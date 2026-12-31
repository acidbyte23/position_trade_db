from __future__ import annotations

import asyncio
import os
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import quote

import plotly.graph_objects as go
from fastapi import Request
from fastapi.responses import FileResponse
from nicegui import Client, app, ui

from market_data import BinanceSpotMarketData
from shared_market_data import SharedMarketData
from runtime_compat import install_asyncio_exception_filter
from liquidity_profile import (
    build_price_aligned_order_book_profile,
    build_volume_profile,
    chart_profile_domains,
)
from monitor import TradeMonitor
from trade_manager import TradeDatabase
from settings_store import DashboardSettings
from price_format import format_price, format_price_pair
from auth_store import (
    AuthStore,
    InvalidMagicLinkError,
    MagicLinkRateLimitError,
    UserRecord,
)
from email_sender import MagicLinkEmailSender
from multi_user_monitor import MultiUserMonitorService
from user_workspace import (
    UserWorkspaceManager,
    WorkspaceNotInitializedError,
)
from env_loader import load_env_file
from database import AppDatabase
from price_alerts import PriceAlertStore
from price_alerts import normalize_symbol as normalize_alert_symbol

from telegram_bot import (
    TelegramBotService,
    TelegramConfig,
    TelegramStore,
)
from exchange_credentials import ExchangeCredentialStore
from blofin_private import BloFinAccountSnapshot, BloFinPrivateClient
from market_data_blofin import BloFinFuturesMarketData
from exchange_execution import BloFinExecutionService, ExchangeExecutionError
from trade_timeline import (
    add_trade_window_shape,
    clipped_trade_window,
    trade_window_style,
)

load_env_file()

PROJECT_DIR = Path(__file__).resolve().parent
ASSETS_DIR = PROJECT_DIR / "assets"
ASSETS_DIR.mkdir(parents=True, exist_ok=True)

ACIDBYTE_LOGO_FILE = ASSETS_DIR / "acid-byte-logo.png"
ACIDBYTE_ICON_FILE = ASSETS_DIR / "acid-byte-icon.png"
ACIDBYTE_FAVICON_FILE = ASSETS_DIR / "acid-byte-icon.png"
ACIDBYTE_APPLE_ICON_FILE = ASSETS_DIR / "apple-touch-icon.png"

ACIDBYTE_LOGO_URL = "/assets/acid-byte-logo.png"
ACIDBYTE_ICON_URL = "/assets/acid-byte-icon.png"
ACIDBYTE_FAVICON_URL = "/assets/acid-byte-icon.png?v=3"
ACIDBYTE_APPLE_ICON_URL = "/assets/apple-touch-icon.png?v=3"

DONATION_ADDRESS = "0x2dda5d9966dca1fb1cbf087296d3921626e553a6"
BLOFIN_PRIVATE_EXECUTION_IMPLEMENTED = True
BLOFIN_PRIVATE_ACCOUNT_READ_IMPLEMENTED = True
BLOFIN_LIVE_TRADING_SERVER_ENABLED = (
    os.getenv("BLOFIN_LIVE_TRADING_SERVER_ENABLED", "0").strip().lower()
    in {"1", "true", "yes", "on"}
)

LOGIN_DISCLAIMER = 'This platform does not provide financial, investment, tax, or legal advice. In Paper Mode, every order, position, deposit, withdrawal, profit, and loss is a virtual record only and no exchange order is submitted. BloFin Real API Mode is a separate, explicitly enabled mode which may submit, cancel, or close real exchange orders and can cause real financial gains or losses. Saving API credentials alone does not enable real trading. Exchange execution may be affected by volatility, slippage, fees, funding, liquidation, insufficient liquidity, delayed or missing data, network outages, exchange downtime, API errors, software defects, and reconciliation failures. You are solely responsible for securing and permissioning your exchange API keys, reviewing every order, monitoring your BloFin account directly, and maintaining the ability to intervene on the exchange. By logging in or enabling an API connection, you accept full responsibility for all use, trading decisions, orders, losses, damages, tax obligations, and other consequences. AcidByte does not guarantee availability, execution, profitability, data accuracy, or loss prevention and is not liable for your decisions, actions, exchange activity, or resulting losses.'

app.add_static_files("/assets", str(ASSETS_DIR))


@app.get("/apple-touch-icon.png", include_in_schema=False)
def apple_touch_icon() -> FileResponse:
    """Serve the conventional URL requested automatically by mobile browsers."""
    return FileResponse(ACIDBYTE_APPLE_ICON_FILE, media_type="image/png")

DATA_DIR = Path(os.getenv("POSITION_CONTROL_DATA_DIR", "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
INITIAL_CAPITAL = os.getenv("INITIAL_CAPITAL", "10000")
APP_BASE_URL = os.getenv("APP_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
AUTH_SESSION_DAYS = max(1, int(os.getenv("AUTH_SESSION_DAYS", "30")))
MAGIC_LINK_TTL_MINUTES = max(
    1,
    int(os.getenv("MAGIC_LINK_TTL_MINUTES", "15")),
)
MAGIC_LINK_MIN_INTERVAL_SECONDS = max(
    0,
    int(os.getenv("MAGIC_LINK_MIN_INTERVAL_SECONDS", "60")),
)


def storage_secret() -> str:
    configured = os.getenv("APP_STORAGE_SECRET", "").strip()
    if configured:
        return configured

    secret_path = DATA_DIR / "app_storage_secret.key"
    if secret_path.exists():
        try:
            os.chmod(secret_path, 0o600)
        except OSError:
            pass
        return secret_path.read_text(encoding="utf-8").strip()

    generated = secrets.token_urlsafe(48)
    secret_path.write_text(generated + "\n", encoding="utf-8")
    try:
        os.chmod(secret_path, 0o600)
    except OSError:
        pass
    return generated


STORAGE_SECRET = storage_secret()
database = AppDatabase.from_environment()
database.assert_schema_ready()
auth_store = AuthStore(database)
workspace_manager = UserWorkspaceManager(
    database,
    initial_capital=INITIAL_CAPITAL,
    currency="USDT",
)
email_sender = MagicLinkEmailSender()
market = SharedMarketData(BinanceSpotMarketData())
monitor_service = MultiUserMonitorService(
    auth_store,
    workspace_manager,
    market,
    poll_seconds=10,
)
telegram_store = TelegramStore(database)
price_alert_store = PriceAlertStore(database)
exchange_credential_store = ExchangeCredentialStore(
    database,
    STORAGE_SECRET,
)
blofin_execution_market = BloFinFuturesMarketData()
exchange_execution_service = BloFinExecutionService(
    database,
    exchange_credential_store,
    blofin_execution_market,
)
telegram_service = TelegramBotService(
    telegram_store,
    TelegramConfig.from_environment(),
    auth_store=auth_store,
    email_sender=email_sender,
    workspace_manager=workspace_manager,
    market=market,
    exchange_credential_store=exchange_credential_store,
    price_alert_store=price_alert_store,
)

GREEN = "#00e676"
BG = "#07110b"
CARD = "#0d1b12"
MUTED = "#8ba394"

def money(value: str | Decimal) -> str:
    return f"{Decimal(value):,.2f}"


def signed_money(value: str | Decimal) -> str:
    number = Decimal(value)
    return f"{number:+,.2f}"


def percentage_price(
    entry_price: str | float | Decimal,
    side: str,
    percentage: str | float | Decimal,
    price_type: str,
) -> Decimal:
    """Return a direction-aware stop-loss or take-profit price."""
    entry = Decimal(str(entry_price))
    pct = Decimal(str(percentage))

    if entry <= 0:
        raise ValueError("Entry price must be greater than zero.")
    if pct <= 0:
        raise ValueError("Percentage must be greater than zero.")
    if side not in {"long", "short"}:
        raise ValueError("Side must be long or short.")
    if price_type not in {"stop", "target"}:
        raise ValueError("price_type must be stop or target.")

    movement = entry * pct / Decimal("100")

    if side == "long":
        result = entry - movement if price_type == "stop" else entry + movement
    else:
        result = entry + movement if price_type == "stop" else entry - movement

    if result <= 0:
        raise ValueError("The selected percentage produces an invalid price.")
    return result


def input_price(value: Decimal) -> float:
    """Keep sufficient precision for micro-priced assets in number inputs."""
    return float(value)



def _canonical_chart_symbol(value: object) -> str:
    """Normalize Binance/BloFin instrument spellings for chart matching."""
    normalized = str(value or "").strip().upper()
    for suffix in ("-SWAP", "_SWAP"):
        if normalized.endswith(suffix):
            normalized = normalized[: -len(suffix)]
    return "".join(
        character
        for character in normalized
        if character.isalnum()
    )


def _chart_decimal(value: object, default: str = "0") -> Decimal:
    try:
        result = Decimal(str(value))
        if result.is_finite():
            return result
    except Exception:
        pass
    return Decimal(default)


def blofin_chart_positions(
    positions: list[dict[str, object]] | None,
    symbol: str,
) -> list[dict[str, object]]:
    """
    Normalize live BloFin futures positions for read-only chart overlays.

    This deliberately does not convert them into paper TradeDatabase rows.
    Exchange position values remain authoritative and are never persisted in
    the virtual ledger.
    """
    wanted = _canonical_chart_symbol(symbol)
    normalized: list[dict[str, object]] = []

    for item in positions or []:
        if _canonical_chart_symbol(item.get("instId")) != wanted:
            continue

        raw_size = _chart_decimal(item.get("positions"))
        if raw_size == 0:
            continue

        position_side = str(
            item.get("positionSide") or "net"
        ).strip().lower()
        side = position_side
        if position_side == "net":
            side = "short" if raw_size < 0 else "long"
        if side not in {"long", "short"}:
            side = "short" if raw_size < 0 else "long"

        average = _chart_decimal(item.get("averagePrice"))
        mark = _chart_decimal(item.get("markPrice"))
        liquidation = _chart_decimal(item.get("liquidationPrice"))
        pnl = _chart_decimal(item.get("unrealizedPnl"))
        leverage = _chart_decimal(item.get("leverage"), "1")

        normalized.append(
            {
                "id": str(
                    item.get("positionId")
                    or item.get("instId")
                    or f"{wanted}-{side}"
                ),
                "instrument": str(item.get("instId") or symbol),
                "side": side,
                "position_side": position_side,
                "size": abs(raw_size),
                "average_price": average,
                "mark_price": mark,
                "liquidation_price": liquidation,
                "unrealized_pnl": pnl,
                "leverage": leverage,
                "margin_mode": str(
                    item.get("marginMode") or "cross"
                ).strip().lower(),
            }
        )

    return normalized



def blofin_chart_tpsl_orders(
    orders: list[dict[str, object]] | None,
    symbol: str,
    position_side: str,
) -> list[dict[str, object]]:
    """
    Return active BloFin TP/SL orders belonging to one chart position.

    Net-mode positions match net TP/SL orders. Hedge-mode long/short positions
    only receive TP/SL orders for that same position side.
    """
    wanted = _canonical_chart_symbol(symbol)
    wanted_side = str(position_side or "net").strip().lower()
    result: list[dict[str, object]] = []

    for item in orders or []:
        if _canonical_chart_symbol(item.get("instId")) != wanted:
            continue

        item_side = str(
            item.get("positionSide") or "net"
        ).strip().lower()
        if item_side != wanted_side:
            continue

        state = str(item.get("state") or "live").strip().lower()
        if state not in {"live", "effective"}:
            continue

        result.append(dict(item))

    return result


def chart_figure(
    symbol: str,
    interval: str,
    trade: dict | None = None,
    calculation: dict | None = None,
    trades_snapshot: list[dict] | None = None,
    price_alerts_snapshot: list[object] | None = None,
    blofin_positions_snapshot: list[dict[str, object]] | None = None,
    blofin_tpsl_snapshot: list[dict[str, object]] | None = None,
    liquidity_mode: str = "Order book",
    liquidity_bins: int = 48,
    show_liquidity: bool = True,
    liquidity_scale: str = "Chart aligned",
    liquidity_width_pct: int = 30,
) -> go.Figure:
    candles = market.candles(symbol, interval, limit=300)
    if not candles:
        raise RuntimeError(
            f"No candle data returned for {symbol} {interval}."
        )

    symbol = symbol.upper()
    x = [c.open_time_iso for c in candles]
    candle_mark = Decimal(str(candles[-1].close))
    visible_start_ms = candles[0].open_time_ms
    visible_end_ms = candles[-1].close_time_ms

    # Scale the price axis from candles only. Entry/exit/SL/TP overlays never
    # compress the price action.
    candle_low = min(
        Decimal(str(c.low))
        for c in candles
    )
    candle_high = max(
        Decimal(str(c.high))
        for c in candles
    )
    candle_span = candle_high - candle_low

    if candle_span <= 0:
        candle_span = max(
            abs(candle_high) * Decimal("0.002"),
            Decimal("0.00000001"),
        )

    candle_padding = candle_span * Decimal("0.04")
    candle_y_range = [
        float(candle_low - candle_padding),
        float(candle_high + candle_padding),
    ]

    fig = go.Figure(
        go.Candlestick(
            x=x,
            open=[float(c.open) for c in candles],
            high=[float(c.high) for c in candles],
            low=[float(c.low) for c in candles],
            close=[float(c.close) for c in candles],
            name=symbol,
            increasing_line_color=GREEN,
            decreasing_line_color="#ff5252",
        )
    )

    profile_summary = None
    profile_axis_title = ""
    profile_price_axis_title = ""
    profile_maximum = Decimal("1")
    profile_y_range = candle_y_range
    profile_uses_independent_y = False
    profile_visible = bool(show_liquidity)

    candle_domain, profile_domain = chart_profile_domains(
        liquidity_width_pct
    )
    candle_panel_end = candle_domain[1]
    profile_panel_start = profile_domain[0]

    if profile_visible:
        if liquidity_mode == "Order book":
            # Use the deepest public snapshot so as much of the candle price
            # range as Binance exposes can be displayed without distorting
            # prices.
            order_book = market.order_book(symbol, limit=5000)

            profile_uses_independent_y = False
            profile_y_range = candle_y_range
            profile_price_axis_title = "Price · shared candle scale"
            profile_y_axis = "y"

            chart_minimum = Decimal(str(candle_y_range[0]))
            chart_maximum = Decimal(str(candle_y_range[1]))
            book_midpoint = (
                order_book.best_bid + order_book.best_ask
            ) / Decimal("2")

            liquidity = build_price_aligned_order_book_profile(
                order_book,
                minimum_price=chart_minimum,
                maximum_price=chart_maximum,
                bins=int(liquidity_bins),
                actual_price=book_midpoint,
            )

            actual_price = liquidity["actual_price"]
            centers = [float(value) for value in liquidity["centers"]]
            bid_values = [
                -float(value)
                for value in liquidity["bids"]
            ]
            ask_values = [
                float(value)
                for value in liquidity["asks"]
            ]
            width = [
                float(value * Decimal("0.88"))
                for value in liquidity["widths"]
            ]
            profile_maximum = max(
                Decimal("1"),
                liquidity["maximum_bin_notional"],
            )

            bid_custom = [
                [
                    float(liquidity["bids"][index]),
                    float(liquidity["asks"][index]),
                    float(
                        liquidity["bids"][index]
                        + liquidity["asks"][index]
                    ),
                    format_price(
                        liquidity["centers"][index]
                        - actual_price,
                        signed=True,
                    ),
                    format_price(liquidity["centers"][index]),
                ]
                for index in range(len(centers))
            ]

            fig.add_trace(
                go.Bar(
                    x=bid_values,
                    y=centers,
                    width=width,
                    orientation="h",
                    xaxis="x2",
                    yaxis="y",
                    name="Bid liquidity",
                    marker=dict(
                        color="rgba(0, 230, 118, 0.78)"
                    ),
                    customdata=bid_custom,
                    hovertemplate=(
                        "<b>Bid liquidity</b><br>"
                        "Price: %{customdata[4]}<br>"
                        "Distance from mark: "
                        "%{customdata[3]}<br>"
                        "Bid notional: "
                        "%{customdata[0]:,.2f} USDT<br>"
                        "Combined bin: "
                        "%{customdata[2]:,.2f} USDT"
                        "<extra></extra>"
                    ),
                    showlegend=False,
                )
            )
            fig.add_trace(
                go.Bar(
                    x=ask_values,
                    y=centers,
                    width=width,
                    orientation="h",
                    xaxis="x2",
                    yaxis="y",
                    name="Ask liquidity",
                    marker=dict(
                        color="rgba(255, 82, 82, 0.78)"
                    ),
                    customdata=bid_custom,
                    hovertemplate=(
                        "<b>Ask liquidity</b><br>"
                        "Price: %{customdata[4]}<br>"
                        "Distance from mark: "
                        "%{customdata[3]}<br>"
                        "Ask notional: "
                        "%{customdata[1]:,.2f} USDT<br>"
                        "Combined bin: "
                        "%{customdata[2]:,.2f} USDT"
                        "<extra></extra>"
                    ),
                    showlegend=False,
                )
            )

            # Subtle halves make the live market price an unmistakable
            # boundary: green liquidity below, red liquidity above.
            fig.add_shape(
                type="rect",
                xref="paper",
                yref="y",
                x0=profile_panel_start,
                x1=1.0,
                y0=candle_y_range[0],
                y1=float(actual_price),
                fillcolor="rgba(0, 230, 118, 0.035)",
                line=dict(width=0),
                layer="below",
            )
            fig.add_shape(
                type="rect",
                xref="paper",
                yref="y",
                x0=profile_panel_start,
                x1=1.0,
                y0=float(actual_price),
                y1=candle_y_range[1],
                fillcolor="rgba(255, 82, 82, 0.035)",
                line=dict(width=0),
                layer="below",
            )

            # The actual market price is the exact separator between the two
            # order-book halves. It shares the candle price coordinate but is
            # clipped horizontally to the right-side profile panel.
            fig.add_shape(
                type="line",
                xref="paper",
                yref="y",
                x0=profile_panel_start,
                x1=1.0,
                y0=float(actual_price),
                y1=float(actual_price),
                line=dict(
                    color="#f5f5f5",
                    width=2,
                    dash="solid",
                ),
                opacity=0.88,
            )
            fig.add_annotation(
                xref="paper",
                yref="y",
                x=0.997,
                y=float(actual_price),
                text=f"MARK · {format_price(actual_price)}",
                showarrow=False,
                xanchor="right",
                yanchor="bottom",
                font=dict(
                    size=10,
                    color="#ffffff",
                ),
                bgcolor="rgba(7, 17, 11, 0.92)",
                bordercolor="#ffffff",
                borderwidth=1,
                borderpad=3,
            )

            for label, price, color in (
                (
                    "BID WALL",
                    liquidity["bid_wall_price"],
                    GREEN,
                ),
                (
                    "ASK WALL",
                    liquidity["ask_wall_price"],
                    "#ff5252",
                ),
            ):
                if price is not None:
                    fig.add_shape(
                        type="line",
                        xref="paper",
                        yref="y",
                        x0=profile_panel_start,
                        x1=1.0,
                        y0=float(price),
                        y1=float(price),
                        line=dict(
                            color=color,
                            width=2,
                            dash="dot",
                        ),
                    )
                    fig.add_annotation(
                        xref="paper",
                        yref="y",
                        x=0.995,
                        y=float(price),
                        text=label,
                        showarrow=False,
                        xanchor="right",
                        yanchor="bottom",
                        font=dict(size=9, color=color),
                        bgcolor="rgba(7, 17, 11, 0.75)",
                    )

            imbalance = liquidity["imbalance_pct"]
            imbalance_color = (
                GREEN if imbalance >= 0 else "#ff6b6b"
            )

            profile_summary = (
                f"<b>PRICE-ALIGNED ORDER BOOK · "
                f"{liquidity_bins} BINS</b><br>"
                f"Mark&nbsp;&nbsp;<b>"
                f"{format_price(actual_price)}</b><br>"
                f"Best bid / ask&nbsp;&nbsp;<b>"
                f"{format_price_pair(
                    liquidity['best_bid'],
                    liquidity['best_ask'],
                )}</b><br>"
                f"Visible bid depth&nbsp;&nbsp;<b>"
                f"{liquidity['total_bid']:,.0f} USDT</b><br>"
                f"Visible ask depth&nbsp;&nbsp;<b>"
                f"{liquidity['total_ask']:,.0f} USDT</b><br>"
                f"Imbalance&nbsp;&nbsp;"
                f"<b><span style='color:{imbalance_color}'>"
                f"{imbalance:+.2f}%</span></b><br>"
                f"Spread&nbsp;&nbsp;<b>"
                f"{format_price(liquidity['spread'])} "
                f"({liquidity['spread_bps']:.2f} bps)</b><br>"
                f"Levels in view&nbsp;&nbsp;<b>"
                f"{liquidity['visible_bid_levels']} bids / "
                f"{liquidity['visible_ask_levels']} asks</b><br>"
                f"Book coverage of chart&nbsp;&nbsp;<b>"
                f"{liquidity['visible_depth_coverage_pct']:.2f}%"
                f"</b>"
            )
            profile_axis_title = (
                "BIDS ← DEPTH · 0 · DEPTH → ASKS"
            )
        else:
            profile_uses_independent_y = False
            profile_y_range = candle_y_range
            profile_price_axis_title = "Price · shared candle scale"
            liquidity = build_volume_profile(
                candles,
                bins=int(liquidity_bins),
                value_area_fraction=Decimal("0.70"),
            )
            centers = [float(value) for value in liquidity["centers"]]
            buy_values = [
                float(value)
                for value in liquidity["buy"]
            ]
            sell_values = [
                -float(value)
                for value in liquidity["sell"]
            ]
            width = [
                float(liquidity["bin_size"] * Decimal("0.88"))
                for _ in centers
            ]
            profile_maximum = max(
                Decimal("1"),
                liquidity["maximum_bin_volume"],
            )

            colors_buy = []
            colors_sell = []
            classifications = []
            for index in range(len(centers)):
                if index == liquidity["poc_index"]:
                    colors_buy.append("rgba(255, 193, 7, 0.92)")
                    colors_sell.append("rgba(255, 193, 7, 0.92)")
                    classifications.append("POC")
                elif (
                    liquidity["value_low_index"]
                    <= index
                    <= liquidity["value_high_index"]
                ):
                    colors_buy.append("rgba(0, 230, 118, 0.72)")
                    colors_sell.append("rgba(255, 82, 82, 0.72)")
                    classifications.append("Value area")
                else:
                    colors_buy.append("rgba(0, 230, 118, 0.28)")
                    colors_sell.append("rgba(255, 82, 82, 0.28)")
                    classifications.append("Outside value area")

            custom = [
                [
                    float(liquidity["buy"][index]),
                    float(liquidity["sell"][index]),
                    float(liquidity["totals"][index]),
                    classifications[index],
                    format_price(liquidity["centers"][index]),
                ]
                for index in range(len(centers))
            ]

            fig.add_trace(
                go.Bar(
                    x=sell_values,
                    y=centers,
                    width=width,
                    orientation="h",
                    xaxis="x2",
                    yaxis="y",
                    marker=dict(color=colors_sell),
                    customdata=custom,
                    hovertemplate=(
                        "<b>Candle volume profile</b><br>"
                        "Price bin: %{customdata[4]}<br>"
                        "Estimated sell volume: %{customdata[1]:,.4f}<br>"
                        "Estimated buy volume: %{customdata[0]:,.4f}<br>"
                        "Total volume: %{customdata[2]:,.4f}<br>"
                        "%{customdata[3]}"
                        "<extra></extra>"
                    ),
                    showlegend=False,
                )
            )
            fig.add_trace(
                go.Bar(
                    x=buy_values,
                    y=centers,
                    width=width,
                    orientation="h",
                    xaxis="x2",
                    yaxis="y",
                    marker=dict(color=colors_buy),
                    customdata=custom,
                    hovertemplate=(
                        "<b>Candle volume profile</b><br>"
                        "Price bin: %{customdata[4]}<br>"
                        "Estimated buy volume: %{customdata[0]:,.4f}<br>"
                        "Estimated sell volume: %{customdata[1]:,.4f}<br>"
                        "Total volume: %{customdata[2]:,.4f}<br>"
                        "%{customdata[3]}"
                        "<extra></extra>"
                    ),
                    showlegend=False,
                )
            )

            for label, price, color, dash, width_value in (
                (
                    "POC",
                    liquidity["poc_price"],
                    "#ffc107",
                    "solid",
                    2,
                ),
                (
                    "VAH",
                    liquidity["value_area_high"],
                    "#90a4ae",
                    "dot",
                    1,
                ),
                (
                    "VAL",
                    liquidity["value_area_low"],
                    "#90a4ae",
                    "dot",
                    1,
                ),
            ):
                fig.add_shape(
                    type="line",
                    xref="paper",
                    yref="y",
                    x0=0.0,
                    x1=1.0,
                    y0=float(price),
                    y1=float(price),
                    line=dict(
                        color=color,
                        width=width_value,
                        dash=dash,
                    ),
                    opacity=0.72,
                )
                fig.add_annotation(
                    xref="paper",
                    yref="y",
                    x=0.995,
                    y=float(price),
                    text=label,
                    showarrow=False,
                    xanchor="right",
                    yanchor="bottom",
                    font=dict(size=9, color=color),
                    bgcolor="rgba(7, 17, 11, 0.75)",
                )

            delta = liquidity["directional_delta"]
            delta_color = GREEN if delta >= 0 else "#ff6b6b"
            hvn_text = ", ".join(
                format_price(price)
                for price in liquidity[
                    "high_volume_node_prices"
                ]
            ) or "—"
            lvn_text = ", ".join(
                format_price(price)
                for price in liquidity[
                    "low_volume_node_prices"
                ]
            ) or "—"

            profile_summary = (
                f"<b>CANDLE VOLUME PROFILE · "
                f"{liquidity_bins} BINS · VA70%</b><br>"
                f"POC&nbsp;&nbsp;<b>"
                f"{format_price(liquidity['poc_price'])}</b><br>"
                f"VAH / VAL&nbsp;&nbsp;<b>"
                f"{format_price_pair(
                    liquidity['value_area_high'],
                    liquidity['value_area_low'],
                )}</b><br>"
                f"Directional delta&nbsp;&nbsp;"
                f"<b><span style='color:{delta_color}'>"
                f"{delta:+,.4f}</span></b><br>"
                f"HVN&nbsp;&nbsp;<b>{hvn_text}</b><br>"
                f"LVN&nbsp;&nbsp;<b>{lvn_text}</b>"
            )
            profile_axis_title = "SELL ← VOLUME → BUY"

        if profile_summary:
            fig.add_annotation(
                xref="paper",
                yref="paper",
                x=0.995,
                y=0.012,
                xanchor="right",
                yanchor="bottom",
                align="left",
                showarrow=False,
                text=profile_summary,
                bgcolor="rgba(13, 27, 18, 0.94)",
                bordercolor="#355844",
                borderwidth=1,
                borderpad=8,
                font=dict(size=10, color="#e7fff0"),
            )

    selected_trade_id = trade.get("id") if trade else None
    if trades_snapshot is None:
        trades_snapshot = []
    if price_alerts_snapshot is None:
        price_alerts_snapshot = []
    if blofin_positions_snapshot is None:
        blofin_positions_snapshot = []
    if blofin_tpsl_snapshot is None:
        blofin_tpsl_snapshot = []

    symbol_blofin_positions = blofin_chart_positions(
        blofin_positions_snapshot,
        symbol,
    )

    symbol_trades = [
        item
        for item in trades_snapshot
        if str(item.get("symbol", "")).upper() == symbol
    ]
    symbol_open_trades = [
        item
        for item in symbol_trades
        if item.get("status") == "open"
    ]
    symbol_pending_orders = [
        item
        for item in symbol_trades
        if item.get("status") == "pending"
    ]

    def timestamp_ms(value: str | None) -> int | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = parsed.astimezone()
            return int(parsed.timestamp() * 1000)
        except (TypeError, ValueError):
            return None

    def visible_timestamp(value: str | None) -> bool:
        value_ms = timestamp_ms(value)
        return bool(
            value_ms is not None
            and visible_start_ms <= value_ms <= visible_end_ms
        )

    total_unrealized = Decimal("0")
    total_margin = Decimal("0")
    total_stop_risk = Decimal("0")
    position_rows: list[str] = []

    for index, position in enumerate(
        symbol_blofin_positions,
        start=1,
    ):
        entry = Decimal(str(position["average_price"]))
        mark_price = Decimal(str(position["mark_price"]))
        liquidation = Decimal(str(position["liquidation_price"]))
        pnl = Decimal(str(position["unrealized_pnl"]))
        side = str(position["side"]).upper()
        size = Decimal(str(position["size"]))
        leverage = Decimal(str(position["leverage"]))
        margin_mode = str(position["margin_mode"]).upper()
        short_id = str(position["id"])[:8]

        # Entry is the primary visual indicator that a real BloFin position
        # exists on this market.
        if entry > 0:
            entry_color = (
                "#ffb74d" if side == "LONG" else "#ff8a65"
            )
            pnl_prefix = "+" if pnl >= 0 else ""
            fig.add_hline(
                y=float(entry),
                line_width=2.4,
                line_color=entry_color,
                line_dash="solid",
                opacity=0.95,
                annotation_text=(
                    f"BLOFIN {side} · E {format_price(entry)} · "
                    f"{leverage:g}x · {size:g} contracts · "
                    f"PnL {pnl_prefix}{pnl:,.2f} USDT"
                ),
                annotation_position=(
                    "top left"
                    if index % 2
                    else "bottom left"
                ),
                annotation_font_size=10,
                annotation_font_color=entry_color,
            )

        # BloFin mark price can differ slightly from the public candle close.
        # Showing it separately makes the exchange PnL source explicit.
        if mark_price > 0:
            fig.add_hline(
                y=float(mark_price),
                line_width=1.2,
                line_color="#29b6f6",
                line_dash="dot",
                opacity=0.75,
                annotation_text=(
                    f"BLOFIN MARK · {format_price(mark_price)}"
                ),
                annotation_position="bottom right",
                annotation_font_size=9,
                annotation_font_color="#29b6f6",
            )

        if liquidation > 0:
            fig.add_hline(
                y=float(liquidation),
                line_width=1.5,
                line_color="#ff1744",
                line_dash="dash",
                opacity=0.8,
                annotation_text=(
                    f"BLOFIN LIQ · {format_price(liquidation)} · "
                    f"{margin_mode}"
                ),
                annotation_position="bottom left",
                annotation_font_size=9,
                annotation_font_color="#ff5252",
            )

        matching_tpsl = blofin_chart_tpsl_orders(
            blofin_tpsl_snapshot,
            str(position["instrument"]),
            str(position["position_side"]),
        )
        drawn_tpsl_levels: set[tuple[str, Decimal, str]] = set()

        for tpsl_index, tpsl in enumerate(
            matching_tpsl,
            start=1,
        ):
            for kind, field, trigger_type_field, color in (
                (
                    "TP",
                    "tpTriggerPrice",
                    "tpTriggerPriceType",
                    GREEN,
                ),
                (
                    "SL",
                    "slTriggerPrice",
                    "slTriggerPriceType",
                    "#ff5252",
                ),
            ):
                trigger_price = _chart_decimal(tpsl.get(field))
                if trigger_price <= 0:
                    continue

                trigger_type = str(
                    tpsl.get(trigger_type_field) or "last"
                ).strip().upper()
                key = (kind, trigger_price, trigger_type)
                if key in drawn_tpsl_levels:
                    continue
                drawn_tpsl_levels.add(key)

                tpsl_id = str(
                    tpsl.get("tpslId")
                    or tpsl.get("clientOrderId")
                    or ""
                )[:6]
                id_suffix = f" · {tpsl_id}" if tpsl_id else ""

                fig.add_hline(
                    y=float(trigger_price),
                    line_width=1.8,
                    line_color=color,
                    line_dash="dash",
                    opacity=0.95,
                    annotation_text=(
                        f"BLOFIN {kind} · "
                        f"{format_price(trigger_price)} · "
                        f"{trigger_type}{id_suffix}"
                    ),
                    annotation_position=(
                        "top right"
                        if (tpsl_index + index) % 2
                        else "bottom right"
                    ),
                    annotation_font_size=10,
                    annotation_font_color=color,
                )

    for index, item in enumerate(symbol_pending_orders, start=1):
        limit_price = Decimal(str(item["entry_price"]))
        short_id = str(item["id"])[:6]
        is_selected = item.get("id") == selected_trade_id
        fig.add_hline(
            y=float(limit_price),
            line_width=3 if is_selected else 1.5,
            line_color="#f7c948",
            line_dash="dot",
            opacity=1.0 if is_selected else 0.75,
            annotation_text=(
                f"{short_id} LIMIT · {format_price(limit_price)}"
            ),
            annotation_position=(
                "top right" if index % 2 else "bottom right"
            ),
            annotation_font_size=10,
            annotation_font_color="#f7c948",
        )

    symbol_active_alerts = [
        item
        for item in price_alerts_snapshot
        if (
            str(getattr(item, "symbol", "")).upper() == symbol
            and str(getattr(item, "status", "")).lower() == "active"
        )
    ]

    for index, item in enumerate(symbol_active_alerts, start=1):
        target_price = Decimal(str(getattr(item, "target_price")))
        direction = str(getattr(item, "direction", "above")).lower()
        short_id = str(getattr(item, "id", ""))[:6]
        note = str(getattr(item, "note", "") or "").strip()
        line_color = "#c77dff" if direction == "above" else "#ff9ff3"
        direction_label = "ALERT ABOVE" if direction == "above" else "ALERT BELOW"
        note_suffix = f" · {note}" if note else ""

        fig.add_hline(
            y=float(target_price),
            line_width=1.6,
            line_color=line_color,
            line_dash="dot",
            opacity=0.9,
            annotation_text=(
                f"{short_id} {direction_label} · "
                f"{format_price(target_price)}{note_suffix}"
            ),
            annotation_position=(
                "top left" if index % 2 else "bottom left"
            ),
            annotation_font_size=10,
            annotation_font_color=line_color,
        )

    # Draw live risk levels and statistics for each open position.
    for index, item in enumerate(symbol_open_trades, start=1):
        entry = Decimal(str(item["entry_price"]))
        stop = Decimal(str(item["stop_loss"]))
        target_raw = item.get("take_profit")
        target = (
            Decimal(str(target_raw))
            if target_raw not in (None, "")
            else None
        )
        quantity = Decimal(str(item["quantity"]))
        side = str(item["side"]).lower()
        short_id = str(item["id"])[:6]
        is_selected = item.get("id") == selected_trade_id

        if side == "long":
            unrealized = (candle_mark - entry) * quantity
        else:
            unrealized = (entry - candle_mark) * quantity

        leverage = Decimal(
            str(
                item.get("selected_leverage")
                or item.get("leverage_used")
                or item.get("max_leverage")
                or "1"
            )
        )
        notional = Decimal(
            str(item.get("notional") or quantity * entry)
        )
        margin = Decimal(
            str(
                item.get("margin_required")
                or notional / leverage
            )
        )
        risk = Decimal(
            str(item.get("risk_amount") or "0")
        )

        margin_return_pct = (
            unrealized / margin * Decimal("100")
            if margin > 0
            else Decimal("0")
        )
        current_r = (
            unrealized / risk
            if risk > 0
            else Decimal("0")
        )

        total_unrealized += unrealized
        total_margin += margin
        total_stop_risk += risk

        pnl_color = (
            GREEN if unrealized >= 0 else "#ff6b6b"
        )
        selected_marker = "● " if is_selected else ""

        position_rows.append(
            f"{selected_marker}<b>{short_id} "
            f"{side.upper()}</b>"
            f" &nbsp; Qty {quantity}"
            f" &nbsp; {leverage:.2f}x"
            f" &nbsp; PnL "
            f"<span style='color:{pnl_color}'>"
            f"{unrealized:+,.2f} USDT</span>"
            f" &nbsp; Margin return "
            f"<span style='color:{pnl_color}'>"
            f"{margin_return_pct:+.2f}%</span>"
            f" &nbsp; {current_r:+.2f}R"
        )

        width = 3 if is_selected else 1.4
        opacity = 1.0 if is_selected else 0.62

        for label, value, color, dash in (
            ("E", entry, "#4fc3f7", "solid"),
            ("SL", stop, "#ff5252", "dash"),
            ("TP", target, GREEN, "dash"),
        ):
            if value is None:
                continue
            fig.add_hline(
                y=float(value),
                line_width=width,
                line_color=color,
                line_dash=dash,
                opacity=opacity,
                annotation_text=(
                    f"{short_id} {label} · "
                    f"{format_price(value)}"
                ),
                annotation_position=(
                    "top right"
                    if index % 2
                    else "bottom right"
                ),
                annotation_font_size=10,
                annotation_font_color=color,
            )

    # Shade the time during which every stored trade was active. The window
    # is clipped to the loaded candles and attached only to the candle x-axis,
    # so it cannot affect time-axis autorange or cover the liquidity panel.
    trade_window_count = 0
    for timeline_trade in symbol_trades:
        if timeline_trade.get("status") in {
            "pending", "cancelled", "rejected"
        }:
            continue
        visible_window = clipped_trade_window(
            timeline_trade,
            visible_start_ms=visible_start_ms,
            visible_end_ms=visible_end_ms,
        )
        if visible_window is None:
            continue

        window_start, window_end = visible_window
        window_style = trade_window_style(
            timeline_trade,
            selected_trade_id=selected_trade_id,
        )
        short_window_id = str(timeline_trade.get("id", ""))[:6]
        window_side = str(
            timeline_trade.get("side", "long")
        ).upper()
        window_status = str(
            timeline_trade.get("status", "open")
        ).upper()

        add_trade_window_shape(
            fig,
            start=window_start,
            end=window_end,
            style=window_style,
        )

        # A small top label makes adjacent or overlapping trade windows
        # identifiable without obscuring candles.
        fig.add_annotation(
            x=window_start,
            y=0.995,
            xref="x",
            yref="paper",
            text=(
                f"{short_window_id} {window_side} "
                f"{window_status}"
            ),
            showarrow=False,
            xanchor="left",
            yanchor="top",
            font=dict(
                size=8,
                color=window_style["border_color"],
            ),
            bgcolor="rgba(7, 17, 11, 0.70)",
            borderpad=2,
        )
        trade_window_count += 1

    # Draw the lifecycle for open and closed trades. Historical points are
    # filtered to the visible candle window so they cannot stretch the x-axis.
    lifecycle_count = 0
    for item in symbol_trades:
        if item.get("status") in {
            "pending", "cancelled", "rejected"
        }:
            continue
        opened_at = item.get("opened_at")
        closed_at = (
            item.get("trigger_candle_close_time")
            or item.get("closed_at")
        )
        entry = Decimal(str(item["entry_price"]))
        side = str(item["side"]).lower()
        quantity = Decimal(str(item["quantity"]))
        short_id = str(item["id"])[:6]
        status = item.get("status", "open")
        open_visible = visible_timestamp(opened_at)
        close_visible = visible_timestamp(closed_at)

        start_color = (
            GREEN if side == "long" else "#ff8a65"
        )
        start_symbol = (
            "triangle-up"
            if side == "long"
            else "triangle-down"
        )

        if open_visible:
            fig.add_trace(
                go.Scatter(
                    x=[opened_at],
                    y=[float(entry)],
                    mode="markers",
                    marker=dict(
                        size=11,
                        symbol=start_symbol,
                        color=start_color,
                        line=dict(
                            width=1,
                            color="#07110b",
                        ),
                    ),
                    name=f"{short_id} start",
                    hovertemplate=(
                        f"<b>{short_id} START</b><br>"
                        f"{side.upper()}<br>"
                        f"Entry: {format_price(entry)}<br>"
                        f"Quantity: {quantity}<br>"
                        f"Opened: {opened_at}"
                        "<extra></extra>"
                    ),
                    showlegend=False,
                )
            )
            lifecycle_count += 1

        if status != "closed" or not item.get("exit_price"):
            continue

        exit_price = Decimal(str(item["exit_price"]))
        net_pnl = Decimal(str(item.get("net_pnl") or "0"))
        exit_color = (
            GREEN if net_pnl >= 0 else "#ff5252"
        )
        close_reason = (
            item.get("close_reason") or "closed"
        )
        close_source = (
            item.get("close_source") or "manual"
        )
        detected_at = item.get("detected_at")

        # Connect entry to exit only when both points are in the visible
        # candle window. This makes trade duration and direction obvious.
        if open_visible and close_visible:
            fig.add_trace(
                go.Scatter(
                    x=[opened_at, closed_at],
                    y=[float(entry), float(exit_price)],
                    mode="lines",
                    line=dict(
                        width=1.5,
                        dash="dot",
                        color=exit_color,
                    ),
                    opacity=0.72,
                    hoverinfo="skip",
                    showlegend=False,
                )
            )

        if close_visible:
            fig.add_trace(
                go.Scatter(
                    x=[closed_at],
                    y=[float(exit_price)],
                    mode="markers",
                    marker=dict(
                        size=12,
                        symbol="x",
                        color=exit_color,
                        line=dict(
                            width=2,
                            color=exit_color,
                        ),
                    ),
                    name=f"{short_id} end",
                    hovertemplate=(
                        f"<b>{short_id} END</b><br>"
                        f"Exit: {format_price(exit_price)}<br>"
                        f"Net PnL: {net_pnl:+,.2f} USDT<br>"
                        f"Reason: {close_reason}<br>"
                        f"Source: {close_source}<br>"
                        f"Closed: {closed_at}<br>"
                        f"Detected: {detected_at or 'same time'}"
                        "<extra></extra>"
                    ),
                    showlegend=False,
                )
            )
            lifecycle_count += 1

    if symbol_open_trades:
        aggregate_color = (
            GREEN if total_unrealized >= 0 else "#ff6b6b"
        )
        positions_summary = (
            f"<b>OPEN POSITIONS · {symbol} · "
            f"{len(symbol_open_trades)}</b><br>"
            f"Mark {format_price(candle_mark)}"
            f" &nbsp; Total PnL "
            f"<span style='color:{aggregate_color}'>"
            f"{total_unrealized:+,.2f} USDT</span>"
            f" &nbsp; Margin {total_margin:,.2f} USDT"
            f" &nbsp; Stop risk "
            f"{total_stop_risk:,.2f} USDT"
            f"<br>"
            + "<br>".join(position_rows)
        )
        fig.add_annotation(
            xref="paper",
            yref="paper",
            x=(
                candle_panel_end - 0.008
                if profile_visible
                else 0.995
            ),
            y=0.985,
            xanchor="right",
            yanchor="top",
            align="left",
            showarrow=False,
            text=positions_summary,
            bgcolor="rgba(13, 27, 18, 0.94)",
            bordercolor=aggregate_color,
            borderwidth=1,
            borderpad=9,
            font=dict(
                size=11,
                color="#e7fff0",
            ),
        )

    # Keep the unsaved calculator preview visible alongside stored trades.
    if calculation:
        entry = Decimal(str(calculation["entry_price"]))
        stop = Decimal(str(calculation["stop_loss"]))
        target_raw = calculation.get("take_profit")
        target = (
            Decimal(str(target_raw))
            if target_raw not in (None, "")
            else None
        )

        fig.add_hrect(
            y0=float(min(entry, stop)),
            y1=float(max(entry, stop)),
            fillcolor="rgba(255, 82, 82, 0.08)",
            line_width=0,
            layer="below",
        )
        if target is not None:
            fig.add_hrect(
                y0=float(min(entry, target)),
                y1=float(max(entry, target)),
                fillcolor="rgba(0, 230, 118, 0.06)",
                line_width=0,
                layer="below",
            )

        for label, value, color in (
            ("Preview entry", entry, "#4fc3f7"),
            ("Preview stop", stop, "#ff5252"),
            ("Preview target", target, GREEN),
        ):
            if value is not None:
                fig.add_hline(
                    y=float(value),
                    line_dash="dot",
                    line_width=2,
                    line_color=color,
                    annotation_text=(
                        f"{label.title()} · "
                        f"{format_price(value)}"
                    ),
                    annotation_position="top left",
                )

        side = str(calculation["side"]).upper()
        tp_summary = ""
        if calculation.get(
            "estimated_tp_gross_pnl"
        ) is not None:
            tp_summary = (
                f"TP gross profit&nbsp;&nbsp;<b>"
                f"{money(calculation['estimated_tp_gross_pnl'])} "
                f"USDT</b><br>"
                f"TP return on margin&nbsp;&nbsp;<b>"
                f"{Decimal(calculation['estimated_tp_return_on_margin_pct']):.2f}%"
                f"</b><br>"
                f"TP return on capital&nbsp;&nbsp;<b>"
                f"{Decimal(calculation['estimated_tp_return_on_sizing_capital_pct']):.2f}%"
                f"</b><br>"
                f"Reward / risk&nbsp;&nbsp;<b>"
                f"{Decimal(calculation['estimated_tp_reward_to_risk']):.2f}R"
                f"</b><br>"
            )

        preview_summary = (
            f"<b>POSITION PREVIEW · {symbol} · "
            f"{side}</b><br>"
            f"Quantity&nbsp;&nbsp;<b>"
            f"{calculation['quantity']}</b><br>"
            f"Notional&nbsp;&nbsp;<b>"
            f"{money(calculation['notional'])} "
            f"USDT</b><br>"
            f"Risk&nbsp;&nbsp;<b>"
            f"{money(calculation['risk_amount'])} USDT "
            f"({Decimal(calculation['actual_risk_pct']):.2f}%)"
            f"</b><br>"
            f"Stop distance&nbsp;&nbsp;<b>"
            f"{Decimal(calculation['stop_distance_pct']):.2f}%"
            f"</b><br>"
            f"Selected leverage&nbsp;&nbsp;<b>"
            f"{Decimal(calculation['selected_leverage']):.2f}x"
            f"</b><br>"
            f"Required margin&nbsp;&nbsp;<b>"
            f"{money(calculation['margin_required'])} "
            f"USDT</b><br>"
            f"{tp_summary}"
            f"Capital after all stops&nbsp;&nbsp;<b>"
            f"{money(calculation['capital_after_all_stops'])} "
            f"USDT</b>"
        )
        fig.add_annotation(
            xref="paper",
            yref="paper",
            x=0.012,
            y=0.985,
            xanchor="left",
            yanchor="top",
            align="left",
            showarrow=False,
            text=preview_summary,
            bgcolor="rgba(13, 27, 18, 0.94)",
            bordercolor=GREEN,
            borderwidth=1,
            borderpad=9,
            font=dict(
                size=12,
                color="#e7fff0",
            ),
        )

    if profile_visible:
        fig.add_shape(
            type="rect",
            xref="paper",
            yref="paper",
            x0=profile_panel_start,
            x1=1.0,
            y0=0.0,
            y1=1.0,
            fillcolor="rgba(13, 27, 18, 0.22)",
            line=dict(width=0),
            layer="below",
        )
        fig.add_shape(
            type="line",
            xref="paper",
            yref="paper",
            x0=profile_panel_start - 0.01,
            x1=profile_panel_start - 0.01,
            y0=0.0,
            y1=1.0,
            line=dict(
                color="rgba(139, 163, 148, 0.55)",
                width=1.5,
            ),
        )

    viewport_key = f"{symbol}:{interval}"
    title_suffix = (
        f" · {len(symbol_open_trades)} open"
        if symbol_open_trades
        else ""
    )
    if symbol_active_alerts:
        title_suffix += f" · {len(symbol_active_alerts)} alert"
        if len(symbol_active_alerts) != 1:
            title_suffix += "s"
    if symbol_blofin_positions:
        title_suffix += (
            f" · {len(symbol_blofin_positions)} BloFin position"
        )
        if len(symbol_blofin_positions) != 1:
            title_suffix += "s"
    if symbol_pending_orders:
        title_suffix += f" · {len(symbol_pending_orders)} pending limit"
        if len(symbol_pending_orders) != 1:
            title_suffix += "s"
    if trade_window_count:
        title_suffix += f" · {trade_window_count} trade window"
        if trade_window_count != 1:
            title_suffix += "s"
    if lifecycle_count:
        title_suffix += " · lifecycle"
    if calculation:
        title_suffix += " · position preview"

    fig.update_layout(
        template="plotly_dark",
        paper_bgcolor=BG,
        plot_bgcolor=BG,
        height=max(
            570,
            500 + len(symbol_open_trades) * 18,
        ),
        margin=dict(l=15, r=15, t=35, b=20),
        xaxis=dict(
            domain=(
                candle_domain
                if profile_visible
                else [0.0, 1.0]
            ),
            rangeslider=dict(visible=False),
        ),
        xaxis2=dict(
            domain=profile_domain,
            anchor="y",
            side="top",
            visible=profile_visible,
            showgrid=False,
            zeroline=True,
            zerolinecolor="#486055",
            zerolinewidth=1,
            showticklabels=False,
            range=[
                -float(profile_maximum) * 1.08,
                float(profile_maximum) * 1.08,
            ],
            title=dict(
                text=profile_axis_title,
                font=dict(size=9, color=MUTED),
            ),
            fixedrange=True,
        ),
        yaxis=dict(
            domain=[0.0, 1.0],
            range=candle_y_range,
            autorange=False,
            fixedrange=False,
            side="left",
        ),
        yaxis2=dict(
            domain=[0.0, 1.0],
            anchor="x2",
            side="right",
            visible=False,
            range=profile_y_range,
            autorange=False,
            fixedrange=False,
            showgrid=True,
            gridcolor="rgba(139, 163, 148, 0.10)",
            zeroline=False,
            tickfont=dict(size=9, color=MUTED),
            tickformat=",.2f",
            title=dict(
                text=profile_price_axis_title,
                font=dict(size=9, color=MUTED),
            ),
        ),
        title=f"{symbol} · {interval}{title_suffix}",
        font=dict(color="#dfffea"),
        hovermode="x unified",
        uirevision=viewport_key,
        showlegend=False,
        barmode="relative",
        bargap=0.02,
    )
    return fig




def _axis_range(values: list[float], minimum_span: float) -> list[float]:
    if not values:
        return [-minimum_span, minimum_span]
    low = min(values)
    high = max(values)
    if low == high:
        padding = max(minimum_span, abs(low) * 0.10)
        return [low - padding, high + padding]
    padding = max((high - low) * 0.12, minimum_span * 0.05)
    return [low - padding, high + padding]



def portfolio_range_selector() -> dict[str, object]:
    """Fixed time windows displayed above the portfolio chart."""
    return {
        "buttons": [
            {
                "count": 1,
                "label": "1D",
                "step": "day",
                "stepmode": "backward",
            },
            {
                "count": 7,
                "label": "1W",
                "step": "day",
                "stepmode": "backward",
            },
            {
                "count": 1,
                "label": "1M",
                "step": "month",
                "stepmode": "backward",
            },
            {
                "count": 6,
                "label": "6M",
                "step": "month",
                "stepmode": "backward",
            },
            {
                "count": 1,
                "label": "1Y",
                "step": "year",
                "stepmode": "backward",
            },
            {
                "count": 4,
                "label": "4Y",
                "step": "year",
                "stepmode": "backward",
            },
            {
                "label": "ALL",
                "step": "all",
            },
        ],
        "x": 1.0,
        "xanchor": "right",
        "y": 1.18,
        "yanchor": "top",
        "bgcolor": "rgba(13, 27, 18, 0.94)",
        "activecolor": "rgba(0, 230, 118, 0.30)",
        "bordercolor": "rgba(0, 230, 118, 0.45)",
        "borderwidth": 1,
        "font": {
            "color": "#dfffea",
            "size": 11,
        },
    }



def _portfolio_from_date_utc(
    from_date: object,
) -> datetime | None:
    if from_date in (None, ""):
        return None
    try:
        return datetime.strptime(
            str(from_date),
            "%Y-%m-%d",
        ).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _portfolio_timestamp_utc(
    value: object,
) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        raw = str(value).strip()
        if raw.isdigit():
            milliseconds = int(raw)
            if milliseconds < 10_000_000_000:
                milliseconds *= 1000
            return datetime.fromtimestamp(
                milliseconds / 1000,
                tz=timezone.utc,
            )
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _portfolio_in_date_range(
    timestamp: object,
    from_date: object,
) -> bool:
    threshold = _portfolio_from_date_utc(from_date)
    if threshold is None:
        return True
    parsed = _portfolio_timestamp_utc(timestamp)
    return parsed is not None and parsed >= threshold



def _portfolio_chart_mode(value: object) -> str:
    mode = str(value or "portfolio_size").strip().lower()
    return mode if mode in {"portfolio_size", "gain_pct"} else "portfolio_size"


def _gain_since_baseline(
    value: object,
    baseline: Decimal | None,
) -> float:
    current = _blofin_decimal(value)
    if baseline is None or baseline == 0:
        return 0.0
    return float(((current / baseline) - Decimal("1")) * Decimal("100"))


def _first_portfolio_baseline(
    series: list[tuple[object, object]],
) -> Decimal | None:
    ordered: list[tuple[datetime, Decimal]] = []
    for timestamp, value in series:
        parsed = _portfolio_timestamp_utc(timestamp)
        amount = _blofin_decimal(value)
        if parsed is None or amount <= 0:
            continue
        ordered.append((parsed, amount))
    if not ordered:
        return None
    ordered.sort(key=lambda item: item[0])
    return ordered[0][1]


def portfolio_yield_figure(
    db_instance: TradeDatabase,
    live_state: dict[str, object],
    *,
    from_date: str | None = None,
    chart_mode: str = "portfolio_size",
) -> go.Figure:
    """
    Build a Paper-only portfolio chart.

    `portfolio_size` plots Paper capital/equity in USDT.
    `gain_pct` rebases the first available Paper portfolio value at/after the
    saved From date to 0.00% and plots percentage change from that baseline.

    BloFin data is never accepted by this function.
    """
    mode = _portfolio_chart_mode(chart_mode)

    history = [
        point
        for point in db_instance.portfolio_history()
        if _portfolio_in_date_range(
            point.get("timestamp"),
            from_date,
        )
    ]
    snapshots_raw = [
        item
        for item in list(live_state.get("snapshots", []))
        if isinstance(item, dict)
        and _portfolio_in_date_range(
            item.get("timestamp"),
            from_date,
        )
    ]

    snapshots_by_time = {
        str(item["timestamp"]): item
        for item in snapshots_raw
        if isinstance(item, dict) and item.get("timestamp")
    }
    snapshots = sorted(
        snapshots_by_time.values(),
        key=lambda item: str(item["timestamp"]),
    )

    historical_x = [
        point.get("timestamp")
        for point in history
    ]
    historical_values = [
        _blofin_decimal(point.get("capital"))
        for point in history
    ]
    historical_labels = [
        str(point.get("label") or "Paper event")
        for point in history
    ]

    live_x = [
        snapshot.get("timestamp")
        for snapshot in snapshots
    ]
    live_values = [
        _blofin_decimal(snapshot.get("live_equity"))
        for snapshot in snapshots
    ]
    live_unrealized = [
        _blofin_decimal(snapshot.get("unrealized_pnl"))
        for snapshot in snapshots
    ]

    baseline = _first_portfolio_baseline(
        list(zip(historical_x, historical_values))
        + list(zip(live_x, live_values))
    )

    if mode == "gain_pct":
        historical_y = [
            _gain_since_baseline(value, baseline)
            for value in historical_values
        ]
        live_y = [
            _gain_since_baseline(value, baseline)
            for value in live_values
        ]
        y_title = "% gain since start"
        value_suffix = "%"
        title_metric = "% gain since start"
    else:
        historical_y = [
            float(value)
            for value in historical_values
        ]
        live_y = [
            float(value)
            for value in live_values
        ]
        y_title = "Paper portfolio size (USDT)"
        value_suffix = " USDT"
        title_metric = "portfolio size"

    fig = go.Figure()

    if historical_x:
        fig.add_trace(
            go.Scatter(
                x=historical_x,
                y=historical_y,
                mode="lines+markers",
                name=(
                    "Paper history gain"
                    if mode == "gain_pct"
                    else "Paper portfolio history"
                ),
                line=dict(
                    color="#90a4ae",
                    dash="dot",
                    width=2,
                ),
                marker=dict(size=7),
                customdata=list(
                    zip(
                        historical_values,
                        historical_labels,
                    )
                ),
                hovertemplate=(
                    "%{x}<br>"
                    + (
                        "Gain since start: %{y:+.3f}%<br>"
                        if mode == "gain_pct"
                        else "Portfolio size: %{y:,.2f} USDT<br>"
                    )
                    + "Portfolio value: %{customdata[0]:,.2f} USDT<br>"
                    + "%{customdata[1]}"
                    + "<extra></extra>"
                ),
                connectgaps=False,
            )
        )

    if live_x:
        fig.add_trace(
            go.Scatter(
                x=live_x,
                y=live_y,
                mode=(
                    "lines+markers"
                    if len(live_x) == 1
                    else "lines"
                ),
                name=(
                    "Paper live gain"
                    if mode == "gain_pct"
                    else "Paper live equity"
                ),
                line=dict(color=GREEN, width=3),
                marker=dict(size=7),
                customdata=list(
                    zip(
                        live_values,
                        live_unrealized,
                    )
                ),
                hovertemplate=(
                    "%{x}<br>"
                    + (
                        "Gain since start: %{y:+.3f}%<br>"
                        if mode == "gain_pct"
                        else "Portfolio size: %{y:,.2f} USDT<br>"
                    )
                    + "Equity: %{customdata[0]:,.2f} USDT<br>"
                    + "Unrealized: %{customdata[1]:+,.2f} USDT"
                    + "<extra></extra>"
                ),
                connectgaps=False,
            )
        )

    if mode == "gain_pct":
        fig.add_hline(
            y=0,
            line_color="#607d8b",
            line_width=1,
            line_dash="dash",
        )

    fig.update_layout(
        template="plotly_dark",
        paper_bgcolor=BG,
        plot_bgcolor=BG,
        height=430,
        margin=dict(l=55, r=25, t=80, b=45),
        title=(
            f"Paper {title_metric}"
            + (
                f" · from {from_date}"
                if from_date
                else " · all history"
            )
            + " · Paper-only"
        ),
        font=dict(color="#dfffea"),
        hovermode="x unified",
        legend=dict(
            orientation="h",
            y=1.16,
            x=0,
            xanchor="left",
            yanchor="top",
        ),
        xaxis=dict(
            title="Time",
            type="date",
            autorange=True,
            rangeselector=portfolio_range_selector(),
            rangeslider=dict(visible=False),
        ),
        yaxis=dict(
            title=y_title,
            fixedrange=False,
            ticksuffix=("%" if mode == "gain_pct" else ""),
        ),
        uirevision=f"portfolio-paper-{mode}-{from_date or 'all'}",
        datarevision=len(history) + len(snapshots),
    )
    return fig


def render_metrics(
    db_instance: TradeDatabase,
    live_state: dict[str, object],
) -> None:
    account = db_instance.account_summary()
    live_summary = live_state.get("summary")
    unrealized = Decimal("0")
    if isinstance(live_summary, dict):
        unrealized = Decimal(
            str(live_summary.get("unrealized_pnl", "0"))
        )

    values = (
        (
            "Realized capital",
            f"{money(account['realized_capital'])} USDT",
            False,
        ),
        (
            "Sizing capital",
            f"{money(account['sizing_capital'])} USDT",
            False,
        ),
        (
            "Reserved stop risk",
            f"{money(account['open_stop_risk'])} USDT",
            False,
        ),
        (
            "Pending limit orders",
            str(account.get("pending_order_count", 0)),
            False,
        ),
        (
            "Realized PnL",
            f"{signed_money(account['realized_pnl'])} USDT",
            Decimal(account["realized_pnl"]) < 0,
        ),
        (
            "Unrealized PnL",
            f"{signed_money(unrealized)} USDT",
            unrealized < 0,
        ),
    )

    with ui.row().classes("w-full gap-4 flex-wrap"):
        for label, value, negative in values:
            with ui.card().classes("grow p-4 min-w-44"):
                ui.label(label).classes("caption")
                value_class = (
                    "text-2xl font-bold text-red-400"
                    if negative
                    else "text-2xl font-bold text-green-400"
                )
                ui.label(value).classes(value_class)



def render_live_portfolio_metrics(
    db_instance: TradeDatabase,
    live_state: dict[str, object],
) -> None:
    summary = live_state.get("summary")
    if not isinstance(summary, dict):
        account = db_instance.account_summary()
        summary = {
            "live_equity": account["realized_capital"],
            "unrealized_pnl": "0",
            "live_yield_pct": account["realized_return_pct"],
            "priced_trade_count": 0,
            "open_trade_count": account["open_trade_count"],
        }

    values = (
        ("Live equity", f"{money(summary['live_equity'])} USDT", False),
        (
            "Unrealized PnL",
            f"{signed_money(summary['unrealized_pnl'])} USDT",
            Decimal(summary["unrealized_pnl"]) < 0,
        ),
        (
            "Total portfolio yield",
            f"{Decimal(summary['live_yield_pct']):+.2f}%",
            Decimal(summary["live_yield_pct"]) < 0,
        ),
        (
            "Priced open trades",
            f"{summary['priced_trade_count']} / "
            f"{summary['open_trade_count']}",
            False,
        ),
    )
    with ui.row().classes("w-full gap-4"):
        for label, value, negative in values:
            with ui.card().classes("grow p-4 min-w-44"):
                ui.label(label).classes("caption")
                value_class = (
                    "text-xl font-bold text-red-400"
                    if negative
                    else "text-xl font-bold text-green-400"
                )
                ui.label(value).classes(value_class)


def render_blofin_account_metrics(
    snapshot: BloFinAccountSnapshot | None,
    error: str | None = None,
) -> None:
    """Render exchange-authoritative funds without mixing the paper ledger."""
    if snapshot is None:
        with ui.card().classes("w-full p-4 border border-yellow-800"):
            ui.label("BLOFIN ACCOUNT").classes("caption text-yellow-300")
            ui.label(
                error
                or "Waiting for an authenticated BloFin balance refresh..."
            ).classes("text-sm text-yellow-200")
        return

    currency = snapshot.currency
    values = (
        ("Portfolio value", snapshot.total_equity, "USD", False),
        (
            "BloFin available equity",
            snapshot.available_equity,
            currency,
            False,
        ),
        ("BloFin cash balance", snapshot.cash_balance, currency, False),
        (
            "Margin frozen for orders",
            snapshot.order_frozen,
            currency,
            False,
        ),
        (
            "BloFin unrealized PnL",
            snapshot.unrealized_pnl,
            currency,
            snapshot.unrealized_pnl < 0,
        ),
    )
    with ui.column().classes("w-full gap-2"):
        ui.label(
            f"BLOFIN {snapshot.environment.upper()} · EXCHANGE-AUTHORITATIVE"
        ).classes("caption text-orange-300")
        with ui.row().classes("w-full gap-4 flex-wrap"):
            for label, amount, unit, negative in values:
                with ui.card().classes("grow p-4 min-w-44"):
                    ui.label(label).classes("caption")
                    value_class = (
                        "text-2xl font-bold text-red-400"
                        if negative
                        else "text-2xl font-bold text-orange-300"
                    )
                    ui.label(f"{money(amount)} {unit}").classes(
                        value_class
                    )
        ui.label(
            f"Fetched {snapshot.fetched_at} · paper balances are hidden in "
            "this mode · orders route to BloFin when LIVE trading is enabled"
        ).classes("text-xs text-gray-400")


def _blofin_decimal(value: object) -> Decimal:
    try:
        result = Decimal(str(value or "0"))
        return result if result.is_finite() else Decimal("0")
    except Exception:
        return Decimal("0")


def _blofin_time(value: object) -> str:
    try:
        return datetime.fromtimestamp(
            int(str(value)) / 1000,
            timezone.utc,
        ).isoformat(timespec="seconds")
    except Exception:
        return "—"


def render_blofin_positions(
    positions: list[dict[str, object]],
    orders: list[dict[str, object]] | None = None,
    *,
    error: str | None = None,
    on_close_position: Callable[[dict[str, object]], Awaitable[None]] | None = None,
    on_cancel_order: Callable[[dict[str, object]], Awaitable[None]] | None = None,
) -> None:
    """Render exchange-authoritative BloFin positions and active orders."""
    ui.label("BLOFIN OPEN POSITIONS").classes("caption text-orange-300")
    if error:
        ui.label(error).classes("text-sm text-red-300")
        return
    position_rows = []
    for item in positions:
        raw_size = _blofin_decimal(item.get("positions"))
        position_side = str(item.get("positionSide") or "net").lower()
        trade_side = position_side
        if position_side == "net":
            trade_side = "short" if raw_size < 0 else "long"
        position_rows.append({
            "id": str(item.get("positionId") or item.get("instId")),
            "instrument": str(item.get("instId") or "—"),
            "side": trade_side.upper(), "trade_side": trade_side,
            "position_side": position_side, "raw_size": format(raw_size, "f"),
            "size": format(abs(raw_size), "f"),
            "average": str(item.get("averagePrice") or "—"),
            "mark": str(item.get("markPrice") or "—"),
            "unrealized": signed_money(_blofin_decimal(item.get("unrealizedPnl"))),
            "leverage": f"{item.get('leverage') or '—'}x",
            "margin": str(item.get("marginMode") or "—").upper(),
            "margin_mode": str(item.get("marginMode") or "cross").lower(),
            "liquidation": str(item.get("liquidationPrice") or "—"),
        })
    columns = [{"name": f, "label": l, "field": f, "align": "left", "sortable": True}
        for f,l in (("instrument","Instrument"),("side","Side"),("size","Contracts"),
        ("average","Average price"),("mark","Mark price"),("unrealized","Unrealized PnL"),
        ("leverage","Leverage"),("margin","Margin"),("liquidation","Liquidation"))]
    if on_close_position is not None:
        columns.append({"name":"action","label":"Action","field":"action","align":"right","sortable":False})
    position_table = ui.table(columns=columns, rows=position_rows, row_key="id").props("dense flat bordered wrap-cells").classes("w-full")
    if on_close_position is not None:
        position_table.add_slot("body-cell-action", r"""
            <q-td :props="props">
              <q-btn dense unelevated no-caps color="negative" icon="close"
                label="Close at market" @click.stop="$parent.$emit('blofin_close', props.row)" />
            </q-td>
        """)
        async def close_event(event) -> None:
            payload = event.args[0] if isinstance(event.args, list) and event.args else event.args
            if isinstance(payload, dict):
                await on_close_position(payload)
        position_table.on("blofin_close", close_event)
    if not position_rows:
        ui.label("No open BloFin futures positions.").classes("text-sm text-gray-400")
    if orders is None:
        return
    ui.label("BLOFIN ACTIVE ORDERS").classes("caption text-orange-300 mt-3")
    order_rows=[{"id":str(i.get("orderId") or i.get("clientOrderId")),"order_id":str(i.get("orderId") or ""),
      "instrument":str(i.get("instId") or "—"),"side":str(i.get("side") or "—").upper(),
      "type":str(i.get("orderType") or "—").upper(),"price":str(i.get("price") or "MARKET"),
      "size":str(i.get("size") or "0"),"filled":str(i.get("filledSize") or "0"),
      "state":str(i.get("state") or "—").upper(),"created":_blofin_time(i.get("createTime"))} for i in orders]
    order_columns=[{"name":f,"label":l,"field":f,"align":"left","sortable":True}
      for f,l in (("instrument","Instrument"),("side","Side"),("type","Type"),("price","Price"),
      ("size","Size"),("filled","Filled"),("state","State"),("created","Created"))]
    if on_cancel_order is not None:
        order_columns.append({"name":"action","label":"Action","field":"action","align":"right","sortable":False})
    order_table=ui.table(columns=order_columns,rows=order_rows,row_key="id").props("dense flat bordered wrap-cells").classes("w-full")
    if on_cancel_order is not None:
        order_table.add_slot("body-cell-action", r"""
            <q-td :props="props">
              <q-btn dense outline no-caps color="warning" icon="cancel"
                label="Cancel" @click.stop="$parent.$emit('blofin_cancel', props.row)" />
            </q-td>
        """)
        async def cancel_event(event) -> None:
            payload = event.args[0] if isinstance(event.args,list) and event.args else event.args
            if isinstance(payload,dict): await on_cancel_order(payload)
        order_table.on("blofin_cancel",cancel_event)
    if not order_rows: ui.label("No active BloFin orders.").classes("text-sm text-gray-400")



def _account_history_begin_ms(value: object) -> int | None:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.strptime(
            str(value),
            "%Y-%m-%d",
        ).replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)
    except (TypeError, ValueError):
        return None


def _account_history_in_range(
    timestamp: object,
    from_date: object,
) -> bool:
    begin_ms = _account_history_begin_ms(from_date)
    if begin_ms is None:
        return True
    if timestamp in (None, ""):
        return False

    try:
        raw = str(timestamp).strip()
        if raw.isdigit():
            numeric = int(raw)
            if numeric < 10_000_000_000:
                numeric *= 1000
            return numeric >= begin_ms

        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(
            parsed.astimezone(timezone.utc).timestamp() * 1000
        ) >= begin_ms
    except (TypeError, ValueError, OverflowError):
        return False


def render_blofin_history(
    history: list[dict[str, object]],
    *,
    error: str | None = None,
    from_date: str | None = None,
) -> None:
    ui.label("BLOFIN POSITION HISTORY").classes(
        "caption text-orange-300"
    )
    if error:
        ui.label(error).classes("text-sm text-red-300")
        return
    # BloFin history has already been filtered by the private client on the
    # documented `updateTime` field after newest-first pagination. Render the
    # exact returned set here without a second transformation.
    filtered_history = list(history)

    if from_date:
        ui.label(
            f"Filtered by BloFin Updated time from {from_date} · "
            f"{len(filtered_history)} record"
            f"{'s' if len(filtered_history) != 1 else ''}"
        ).classes("text-xs text-gray-400")

    rows = [
        {
            "id": str(item.get("historyId") or item.get("positionId")),
            "updated": _blofin_time(item.get("updateTime")),
            "instrument": str(item.get("instId") or "—"),
            "side": str(item.get("side") or item.get("positionSide") or "—").upper(),
            "quantity": str(item.get("closePositions") or "0"),
            "open": str(item.get("openAveragePrice") or "—"),
            "close": str(item.get("closeAveragePrice") or "—"),
            "pnl": signed_money(_blofin_decimal(item.get("realizedPnl"))),
            "fee": money(_blofin_decimal(item.get("fee"))),
        }
        for item in filtered_history
    ]
    columns = [
        {
            "name": field,
            "label": label,
            "field": field,
            "align": "left",
            "sortable": True,
        }
        for field, label in (
            ("updated", "Updated"),
            ("instrument", "Instrument"),
            ("side", "Side"),
            ("quantity", "Closed contracts"),
            ("open", "Open average"),
            ("close", "Close average"),
            ("pnl", "Realized PnL"),
            ("fee", "Fee"),
        )
    ]
    ui.table(
        columns=columns,
        rows=rows,
        row_key="id",
    ).props(
        "dense flat bordered wrap-cells rows-per-page-options='[10,20,50,100]'"
    ).classes("w-full")
    if not rows:
        ui.label("No recent BloFin position history.").classes(
            "text-sm text-gray-400"
        )


def blofin_equity_history_points(
    history: list[dict[str, object]],
    snapshot: BloFinAccountSnapshot | None,
    *,
    from_date: str | None = None,
) -> list[dict[str, object]]:
    """
    Reconstruct an exchange-only realized-equity curve.

    BloFin exposes closed-position realizedPnl, fee and updateTime, but not a
    historical totalEquity time series on the positions-history endpoint.
    Work backwards from today's realized equity, then replay those exchange
    deltas chronologically. No Paper rows or Paper snapshots are involved.
    """
    if snapshot is None:
        return []

    threshold = _portfolio_from_date_utc(from_date)
    events: list[tuple[datetime, Decimal, dict[str, object]]] = []

    for item in history:
        updated = _portfolio_timestamp_utc(
            item.get("updateTime")
            or item.get("createTime")
        )
        if updated is None:
            continue
        if threshold is not None and updated < threshold:
            continue

        realized_pnl = _blofin_decimal(item.get("realizedPnl"))
        fee = _blofin_decimal(item.get("fee"))
        # BloFin presents fee separately in position history; fees are signed
        # values in the API/UI, so adding them produces the cash-equity delta.
        net_delta = realized_pnl + fee
        events.append((updated, net_delta, item))

    events.sort(key=lambda row: row[0])

    current_realized_equity = (
        snapshot.total_equity - snapshot.unrealized_pnl
    )
    total_event_delta = sum(
        (event[1] for event in events),
        Decimal("0"),
    )
    running = current_realized_equity - total_event_delta

    if threshold is not None:
        baseline_time = threshold
    elif events:
        baseline_time = events[0][0] - timedelta(seconds=1)
    else:
        baseline_time = _portfolio_timestamp_utc(
            snapshot.fetched_at
        ) or datetime.now(timezone.utc)

    points: list[dict[str, object]] = [
        {
            "timestamp": baseline_time.isoformat(timespec="seconds"),
            "portfolio_value": running,
            "source": "history_baseline",
            "label": (
                f"BloFin baseline from {from_date}"
                if from_date
                else "BloFin pre-history baseline"
            ),
        }
    ]

    for updated, net_delta, item in events:
        running += net_delta
        instrument = str(item.get("instId") or "BloFin")
        points.append(
            {
                "timestamp": updated.isoformat(timespec="seconds"),
                "portfolio_value": running,
                "source": "position_history",
                "label": (
                    f"{instrument} · realized "
                    f"{signed_money(_blofin_decimal(item.get('realizedPnl')))} "
                    f"· fee {signed_money(_blofin_decimal(item.get('fee')))}"
                ),
            }
        )

    return points



def blofin_equity_figure(
    history: list[dict[str, object]],
    samples: list[dict[str, object]],
    snapshot: BloFinAccountSnapshot | None,
    *,
    from_date: str | None = None,
    chart_mode: str = "portfolio_size",
) -> go.Figure:
    """
    Build a BloFin-only historical + live portfolio chart.

    `portfolio_size` plots exchange equity in USDT.
    `gain_pct` rebases the first BloFin point inside the saved From-date range
    to 0.00% and plots percentage change from that baseline.

    Paper data is never accepted by this function.
    """
    mode = _portfolio_chart_mode(chart_mode)

    historical = blofin_equity_history_points(
        history,
        snapshot,
        from_date=from_date,
    )
    live_samples = [
        item
        for item in samples
        if isinstance(item, dict)
        and _portfolio_in_date_range(
            item.get("timestamp"),
            from_date,
        )
    ]

    live_by_time = {
        str(item.get("timestamp")): item
        for item in live_samples
        if item.get("timestamp")
    }
    live_samples = [
        live_by_time[key]
        for key in sorted(live_by_time)
    ]

    baseline_candidates: list[tuple[object, object]] = [
        (
            item.get("timestamp"),
            item.get("portfolio_value"),
        )
        for item in historical
    ]
    baseline_candidates.extend(
        (
            item.get("timestamp"),
            item.get("portfolio_value"),
        )
        for item in live_samples
    )
    if snapshot is not None:
        baseline_candidates.append(
            (snapshot.fetched_at, snapshot.total_equity)
        )

    baseline = _first_portfolio_baseline(
        baseline_candidates
    )

    def display_value(value: object) -> float:
        if mode == "gain_pct":
            return _gain_since_baseline(value, baseline)
        return float(_blofin_decimal(value))

    figure = go.Figure()

    if historical:
        figure.add_trace(
            go.Scatter(
                x=[
                    item["timestamp"]
                    for item in historical
                ],
                y=[
                    display_value(item["portfolio_value"])
                    for item in historical
                ],
                mode="lines+markers",
                name=(
                    "BloFin history gain"
                    if mode == "gain_pct"
                    else "BloFin history"
                ),
                line=dict(
                    color="#ffb74d",
                    width=2,
                    dash="dot",
                ),
                marker=dict(size=7),
                customdata=[
                    [
                        float(
                            _blofin_decimal(
                                item["portfolio_value"]
                            )
                        ),
                        str(item.get("label") or ""),
                    ]
                    for item in historical
                ],
                hovertemplate=(
                    "%{x}<br>"
                    + (
                        "Gain since start: %{y:+.3f}%<br>"
                        if mode == "gain_pct"
                        else "Reconstructed equity: %{y:,.4f} USDT<br>"
                    )
                    + "Equity: %{customdata[0]:,.4f} USDT<br>"
                    + "%{customdata[1]}"
                    + "<extra></extra>"
                ),
                connectgaps=False,
            )
        )

    if live_samples:
        figure.add_trace(
            go.Scatter(
                x=[
                    item["timestamp"]
                    for item in live_samples
                ],
                y=[
                    display_value(item["portfolio_value"])
                    for item in live_samples
                ],
                mode=(
                    "lines+markers"
                    if len(live_samples) == 1
                    else "lines"
                ),
                name=(
                    "BloFin live gain"
                    if mode == "gain_pct"
                    else "BloFin live total equity"
                ),
                line=dict(color="#ff9800", width=3),
                marker=dict(size=7),
                customdata=[
                    float(
                        _blofin_decimal(
                            item["portfolio_value"]
                        )
                    )
                    for item in live_samples
                ],
                hovertemplate=(
                    "%{x}<br>"
                    + (
                        "Gain since start: %{y:+.3f}%<br>"
                        if mode == "gain_pct"
                        else "Live total equity: %{y:,.4f} USDT<br>"
                    )
                    + "Equity: %{customdata:,.4f} USDT"
                    + "<extra></extra>"
                ),
                connectgaps=False,
            )
        )

    if snapshot is not None:
        current_timestamp = snapshot.fetched_at
        if _portfolio_in_date_range(
            current_timestamp,
            from_date,
        ):
            figure.add_trace(
                go.Scatter(
                    x=[current_timestamp],
                    y=[
                        display_value(
                            snapshot.total_equity
                        )
                    ],
                    mode="markers",
                    name=(
                        "BloFin current gain"
                        if mode == "gain_pct"
                        else "BloFin current equity"
                    ),
                    marker=dict(
                        size=10,
                        symbol="diamond",
                    ),
                    customdata=[
                        float(snapshot.total_equity)
                    ],
                    hovertemplate=(
                        "%{x}<br>"
                        + (
                            "Gain since start: %{y:+.3f}%<br>"
                            if mode == "gain_pct"
                            else "Current total equity: %{y:,.4f} USDT<br>"
                        )
                        + "Equity: %{customdata:,.4f} USDT"
                        + "<extra></extra>"
                    ),
                )
            )

    if mode == "gain_pct":
        figure.add_hline(
            y=0,
            line_color="#607d8b",
            line_width=1,
            line_dash="dash",
        )

    figure.update_layout(
        template="plotly_dark",
        paper_bgcolor=BG,
        plot_bgcolor=BG,
        height=430,
        margin=dict(l=55, r=25, t=80, b=45),
        title=(
            "BloFin "
            + (
                "% gain since start"
                if mode == "gain_pct"
                else "portfolio size"
            )
            + (
                f" · from {from_date}"
                if from_date
                else " · all history"
            )
            + " · exchange-only"
        ),
        font=dict(color="#dfffea"),
        hovermode="x unified",
        legend=dict(
            orientation="h",
            y=1.16,
            x=0,
            xanchor="left",
            yanchor="top",
        ),
        xaxis=dict(
            title="Time",
            type="date",
            autorange=True,
            rangeselector=portfolio_range_selector(),
            rangeslider=dict(visible=False),
        ),
        yaxis=dict(
            title=(
                "% gain since start"
                if mode == "gain_pct"
                else "BloFin portfolio size (USDT)"
            ),
            fixedrange=False,
            ticksuffix=("%" if mode == "gain_pct" else ""),
        ),
        uirevision=f"portfolio-blofin-{mode}-{from_date or 'all'}",
        datarevision=len(historical) + len(live_samples),
    )
    return figure



def render_trades_table(
    db_instance: TradeDatabase,
    live_state: dict[str, object],
    on_market_close: (
        Callable[[dict[str, object]], Awaitable[None]] | None
    ) = None,
    on_order_cancel: (
        Callable[[dict[str, object]], Awaitable[None]] | None
    ) = None,
    statuses: set[str] | None = None,
) -> None:
    """
    Render the user's complete trade ledger from the current database state.

    MariaDB-backed repositories keep an in-memory calculation state. Refresh
    it before building the table so trades created or resolved by another
    session/background task are visible immediately.
    """
    refresh_repository = getattr(db_instance, "refresh", None)
    if callable(refresh_repository):
        refresh_repository()

    summary = live_state.get("summary")
    live_marks: dict[str, dict[str, object]] = {}
    if isinstance(summary, dict):
        live_marks = {
            str(item["trade_id"]): item
            for item in summary.get("trades", [])
            if isinstance(item, dict) and item.get("trade_id")
        }

    trades = list(reversed(db_instance.list_trades()))
    if statuses is not None:
        trades = [
            trade for trade in trades
            if str(trade.get("status")) in statuses
        ]
    rows: list[dict[str, object]] = []
    for trade in trades:
        mark = live_marks.get(str(trade["id"]), {})
        rows.append(
            {
                "trade_id": trade["id"],
                "id": str(trade["id"])[:8],
                "symbol": trade["symbol"],
                "side": str(trade["side"]).upper(),
                "status": str(trade["status"]).upper(),
                "execution_mode": str(
                    trade.get("execution_mode") or "paper"
                ).replace("_", " ").upper(),
                "order_type": str(
                    trade.get("order_type") or "market"
                ).upper(),
                "margin_mode": str(
                    trade.get("margin_mode") or "cross"
                ).upper(),
                "position_side": str(
                    trade.get("position_side") or trade.get("side") or "net"
                ).upper(),
                "filled": trade.get("filled_quantity") or trade.get("quantity"),
                "remaining": trade.get("remaining_quantity") or "0",
                "entry": trade["entry_price"],
                "mark": mark.get("mark_price") or "—",
                "stop": trade["stop_loss"],
                "target": trade.get("take_profit") or "—",
                "qty": trade["quantity"],
                "unrealized": mark.get("unrealized_pnl") or "—",
                "tp_estimate": (
                    trade.get("estimated_tp_gross_pnl") or "—"
                ),
                "exit": trade.get("exit_price") or "—",
                "pnl": trade.get("net_pnl") or "—",
                "reason": trade.get("close_reason") or "—",
                "edited": trade.get("corrected_at") or "—",
            }
        )

    open_count = sum(
        1 for trade in trades if trade.get("status") == "open"
    )
    pending_count = sum(
        1 for trade in trades if trade.get("status") == "pending"
    )
    count_text = (
        f"{open_count} open position"
        f"{'s' if open_count != 1 else ''}"
        if statuses == {"open"}
        else (
            f"{len(rows)} trade{'s' if len(rows) != 1 else ''} in ledger"
            f" · {open_count} open · {pending_count} pending"
        )
    )
    ui.label(count_text).classes("text-xs text-gray-400 mb-2")

    if not rows:
        with ui.card().classes(
            "w-full p-5 border border-dashed border-green-900"
        ):
            ui.label(
                "No open positions."
                if statuses == {"open"}
                else "No trades found for this account."
            ).classes(
                "text-gray-400 text-center"
            )
        return

    columns = [
        {
            "name": field,
            "label": label,
            "field": field,
            "align": "left",
            "sortable": True,
        }
        for field, label in (
            ("id", "ID"),
            ("symbol", "Symbol"),
            ("side", "Side"),
            ("status", "Status"),
            ("execution_mode", "Platform"),
            ("order_type", "Order type"),
            ("margin_mode", "Margin"),
            ("position_side", "Position side"),
            ("entry", "Entry"),
            ("mark", "Mark"),
            ("stop", "Stop"),
            ("target", "Target"),
            ("qty", "Quantity"),
            ("filled", "Filled"),
            ("remaining", "Remaining"),
            ("unrealized", "Unrealized"),
            ("tp_estimate", "TP estimate"),
            ("exit", "Exit"),
            ("pnl", "PnL"),
            ("reason", "Reason"),
            ("edited", "Edited"),
        )
    ]
    columns.append(
        {
            "name": "action",
            "label": "Action",
            "field": "action",
            "align": "right",
            "sortable": False,
        }
    )

    ledger_table = ui.table(
        columns=columns,
        rows=rows,
        row_key="trade_id",
    ).classes("w-full trade-ledger-table")
    ledger_table.props(
        "dense flat bordered wrap-cells "
        "rows-per-page-options='[5,10,20,50]'"
    )
    if on_market_close is not None or on_order_cancel is not None:
        ledger_table.add_slot(
            "body-cell-action",
            r"""
            <q-td :props="props">
              <q-btn
                v-if="props.row.status === 'OPEN'"
                dense unelevated no-caps
                color="negative"
                icon="close"
                label="Close at market"
                @click.stop="$parent.$emit('market_close', props.row)"
              />
              <q-btn
                v-else-if="props.row.status === 'PENDING'"
                dense outline no-caps
                color="warning"
                icon="cancel"
                label="Cancel order"
                @click.stop="$parent.$emit('order_cancel', props.row)"
              />
              <span v-else class="text-grey-7">—</span>
            </q-td>
            """,
        )

        async def handle_market_close(event) -> None:
            payload = event.args
            if isinstance(payload, list) and payload:
                payload = payload[0]
            if not isinstance(payload, dict):
                ui.notify("Could not identify this trade.", type="negative")
                return
            await on_market_close(payload)

        if on_market_close is not None:
            ledger_table.on("market_close", handle_market_close)

        async def handle_order_cancel(event) -> None:
            payload = event.args
            if isinstance(payload, list) and payload:
                payload = payload[0]
            if not isinstance(payload, dict):
                ui.notify("Could not identify this order.", type="negative")
                return
            if on_order_cancel is not None:
                await on_order_cancel(payload)

        if on_order_cancel is not None:
            ledger_table.on("order_cancel", handle_order_cancel)



def acidbyte_favicon_href() -> str:
    """Use the real AcidByte favicon when present, otherwise an AB fallback."""
    if ACIDBYTE_FAVICON_FILE.exists():
        return ACIDBYTE_FAVICON_URL
    if ACIDBYTE_ICON_FILE.exists():
        return ACIDBYTE_ICON_URL + "?v=2"

    fallback_svg = """
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
      <rect width="64" height="64" rx="12" fill="#07110b"/>
      <path d="M14 49 27 14h10l13 35h-9l-3-9H25l-3 9Zm14-17h8l-4-12Z"
            fill="#00e676"/>
      <path d="m37 8-8 17h8l-5 16 17-22h-9l6-11Z"
            fill="#b9ffcf" opacity=".9"/>
    </svg>
    """.strip()
    return "data:image/svg+xml," + quote(fallback_svg)


def render_acidbyte_brand_mark() -> None:
    """Render the original compact AcidByte logo or a small AB fallback."""
    if ACIDBYTE_LOGO_FILE.exists():
        ui.image(ACIDBYTE_LOGO_URL).classes(
            "acidbyte-header-logo"
        ).props("fit=contain")
        return

    if ACIDBYTE_ICON_FILE.exists():
        ui.image(ACIDBYTE_ICON_URL).classes(
            "acidbyte-header-icon"
        ).props("fit=contain")
        return

    ui.label("AB").classes("acidbyte-logo-fallback")


def render_footer() -> None:
    """Render the AcidByte coffee donation footer."""
    async def copy_donation_address() -> None:
        await ui.run_javascript(
            f"navigator.clipboard.writeText('{DONATION_ADDRESS}')"
        )
        ui.notify(
            "EVM donation address copied.",
            type="positive",
        )

    with ui.element("footer").classes(
        "acidbyte-footer w-full mt-10"
    ):
        with ui.column().classes(
            "w-full items-center justify-center gap-2 px-4 py-5"
        ):
            ui.label(
                "If you like my content, donate me a coffee on "
                "ETH/BNB EVM:"
            ).classes("text-sm text-gray-300 text-center")
            with ui.row().classes(
                "items-center justify-center gap-1 max-w-full"
            ):
                ui.label(DONATION_ADDRESS).classes(
                    "acidbyte-wallet-address"
                )
                ui.button(
                    icon="content_copy",
                    on_click=copy_donation_address,
                ).props(
                    "flat round dense color=positive "
                    'aria-label="Copy donation address"'
                ).tooltip("Copy EVM address")


def apply_theme() -> None:
    ui.colors(primary="green", secondary="lime", accent="green")
    ui.dark_mode(True)
    ui.add_head_html(
        f'<link rel="apple-touch-icon" sizes="180x180" '
        f'href="{ACIDBYTE_APPLE_ICON_URL}">'
        f'<meta name="theme-color" content="#07110b">'
    )
    ui.add_head_html(f"""
    <style>
    body {{ background: {BG}; color: #e7fff0; }}
    .q-card {{ background: {CARD}; border: 1px solid #173c27; border-radius: 14px; }}
    .metric {{ font-size: 1.55rem; font-weight: 700; color: {GREEN}; }}
    .caption {{ color: {MUTED}; font-size: .78rem; text-transform: uppercase; letter-spacing: .08em; }}

    .acidbyte-header-logo {{
        width: 112px;
        height: 46px;
        flex: 0 0 auto;
        object-fit: contain;
        object-position: left center;
        filter: drop-shadow(0 0 8px rgba(0, 230, 118, .18));
    }}
    .acidbyte-header-icon {{
        width: 46px;
        height: 46px;
        flex: 0 0 auto;
        object-fit: contain;
        filter: drop-shadow(0 0 8px rgba(0, 230, 118, .22));
    }}
    .acidbyte-logo-fallback {{
        display: inline-flex;
        width: 46px;
        height: 46px;
        align-items: center;
        justify-content: center;
        border: 1px solid #00e676;
        border-radius: 10px;
        background: linear-gradient(145deg, #0d1b12, #07110b);
        color: #00e676;
        font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
        font-size: 1rem;
        font-weight: 800;
        letter-spacing: .08em;
        box-shadow: 0 0 14px rgba(0, 230, 118, .12);
        flex: 0 0 auto;
    }}
    .acidbyte-footer {{
        border-top: 1px solid rgba(0, 230, 118, .22);
        background: linear-gradient(
            180deg,
            rgba(13, 27, 18, .35),
            rgba(7, 17, 11, .92)
        );
    }}
    .acidbyte-wallet-address {{
        max-width: calc(100vw - 90px);
        overflow-wrap: anywhere;
        color: #8fffb2;
        font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
        font-size: .82rem;
        letter-spacing: .015em;
        text-align: center;
    }}
    .login-disclaimer {{
        background: rgba(255, 193, 7, .055);
        border: 1px solid rgba(255, 193, 7, .42);
        border-radius: 12px;
        box-shadow: 0 0 18px rgba(255, 193, 7, .04);
    }}
    .login-disclaimer-title {{
        color: #ffd166;
        font-weight: 750;
        letter-spacing: .035em;
    }}
    .login-disclaimer-text {{
        color: #d7d7d7;
        font-size: .82rem;
        line-height: 1.55;
    }}
    .trade-ledger-table {{
        overflow-x: auto;
        border: 1px solid rgba(0, 230, 118, .20);
        border-radius: 10px;
        background: rgba(13, 27, 18, .55);
    }}
    .trade-ledger-table .q-table__container {{
        min-width: 100%;
    }}
    .trade-ledger-table table {{
        min-width: 1420px;
    }}
    .trade-ledger-table thead tr {{
        background: rgba(0, 230, 118, .075);
    }}
    .trade-ledger-table th {{
        color: #8fffb2;
        font-weight: 700;
        white-space: nowrap;
    }}
    .trade-ledger-table td {{
        color: #dfffea;
        white-space: nowrap;
    }}

    .capital-ledger-table {{
        overflow-x: auto;
        border: 1px solid rgba(0, 230, 118, .20);
        border-radius: 10px;
    }}
    .capital-ledger-table table {{
        min-width: 820px;
    }}
    .capital-ledger-table thead tr {{
        background: rgba(0, 230, 118, .075);
    }}
    .capital-ledger-table th {{
        color: #8fffb2;
        font-weight: 700;
        white-space: nowrap;
    }}

    /* Hide NiceGUI framework connection-status overlays from visitors. */
    .nicegui-reconnect-dialog,
    .nicegui-connection-lost,
    [data-testid="reconnect-dialog"],
    .q-dialog:has(.nicegui-reconnect-dialog),
    .q-dialog:has(.nicegui-connection-lost) {{
        display: none !important;
        visibility: hidden !important;
        pointer-events: none !important;
    }}

    @media (max-width: 640px) {{
        .acidbyte-header-logo {{
            width: 86px;
            height: 40px;
        }}
        .acidbyte-header-icon,
        .acidbyte-logo-fallback {{
            width: 40px;
            height: 40px;
        }}
    }}
    </style>
    """)


def clear_login_session() -> None:
    app.storage.user.clear()


def authenticated_user() -> UserRecord | None:
    user_id = str(app.storage.user.get("user_id") or "")
    expires_at_raw = app.storage.user.get("session_expires_at")
    if not user_id or not expires_at_raw:
        return None

    try:
        expires_at = datetime.fromisoformat(str(expires_at_raw))
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        clear_login_session()
        return None

    if expires_at <= datetime.now(timezone.utc):
        clear_login_session()
        return None

    user = auth_store.get_user(user_id)
    if user is None:
        clear_login_session()
        return None
    return user


@ui.page("/login")
def login_page(request: Request) -> None:
    apply_theme()
    if authenticated_user() is not None:
        ui.navigate.to("/")
        return

    with ui.column().classes(
        "absolute-center w-full max-w-md items-stretch gap-4 px-4"
    ):
        ui.label("POSITION CONTROL").classes(
            "text-3xl font-bold text-green-400 text-center"
        )
        ui.label(
            "Passwordless login · receive a one-time link by email"
        ).classes("text-gray-400 text-center")

        with ui.card().classes("w-full p-6 gap-4"):
            email_input = ui.input(
                "Email address",
                placeholder="trader@example.com",
            ).props("outlined type=email autocomplete=email").classes("w-full")
            status = ui.label("").classes("text-sm text-gray-400")
            development_link = ui.column().classes("w-full")

            async def request_link() -> None:
                try:
                    magic_request = await asyncio.to_thread(
                        auth_store.request_magic_link,
                        email_input.value,
                        ttl_seconds=MAGIC_LINK_TTL_MINUTES * 60,
                        minimum_interval_seconds=(
                            MAGIC_LINK_MIN_INTERVAL_SECONDS
                        ),
                        request_ip=(
                            request.client.host
                            if request.client is not None
                            else None
                        ),
                    )
                    link = (
                        f"{APP_BASE_URL}/auth/verify?token="
                        f"{quote(magic_request.token)}"
                    )
                    try:
                        delivery = await asyncio.to_thread(
                            email_sender.send_magic_link,
                            recipient=magic_request.user.email,
                            link=link,
                            expires_minutes=MAGIC_LINK_TTL_MINUTES,
                        )
                    except Exception:
                        auth_store.revoke_magic_link(
                            magic_request.token
                        )
                        raise

                    development_link.clear()
                    if delivery.mode == "smtp":
                        status.set_text(
                            "Check your inbox for your one-time login link."
                        )
                        ui.notify(
                            "Login link sent.",
                            type="positive",
                        )
                    else:
                        # Console mode remains available for local development,
                        # but technical delivery details stay out of the UI.
                        with development_link:
                            ui.link(
                                "Open local login link",
                                link,
                                new_tab=False,
                            ).classes(
                                "text-green-400 font-bold"
                            )
                        status.set_text(
                            "Use the local login link below."
                        )
                except MagicLinkRateLimitError as exc:
                    status.set_text(str(exc))
                    ui.notify(str(exc), type="warning")
                except Exception:
                    status.set_text(
                        "We could not send the login link. Please try again "
                        "in a moment."
                    )
                    ui.notify(
                        "Login link could not be sent.",
                        type="negative",
                    )

            ui.button(
                "Email me a login link",
                on_click=request_link,
                icon="mail",
            ).props("unelevated").classes("w-full")
            email_input.on(
                "keydown.enter",
                lambda _event=None: request_link(),
            )

        with ui.card().classes(
            "login-disclaimer w-full p-4 gap-2"
        ):
            with ui.row().classes("items-center gap-2"):
                ui.icon(
                    "warning_amber",
                    size="sm",
                ).classes("text-amber-300")
                ui.label("IMPORTANT DISCLAIMER").classes(
                    "login-disclaimer-title text-sm"
                )
            ui.label(LOGIN_DISCLAIMER).classes(
                "login-disclaimer-text"
            )



@ui.page("/auth/verify")
def verify_magic_link(token: str = "") -> None:
    apply_theme()
    with ui.column().classes(
        "absolute-center w-full max-w-md items-center gap-4 px-4"
    ):
        try:
            user = auth_store.consume_magic_link(token)
            telegram_connection = (
                telegram_service.complete_email_magic_link(
                    token,
                    user.id,
                )
            )
            if telegram_connection is not None:
                async def confirm_telegram_connection() -> None:
                    await telegram_service.send_link_confirmation(
                        telegram_connection
                    )

                ui.timer(
                    0.1,
                    confirm_telegram_connection,
                    once=True,
                )
            expires = datetime.now(timezone.utc) + timedelta(
                days=AUTH_SESSION_DAYS
            )
            app.storage.user.clear()
            app.storage.user.update(
                {
                    "user_id": user.id,
                    "email": user.email,
                    "verified_at": datetime.now(timezone.utc).isoformat(
                        timespec="seconds"
                    ),
                    "session_expires_at": expires.isoformat(
                        timespec="seconds"
                    ),
                }
            )
            destination = (
                "/"
                if workspace_manager.is_initialized(user.id)
                else "/setup"
            )
            ui.label("Login confirmed").classes(
                "text-2xl font-bold text-green-400"
            )
            ui.label("Opening your dashboard…").classes("text-gray-400")
            ui.timer(
                0.2,
                lambda: ui.navigate.to(destination),
                once=True,
            )
        except InvalidMagicLinkError as exc:
            ui.label("Login link rejected").classes(
                "text-2xl font-bold text-red-400"
            )
            ui.label(str(exc)).classes("text-gray-300 text-center")
            ui.button(
                "Request a new link",
                on_click=lambda: ui.navigate.to("/login"),
                icon="mail",
            ).props("unelevated")



@ui.page("/setup")
def setup_account_page() -> None:
    apply_theme()
    user = authenticated_user()
    if user is None:
        ui.navigate.to("/login")
        return
    if workspace_manager.is_initialized(user.id):
        ui.navigate.to("/")
        return

    with ui.column().classes(
        "absolute-center w-full max-w-lg items-stretch gap-4 px-4"
    ):
        ui.label("SET UP YOUR ACCOUNT").classes(
            "text-3xl font-bold text-green-400 text-center"
        )
        ui.label(user.email).classes(
            "text-sm text-gray-400 text-center"
        )
        with ui.card().classes("w-full p-6 gap-4"):
            ui.label(
                "Enter the virtual capital that the calculator should use "
                "for your first position."
            ).classes("text-gray-300")
            capital_input = ui.number(
                "Starting capital (USDT)",
                value=1000,
                min=0.01,
                step=100,
                format="%.2f",
            ).props("outlined").classes("w-full")
            status = ui.label("").classes(
                "text-sm text-gray-400"
            )

            def create_account() -> None:
                try:
                    workspace_manager.initialize(
                        user.id,
                        user.email,
                        starting_capital=capital_input.value,
                    )
                    status.set_text("Account created.")
                    ui.notify(
                        "Starting capital saved.",
                        type="positive",
                    )
                    ui.navigate.to("/")
                except Exception as exc:
                    status.set_text(str(exc))
                    ui.notify(str(exc), type="negative")

            ui.button(
                "Create portfolio",
                on_click=create_account,
                icon="account_balance_wallet",
            ).props("unelevated").classes("w-full")


@ui.page("/")
def index(client: Client) -> None:
    # NiceGUI 3 requires all page-specific UI creation to happen inside
    # a page function when @ui.page is used.
    apply_theme()

    page_timers: list[tuple[object, bool]] = []

    def page_timer(
        interval: float,
        callback,
        *,
        once: bool = False,
        immediate: bool = True,
    ):
        # Always parent timers directly to the page client instead of a tab,
        # refreshable panel, or other element that may later be deleted.
        with client:
            timer = ui.timer(
                interval,
                callback,
                once=once,
                immediate=immediate,
            )
        page_timers.append((timer, once))
        return timer

    def pause_page_timers() -> None:
        for timer, once in list(page_timers):
            try:
                if once:
                    timer.cancel()
                else:
                    timer.deactivate()
            except Exception:
                pass

    def resume_page_timers() -> None:
        for timer, once in list(page_timers):
            if once:
                continue
            try:
                timer.activate()
            except Exception:
                pass

    def cancel_page_timers() -> None:
        for timer, _once in list(page_timers):
            try:
                timer.cancel()
            except Exception:
                pass
        page_timers.clear()

    client.on_disconnect(pause_page_timers)
    client.on_connect(resume_page_timers)
    client.on_delete(cancel_page_timers)
    user = authenticated_user()
    if user is None:
        ui.navigate.to("/login")
        return

    if not workspace_manager.is_initialized(user.id):
        ui.navigate.to("/setup")
        return

    workspace = workspace_manager.get(user.id, user.email)
    db = workspace.db
    settings_store = workspace.settings
    monitor_state = monitor_service.state_for(user.id)
    ledger_live_state: dict[str, object] = {
        "prices": {},
        "summary": None,
        "snapshots": workspace.portfolio.list_for_chart(),
    }
    trade_action_hooks: dict[str, object] = {}
    blofin_action_hooks: dict[str, object] = {}

    async def dispatch_blofin_close(row: dict[str, object]) -> None:
        handler = blofin_action_hooks.get("request_close_position")
        if callable(handler):
            await handler(row); return
        ui.notify("BloFin controls are still loading.", type="warning")

    async def dispatch_blofin_cancel(row: dict[str, object]) -> None:
        handler = blofin_action_hooks.get("request_cancel_order")
        if callable(handler):
            await handler(row); return
        ui.notify("BloFin controls are still loading.", type="warning")

    async def dispatch_market_close(row: dict[str, object]) -> None:
        handler = trade_action_hooks.get("request_market_close")
        if callable(handler):
            await handler(row)
            return
        ui.notify(
            "The trade controls are still loading. Please try again.",
            type="warning",
        )

    async def dispatch_order_cancel(row: dict[str, object]) -> None:
        handler = trade_action_hooks.get("request_order_cancel")
        if callable(handler):
            await handler(row)
            return
        ui.notify(
            "The order controls are still loading. Please try again.",
            type="warning",
        )

    # Refreshable wrappers are created per page/client. Keeping them local
    # prevents one user's refresh from touching another user's UI instance.
    @ui.refreshable
    def user_metrics() -> None:
        if state.get("execution_mode") == "blofin_live":
            render_blofin_account_metrics(
                blofin_account_state.get("snapshot"),
                str(blofin_account_state.get("error") or "") or None,
            )
        else:
            render_metrics(db, ledger_live_state)

    @ui.refreshable
    def user_live_portfolio_metrics() -> None:
        if state.get("execution_mode") == "blofin_live":
            render_blofin_account_metrics(
                blofin_account_state.get("snapshot"),
                str(blofin_account_state.get("error") or "") or None,
            )
        else:
            render_live_portfolio_metrics(db, ledger_live_state)

    @ui.refreshable
    def calculator_funding_source() -> None:
        """Show which account balance will fund the next calculation."""
        with ui.card().classes(
            "w-full p-3 border border-green-900 bg-green-950/20"
        ):
            if state.get("execution_mode") == "blofin_live":
                snapshot = blofin_account_state.get("snapshot")
                ui.label("BLOFIN REAL API FUNDING").classes("caption")
                if snapshot is None:
                    ui.label("Exchange balance unavailable").classes(
                        "text-lg font-bold text-red-300"
                    )
                    error = str(blofin_account_state.get("error") or "")
                    if error:
                        ui.label(error).classes("text-xs text-red-300")
                    return
                ui.label(
                    f"{money(snapshot.available_equity)} USDT available"
                ).classes("text-lg font-bold text-green-400")
                ui.label(
                    f"Total exchange equity: "
                    f"{money(snapshot.total_equity)} USDT"
                ).classes("text-xs text-gray-300")
                return

            account = db.account_summary()
            ui.label("PAPER MODE FUNDING").classes("caption")
            ui.label(
                f"{money(account['sizing_capital'])} USDT available"
            ).classes("text-lg font-bold text-green-400")
            ui.label(
                "Position sizing uses the virtual paper ledger."
            ).classes("text-xs text-gray-300")

    @ui.refreshable
    def user_trades_table() -> None:
        if state.get("execution_mode") == "blofin_live":
            render_blofin_positions(
                list(blofin_account_state.get("positions") or []),
                list(blofin_account_state.get("orders") or []),
                error=str(blofin_account_state.get("error") or "") or None,
                on_close_position=dispatch_blofin_close,
                on_cancel_order=dispatch_blofin_cancel,
            )
            render_blofin_history(
                list(blofin_account_state.get("history") or []),
                error=str(blofin_account_state.get("error") or "") or None,
                from_date=state.get("account_history_from"),
            )
        else:
            render_trades_table(
                db,
                ledger_live_state,
                on_market_close=dispatch_market_close,
                on_order_cancel=dispatch_order_cancel,
            )

    @ui.refreshable
    def user_open_trades_table() -> None:
        if state.get("execution_mode") == "blofin_live":
            render_blofin_positions(
                list(blofin_account_state.get("positions") or []),
                error=str(blofin_account_state.get("error") or "") or None,
            )
        else:
            render_trades_table(
                db,
                ledger_live_state,
                on_market_close=dispatch_market_close,
                statuses={"open"},
            )

    @ui.refreshable
    def user_account_summary_cards() -> None:
        if state.get("execution_mode") == "blofin_live":
            render_blofin_account_metrics(
                blofin_account_state.get("snapshot"),
                str(blofin_account_state.get("error") or "") or None,
            )
            return
        account_summary = db.account_summary()
        with ui.row().classes("w-full gap-4 flex-wrap"):
            for label, value in (
                (
                    "Paper starting capital",
                    f"{money(account_summary['initial_capital'])} USDT",
                ),
                (
                    "Paper deposits",
                    f"{money(account_summary['total_deposits'])} USDT",
                ),
                (
                    "Paper withdrawals",
                    f"{money(account_summary['total_withdrawals'])} USDT",
                ),
                (
                    "Paper realized capital",
                    f"{money(account_summary['realized_capital'])} USDT",
                ),
            ):
                with ui.card().classes("grow min-w-44 p-4"):
                    ui.label(label).classes("caption")
                    ui.label(value).classes("metric")

    @ui.refreshable
    def user_capital_ledger() -> None:
        if state.get("execution_mode") == "blofin_live":
            render_blofin_history(
                list(blofin_account_state.get("history") or []),
                error=str(blofin_account_state.get("error") or "") or None,
                from_date=state.get("account_history_from"),
            )
            return
        rows = []
        for item in db.list_capital_ledger():
            if not _account_history_in_range(
                item.get("timestamp"),
                state.get("account_history_from"),
            ):
                continue
            rows.append(
                {
                    "id": item["id"],
                    "time": item["timestamp"],
                    "type": item.get("label") or item["kind"].title(),
                    "amount": signed_money(item["signed_amount"]),
                    "note": item.get("note") or "—",
                    "capital_after": money(
                        item["realized_capital_after"]
                    ),
                }
            )

        columns = [
            {
                "name": field,
                "label": label,
                "field": field,
                "align": "left",
                "sortable": True,
            }
            for field, label in (
                ("time", "Time"),
                ("type", "Type"),
                ("amount", "Amount (USDT)"),
                ("note", "Note"),
                ("capital_after", "Capital after"),
            )
        ]
        ui.table(
            columns=columns,
            rows=rows,
            row_key="id",
        ).props(
            "dense flat bordered wrap-cells "
            "rows-per-page-options='[10,20,50]'"
        ).classes("w-full capital-ledger-table")


    @ui.refreshable
    def user_telegram_panel() -> None:
        with ui.card().classes("w-full max-w-2xl p-5"):
            ui.label("TELEGRAM NOTIFICATIONS").classes(
                "text-lg font-bold text-green-400"
            )
            ui.label(
                "Connect a private Telegram chat to receive automatic "
                "messages for Paper/BloFin trade events and one-shot price "
                "levels. Price alerts keep running while you are logged out."
            ).classes("text-sm text-gray-400")

            if not telegram_service.enabled:
                ui.label(
                    "Telegram notifications are currently unavailable."
                ).classes("text-sm text-gray-400 mt-2")
                return

            connection = telegram_store.get_connection(user.id)
            if connection is None:
                link_holder = ui.column().classes("w-full gap-2 mt-2")
                status_label = ui.label("").classes(
                    "text-xs text-gray-400"
                )

                async def create_telegram_link() -> None:
                    try:
                        url, expires_at = (
                            telegram_service.create_link_url(user.id)
                        )
                        link_holder.clear()
                        with link_holder:
                            ui.link(
                                "Open Telegram and press Start",
                                url,
                                new_tab=True,
                            ).classes("text-green-400 font-bold")
                        status_label.set_text(
                            "The one-time link expires at "
                            f"{expires_at}. Connection status updates "
                            "automatically."
                        )
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

                ui.button(
                    "Connect Telegram",
                    on_click=create_telegram_link,
                    icon="send",
                ).props("unelevated")
                return

            display_name = (
                f"@{connection.telegram_username}"
                if connection.telegram_username
                else connection.first_name
                or f"chat {connection.chat_id}"
            )
            ui.label(
                f"Connected to {display_name}"
            ).classes("text-green-300 font-medium")
            ui.label(
                f"Linked {connection.linked_at}"
            ).classes("text-xs text-gray-400")

            notifications_toggle = ui.switch(
                "Paper + BloFin alerts (fills and SL/TP)",
                value=connection.notifications_enabled,
            )

            def change_notification_state(_event) -> None:
                telegram_store.set_notifications_enabled(
                    user.id,
                    bool(notifications_toggle.value),
                )
                ui.notify(
                    "Telegram notifications updated.",
                    type="positive",
                )

            notifications_toggle.on_value_change(
                change_notification_state,
            )

            async def send_telegram_test() -> None:
                try:
                    await telegram_service.send_test_message(user.id)
                    ui.notify(
                        "Telegram test message sent.",
                        type="positive",
                    )
                except Exception as exc:
                    ui.notify(str(exc), type="negative")

            def disconnect_telegram() -> None:
                telegram_store.disconnect_user(user.id)
                ui.notify("Telegram disconnected.", type="positive")
                user_telegram_panel.refresh()

            with ui.row().classes("gap-3 mt-2"):
                ui.button(
                    "Send test",
                    on_click=send_telegram_test,
                    icon="notifications_active",
                ).props("outline")
                ui.button(
                    "Disconnect",
                    on_click=disconnect_telegram,
                    icon="link_off",
                ).props("outline color=negative")

    price_alert_ui_hooks: dict[str, object] = {}

    async def refresh_price_alert_chart() -> None:
        refresh_handler = price_alert_ui_hooks.get("refresh_chart")
        if callable(refresh_handler):
            await refresh_handler(notify_on_error=False)

    @ui.refreshable
    def user_price_alerts_panel() -> None:
        with ui.card().classes("w-full p-5 border border-green-900"):
            ui.label("PRICE ALERTS").classes(
                "text-lg font-bold text-green-400"
            )
            ui.label(
                "Set a one-shot level and receive a Telegram message when "
                "the market reaches it. Uses the same public price source "
                "as the Market Chart and runs while you are offline."
            ).classes("text-sm text-gray-400")

            connection = telegram_store.get_connection(user.id)
            if connection is None:
                ui.label(
                    "Connect Telegram in Account → Integrations before "
                    "creating price alerts."
                ).classes("text-sm text-yellow-300 mt-2")
                return

            alerts = price_alert_store.list_user(user.id, limit=100)
            with ui.row().classes("w-full gap-3 items-end flex-wrap mt-2"):
                alert_symbol = ui.input(
                    "Ticker",
                    value=state.get("symbol") or "BTCUSDT",
                ).props("outlined dense").classes("w-40")
                alert_direction = ui.select(
                    {"above": "Above", "below": "Below"},
                    value="above",
                    label="Direction",
                ).props("outlined dense").classes("w-36")
                alert_target = ui.input(
                    "Target price",
                    placeholder="e.g. 70000",
                ).props("outlined dense").classes("w-44")
                alert_note = ui.input(
                    "Note (optional)",
                ).props("outlined dense").classes("min-w-52")

                async def create_price_alert() -> None:
                    try:
                        symbol_value = normalize_alert_symbol(
                            str(alert_symbol.value or "")
                        )
                        current = await asyncio.to_thread(
                            market.last_price,
                            symbol_value,
                        )
                        alert = await asyncio.to_thread(
                            price_alert_store.create,
                            user_id=user.id,
                            symbol=symbol_value,
                            direction=str(
                                alert_direction.value or "above"
                            ),
                            target_price=alert_target.value,
                            current_price=current,
                            note=str(alert_note.value or ""),
                        )
                        ui.notify(
                            f"Alert {alert.id[:8]} armed for "
                            f"{alert.symbol}.",
                            type="positive",
                        )
                        user_price_alerts_panel.refresh()
                        await refresh_price_alert_chart()
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

                ui.button(
                    "Set price alert",
                    on_click=create_price_alert,
                    icon="notifications_active",
                ).props("unelevated")

            rows = []
            for item in alerts:
                rows.append(
                    {
                        "id": item.id[:8],
                        "symbol": item.symbol,
                        "direction": item.direction.upper(),
                        "target": format_price(item.target_price),
                        "status": item.status.upper(),
                        "triggered": (
                            item.triggered_at or "—"
                        ),
                        "observed": (
                            format_price(item.triggered_price)
                            if item.triggered_price is not None
                            else "—"
                        ),
                        "note": item.note or "—",
                    }
                )
            if rows:
                columns = [
                    {
                        "name": name,
                        "label": label,
                        "field": name,
                        "align": "left",
                        "sortable": True,
                    }
                    for name, label in (
                        ("id", "ID"),
                        ("symbol", "Ticker"),
                        ("direction", "Direction"),
                        ("target", "Target"),
                        ("status", "Status"),
                        ("triggered", "Triggered"),
                        ("observed", "Observed"),
                        ("note", "Note"),
                    )
                ]
                ui.table(
                    columns=columns,
                    rows=rows,
                    row_key="id",
                ).props(
                    "dense flat bordered wrap-cells "
                    "rows-per-page-options='[10,20,50]'"
                ).classes("w-full mt-3")

                option_map = {
                    item.id: (
                        f"{item.id[:8]} · {item.symbol} · "
                        f"{item.direction} {format_price(item.target_price)} "
                        f"· {item.status}"
                    )
                    for item in alerts
                }
                manage_alert = ui.select(
                    option_map,
                    label="Manage alert",
                    clearable=True,
                ).props("outlined dense").classes("w-full max-w-xl mt-3")

                async def rearm_alert() -> None:
                    alert_id = manage_alert.value
                    if not alert_id:
                        ui.notify("Select an alert first.", type="warning")
                        return
                    item = price_alert_store.get(user.id, alert_id)
                    if item is None:
                        user_price_alerts_panel.refresh()
                        return
                    try:
                        current = await asyncio.to_thread(
                            market.last_price,
                            item.symbol,
                        )
                        await asyncio.to_thread(
                            price_alert_store.set_enabled,
                            user_id=user.id,
                            alert_id=item.id,
                            enabled=True,
                            current_price=current,
                        )
                        ui.notify(
                            f"Alert {item.id[:8]} re-armed.",
                            type="positive",
                        )
                        user_price_alerts_panel.refresh()
                        await refresh_price_alert_chart()
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

                async def disable_alert() -> None:
                    alert_id = manage_alert.value
                    if not alert_id:
                        ui.notify("Select an alert first.", type="warning")
                        return
                    price_alert_store.set_enabled(
                        user_id=user.id,
                        alert_id=alert_id,
                        enabled=False,
                    )
                    ui.notify("Price alert disabled.", type="positive")
                    user_price_alerts_panel.refresh()
                    await refresh_price_alert_chart()

                async def delete_alert() -> None:
                    alert_id = manage_alert.value
                    if not alert_id:
                        ui.notify("Select an alert first.", type="warning")
                        return
                    price_alert_store.delete(
                        user_id=user.id,
                        alert_id=alert_id,
                    )
                    ui.notify("Price alert deleted.", type="positive")
                    user_price_alerts_panel.refresh()
                    await refresh_price_alert_chart()

                with ui.row().classes("gap-2 mt-2"):
                    ui.button(
                        "Re-arm",
                        on_click=rearm_alert,
                        icon="restart_alt",
                    ).props("outline")
                    ui.button(
                        "Disable",
                        on_click=disable_alert,
                        icon="notifications_off",
                    ).props("outline")
                    ui.button(
                        "Delete",
                        on_click=delete_alert,
                        icon="delete",
                    ).props("outline color=negative")
            else:
                ui.label("No price alerts yet.").classes(
                    "text-sm text-gray-500 mt-3"
                )

    @ui.refreshable
    def user_blofin_credentials_panel() -> None:
        with ui.card().classes("w-full max-w-2xl p-5"):
            ui.label("BLOFIN API CONNECTION").classes(
                "text-lg font-bold text-green-400"
            )
            ui.label(
                "SERVER LIVE EXECUTION: ENABLED"
                if BLOFIN_LIVE_TRADING_SERVER_ENABLED
                else "SERVER LIVE EXECUTION: DISABLED"
            ).classes(
                "text-xs font-bold text-red-300"
                if BLOFIN_LIVE_TRADING_SERVER_ENABLED
                else "text-xs font-bold text-yellow-300"
            )
            ui.label(
                "Credentials are encrypted at rest with the server-side "
                "APP_STORAGE_SECRET. Secrets are never displayed again after "
                "saving. LIVE trading requires verification plus the explicit "
                "real-trading switch below."
            ).classes("text-sm text-gray-400")
            ui.label(
                "Do not grant TRANSFER or withdrawal access. Use HTTPS and an "
                "IP-bound BloFin key. Test with small sizes first."
            ).classes("text-xs text-yellow-300")

            removal_state: dict[str, str | None] = {"environment": None}
            with ui.dialog() as remove_credentials_dialog:
                with ui.card().classes("w-full max-w-md p-5"):
                    ui.label("Remove saved BloFin credentials?").classes(
                        "text-lg font-bold text-red-400"
                    )
                    ui.label(
                        "The encrypted API key, secret and passphrase will be "
                        "permanently deleted from Position Control."
                    ).classes("text-sm text-gray-400")

                    async def confirm_remove_credentials() -> None:
                        env = removal_state.get("environment")
                        if not env:
                            remove_credentials_dialog.close()
                            return
                        try:
                            await asyncio.to_thread(
                                exchange_credential_store.delete_connection,
                                user_id=user.id,
                                exchange="blofin",
                                environment=env,
                            )
                            if env == "live":
                                blofin_account_state["snapshot"] = None
                                blofin_account_state["error"] = None
                                persist(execution_mode="paper")
                                execution_mode_i.value = "paper"
                                execution_mode_i.update()
                                execution_mode_status.set_text(
                                    "Paper mode active · the saved BloFin LIVE "
                                    "connection was removed."
                                )
                                user_metrics.refresh()
                                user_live_portfolio_metrics.refresh()
                            remove_credentials_dialog.close()
                            ui.notify(
                                f"BloFin {env} credentials removed.",
                                type="positive",
                            )
                            user_blofin_credentials_panel.refresh()
                        except Exception as exc:
                            ui.notify(str(exc), type="negative")

                    with ui.row().classes("w-full justify-end gap-3"):
                        ui.button(
                            "Keep credentials",
                            on_click=remove_credentials_dialog.close,
                        ).props("outline")
                        ui.button(
                            "Remove permanently",
                            on_click=confirm_remove_credentials,
                            icon="key_off",
                        ).props("unelevated color=negative")

            saved_connections = exchange_credential_store.list_for_user(
                user.id
            )
            if saved_connections:
                with ui.column().classes("w-full gap-2 my-2"):
                    for connection in saved_connections:
                        with ui.row().classes(
                            "w-full items-center justify-between gap-3 "
                            "border border-green-900 rounded p-3"
                        ):
                            with ui.column().classes("gap-0"):
                                ui.label(
                                    f"BloFin {connection.environment.upper()} · "
                                    f"{connection.api_key_hint}"
                                ).classes("font-bold text-green-300")
                                ui.label(
                                    "Permissions: "
                                    + ", ".join(connection.permissions)
                                    + (
                                        " · LIVE ORDER PLACEMENT ENABLED"
                                        if connection.trading_enabled
                                        else " · order placement disabled"
                                    )
                                ).classes("text-xs text-gray-400")
                                ui.label(
                                    f"Updated {connection.updated_at}"
                                ).classes("text-xs text-gray-500")
                                ui.label(
                                    (
                                        "Authenticated connection verified "
                                        f"{connection.last_verified_at}"
                                        if connection.last_verified_at
                                        else "Not verified · use Test connection"
                                    )
                                ).classes(
                                    "text-xs text-green-400"
                                    if connection.last_verified_at
                                    else "text-xs text-yellow-300"
                                )

                            def request_remove_connection(
                                env=connection.environment,
                            ) -> None:
                                removal_state["environment"] = env
                                remove_credentials_dialog.open()

                            async def test_saved_connection(
                                env=connection.environment,
                            ) -> None:
                                try:
                                    key_info, snapshot = await asyncio.to_thread(
                                        verify_blofin_connection,
                                        env,
                                    )
                                    if env == "live":
                                        blofin_account_state["snapshot"] = snapshot
                                        blofin_account_state["error"] = None
                                    access = (
                                        "READ only"
                                        if key_info.read_only
                                        else "READ + TRADE"
                                    )
                                    ip_status = (
                                        f"{len(key_info.bound_ips)} bound IP(s)"
                                        if key_info.bound_ips
                                        else "no bound IP"
                                    )
                                    ui.notify(
                                        f"BloFin {env} verified · {access} · "
                                        f"{ip_status} · available equity "
                                        f"{money(snapshot.available_equity)} "
                                        f"{snapshot.currency}",
                                        type="positive",
                                    )
                                    user_blofin_credentials_panel.refresh()
                                    user_metrics.refresh()
                                    user_live_portfolio_metrics.refresh()
                                except Exception as exc:
                                    ui.notify(str(exc), type="negative")

                            with ui.row().classes("gap-2"):
                                ui.button(
                                    "Test connection",
                                    on_click=test_saved_connection,
                                    icon="verified_user",
                                ).props("outline dense")
                                ui.button(
                                    "Remove",
                                    on_click=request_remove_connection,
                                    icon="key_off",
                                ).props("outline color=negative dense")

                            if connection.environment == "live":
                                async def toggle_live_trading(
                                    enabled: bool, env=connection.environment
                                ) -> None:
                                    try:
                                        result = await asyncio.to_thread(
                                            exchange_credential_store.set_trading_enabled,
                                            user_id=user.id, exchange="blofin",
                                            environment=env, enabled=enabled,
                                        )
                                        ui.notify(
                                            "REAL BloFin order placement ENABLED." if result.trading_enabled
                                            else "BloFin order placement disabled.",
                                            type="warning" if result.trading_enabled else "positive",
                                        )
                                        user_blofin_credentials_panel.refresh()
                                    except Exception as exc:
                                        ui.notify(str(exc), type="negative")
                                live_switch = ui.switch(
                                    "Enable REAL BloFin order placement",
                                    value=connection.trading_enabled,
                                ).classes("text-red-300")
                                if not BLOFIN_LIVE_TRADING_SERVER_ENABLED:
                                    live_switch.disable()
                                    ui.label(
                                        "Set BLOFIN_LIVE_TRADING_SERVER_ENABLED=1 in .env and restart before enabling real order placement."
                                    ).classes("text-xs text-yellow-300")
                                async def live_trading_changed(
                                    _event=None,
                                    sw=live_switch,
                                ) -> None:
                                    # Stay inside the NiceGUI client context so
                                    # ui.notify and refreshable UI are safe.
                                    await toggle_live_trading(bool(sw.value))

                                live_switch.on_value_change(
                                    live_trading_changed
                                )

            environment_i = ui.select(
                {"demo": "Demo trading", "live": "Live account"},
                value="demo",
                label="BloFin environment",
            ).props("outlined").classes("w-full")
            permissions_i = ui.select(
                ["READ", "TRADE"],
                value=["READ"],
                label="Permissions present on this key",
                multiple=True,
            ).props("outlined use-chips").classes("w-full")
            api_key_i = ui.input(
                "API key",
                password=True,
                password_toggle_button=True,
            ).props("outlined autocomplete=off").classes("w-full")
            api_secret_i = ui.input(
                "Secret key",
                password=True,
                password_toggle_button=True,
            ).props("outlined autocomplete=new-password").classes("w-full")
            passphrase_i = ui.input(
                "API passphrase",
                password=True,
                password_toggle_button=True,
            ).props("outlined autocomplete=new-password").classes("w-full")
            acknowledge_i = ui.checkbox(
                "I understand that these credentials can be enabled for real exchange trading."
            )

            async def save_blofin_credentials() -> None:
                if not acknowledge_i.value:
                    ui.notify(
                        "Confirm the credential-storage notice first.",
                        type="warning",
                    )
                    return
                save_credentials_button.disable()
                try:
                    summary = await asyncio.to_thread(
                        exchange_credential_store.save_blofin,
                        user_id=user.id,
                        environment=environment_i.value,
                        api_key=api_key_i.value,
                        api_secret=api_secret_i.value,
                        passphrase=passphrase_i.value,
                        permissions=permissions_i.value or ["READ"],
                    )
                    # Clear every browser-side secret immediately after save.
                    for component in (
                        api_key_i,
                        api_secret_i,
                        passphrase_i,
                    ):
                        component.value = ""
                        component.update()
                    ui.notify(
                        f"BloFin {summary.environment} credentials encrypted "
                        "and saved. Verify the key, then explicitly enable real trading.",
                        type="positive",
                    )
                    user_blofin_credentials_panel.refresh()
                except Exception as exc:
                    ui.notify(str(exc), type="negative")
                finally:
                    save_credentials_button.enable()

            save_credentials_button = ui.button(
                "Encrypt and save credentials",
                on_click=save_blofin_credentials,
                icon="enhanced_encryption",
            ).props("unelevated")

    # Reload the MariaDB row on each page build so this user's last selected
    # Paper/BloFin mode survives logout, restart, and another browser session.
    saved = settings_store.refresh()
    state = {
        **saved,
        "calculation_preview": None,
        "symbol_syncing": False,
    }
    blofin_account_state: dict[str, object | None] = {
        "snapshot": None,
        "error": None,
        "positions": [],
        "orders": [],
        "tpsl_orders": [],
        "history": [],
        "equity_samples": [],
        "last_history_fetch_ms": 0,
    }
    paper_only_components: list[object] = []
    mode_ui_hooks: dict[str, object] = {}
    symbol_inputs = []
    watchlist_live_state: dict[str, object] = {
        "rows": {},
        "last_update": None,
        "error": None,
    }
    watchlist_refresh_lock = asyncio.Lock()

    def blofin_client(environment: str = "live") -> BloFinPrivateClient:
        credentials = exchange_credential_store.get_credentials(
            user_id=user.id,
            exchange="blofin",
            environment=environment,
        )
        if credentials is None:
            raise RuntimeError(
                f"No BloFin {environment} credentials are saved."
            )
        return BloFinPrivateClient(
            api_key=credentials.api_key,
            api_secret=credentials.api_secret,
            passphrase=credentials.passphrase,
            environment=credentials.environment,
        )

    def verify_blofin_connection(
        environment: str = "live",
    ) -> tuple[object, BloFinAccountSnapshot]:
        client = blofin_client(environment)
        key_info = client.api_key_info()
        snapshot = client.futures_account_snapshot()
        permissions = (
            ("READ",)
            if key_info.read_only
            else ("READ", "TRADE")
        )
        exchange_credential_store.mark_verified(
            user_id=user.id,
            exchange="blofin",
            environment=environment,
            permissions=permissions,
        )
        return key_info, snapshot

    async def refresh_blofin_account(
        environment: str = "live",
    ) -> BloFinAccountSnapshot:
        try:
            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            refresh_history = bool(
                not blofin_account_state.get("history")
                or now_ms
                - int(
                    blofin_account_state.get("last_history_fetch_ms") or 0
                )
                >= 60_000
            )

            def fetch_exchange_state():
                client = blofin_client(environment)
                snapshot_value = client.futures_account_snapshot()
                positions_value = client.positions()
                orders_value = client.active_orders()
                tpsl_orders_value = client.active_tpsl_orders()
                history_updated_since_ms = _account_history_begin_ms(
                    state.get("account_history_from")
                )
                history_value = (
                    client.position_history(
                        updated_since=history_updated_since_ms,
                        all_pages=True,
                    )
                    if refresh_history
                    else None
                )
                return (
                    snapshot_value,
                    positions_value,
                    orders_value,
                    tpsl_orders_value,
                    history_value,
                )

            (
                snapshot,
                positions,
                orders,
                tpsl_orders,
                history,
            ) = await asyncio.to_thread(
                fetch_exchange_state
            )
            blofin_account_state["snapshot"] = snapshot
            blofin_account_state["positions"] = positions
            blofin_account_state["orders"] = orders
            blofin_account_state["tpsl_orders"] = tpsl_orders
            if history is not None:
                blofin_account_state["history"] = history
                blofin_account_state["last_history_fetch_ms"] = now_ms
            samples = list(
                blofin_account_state.get("equity_samples") or []
            )
            samples.append(
                {
                    "timestamp": snapshot.fetched_at,
                    "portfolio_value": snapshot.total_equity,
                }
            )
            blofin_account_state["equity_samples"] = samples[-720:]
            blofin_account_state["error"] = None
            return snapshot
        except Exception as exc:
            blofin_account_state["snapshot"] = None
            blofin_account_state["error"] = str(exc)
            raise

    def selected_portfolio_figure() -> go.Figure:
        from_date = state.get("account_history_from")
        chart_mode = _portfolio_chart_mode(
            state.get("portfolio_chart_mode")
        )
        if state.get("execution_mode") == "blofin_live":
            return blofin_equity_figure(
                list(blofin_account_state.get("history") or []),
                list(
                    blofin_account_state.get("equity_samples") or []
                ),
                blofin_account_state.get("snapshot"),
                from_date=(
                    str(from_date)
                    if from_date
                    else None
                ),
                chart_mode=chart_mode,
            )
        return portfolio_yield_figure(
            db,
            ledger_live_state,
            from_date=(
                str(from_date)
                if from_date
                else None
            ),
            chart_mode=chart_mode,
        )

    blofin_close_state: dict[str, object] = {}
    with ui.dialog() as blofin_close_dialog:
        with ui.card().classes("w-full max-w-lg p-5"):
            ui.label("Close REAL BloFin position?").classes("text-xl font-bold text-red-400")
            blofin_close_text = ui.label("").classes("text-sm text-gray-300")
            ui.label("This submits a real reduce-only MARKET order.").classes("text-sm font-bold text-red-300")
            async def confirm_blofin_close() -> None:
                row=dict(blofin_close_state.get("row") or {})
                try:
                    await asyncio.to_thread(exchange_execution_service.close_position, user_id=user.id,
                        inst_id=str(row["instrument"]), margin_mode=str(row.get("margin_mode") or "cross"),
                        position_side=str(row.get("position_side") or "net"), trade_side=str(row.get("trade_side") or "long"),
                        contracts=str(row.get("size") or "0"))
                    blofin_close_dialog.close(); await refresh_blofin_account("live")
                    user_trades_table.refresh(); user_open_trades_table.refresh(); user_metrics.refresh()
                    ui.notify("BloFin close order submitted.", type="positive")
                except Exception as exc: ui.notify(str(exc), type="negative")
            with ui.row().classes("w-full justify-end gap-3"):
                ui.button("Do not close",on_click=blofin_close_dialog.close).props("outline")
                ui.button("CLOSE REAL POSITION",on_click=confirm_blofin_close,icon="warning").props("unelevated color=negative")
    async def request_blofin_close(row: dict[str, object]) -> None:
        blofin_close_state["row"]=dict(row); blofin_close_text.set_text(
            f"{row.get('instrument')} · {row.get('side')} · {row.get('size')} contracts")
        blofin_close_dialog.open()

    blofin_cancel_state: dict[str, object] = {}
    with ui.dialog() as blofin_cancel_dialog:
        with ui.card().classes("w-full max-w-lg p-5"):
            ui.label("Cancel REAL BloFin order?").classes("text-xl font-bold text-yellow-300")
            blofin_cancel_text=ui.label("").classes("text-sm text-gray-300")
            async def confirm_blofin_cancel() -> None:
                row=dict(blofin_cancel_state.get("row") or {})
                try:
                    await asyncio.to_thread(exchange_execution_service.cancel_order,user_id=user.id,
                        order_id=str(row["order_id"]),inst_id=str(row.get("instrument") or "") or None)
                    blofin_cancel_dialog.close(); await refresh_blofin_account("live")
                    user_trades_table.refresh(); user_metrics.refresh(); ui.notify("BloFin order cancelled.",type="positive")
                except Exception as exc: ui.notify(str(exc),type="negative")
            with ui.row().classes("w-full justify-end gap-3"):
                ui.button("Keep order",on_click=blofin_cancel_dialog.close).props("outline")
                ui.button("CANCEL REAL ORDER",on_click=confirm_blofin_cancel,icon="cancel").props("unelevated color=warning")
    async def request_blofin_cancel(row: dict[str, object]) -> None:
        blofin_cancel_state["row"]=dict(row); blofin_cancel_text.set_text(
            f"{row.get('instrument')} · {row.get('type')} · {row.get('size')} contracts @ {row.get('price')}")
        blofin_cancel_dialog.open()
    blofin_action_hooks["request_close_position"]=request_blofin_close
    blofin_action_hooks["request_cancel_order"]=request_blofin_cancel

    def persist(**changes) -> None:
        """Persist stable UI preferences and the current trade-form draft."""
        saved.update(settings_store.update(**changes))
        state.update(
            {
                key: value
                for key, value in saved.items()
                if key in state
            }
        )

    def live_blofin_trading_enabled() -> bool:
        return bool(BLOFIN_LIVE_TRADING_SERVER_ENABLED and any(
            item.exchange == "blofin" and item.environment == "live"
            and item.last_verified_at and item.trading_enabled
            and "TRADE" in item.permissions
            for item in exchange_credential_store.list_for_user(user.id)
        ))

    def has_verified_live_blofin_connection() -> bool:
        return bool(
            BLOFIN_PRIVATE_ACCOUNT_READ_IMPLEMENTED
            and any(
                item.exchange == "blofin"
                and item.environment == "live"
                and item.last_verified_at
                for item in exchange_credential_store.list_for_user(user.id)
            )
        )

    blofin_account_ready = has_verified_live_blofin_connection()
    initial_execution_mode = state.get("execution_mode", "paper")
    if (
        initial_execution_mode == "blofin_live"
        and not blofin_account_ready
    ):
        initial_execution_mode = "paper"
        persist(execution_mode="paper")

    with ui.row().classes(
        "w-full items-center justify-between gap-3 flex-wrap"
    ):
        with ui.row().classes("items-center gap-3"):
            render_acidbyte_brand_mark()
            with ui.column().classes("gap-0"):
                ui.label("POSITION CONTROL").classes(
                    "text-2xl font-bold text-green-400"
                )
                ui.label(
                    "Risk sizing · Paper simulation / BloFin LIVE execution"
                ).classes("text-gray-400")
        with ui.row().classes("items-center gap-2 flex-wrap"):
            execution_mode_i = ui.toggle(
                {
                    "paper": "Paper mode",
                    "blofin_live": "BloFin real API",
                },
                value=initial_execution_mode,
            ).props("dense").classes("min-w-56")
            ui.label(user.email).classes("text-sm text-gray-300")

            def reset_saved_preferences() -> None:
                settings_store.reset()
                ui.notify(
                    "Saved UI preferences reset. Reload the page to apply defaults.",
                    type="positive",
                )

            def logout() -> None:
                clear_login_session()
                ui.navigate.to("/login")

            ui.button(
                "Reset saved UI",
                on_click=reset_saved_preferences,
                icon="restart_alt",
            ).props("flat dense")
            ui.button(
                "Log out",
                on_click=logout,
                icon="logout",
            ).props("outline dense")

    execution_mode_status = ui.label(
        (
            "BloFin account verified · select BloFin to retrieve its current "
            "balance and use it as portfolio value and sizing capital. Real "
            "order submission remains locked."
            if blofin_account_ready
            else "Paper mode active · save a LIVE BloFin key in Account and "
            "press Test connection before selecting BloFin."
        )
    ).classes(
        "w-full text-right text-xs text-green-300"
        if blofin_account_ready
        else "w-full text-right text-xs text-yellow-300"
    )

    async def execution_mode_changed(_event) -> None:
        requested = str(execution_mode_i.value or "paper")
        if (
            requested == "blofin_live"
            and not has_verified_live_blofin_connection()
        ):
            execution_mode_i.value = "paper"
            execution_mode_i.update()
            persist(execution_mode="paper")
            execution_mode_status.set_text(
                "BloFin is not verified. Open Account, save a LIVE key, and "
                "press Test connection first."
            )
            ui.notify(
                "A verified BloFin LIVE connection is required; Paper mode "
                "remains selected.",
                type="warning",
            )
            return
        if requested == "blofin_live":
            try:
                await refresh_blofin_account("live")
            except Exception as exc:
                execution_mode_i.value = "paper"
                execution_mode_i.update()
                persist(execution_mode="paper")
                execution_mode_status.set_text(
                    "BloFin balance refresh failed; Paper mode remains "
                    "selected."
                )
                ui.notify(str(exc), type="negative")
                user_metrics.refresh()
                user_live_portfolio_metrics.refresh()
                return
        persist(execution_mode=requested)
        state["calculation_preview"] = None
        execution_mode_status.set_text(
            (
                "BloFin portfolio value is active and refreshed from the "
                "exchange · calculator sizing uses available equity · real "
                "order submission remains locked."
                if requested == "blofin_live"
                else "Paper mode active · displayed funds and calculator "
                "sizing use the virtual ledger."
            )
        )
        user_metrics.refresh()
        user_live_portfolio_metrics.refresh()
        calculator_funding_source.refresh()
        user_trades_table.refresh()
        user_open_trades_table.refresh()
        user_account_summary_cards.refresh()
        user_capital_ledger.refresh()
        for component in paper_only_components:
            component.set_visibility(requested == "paper")
        reset_calculator_preview = mode_ui_hooks.get(
            "reset_calculator_preview"
        )
        if callable(reset_calculator_preview):
            reset_calculator_preview()
        try:
            # Never leave paper-derived watchlist position values visible
            # while changing the authoritative account source.
            watchlist_live_state["rows"] = {}
            watchlist_panel.refresh()
            await refresh_watchlist()
            trade_select.value = None
            trade_select.options = (
                {}
                if requested == "blofin_live"
                else {
                    item["id"]: (
                        f"{item['symbol']} · {item['side']} · "
                        f"{item['id'][:8]}"
                    )
                    for item in db.list_trades()
                    if item.get("status") in {"pending", "open"}
                }
            )
            trade_select.update()
            portfolio_plot.figure = selected_portfolio_figure()
            portfolio_plot.update()
            portfolio_status.set_text(
                (
                    "BloFin-only equity view · exchange balance, positions, "
                    "orders, and PnL are authoritative"
                    if requested == "blofin_live"
                    else "Paper portfolio view · virtual ledger, positions, "
                    "and PnL are authoritative"
                )
            )
            await refresh_chart(notify_on_error=False)
        except (NameError, UnboundLocalError):
            pass

    execution_mode_i.on_value_change(execution_mode_changed)

    async def initial_blofin_balance_refresh() -> None:
        try:
            await refresh_blofin_account("live")
        except Exception:
            pass
        user_metrics.refresh()
        user_live_portfolio_metrics.refresh()
        calculator_funding_source.refresh()
        user_trades_table.refresh()
        user_open_trades_table.refresh()
        user_account_summary_cards.refresh()
        user_capital_ledger.refresh()
        try:
            watchlist_live_state["rows"] = {}
            watchlist_panel.refresh()
            await refresh_watchlist()
            portfolio_plot.figure = selected_portfolio_figure()
            portfolio_plot.update()
            await refresh_chart(notify_on_error=False)
        except (NameError, UnboundLocalError):
            pass

    if initial_execution_mode == "blofin_live":
        page_timer(
            0.2,
            initial_blofin_balance_refresh,
            once=True,
        )
    user_metrics()

    async def choose_watchlist_symbol(ticker: str) -> None:
        await set_shared_symbol(ticker)
        watchlist_panel.refresh()

    def canonical_watchlist_symbol(value: object) -> str:
        """Normalize BloFin instrument IDs such as SOL-USDT for matching."""
        normalized = str(value or "").strip().upper()
        for suffix in ("-SWAP", "_SWAP"):
            if normalized.endswith(suffix):
                normalized = normalized[: -len(suffix)]
        return "".join(
            character
            for character in normalized
            if character.isalnum()
        )

    def save_watchlist(items: list[str]) -> None:
        persist(watchlist=items)
        state["watchlist"] = list(saved["watchlist"])

    async def remove_watchlist_symbol(ticker: str) -> None:
        items = [
            item
            for item in state.get("watchlist", [])
            if item != ticker
        ]
        save_watchlist(items)
        watchlist_live_state["rows"] = {
            key: value
            for key, value in dict(
                watchlist_live_state.get("rows", {})
            ).items()
            if key in items
        }
        watchlist_panel.refresh()
        await refresh_watchlist()

    def move_watchlist_symbol(
        ticker: str,
        direction: int,
    ) -> None:
        items = list(state.get("watchlist", []))
        if ticker not in items:
            return
        old_index = items.index(ticker)
        new_index = max(
            0,
            min(len(items) - 1, old_index + direction),
        )
        if new_index == old_index:
            return
        items.insert(new_index, items.pop(old_index))
        save_watchlist(items)
        watchlist_panel.refresh()

    with ui.card().classes("w-full p-4"):
        with ui.row().classes(
            "w-full items-end justify-between gap-3 flex-wrap"
        ):
            with ui.column().classes("gap-0"):
                ui.label("WATCHLIST").classes(
                    "text-lg font-bold text-green-400"
                )
                ui.label(
                    "Persistent symbols · live 24h market data · "
                    "click a ticker to use it everywhere"
                ).classes("text-xs text-gray-400")

            with ui.row().classes("items-end gap-2 flex-wrap"):
                watchlist_input = ui.input(
                    "Add ticker",
                    placeholder="ETHUSDT",
                ).props("outlined dense")

                async def add_watchlist_symbol(
                    raw_symbol=None,
                ) -> None:
                    raw = (
                        raw_symbol
                        if raw_symbol not in (None, "")
                        else watchlist_input.value
                    )
                    normalized = market.normalize_symbol(str(raw or ""))
                    if (
                        not normalized.isalnum()
                        or not 5 <= len(normalized) <= 24
                    ):
                        ui.notify(
                            "Enter a valid Binance ticker, for example ETHUSDT.",
                            type="warning",
                        )
                        return

                    items = list(state.get("watchlist", []))
                    if normalized in items:
                        ui.notify(
                            f"{normalized} is already in the watchlist.",
                            type="warning",
                        )
                        return
                    if len(items) >= 20:
                        ui.notify(
                            "The watchlist limit is 20 symbols.",
                            type="warning",
                        )
                        return

                    try:
                        quote = await asyncio.to_thread(
                            market.ticker_24h,
                            normalized,
                        )
                    except Exception as exc:
                        ui.notify(
                            f"Could not add {normalized}: {exc}",
                            type="negative",
                        )
                        return

                    items.append(normalized)
                    save_watchlist(items)
                    watchlist_input.value = ""
                    watchlist_input.update()

                    current_rows = dict(
                        watchlist_live_state.get("rows", {})
                    )
                    current_rows[normalized] = {
                        "ticker": normalized,
                        "price": quote.last_price,
                        "change_pct": quote.price_change_pct,
                        "high": quote.high_price,
                        "low": quote.low_price,
                        "quote_volume": quote.quote_volume,
                        "open_trade_count": 0,
                        "unrealized_pnl": Decimal("0"),
                        "error": None,
                    }
                    watchlist_live_state["rows"] = current_rows
                    watchlist_panel.refresh()
                    ui.notify(
                        f"Added {normalized} to the watchlist.",
                        type="positive",
                    )

                ui.button(
                    "Add",
                    on_click=add_watchlist_symbol,
                    icon="playlist_add",
                ).props("unelevated dense")
                ui.button(
                    "Add current",
                    on_click=lambda: add_watchlist_symbol(
                        state["symbol"]
                    ),
                    icon="star",
                ).props("outline dense")

        @ui.refreshable
        def watchlist_panel() -> None:
            tickers = list(state.get("watchlist", []))
            rows = dict(watchlist_live_state.get("rows", {}))
            blofin_mode = state.get("execution_mode") == "blofin_live"

            if not tickers:
                ui.label(
                    "The watchlist is empty. Add a Binance ticker above."
                ).classes("text-sm text-gray-400 py-3")
                return

            with ui.row().classes(
                "w-full gap-3 flex-wrap items-stretch"
            ):
                for index, ticker in enumerate(tickers):
                    row = rows.get(ticker, {})
                    is_active = ticker == state.get("symbol")
                    card_classes = (
                        "p-3 min-w-52 grow max-w-72 "
                        + (
                            "border-2 border-green-400"
                            if is_active
                            else ""
                        )
                    )
                    with ui.card().classes(card_classes):
                        with ui.row().classes(
                            "w-full items-center justify-between"
                        ):
                            ui.button(
                                ticker,
                                on_click=lambda _, item=ticker: (
                                    choose_watchlist_symbol(item)
                                ),
                                icon=(
                                    "radio_button_checked"
                                    if is_active
                                    else "show_chart"
                                ),
                            ).props("flat dense")

                            with ui.row().classes("gap-0"):
                                ui.button(
                                    icon="arrow_back",
                                    on_click=lambda _, item=ticker: (
                                        move_watchlist_symbol(item, -1)
                                    ),
                                ).props(
                                    "flat round dense"
                                ).set_enabled(index > 0)
                                ui.button(
                                    icon="arrow_forward",
                                    on_click=lambda _, item=ticker: (
                                        move_watchlist_symbol(item, 1)
                                    ),
                                ).props(
                                    "flat round dense"
                                ).set_enabled(
                                    index < len(tickers) - 1
                                )
                                ui.button(
                                    icon="close",
                                    on_click=lambda _, item=ticker: (
                                        remove_watchlist_symbol(item)
                                    ),
                                ).props("flat round dense color=negative")

                        if row.get("error"):
                            ui.label("Market data unavailable").classes(
                                "text-sm text-red-300"
                            )
                            ui.label(str(row["error"])).classes(
                                "text-xs text-gray-500"
                            )
                            continue

                        price = row.get("price")
                        change_pct = row.get("change_pct")
                        if price is None or change_pct is None:
                            ui.label("Loading…").classes(
                                "text-lg text-gray-400"
                            )
                            continue

                        change = Decimal(str(change_pct))
                        change_class = (
                            "text-green-400"
                            if change >= 0
                            else "text-red-400"
                        )
                        ui.label(format_price(price)).classes(
                            "text-xl font-bold"
                        )
                        ui.label(
                            f"{change:+.2f}% · 24h"
                        ).classes(f"text-sm font-bold {change_class}")

                        with ui.row().classes(
                            "w-full justify-between gap-3"
                        ):
                            with ui.column().classes("gap-0"):
                                ui.label("24H HIGH / LOW").classes(
                                    "caption"
                                )
                                ui.label(
                                    format_price_pair(
                                        row["high"],
                                        row["low"],
                                    )
                                ).classes("text-xs")

                            with ui.column().classes("gap-0 items-end"):
                                ui.label(
                                    "OPEN POSITIONS"
                                    if blofin_mode
                                    else "OPEN TRADES"
                                ).classes(
                                    "caption"
                                )
                                ui.label(
                                    str(row.get("open_trade_count", 0))
                                ).classes("text-sm font-bold")

                        unrealized = Decimal(
                            str(row.get("unrealized_pnl", "0"))
                        )
                        pnl_class = (
                            "text-green-400"
                            if unrealized >= 0
                            else "text-red-400"
                        )
                        ui.label(
                            (
                                "BloFin unrealized "
                                if blofin_mode
                                else "Paper unrealized "
                            )
                            + f"{unrealized:+,.2f} USDT"
                        ).classes(f"text-xs {pnl_class}")

        watchlist_panel()
        watchlist_status = ui.label(
            "Waiting for watchlist market data…"
        ).classes("text-xs text-gray-400")

    async def refresh_watchlist() -> None:
        async with watchlist_refresh_lock:
            tickers = list(state.get("watchlist", []))
            if not tickers:
                watchlist_live_state["rows"] = {}
                watchlist_live_state["last_update"] = (
                    datetime.now().strftime("%H:%M:%S")
                )
                watchlist_live_state["error"] = None
                watchlist_panel.refresh()
                watchlist_status.set_text("Watchlist is empty.")
                return

            try:
                quotes = await asyncio.to_thread(
                    market.ticker_24h_many,
                    tickers,
                )
                blofin_mode = (
                    state.get("execution_mode") == "blofin_live"
                )
                positions_by_symbol: dict[str, list[dict]] = {}
                trades_by_symbol: dict[str, list[dict]] = {}
                if blofin_mode:
                    for position in list(
                        blofin_account_state.get("positions") or []
                    ):
                        if _blofin_decimal(position.get("positions")) == 0:
                            continue
                        position_symbol = canonical_watchlist_symbol(
                            position.get("instId")
                        )
                        positions_by_symbol.setdefault(
                            position_symbol,
                            [],
                        ).append(position)
                else:
                    for trade_item in db.list_trades("open"):
                        trades_by_symbol.setdefault(
                            canonical_watchlist_symbol(
                                trade_item["symbol"]
                            ),
                            [],
                        ).append(trade_item)

                rows: dict[str, dict] = {}
                missing: list[str] = []
                for ticker in tickers:
                    quote = quotes.get(ticker)
                    if quote is None:
                        missing.append(ticker)
                        rows[ticker] = {
                            "ticker": ticker,
                            "error": "No current Binance ticker snapshot.",
                        }
                        continue

                    ticker_key = canonical_watchlist_symbol(ticker)
                    unrealized = Decimal("0")
                    if blofin_mode:
                        matching_positions = positions_by_symbol.get(
                            ticker_key,
                            [],
                        )
                        unrealized = sum(
                            (
                                _blofin_decimal(
                                    position.get("unrealizedPnl")
                                )
                                for position in matching_positions
                            ),
                            Decimal("0"),
                        )
                        open_item_count = len(matching_positions)
                    else:
                        matching_trades = trades_by_symbol.get(
                            ticker_key,
                            [],
                        )
                        for trade_item in matching_trades:
                            entry = Decimal(
                                str(trade_item["entry_price"])
                            )
                            quantity = Decimal(
                                str(trade_item["quantity"])
                            )
                            if trade_item["side"] == "long":
                                unrealized += (
                                    quote.last_price - entry
                                ) * quantity
                            else:
                                unrealized += (
                                    entry - quote.last_price
                                ) * quantity
                        open_item_count = len(matching_trades)

                    rows[ticker] = {
                        "ticker": ticker,
                        "price": quote.last_price,
                        "change_pct": quote.price_change_pct,
                        "high": quote.high_price,
                        "low": quote.low_price,
                        "quote_volume": quote.quote_volume,
                        "open_trade_count": open_item_count,
                        "unrealized_pnl": unrealized,
                        "position_source": (
                            "blofin" if blofin_mode else "paper"
                        ),
                        "error": None,
                    }

                updated = datetime.now().strftime("%H:%M:%S")
                watchlist_live_state["rows"] = rows
                watchlist_live_state["last_update"] = updated
                watchlist_live_state["error"] = None
                watchlist_panel.refresh()

                if missing:
                    watchlist_status.set_text(
                        f"Updated {updated} · unavailable: "
                        + ", ".join(missing)
                    )
                else:
                    watchlist_status.set_text(
                        f"Updated {updated} · "
                        f"{len(tickers)} symbols · "
                        + (
                            "BloFin positions/PnL · "
                            if blofin_mode
                            else "paper positions/PnL · "
                        )
                        + "10-second refresh"
                    )
            except Exception as exc:
                watchlist_live_state["error"] = str(exc)
                watchlist_status.set_text(
                    f"Watchlist refresh error: {exc}"
                )

    with ui.tabs().classes("w-full") as tabs:
        chart_tab = ui.tab("Market chart")
        trade_tab = ui.tab("New trade")
        ledger_tab = ui.tab("Trade ledger")
        account_tab = ui.tab("Account")

    tab_by_name = {
        "Market chart": chart_tab,
        "New trade": trade_tab,
        "Trade ledger": ledger_tab,
        "Account": account_tab,
    }
    initial_tab = tab_by_name.get(
        state["active_tab"],
        chart_tab,
    )

    def select_tab(name: str) -> None:
        persist(active_tab=name)
        tabs.set_value(tab_by_name[name])

    def tab_changed(event) -> None:
        value = str(getattr(event, "value", "") or "")
        if value in tab_by_name:
            persist(active_tab=value)

    tabs.on("update:model-value", tab_changed)

    with ui.tab_panels(
        tabs,
        value=initial_tab,
    ).classes("w-full bg-transparent"):
        with ui.tab_panel(chart_tab):
            with ui.row().classes(
                "w-full items-end gap-3 flex-wrap"
            ):
                symbol = ui.input(
                    "Ticker",
                    value=state["symbol"],
                ).props("outlined dense")
                symbol_inputs.append(symbol)
                interval = ui.select(
                    [
                        "1m",
                        "5m",
                        "15m",
                        "1h",
                        "4h",
                        "1d",
                        "1w",
                        "1M",
                    ],
                    value=state["interval"],
                    label="Timeframe",
                ).props("outlined dense")
                liquidity_mode = ui.select(
                    ["Order book", "Candle volume"],
                    value=state["liquidity_mode"],
                    label="Right profile",
                ).props("outlined dense")
                liquidity_bins = ui.select(
                    [24, 36, 48, 64, 96],
                    value=state["liquidity_bins"],
                    label="Profile bins",
                ).props("outlined dense")
                liquidity_width = ui.select(
                    [22, 26, 30, 34, 38],
                    value=state["liquidity_width_pct"],
                    label="Profile width %",
                ).props("outlined dense")
                show_liquidity = ui.switch(
                    "Liquidity profile",
                    value=state["show_liquidity"],
                )
                open_trade_options = (
                    {}
                    if state.get("execution_mode") == "blofin_live"
                    else {
                        t["id"]: (
                            f"{t['symbol']} · {t['side']} · "
                            f"{t['id'][:8]}"
                        )
                        for t in db.list_trades()
                        if t.get("status") in {"pending", "open"}
                    }
                )
                restored_highlight = state.get(
                    "highlight_trade_id"
                )
                if restored_highlight not in open_trade_options:
                    restored_highlight = None
                    persist(highlight_trade_id=None)

                trade_select = ui.select(
                    open_trade_options,
                    value=restored_highlight,
                    label="Highlight trade / order",
                    clearable=True,
                ).props("outlined dense")
                price_label = ui.label("Price: —").classes("metric")
            plot = ui.plotly(
                chart_figure(
                    state["symbol"],
                    state["interval"],
                    trades_snapshot=(
                        []
                        if state.get("execution_mode") == "blofin_live"
                        else db.list_trades()
                    ),
                    price_alerts_snapshot=price_alert_store.list_user(
                        user.id,
                        limit=200,
                    ),
                    blofin_positions_snapshot=(
                        list(
                            blofin_account_state.get("positions") or []
                        )
                        if state.get("execution_mode") == "blofin_live"
                        else []
                    ),
                    blofin_tpsl_snapshot=(
                        list(
                            blofin_account_state.get("tpsl_orders") or []
                        )
                        if state.get("execution_mode") == "blofin_live"
                        else []
                    ),
                    liquidity_mode=state["liquidity_mode"],
                    liquidity_bins=state["liquidity_bins"],
                    show_liquidity=state["show_liquidity"],
                    liquidity_scale="Chart aligned",
                    liquidity_width_pct=state[
                        "liquidity_width_pct"
                    ],
                )
            ).classes("w-full")
            ui.label(
                "Order-book bars, MARK, bid/ask walls, and shading are "
                "confined to the right profile panel while retaining the exact "
                "same vertical price scale as the candles."
            ).classes("text-xs text-gray-400")
            user_price_alerts_panel()
            ui.separator().classes("my-3")
            ui.label("OPEN TRADES").classes(
                "text-lg font-bold text-green-400"
            )
            ui.label(
                "Uses the selected platform only. BloFin Mode retrieves open "
                "exchange positions; Paper Mode shows virtual positions."
            ).classes("text-xs text-gray-400")
            user_open_trades_table()
            refresh_status = ui.label(
                "Auto refresh: every 10 seconds · limit fills and exits use 1m candles"
            ).classes("text-xs text-gray-400")
            settings_status = ui.label(
                "Chart preferences loaded from ui_settings.json"
            ).classes("text-xs text-gray-500")

            def current_chart_preferences() -> dict:
                """Return normalized values from every chart control."""
                return {
                    "interval": str(interval.value or "5m"),
                    "liquidity_mode": str(
                        liquidity_mode.value or "Order book"
                    ),
                    "liquidity_bins": int(
                        liquidity_bins.value or 48
                    ),
                    "liquidity_scale": "Chart aligned",
                    "liquidity_width_pct": int(
                        liquidity_width.value or 30
                    ),
                    "show_liquidity": bool(
                        show_liquidity.value
                    ),
                }

            def persist_chart_preferences() -> None:
                """
                Persist chart controls independently of market-data success.

                This function is deliberately synchronous and runs before any
                Binance request, so a network error cannot prevent settings
                from being saved.
                """
                preferences = current_chart_preferences()
                persist(**preferences)
                state.update(preferences)
                settings_status.set_text(
                    "Saved chart preferences · "
                    f"{datetime.now().strftime('%H:%M:%S')}"
                )

            async def refresh_chart(*, notify_on_error: bool = True) -> None:
                try:
                    state["symbol"] = symbol.value.strip().upper()

                    # Save before fetching candles/order-book data. This means
                    # timeframe and profile settings still persist when the
                    # market API is temporarily unavailable.
                    persist_chart_preferences()

                    selected = (
                        db.get_trade(trade_select.value)
                        if trade_select.value
                        and state.get("execution_mode") != "blofin_live"
                        else None
                    )
                    preview = None if selected else state.get("calculation_preview")
                    if preview and preview.get("symbol") != state["symbol"]:
                        preview = None

                    trade_snapshot = (
                        []
                        if state.get("execution_mode") == "blofin_live"
                        else db.list_trades()
                    )
                    alert_snapshot = price_alert_store.list_user(
                        user.id,
                        limit=200,
                    )
                    blofin_position_snapshot = (
                        list(
                            blofin_account_state.get("positions") or []
                        )
                        if state.get("execution_mode") == "blofin_live"
                        else []
                    )
                    blofin_tpsl_snapshot = (
                        list(
                            blofin_account_state.get("tpsl_orders") or []
                        )
                        if state.get("execution_mode") == "blofin_live"
                        else []
                    )

                    # Binance requests are synchronous, so run them outside
                    # NiceGUI's event loop to keep the page responsive.
                    figure, last_price = await asyncio.gather(
                        asyncio.to_thread(
                            chart_figure,
                            state["symbol"],
                            state["interval"],
                            selected,
                            preview,
                            trade_snapshot,
                            alert_snapshot,
                            blofin_position_snapshot,
                            blofin_tpsl_snapshot,
                            state["liquidity_mode"],
                            state["liquidity_bins"],
                            state["show_liquidity"],
                            "Chart aligned",
                            state["liquidity_width_pct"],
                        ),
                        asyncio.to_thread(market.last_price, state["symbol"]),
                    )
                    plot.figure = figure
                    plot.update()
                    price_label.set_text(f"Price: {format_price(last_price)}")
                except Exception as exc:
                    refresh_status.set_text(f"Market refresh error: {exc}")
                    if notify_on_error:
                        ui.notify(str(exc), type="negative")

            price_alert_ui_hooks["refresh_chart"] = refresh_chart

            async def chart_preference_changed(
                _event=None,
            ) -> None:
                persist_chart_preferences()
                await refresh_chart(notify_on_error=False)

            # NiceGUI's select and toggle controls are backed by Quasar
            # model-value components. Listen to their actual value-update
            # event instead of the generic browser "change" event.
            for preference_control in (
                interval,
                liquidity_mode,
                liquidity_bins,
                liquidity_width,
                show_liquidity,
            ):
                preference_control.on(
                    "update:model-value",
                    chart_preference_changed,
                )

            # A blur fallback is harmless and covers browser/plugin edge cases.
            for select_control in (
                interval,
                liquidity_mode,
                liquidity_bins,
                liquidity_width,
            ):
                select_control.on(
                    "blur",
                    lambda _event=None: (
                        persist_chart_preferences()
                    ),
                )

            # Save the restored values once after the controls exist. This
            # normalizes settings files created by earlier dashboard versions.
            page_timer(
                0.5,
                persist_chart_preferences,
                once=True,
            )

            portfolio_refresh_lock = asyncio.Lock()
            ledger_editor_hooks: dict[str, object] = {}

            async def refresh_live_portfolio() -> None:
                async with portfolio_refresh_lock:
                    if state.get("execution_mode") == "blofin_live":
                        user_metrics.refresh()
                        user_live_portfolio_metrics.refresh()
                        user_trades_table.refresh()
                        user_open_trades_table.refresh()
                        user_account_summary_cards.refresh()
                        user_capital_ledger.refresh()
                        portfolio_plot.figure = selected_portfolio_figure()
                        portfolio_plot.update()
                        portfolio_status.set_text(
                            "BloFin-only historical + live equity · "
                            "history uses exchange position PnL/fees from the "
                            "saved From date · live total equity refreshes "
                            "every 10 seconds · no Paper data"
                        )
                        return
                    open_trades = db.list_trades("open")
                    symbols = sorted(
                        {trade["symbol"] for trade in open_trades}
                    )
                    cached_prices = dict(
                        ledger_live_state.get("prices", {})
                    )

                    if symbols:
                        results = await asyncio.gather(
                            *(
                                asyncio.to_thread(market.last_price, item)
                                for item in symbols
                            ),
                            return_exceptions=True,
                        )
                        for item, result in zip(symbols, results):
                            if not isinstance(result, Exception):
                                cached_prices[item] = result

                    summary = db.mark_to_market(cached_prices)
                    ledger_live_state["prices"] = cached_prices
                    ledger_live_state["summary"] = summary

                    now = datetime.now().astimezone().isoformat(
                        timespec="seconds"
                    )
                    # Historical samples belong to the process-wide monitor,
                    # not to a connected browser. Reload the authoritative
                    # curve and add only one temporary live point for the
                    # smooth ten-second dashboard display.
                    snapshots = await asyncio.to_thread(
                        workspace.portfolio.list_for_chart
                    )
                    live_snapshot = {
                        "timestamp": now,
                        "live_equity": summary["live_equity"],
                        "live_yield_pct": summary["live_yield_pct"],
                        "unrealized_pnl": summary["unrealized_pnl"],
                        "realized_capital": summary[
                            "realized_capital"
                        ],
                    }
                    ledger_live_state["snapshots"] = (
                        snapshots + [live_snapshot]
                    )

                    user_metrics.refresh()
                    user_live_portfolio_metrics.refresh()
                    user_trades_table.refresh()
                    user_open_trades_table.refresh()
                    portfolio_plot.figure = selected_portfolio_figure()
                    portfolio_plot.update()

                    missing = summary["missing_symbols"]
                    portfolio_error = monitor_state.get(
                        "last_portfolio_error"
                    )
                    remaining = int(
                        monitor_state.get(
                            "portfolio_points_remaining",
                            0,
                        )
                        or 0
                    )
                    if state.get("execution_mode") == "blofin_live":
                        portfolio_status.set_text(
                            "BloFin-only historical + live equity · no Paper "
                            "ledger or Paper snapshots are shown."
                        )
                    elif portfolio_error:
                        portfolio_status.set_text(
                            "Portfolio history error: "
                            + str(portfolio_error)
                        )
                    elif missing:
                        portfolio_status.set_text(
                            "Live graph is using cached/partial marks; missing: "
                            + ", ".join(missing)
                        )
                    elif remaining:
                        portfolio_status.set_text(
                            f"Reconstructing offline portfolio history · "
                            f"{remaining:,} minute points remaining"
                        )
                    else:
                        portfolio_status.set_text(
                            f"Updated {datetime.now().strftime('%H:%M:%S')} · "
                            "Paper-only history from the saved From date · "
                            "10-second live updates · 1-minute background "
                            "portfolio history · no BloFin data"
                        )

            async def refresh_all() -> None:
                # Pull the newest account/trade state from MariaDB first.
                # This includes changes made by the background scanner or
                # another active browser session.
                refresh_repository = getattr(db, "refresh", None)
                if callable(refresh_repository):
                    await asyncio.to_thread(refresh_repository)

                if state.get("execution_mode") == "blofin_live":
                    try:
                        await refresh_blofin_account("live")
                    except Exception:
                        # The metric card displays the redacted connection
                        # error. Never fall back to paper funds silently.
                        pass

                user_metrics.refresh()
                user_account_summary_cards.refresh()
                user_capital_ledger.refresh()
                await refresh_watchlist()
                await refresh_live_portfolio()

                open_options = (
                    {}
                    if state.get("execution_mode") == "blofin_live"
                    else {
                        t["id"]: (
                            f"{t['symbol']} · {t['side']} · {t['id'][:8]}"
                        )
                        for t in db.list_trades()
                        if t.get("status") in {"pending", "open"}
                    }
                )
                if trade_select.value not in open_options:
                    trade_select.value = None
                    persist(highlight_trade_id=None)
                trade_select.options = open_options
                trade_select.update()

                for hook_name in (
                    "refresh_options",
                    "refresh_trade_delete_options",
                    "refresh_capital_delete_options",
                ):
                    refresh_hook = ledger_editor_hooks.get(hook_name)
                    if callable(refresh_hook):
                        refresh_hook()

                await refresh_chart(notify_on_error=False)

                checked = monitor_state.get("last_check") or "waiting for first check"
                monitor_error = monitor_state.get("last_error")
                if monitor_error:
                    refresh_status.set_text(
                        f"UI refreshed {datetime.now().strftime('%H:%M:%S')} · "
                        f"monitor error: {monitor_error}"
                    )
                else:
                    refresh_status.set_text(
                        f"UI refreshed {datetime.now().strftime('%H:%M:%S')} · "
                        f"monitor checked {checked}"
                    )

            # Live dashboard data refreshes automatically.
            page_timer(10.0, refresh_all)

        with ui.tab_panel(trade_tab):
            with ui.card().classes("w-full max-w-3xl p-6"):
                calculator_funding_source()
                symbol_i = ui.input(
                    "Ticker",
                    value=state["symbol"],
                ).props("outlined")
                symbol_inputs.append(symbol_i)
                side_i = ui.toggle(["long", "short"], value=state["trade_side"])
                order_type_i = ui.select(
                    {
                        "market": "Market",
                        "limit": "Limit",
                        "post_only": "Post-only",
                        "ioc": "IOC",
                        "fok": "FOK",
                    },
                    value=state.get("order_type", "market"),
                    label="Order type",
                ).props("outlined").classes("w-full")
                ui.label(
                    "Market fills now; Limit rests until touched; Post-only "
                    "rejects if it would take liquidity; IOC/FOK fill now or "
                    "cancel. Virtual execution currently treats IOC/FOK as "
                    "all-or-nothing because order-book partial fills are not "
                    "simulated yet."
                ).classes("text-xs text-gray-400")
                with ui.row().classes("w-full gap-3 items-end"):
                    margin_mode_i = ui.toggle(
                        {"cross": "Cross", "isolated": "Isolated"},
                        value=state.get("margin_mode", "cross"),
                    ).classes("grow")
                    position_mode_i = ui.toggle(
                        {
                            "net_mode": "One-way",
                            "long_short_mode": "Hedge",
                        },
                        value=state.get("position_mode", "net_mode"),
                    ).classes("grow")
                    reduce_only_i = ui.switch(
                        "Reduce only",
                        value=state.get("reduce_only", False),
                    )
                with ui.row().classes("w-full items-end"):
                    entry_i = ui.number(
                        "Entry price",
                        value=state["entry_price"],
                        format="%.16f",
                    ).classes("grow")
                    live_price_button_slot = ui.row()
                    stop_i = ui.number(
                        "Stop loss",
                        value=state["stop_loss"],
                        format="%.16f",
                    ).classes("grow")
                    target_i = ui.number(
                        "Take profit (optional)",
                        value=state["take_profit"],
                        format="%.16f",
                    ).classes("grow")

                with ui.row().classes("w-full gap-3 items-end"):
                    sl_trigger_type_i = ui.select(
                        {"last": "Last price", "mark": "Mark price", "index": "Index price"},
                        value=state.get("sl_trigger_price_type", "last"),
                        label="Stop-loss trigger source",
                    ).props("outlined dense").classes("grow")
                    tp_trigger_type_i = ui.select(
                        {"last": "Last price", "mark": "Mark price", "index": "Index price"},
                        value=state.get("tp_trigger_price_type", "last"),
                        label="Take-profit trigger source",
                    ).props("outlined dense").classes("grow")

                async def fill_actual_price() -> None:
                    try:
                        selected_symbol = symbol_i.value.strip().upper()
                        if not selected_symbol:
                            raise ValueError("Enter a symbol first.")

                        price_source = blofin_execution_market if execution_mode_i.value == "blofin_live" else market
                        live_price = await asyncio.to_thread(price_source.last_price, selected_symbol)
                        entry_i.value = input_price(live_price)
                        entry_i.update()
                        persist_trade_form()
                        ui.notify(
                            f"{selected_symbol} entry set to {live_price}",
                            type="positive",
                        )
                    except Exception as exc:
                        ui.notify(
                            f"Could not load live price: {exc}",
                            type="negative",
                        )

                with live_price_button_slot:
                    ui.button(
                        "Use live price",
                        on_click=fill_actual_price,
                        icon="currency_exchange",
                    ).props("outline")

                def apply_percentage(
                    price_type: str,
                    percentage: float,
                ) -> None:
                    try:
                        calculated_price = percentage_price(
                            entry_i.value,
                            side_i.value,
                            percentage,
                            price_type,
                        )
                        component = (
                            stop_i if price_type == "stop" else target_i
                        )
                        component.value = input_price(calculated_price)
                        component.update()
                        persist_trade_form()
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

                with ui.column().classes("w-full gap-1"):
                    ui.label("QUICK STOP-LOSS").classes("caption")
                    with ui.row().classes("w-full gap-2 flex-wrap"):
                        for percentage in (0.5, 1, 2, 3, 5):
                            ui.button(
                                f"{percentage:g}%",
                                on_click=lambda _, pct=percentage: (
                                    apply_percentage("stop", pct)
                                ),
                            ).props("outline dense")

                    ui.label("QUICK TAKE-PROFIT").classes(
                        "caption mt-2"
                    )
                    with ui.row().classes("w-full gap-2 flex-wrap"):
                        for percentage in (1, 2, 3, 5, 10):
                            ui.button(
                                f"{percentage:g}%",
                                on_click=lambda _, pct=percentage: (
                                    apply_percentage("target", pct)
                                ),
                            ).props("outline dense")

                    ui.label(
                        "Presets are calculated from the entry price and "
                        "automatically reverse for short positions."
                    ).classes("text-xs text-gray-400")

                with ui.row().classes("w-full"):
                    risk_i = ui.number(
                        "Maximum loss %",
                        value=state["max_loss_pct"],
                        min=0.01,
                        max=100,
                        step=0.1,
                    ).classes("grow")
                    step_i = ui.input(
                        "Quantity step",
                        value=state["quantity_step"],
                    ).classes("grow")
                    leverage_i = ui.number(
                        "Leverage multiplier",
                        value=state["leverage"],
                        min=1,
                        step=1,
                    ).classes("grow")

                def set_leverage(value: int) -> None:
                    leverage_i.value = value
                    leverage_i.update()
                    persist_trade_form()

                with ui.row().classes("w-full gap-2 items-center flex-wrap"):
                    ui.label("LEVERAGE").classes("caption")
                    for leverage_value in (1, 2, 3, 5, 10, 20):
                        ui.button(
                            f"{leverage_value}x",
                            on_click=lambda _, value=leverage_value: (
                                set_leverage(value)
                            ),
                        ).props("outline dense")
                ui.label(
                    "Stop distance and maximum loss determine position size. "
                    "The selected multiplier determines required margin only."
                ).classes("text-xs text-gray-400")

                def persist_trade_form() -> None:
                    persist(
                        trade_side=side_i.value,
                        execution_mode=execution_mode_i.value,
                        order_type=order_type_i.value,
                        margin_mode=margin_mode_i.value,
                        position_mode=position_mode_i.value,
                        reduce_only=bool(reduce_only_i.value),
                        tp_trigger_price_type=tp_trigger_type_i.value,
                        sl_trigger_price_type=sl_trigger_type_i.value,
                        entry_price=entry_i.value,
                        stop_loss=stop_i.value,
                        take_profit=target_i.value,
                        max_loss_pct=risk_i.value,
                        quantity_step=step_i.value,
                        leverage=leverage_i.value,
                    )

                for component in (
                    side_i,
                    order_type_i,
                    margin_mode_i,
                    position_mode_i,
                    reduce_only_i,
                    tp_trigger_type_i,
                    sl_trigger_type_i,
                    entry_i,
                    stop_i,
                    target_i,
                    risk_i,
                    step_i,
                    leverage_i,
                ):
                    component.on(
                        "change",
                        lambda _event=None: persist_trade_form(),
                    )

                result_panel = ui.column().classes("w-full")

                def reset_calculator_preview() -> None:
                    result_panel.clear()
                    with result_panel:
                        ui.label(
                            "Calculate to place the position, risk zone, "
                            "target zone, and sizing details directly on the "
                            "market chart."
                        ).classes("text-sm text-gray-400")

                mode_ui_hooks[
                    "reset_calculator_preview"
                ] = reset_calculator_preview
                reset_calculator_preview()

                def show_result_cards(result: dict) -> None:
                    result_panel.clear()
                    cards = [
                        (
                            "Capital source",
                            (
                                "BloFin LIVE available equity"
                                if result.get("capital_source")
                                == "blofin_live"
                                else "Paper ledger"
                            ),
                        ),
                        ("Quantity", result["quantity"]),
                        ("Position value", f"{money(result['notional'])} USDT"),
                        ("Maximum loss", f"{money(result['risk_amount'])} USDT"),
                        (
                            "Risk of sizing capital",
                            f"{Decimal(result['actual_risk_pct']):.2f}%",
                        ),
                        (
                            "Stop distance",
                            f"{Decimal(result['stop_distance_pct']):.2f}%",
                        ),
                        (
                            "Selected leverage",
                            f"{Decimal(result['selected_leverage']):.2f}x",
                        ),
                        (
                            "Required margin",
                            f"{money(result['margin_required'])} USDT",
                        ),
                        (
                            "Margin usage",
                            f"{Decimal(result['margin_usage_pct']):.2f}%",
                        ),
                        (
                            "Minimum leverage needed",
                            f"{Decimal(result['minimum_leverage_required']):.2f}x",
                        ),
                        (
                            "Sizing capital",
                            f"{money(result['sizing_capital'])} USDT",
                        ),
                        (
                            "Capital after all stops",
                            f"{money(result['capital_after_all_stops'])} USDT",
                        ),
                    ]
                    if result.get("estimated_tp_gross_pnl") is not None:
                        cards.extend(
                            [
                                (
                                    "Estimated TP profit",
                                    f"{money(result['estimated_tp_gross_pnl'])} "
                                    "USDT",
                                ),
                                (
                                    "TP return on margin",
                                    f"{Decimal(result['estimated_tp_return_on_margin_pct']):.2f}%",
                                ),
                                (
                                    "TP return on capital",
                                    f"{Decimal(result['estimated_tp_return_on_sizing_capital_pct']):.2f}%",
                                ),
                                (
                                    "Reward / risk",
                                    f"{Decimal(result['estimated_tp_reward_to_risk']):.2f}R",
                                ),
                                (
                                    "Projected sizing capital",
                                    f"{money(result['estimated_sizing_capital_at_tp'])} "
                                    "USDT",
                                ),
                            ]
                        )
                    with result_panel:
                        ui.label("POSITION PREVIEW").classes(
                            "caption text-green-400"
                        )
                        with ui.row().classes("w-full gap-3 flex-wrap"):
                            for label, value in cards:
                                with ui.card().classes(
                                    "grow min-w-40 p-3"
                                ):
                                    ui.label(label).classes("caption")
                                    ui.label(value).classes(
                                        "text-lg font-bold text-green-400"
                                    )
                        if result.get("estimated_tp_gross_pnl") is not None:
                            ui.label(
                                "TP estimate is gross and excludes fees, "
                                "funding, spread, slippage, and tax."
                            ).classes("text-xs text-gray-400")
                        if not result["position_affordable"]:
                            ui.label(
                                "Selected leverage is too low to fund this "
                                "risk-sized position. Increase it to at least "
                                f"{Decimal(result['minimum_leverage_required']):.2f}x."
                            ).classes(
                                "w-full p-3 rounded border border-red-500 "
                                "text-red-300 bg-red-950"
                            )

                async def calculate() -> None:
                    try:
                        persist_trade_form()
                        sizing_capital_override = None
                        capital_source = "paper"
                        if execution_mode_i.value == "blofin_live":
                            snapshot = await refresh_blofin_account("live")
                            if snapshot.available_equity <= 0:
                                raise RuntimeError(
                                    "BloFin available equity must be positive "
                                    "before sizing a position."
                                )
                            sizing_capital_override = (
                                snapshot.available_equity
                            )
                            capital_source = "blofin_live"
                        effective_entry = entry_i.value
                        price_source = blofin_execution_market if execution_mode_i.value == "blofin_live" else getattr(market, "source", market)
                        current_market_price = await asyncio.to_thread(
                            price_source.last_price, symbol_i.value.strip().upper()
                        )
                        if order_type_i.value == "market":
                            effective_entry = current_market_price
                            entry_i.value = input_price(effective_entry)
                            entry_i.update()
                            persist_trade_form()
                        result = db.calculate_position(
                            entry_price=effective_entry,
                            stop_loss=stop_i.value,
                            max_loss_pct=risk_i.value,
                            side=side_i.value,
                            quantity_step=step_i.value or None,
                            leverage=leverage_i.value,
                            take_profit=target_i.value or None,
                            sizing_capital_override=sizing_capital_override,
                            capital_source=capital_source,
                        )
                        preview_data = {
                            **result,
                            "symbol": symbol_i.value.strip().upper(),
                            "order_type": order_type_i.value,
                        }
                        state["calculation_preview"] = preview_data

                        # Display the same result as readable cards in the form.
                        show_result_cards(result)

                        # Synchronize the selected ticker on every page and
                        # put the preview on the main chart immediately.
                        await set_shared_symbol(
                            preview_data["symbol"],
                            refresh=False,
                        )
                        await refresh_chart()
                        select_tab("Market chart")
                        if result["position_affordable"]:
                            ui.notify(
                                "Position preview added to the chart",
                                type="positive",
                            )
                        else:
                            ui.notify(
                                "Preview created, but leverage is too low "
                                "to open this position.",
                                type="warning",
                            )
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

                live_order_state: dict[str, object] = {}
                with ui.dialog() as live_order_dialog:
                    with ui.card().classes("w-full max-w-xl p-5"):
                        ui.label("Submit REAL BloFin order?").classes("text-xl font-bold text-red-400")
                        live_order_text=ui.label("").classes("text-sm text-gray-300 whitespace-pre-line")
                        ui.label("This order uses real funds and can create real losses.").classes("text-sm font-bold text-red-300")
                        async def confirm_live_order() -> None:
                            preview=live_order_state.get("preview")
                            if preview is None: live_order_dialog.close(); return
                            submit_live_button.disable()
                            try:
                                response=await asyncio.to_thread(exchange_execution_service.submit_order,user_id=user.id,preview=preview,
                                    tp_trigger_price_type=str(tp_trigger_type_i.value or "last"),sl_trigger_price_type=str(sl_trigger_type_i.value or "last"))
                                live_order_dialog.close(); state["calculation_preview"]=None
                                await refresh_blofin_account("live"); user_metrics.refresh(); user_live_portfolio_metrics.refresh()
                                user_trades_table.refresh(); user_open_trades_table.refresh(); await refresh_chart(notify_on_error=False)
                                select_tab("Market chart")
                                ui.notify(f"REAL BloFin order submitted · orderId {response.get('orderId')}",type="positive")
                            except Exception as exc: ui.notify(str(exc),type="negative")
                            finally: submit_live_button.enable()
                        with ui.row().classes("w-full justify-end gap-3"):
                            ui.button("Do not send",on_click=live_order_dialog.close).props("outline")
                            submit_live_button=ui.button("SEND REAL ORDER",on_click=confirm_live_order,icon="warning").props("unelevated color=negative")

                async def save_trade() -> None:
                    try:
                        persist_trade_form()
                        if execution_mode_i.value == "blofin_live":
                            if not live_blofin_trading_enabled():
                                raise RuntimeError("BloFin LIVE order placement is disabled. Test the LIVE key and enable real order placement under Account.")
                            snapshot=await refresh_blofin_account("live")
                            if snapshot.available_equity <= 0: raise RuntimeError("BloFin available equity must be positive.")
                            selected_symbol=symbol_i.value.strip().upper()
                            current_market_price=await asyncio.to_thread(blofin_execution_market.last_price,selected_symbol)
                            effective_entry=current_market_price if order_type_i.value == "market" else entry_i.value
                            result=db.calculate_position(entry_price=effective_entry,stop_loss=stop_i.value,max_loss_pct=risk_i.value,
                                side=side_i.value,quantity_step=step_i.value or None,leverage=leverage_i.value,take_profit=target_i.value or None,
                                sizing_capital_override=snapshot.available_equity,capital_source="blofin_live")
                            if not result["position_affordable"]: raise RuntimeError("Selected leverage does not provide enough margin.")
                            preview=await asyncio.to_thread(exchange_execution_service.preview_order,symbol=selected_symbol,trade_side=str(side_i.value),
                                position_mode=str(position_mode_i.value),margin_mode=str(margin_mode_i.value),order_type=str(order_type_i.value),
                                reduce_only=bool(reduce_only_i.value),base_quantity=result["quantity"],
                                price=None if order_type_i.value == "market" else effective_entry,stop_loss=stop_i.value,take_profit=target_i.value or None,
                                leverage=leverage_i.value)
                            live_order_state["preview"]=preview
                            base_symbol=preview.inst_id.split("-")[0]
                            live_order_text.set_text(f"{preview.inst_id} · {preview.trade_side.upper()} · {preview.order_type.upper()}\n"
                                f"{preview.contracts} contracts = {preview.effective_base_quantity} {base_symbol}\n"
                                f"Price: {'MARKET' if preview.price is None else preview.price}\n"
                                f"SL: {preview.stop_loss or '—'} · TP: {preview.take_profit or '—'}\n"
                                f"{preview.margin_mode.upper()} · {preview.position_side.upper()} · {preview.leverage}x\n"
                                f"BloFin available equity: {snapshot.available_equity} USDT · "
                                f"effective stop risk: "
                                f"{(preview.effective_base_quantity * abs(Decimal(str(effective_entry)) - preview.stop_loss)) if preview.stop_loss is not None else Decimal('0')} USDT")
                            live_order_dialog.open(); return
                        effective_entry=entry_i.value
                        source=getattr(market,"source",market); current_market_price=await asyncio.to_thread(source.last_price,symbol_i.value.strip().upper())
                        if order_type_i.value == "market":
                            effective_entry=current_market_price; entry_i.value=input_price(effective_entry); entry_i.update(); persist_trade_form()
                        trade=db.open_trade(symbol=symbol_i.value,side=side_i.value,entry_price=effective_entry,stop_loss=stop_i.value,
                            take_profit=target_i.value or None,max_loss_pct=risk_i.value,quantity_step=step_i.value or None,leverage=leverage_i.value,
                            order_type=order_type_i.value,current_market_price=current_market_price,margin_mode=margin_mode_i.value,position_mode=position_mode_i.value,
                            reduce_only=bool(reduce_only_i.value),tp_trigger_price_type=tp_trigger_type_i.value,sl_trigger_price_type=sl_trigger_type_i.value,execution_mode="paper")
                        state["calculation_preview"]=None; user_metrics.refresh(); await refresh_live_portfolio()
                        open_options={t["id"]:f"{t['symbol']} · {t['side']} · {t['id'][:8]}" for t in db.list_trades() if t.get("status") in {"pending","open"}}
                        trade_select.options=open_options; trade_select.value=trade["id"] if trade["status"] in {"pending","open"} else None; trade_select.update()
                        await set_shared_symbol(trade["symbol"],refresh=False,clear_overlay=False); await refresh_chart(); select_tab("Market chart")
                        ui.notify(f"Paper {trade['symbol']} {str(trade['order_type']).upper()} recorded.",type="positive")
                    except Exception as exc: ui.notify(str(exc),type="negative")

                with ui.row():
                    ui.button(
                        "Calculate and preview",
                        on_click=calculate,
                        icon="calculate",
                    ).props("outline")
                    ui.button(
                        "Place order",
                        on_click=save_trade,
                        icon="add_chart",
                    ).props("unelevated")

        with ui.tab_panel(ledger_tab):
            with ui.row().classes("w-full items-end gap-3"):
                ledger_symbol = ui.input(
                    "Ticker",
                    value=state["symbol"],
                ).props("outlined dense")
                symbol_inputs.append(ledger_symbol)

                async def set_shared_symbol(
                    raw_symbol,
                    *,
                    refresh: bool = True,
                    clear_overlay: bool = True,
                ) -> None:
                    """Synchronize one ticker across every dashboard tab."""
                    if state["symbol_syncing"]:
                        return

                    normalized = str(raw_symbol or "").strip().upper()
                    if not normalized:
                        ui.notify("Ticker cannot be empty.", type="warning")
                        normalized = state["symbol"]

                    state["symbol_syncing"] = True
                    try:
                        state["symbol"] = normalized
                        persist(symbol=normalized)

                        preview = state.get("calculation_preview")
                        if preview and preview.get("symbol") != normalized:
                            state["calculation_preview"] = None

                        for ticker_input in symbol_inputs:
                            if ticker_input.value != normalized:
                                ticker_input.value = normalized
                                ticker_input.update()

                        if clear_overlay and trade_select.value:
                            try:
                                selected_trade = db.get_trade(
                                    trade_select.value
                                )
                            except Exception:
                                selected_trade = None

                            if (
                                selected_trade is None
                                or selected_trade["symbol"] != normalized
                            ):
                                trade_select.value = None
                                trade_select.update()
                    finally:
                        state["symbol_syncing"] = False

                    watchlist_panel.refresh()
                    user_price_alerts_panel.refresh()

                    if refresh:
                        await refresh_chart(notify_on_error=False)

                async def chart_ticker_changed(_event=None) -> None:
                    await set_shared_symbol(symbol.value)

                async def calculator_ticker_changed(_event=None) -> None:
                    await set_shared_symbol(symbol_i.value)

                async def ledger_ticker_changed(_event=None) -> None:
                    await set_shared_symbol(ledger_symbol.value)

                async def overlay_trade_changed(_event=None) -> None:
                    persist(
                        highlight_trade_id=trade_select.value
                    )
                    if trade_select.value:
                        try:
                            selected_trade = db.get_trade(
                                trade_select.value
                            )
                            await set_shared_symbol(
                                selected_trade["symbol"],
                                refresh=False,
                                clear_overlay=False,
                            )
                        except Exception as exc:
                            ui.notify(str(exc), type="negative")
                    await refresh_chart(notify_on_error=False)

                async def show_selected_ticker_on_chart() -> None:
                    await set_shared_symbol(
                        ledger_symbol.value,
                        refresh=False,
                    )
                    select_tab("Market chart")
                    await refresh_chart()

                # Quasar's change event commits on Enter or when the user
                # leaves the input, avoiding API calls for every keystroke.
                symbol.on("change", chart_ticker_changed)
                symbol_i.on("change", calculator_ticker_changed)
                ledger_symbol.on("change", ledger_ticker_changed)
                trade_select.on("change", overlay_trade_changed)

                ui.button(
                    "Show on chart",
                    on_click=show_selected_ticker_on_chart,
                    icon="candlestick_chart",
                ).props("unelevated")

            ui.label(
                "The selected ticker is shared by the market chart, "
                "calculator, and ledger."
            ).classes("text-xs text-gray-400")

            ui.label("PORTFOLIO PERFORMANCE").classes(
                "text-xl font-bold text-green-400"
            )
            ui.label(
                "The selected platform is authoritative. Paper Mode uses the "
                "virtual ledger; BloFin Mode uses only exchange equity, "
                "positions, orders, and PnL."
            ).classes("text-sm text-gray-400")
            user_live_portfolio_metrics()

            with ui.row().classes(
                "w-full items-center justify-between gap-3 flex-wrap"
            ):
                ui.label("Chart display").classes(
                    "text-xs font-bold text-gray-400"
                )
                portfolio_chart_mode_i = ui.toggle(
                    {
                        "portfolio_size": "Portfolio size",
                        "gain_pct": "% gain since start",
                    },
                    value=_portfolio_chart_mode(
                        state.get("portfolio_chart_mode")
                    ),
                ).props("dense")

            portfolio_plot = ui.plotly(
                selected_portfolio_figure()
            ).classes("w-full")

            def portfolio_chart_mode_changed(_event=None) -> None:
                requested = _portfolio_chart_mode(
                    portfolio_chart_mode_i.value
                )
                persist(portfolio_chart_mode=requested)
                portfolio_plot.figure = selected_portfolio_figure()
                portfolio_plot.update()

            portfolio_chart_mode_i.on_value_change(
                portfolio_chart_mode_changed
            )

            portfolio_status = ui.label(
                "Waiting for the first live portfolio update..."
            ).classes("text-xs text-gray-400")
            ui.separator().classes("my-3")
            ui.label("POSITIONS / ORDERS / HISTORY").classes(
                "text-lg font-bold text-green-400"
            )
            user_trades_table()

            market_close_state: dict[str, object] = {
                "trade_id": None,
                "quoted_price": None,
                "quoted_at": None,
            }

            with ui.dialog() as market_close_dialog:
                with ui.card().classes("w-full max-w-lg p-5"):
                    ui.label("Close virtual trade at market?").classes(
                        "text-xl font-bold text-red-400"
                    )
                    market_close_summary = ui.label("").classes(
                        "text-sm text-gray-200 whitespace-pre-line"
                    )
                    ui.label(
                        "The price is refreshed again when you confirm. This "
                        "only closes the virtual ledger position; it does not "
                        "submit an order to an exchange. Fees are recorded as "
                        "0 USDT."
                    ).classes("text-xs text-gray-400")

                    async def confirm_market_close() -> None:
                        trade_id = market_close_state.get("trade_id")
                        if not trade_id:
                            market_close_dialog.close()
                            return

                        market_close_confirm_button.disable()
                        try:
                            refresh_repository = getattr(db, "refresh", None)
                            if callable(refresh_repository):
                                await asyncio.to_thread(refresh_repository)
                            trade = await asyncio.to_thread(
                                db.get_trade,
                                str(trade_id),
                            )
                            if trade.get("status") != "open":
                                raise RuntimeError(
                                    "This trade has already been closed."
                                )

                            source = getattr(market, "source", market)
                            exit_price = await asyncio.to_thread(
                                source.last_price,
                                trade["symbol"],
                            )
                            closed = await asyncio.to_thread(
                                db.close_trade,
                                str(trade_id),
                                exit_price=str(exit_price),
                                fees="0",
                                close_reason="manual_market",
                                close_source="dashboard_market_price",
                            )
                            market_close_state["trade_id"] = None
                            market_close_dialog.close()
                            await refresh_all()
                            ui.notify(
                                f"{closed['symbol']} closed at "
                                f"{format_price(closed['exit_price'])} · "
                                f"PnL {signed_money(closed['net_pnl'])} USDT",
                                type=(
                                    "positive"
                                    if Decimal(closed["net_pnl"]) >= 0
                                    else "warning"
                                ),
                            )
                        except Exception as exc:
                            ui.notify(str(exc), type="negative")
                        finally:
                            market_close_confirm_button.enable()

                    with ui.row().classes(
                        "w-full justify-end gap-3 mt-3"
                    ):
                        ui.button(
                            "Cancel",
                            on_click=market_close_dialog.close,
                        ).props("outline")
                        market_close_confirm_button = ui.button(
                            "Confirm market close",
                            on_click=confirm_market_close,
                            icon="close",
                        ).props("unelevated color=negative")

            async def request_market_close(
                row: dict[str, object],
            ) -> None:
                trade_id = str(row.get("trade_id") or "").strip()
                if not trade_id:
                    ui.notify("Could not identify this trade.", type="negative")
                    return

                try:
                    refresh_repository = getattr(db, "refresh", None)
                    if callable(refresh_repository):
                        await asyncio.to_thread(refresh_repository)
                    trade = await asyncio.to_thread(db.get_trade, trade_id)
                    if trade.get("status") != "open":
                        raise RuntimeError(
                            "This trade has already been closed."
                        )

                    source = getattr(market, "source", market)
                    quoted_price = Decimal(
                        str(
                            await asyncio.to_thread(
                                source.last_price,
                                trade["symbol"],
                            )
                        )
                    )
                    entry = Decimal(str(trade["entry_price"]))
                    quantity = Decimal(str(trade["quantity"]))
                    estimated_pnl = (
                        (quoted_price - entry) * quantity
                        if trade["side"] == "long"
                        else (entry - quoted_price) * quantity
                    )
                    quoted_at = datetime.now(timezone.utc).isoformat(
                        timespec="seconds"
                    )
                    market_close_state.update(
                        {
                            "trade_id": trade_id,
                            "quoted_price": str(quoted_price),
                            "quoted_at": quoted_at,
                        }
                    )
                    market_close_summary.set_text(
                        f"{trade['symbol']} · {str(trade['side']).upper()}\n"
                        f"Quantity: {trade['quantity']}\n"
                        f"Entry: {format_price(trade['entry_price'])}\n"
                        f"Current quote: {format_price(quoted_price)}\n"
                        f"Estimated PnL: {signed_money(estimated_pnl)} USDT\n"
                        f"Quote time: {quoted_at}"
                    )
                    market_close_dialog.open()
                except Exception as exc:
                    ui.notify(str(exc), type="negative")

            trade_action_hooks["request_market_close"] = (
                request_market_close
            )

            order_cancel_state: dict[str, object] = {"trade_id": None}
            with ui.dialog() as order_cancel_dialog:
                with ui.card().classes("w-full max-w-lg p-5"):
                    ui.label("Cancel pending virtual order?").classes(
                        "text-xl font-bold text-yellow-400"
                    )
                    order_cancel_summary = ui.label("").classes(
                        "text-sm text-gray-200 whitespace-pre-line"
                    )
                    ui.label(
                        "The order remains in the ledger as CANCELLED and its "
                        "reserved stop risk is released. No exchange request "
                        "is sent."
                    ).classes("text-xs text-gray-400")

                    async def confirm_order_cancel() -> None:
                        trade_id = order_cancel_state.get("trade_id")
                        if not trade_id:
                            order_cancel_dialog.close()
                            return
                        try:
                            cancelled = await asyncio.to_thread(
                                db.cancel_pending_order,
                                str(trade_id),
                                reason="dashboard_user_cancelled",
                            )
                            order_cancel_state["trade_id"] = None
                            order_cancel_dialog.close()
                            await refresh_all()
                            ui.notify(
                                f"{cancelled['symbol']} order cancelled; "
                                "reserved risk released.",
                                type="positive",
                            )
                        except Exception as exc:
                            ui.notify(str(exc), type="negative")

                    with ui.row().classes("w-full justify-end gap-3 mt-3"):
                        ui.button(
                            "Keep order",
                            on_click=order_cancel_dialog.close,
                        ).props("outline")
                        ui.button(
                            "Confirm cancellation",
                            on_click=confirm_order_cancel,
                            icon="cancel",
                        ).props("unelevated color=warning")

            async def request_order_cancel(
                row: dict[str, object],
            ) -> None:
                trade_id = str(row.get("trade_id") or "").strip()
                if not trade_id:
                    ui.notify("Could not identify this order.", type="negative")
                    return
                try:
                    trade = await asyncio.to_thread(db.get_trade, trade_id)
                    if trade.get("status") != "pending":
                        raise RuntimeError("This order is no longer pending.")
                    order_cancel_state["trade_id"] = trade_id
                    order_cancel_summary.set_text(
                        f"{trade['symbol']} · {str(trade['side']).upper()}\n"
                        f"{str(trade.get('order_type') or 'limit').upper()} · "
                        f"{format_price(trade['entry_price'])}\n"
                        f"Remaining: {trade.get('remaining_quantity') or trade['quantity']}\n"
                        f"Reserved risk: {trade['risk_amount']} USDT"
                    )
                    order_cancel_dialog.open()
                except Exception as exc:
                    ui.notify(str(exc), type="negative")

            trade_action_hooks["request_order_cancel"] = request_order_cancel

            edit_trade_card = ui.card().classes(
                "w-full max-w-4xl p-5 mt-4"
            )
            paper_only_components.append(edit_trade_card)
            edit_trade_card.set_visibility(
                state.get("execution_mode") == "paper"
            )
            with edit_trade_card:
                ui.label("EDIT OPEN TRADE").classes(
                    "text-lg font-bold text-green-400"
                )
                ui.label(
                    "Correct an entry, stop loss, or take profit. Side and "
                    "quantity remain unchanged; risk, notional, margin, and "
                    "target estimates are recalculated."
                ).classes("text-sm text-gray-400")

                def open_trade_options() -> dict[str, str]:
                    return {
                        item["id"]: (
                            f"{item['symbol']} · {item['side']} · "
                            f"{item['id'][:8]} · entry "
                            f"{format_price(item['entry_price'])}"
                        )
                        for item in db.list_trades("open")
                    }

                edit_trade_select = ui.select(
                    open_trade_options(),
                    label="Open trade",
                    clearable=True,
                ).props("outlined").classes("w-full")

                with ui.row().classes("w-full gap-3"):
                    edit_entry = ui.input(
                        "Entry price",
                    ).props(
                        "outlined inputmode=decimal"
                    ).classes("grow")
                    edit_stop = ui.input(
                        "Stop loss",
                    ).props(
                        "outlined inputmode=decimal"
                    ).classes("grow")
                    edit_target = ui.input(
                        "Take profit (blank removes TP)",
                    ).props(
                        "outlined inputmode=decimal"
                    ).classes("grow")

                edit_reason = ui.input(
                    "Correction reason",
                    value="Corrected ledger entry",
                ).props("outlined").classes("w-full")
                edit_details = ui.label(
                    "Select an open trade to load its current values."
                ).classes("text-xs text-gray-400")

                def load_selected_trade(_event=None) -> None:
                    trade_id = edit_trade_select.value
                    if not trade_id:
                        edit_entry.value = ""
                        edit_stop.value = ""
                        edit_target.value = ""
                        edit_details.set_text(
                            "Select an open trade to load its current values."
                        )
                        return
                    try:
                        item = db.get_trade(trade_id)
                        edit_entry.value = item["entry_price"]
                        edit_stop.value = item["stop_loss"]
                        edit_target.value = (
                            item.get("take_profit") or ""
                        )
                        edit_entry.update()
                        edit_stop.update()
                        edit_target.update()
                        edit_details.set_text(
                            f"{item['symbol']} · {item['side']} · "
                            f"quantity {item['quantity']} · "
                            f"leverage {item['selected_leverage']}x"
                        )
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

                def refresh_editor_options() -> None:
                    options = open_trade_options()
                    selected = edit_trade_select.value
                    edit_trade_select.options = options
                    if selected not in options:
                        edit_trade_select.value = None
                    edit_trade_select.update()
                    load_selected_trade()

                edit_trade_select.on(
                    "change",
                    load_selected_trade,
                )
                ledger_editor_hooks[
                    "refresh_options"
                ] = refresh_editor_options

                async def save_trade_correction() -> None:
                    if state.get("execution_mode") != "paper":
                        ui.notify(
                            "Virtual trade corrections are available only in "
                            "Paper mode.",
                            type="warning",
                        )
                        return
                    trade_id = edit_trade_select.value
                    if not trade_id:
                        ui.notify(
                            "Select an open trade first.",
                            type="warning",
                        )
                        return

                    try:
                        updated = db.edit_open_trade(
                            trade_id,
                            entry_price=edit_entry.value,
                            stop_loss=edit_stop.value,
                            take_profit=(
                                edit_target.value
                                if str(
                                    edit_target.value or ""
                                ).strip()
                                else None
                            ),
                            edit_reason=edit_reason.value,
                        )
                        # Entry corrections change every historical unrealized
                        # value. SL/TP corrections can also change the eventual
                        # historical close, so rebuild the curve from opening.
                        await asyncio.to_thread(
                            workspace.portfolio.delete_from,
                            updated["opened_at"],
                        )
                        ledger_live_state["snapshots"] = (
                            workspace.portfolio.list_for_chart()
                        )

                        await set_shared_symbol(
                            updated["symbol"],
                            refresh=False,
                            clear_overlay=False,
                        )

                        # Keep the corrected trade selected on the chart.
                        trade_select.value = updated["id"]
                        persist(
                            highlight_trade_id=updated["id"]
                        )
                        await refresh_all()
                        edit_trade_select.value = updated["id"]
                        edit_trade_select.update()
                        load_selected_trade()

                        affordability_note = (
                            ""
                            if updated["position_affordable"]
                            else " Warning: recorded leverage is below the "
                            "recalculated minimum."
                        )
                        ui.notify(
                            "Trade prices corrected; quantity was preserved."
                            + affordability_note,
                            type=(
                                "positive"
                                if updated["position_affordable"]
                                else "warning"
                            ),
                        )
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

                with ui.row().classes("gap-3"):
                    ui.button(
                        "Save correction",
                        on_click=save_trade_correction,
                        icon="edit",
                    ).props("unelevated")
                    ui.button(
                        "Reload values",
                        on_click=load_selected_trade,
                        icon="restart_alt",
                    ).props("outline")

            delete_trade_card = ui.card().classes(
                "w-full max-w-4xl p-5 mt-4 border border-red-900"
            )
            paper_only_components.append(delete_trade_card)
            delete_trade_card.set_visibility(
                state.get("execution_mode") == "paper"
            )
            with delete_trade_card:
                ui.label("DELETE TRADE").classes(
                    "text-lg font-bold text-red-400"
                )
                ui.label(
                    "Permanently delete a pending order or an open/closed "
                    "trade. Pending orders are cancelled, active trades "
                    "release reserved stop risk, and closed trades reverse "
                    "their realized PnL."
                ).classes("text-sm text-gray-400")

                def all_trade_delete_options() -> dict[str, str]:
                    return {
                        item["id"]: (
                            f"{item['symbol']} · "
                            f"{str(item['side']).upper()} · "
                            f"{str(item['status']).upper()} · "
                            f"{item['id'][:8]}"
                        )
                        for item in reversed(db.list_trades())
                    }

                trade_delete_select = ui.select(
                    all_trade_delete_options(),
                    label="Trade to delete",
                    clearable=True,
                ).props("outlined").classes("w-full")
                trade_delete_details = ui.label(
                    "Select a trade to review the effect."
                ).classes("text-xs text-gray-400")

                def load_trade_delete_details(_event=None) -> None:
                    trade_id = trade_delete_select.value
                    if not trade_id:
                        trade_delete_details.set_text(
                            "Select a trade to review the effect."
                        )
                        return
                    try:
                        item = db.get_trade(trade_id)
                        if item["status"] == "closed":
                            trade_delete_details.set_text(
                                f"Closed {item['symbol']} trade · net PnL "
                                f"{item.get('net_pnl', '0')} USDT will be "
                                "reversed."
                            )
                        elif item["status"] == "pending":
                            trade_delete_details.set_text(
                                f"Pending {item['symbol']} limit order · "
                                f"reserved risk {item.get('risk_amount', '0')} "
                                "USDT will be released."
                            )
                        elif item["status"] == "open":
                            trade_delete_details.set_text(
                                f"Open {item['symbol']} trade · reserved risk "
                                f"{item.get('risk_amount', '0')} USDT will "
                                "be released."
                            )
                        else:
                            trade_delete_details.set_text(
                                f"{str(item['status']).title()} "
                                f"{item['symbol']} order · its audit row will "
                                "be permanently removed."
                            )
                    except Exception as exc:
                        trade_delete_details.set_text(str(exc))

                def refresh_trade_delete_options() -> None:
                    options = all_trade_delete_options()
                    selected = trade_delete_select.value
                    trade_delete_select.options = options
                    if selected not in options:
                        trade_delete_select.value = None
                    trade_delete_select.update()
                    load_trade_delete_details()

                trade_delete_select.on(
                    "change",
                    load_trade_delete_details,
                )
                ledger_editor_hooks[
                    "refresh_trade_delete_options"
                ] = refresh_trade_delete_options

                with ui.dialog() as trade_delete_dialog:
                    with ui.card().classes("w-full max-w-lg p-5"):
                        ui.label("Permanently delete trade?").classes(
                            "text-xl font-bold text-red-400"
                        )
                        trade_delete_confirmation = ui.label("").classes(
                            "text-sm text-gray-300"
                        )
                        ui.label(
                            "This action cannot be undone."
                        ).classes("text-sm font-bold text-red-300")

                        async def confirm_trade_deletion() -> None:
                            trade_id = trade_delete_select.value
                            if not trade_id:
                                trade_delete_dialog.close()
                                return
                            try:
                                deleted = await asyncio.to_thread(
                                    db.delete_trade,
                                    trade_id,
                                )
                                await asyncio.to_thread(
                                    workspace.portfolio.delete_from,
                                    deleted["opened_at"],
                                )
                                ledger_live_state["snapshots"] = (
                                    workspace.portfolio.list_for_chart()
                                )
                                if trade_select.value == trade_id:
                                    trade_select.value = None
                                    trade_select.update()
                                    persist(highlight_trade_id=None)
                                trade_delete_select.value = None
                                trade_delete_dialog.close()
                                await refresh_all()
                                ui.notify(
                                    "Trade deleted permanently.",
                                    type="positive",
                                )
                            except Exception as exc:
                                trade_delete_dialog.close()
                                ui.notify(str(exc), type="negative")

                        with ui.row().classes(
                            "w-full justify-end gap-3 mt-3"
                        ):
                            ui.button(
                                "Cancel",
                                on_click=trade_delete_dialog.close,
                            ).props("outline")
                            ui.button(
                                "Delete permanently",
                                on_click=confirm_trade_deletion,
                                icon="delete_forever",
                            ).props("unelevated color=negative")

                def request_trade_deletion() -> None:
                    if state.get("execution_mode") != "paper":
                        ui.notify(
                            "Virtual trade deletion is available only in "
                            "Paper mode.",
                            type="warning",
                        )
                        return
                    trade_id = trade_delete_select.value
                    if not trade_id:
                        ui.notify("Select a trade first.", type="warning")
                        return
                    item = db.get_trade(trade_id)
                    trade_delete_confirmation.set_text(
                        f"{item['symbol']} · "
                        f"{str(item['side']).upper()} · "
                        f"{str(item['status']).upper()} · "
                        f"{item['id'][:8]}"
                    )
                    trade_delete_dialog.open()

                ui.button(
                    "Delete selected trade",
                    on_click=request_trade_deletion,
                    icon="delete",
                ).props("unelevated color=negative")

            # Populate the ledger automatically when the tab is created.
            page_timer(0.5, refresh_all, once=True)

        with ui.tab_panel(account_tab):
            ui.label("ACCOUNT OVERVIEW").classes(
                "text-xl font-bold text-green-400"
            )
            ui.label(
                "The selected platform is authoritative. BloFin Mode reads "
                "exchange funds and history; Paper Mode exposes the virtual "
                "cash-flow ledger."
            ).classes("text-sm text-gray-400")

            user_account_summary_cards()

            with ui.card().classes("w-full max-w-2xl p-4"):
                ui.label("ACCOUNT HISTORY FILTER").classes(
                    "text-sm font-bold text-green-400"
                )
                ui.label(
                    "Show account history from this date onward. The setting "
                    "is stored in MariaDB per user and survives logout/restart. "
                    "It applies to both Paper and BloFin."
                ).classes("text-xs text-gray-400")
                with ui.row().classes("w-full gap-3 items-end"):
                    history_from_i = ui.input(
                        "From date (saved per user)",
                        value=state.get("account_history_from") or "",
                    ).props("outlined dense type=date").classes("grow")

                    async def apply_history_filter(_event=None) -> None:
                        raw = str(history_from_i.value or "").strip()
                        normalized = raw or None
                        if (
                            normalized is not None
                            and _account_history_begin_ms(normalized) is None
                        ):
                            ui.notify(
                                "Choose a valid date.",
                                type="warning",
                            )
                            return

                        persist(account_history_from=normalized)
                        blofin_account_state["last_history_fetch_ms"] = 0

                        if state.get("execution_mode") == "blofin_live":
                            try:
                                await refresh_blofin_account("live")
                            except Exception as exc:
                                ui.notify(
                                    f"Could not refresh BloFin history: {exc}",
                                    type="negative",
                                )

                        user_capital_ledger.refresh()
                        user_trades_table.refresh()
                        try:
                            portfolio_plot.figure = (
                                selected_portfolio_figure()
                            )
                            portfolio_plot.update()
                        except (NameError, UnboundLocalError):
                            pass

                    history_from_i.on_value_change(
                        apply_history_filter
                    )

                    async def clear_history_filter() -> None:
                        history_from_i.value = ""
                        history_from_i.update()
                        await apply_history_filter()

                    ui.button(
                        "All history",
                        on_click=clear_history_filter,
                        icon="history",
                    ).props("outline")

            virtual_cash_flow_card = ui.card().classes(
                "w-full max-w-2xl p-5"
            )
            paper_only_components.append(virtual_cash_flow_card)
            virtual_cash_flow_card.set_visibility(
                state.get("execution_mode") == "paper"
            )
            with virtual_cash_flow_card:
                ui.label("VIRTUAL CASH FLOW").classes(
                    "text-lg font-bold text-green-400"
                )
                with ui.row().classes("w-full gap-3 items-end"):
                    cash_amount = ui.number(
                        "Amount (USDT)",
                        value=100,
                        min=0.01,
                        step=10,
                        format="%.2f",
                    ).props("outlined").classes("grow")
                    cash_note = ui.input(
                        "Note",
                        placeholder="Optional reason",
                    ).props("outlined").classes("grow")

                async def apply_cash_flow(kind: str) -> None:
                    if state.get("execution_mode") != "paper":
                        ui.notify(
                            "Virtual deposits and withdrawals are available "
                            "only in Paper mode.",
                            type="warning",
                        )
                        return
                    try:
                        transaction = db.adjust_capital(
                            kind=kind,
                            amount=cash_amount.value,
                            note=cash_note.value,
                        )
                        # Recompute and persist a graph point immediately.
                        cached_prices = dict(
                            ledger_live_state.get("prices", {})
                        )
                        summary = db.mark_to_market(cached_prices)
                        now = datetime.now().astimezone().isoformat(
                            timespec="seconds"
                        )
                        live_snapshot = {
                            "timestamp": now,
                            "live_equity": summary["live_equity"],
                            "live_yield_pct": summary["live_yield_pct"],
                            "unrealized_pnl": summary["unrealized_pnl"],
                            "realized_capital": summary[
                                "realized_capital"
                            ],
                        }
                        ledger_live_state["snapshots"] = (
                            workspace.portfolio.list_for_chart()
                            + [live_snapshot]
                        )
                        ledger_live_state["summary"] = summary
                        user_metrics.refresh()
                        user_live_portfolio_metrics.refresh()
                        user_account_summary_cards.refresh()
                        user_capital_ledger.refresh()
                        refresh_capital_delete_options = (
                            ledger_editor_hooks.get(
                                "refresh_capital_delete_options"
                            )
                        )
                        if callable(refresh_capital_delete_options):
                            refresh_capital_delete_options()
                        portfolio_plot.figure = selected_portfolio_figure()
                        portfolio_plot.update()
                        ui.notify(
                            f"{transaction['label']} recorded.",
                            type="positive",
                        )
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

                with ui.row().classes("gap-3"):
                    ui.button(
                        "Deposit",
                        on_click=lambda: apply_cash_flow("deposit"),
                        icon="add_card",
                    ).props("unelevated")
                    ui.button(
                        "Withdraw",
                        on_click=lambda: apply_cash_flow(
                            "withdrawal"
                        ),
                        icon="payments",
                    ).props("outline color=negative")

            ui.label("ACCOUNT ACTIVITY").classes(
                "text-lg font-bold text-green-400 mt-4"
            )
            ui.label(
                "BloFin Mode shows exchange position history. Paper Mode "
                "shows deposits, withdrawals, and immutable initial capital."
            ).classes("text-xs text-gray-400")
            user_capital_ledger()

            delete_cash_flow_card = ui.card().classes(
                "w-full max-w-2xl p-5 mt-4 border border-red-900"
            )
            paper_only_components.append(delete_cash_flow_card)
            delete_cash_flow_card.set_visibility(
                state.get("execution_mode") == "paper"
            )
            with delete_cash_flow_card:
                ui.label("DELETE CASH-FLOW ENTRY").classes(
                    "text-lg font-bold text-red-400"
                )
                ui.label(
                    "Delete a virtual deposit or withdrawal. The initial "
                    "capital cannot be deleted. Account totals and later "
                    "running balances are recalculated automatically."
                ).classes("text-sm text-gray-400")

                def capital_delete_options() -> dict[str, str]:
                    return {
                        item["id"]: (
                            f"{item['label']} · {item['amount']} USDT · "
                            f"{item['timestamp']}"
                        )
                        for item in reversed(
                            db.list_capital_transactions()
                        )
                    }

                capital_delete_select = ui.select(
                    capital_delete_options(),
                    label="Deposit or withdrawal to delete",
                    clearable=True,
                ).props("outlined").classes("w-full")
                capital_delete_details = ui.label(
                    "Select a cash-flow entry to review the effect."
                ).classes("text-xs text-gray-400")

                def load_capital_delete_details(_event=None) -> None:
                    transaction_id = capital_delete_select.value
                    if not transaction_id:
                        capital_delete_details.set_text(
                            "Select a cash-flow entry to review the effect."
                        )
                        return
                    try:
                        item = db.get_capital_transaction(transaction_id)
                        reverse_action = (
                            "subtracted from"
                            if item["kind"] == "deposit"
                            else "restored to"
                        )
                        capital_delete_details.set_text(
                            f"{item['label']} · {item['amount']} USDT will be "
                            f"{reverse_action} realized capital."
                        )
                    except Exception as exc:
                        capital_delete_details.set_text(str(exc))

                def refresh_capital_delete_options() -> None:
                    options = capital_delete_options()
                    selected = capital_delete_select.value
                    capital_delete_select.options = options
                    if selected not in options:
                        capital_delete_select.value = None
                    capital_delete_select.update()
                    load_capital_delete_details()

                capital_delete_select.on(
                    "change",
                    load_capital_delete_details,
                )
                ledger_editor_hooks[
                    "refresh_capital_delete_options"
                ] = refresh_capital_delete_options

                with ui.dialog() as capital_delete_dialog:
                    with ui.card().classes("w-full max-w-lg p-5"):
                        ui.label(
                            "Permanently delete cash-flow entry?"
                        ).classes(
                            "text-xl font-bold text-red-400"
                        )
                        capital_delete_confirmation = ui.label("").classes(
                            "text-sm text-gray-300"
                        )
                        ui.label(
                            "This action cannot be undone."
                        ).classes("text-sm font-bold text-red-300")

                        async def confirm_capital_deletion() -> None:
                            transaction_id = capital_delete_select.value
                            if not transaction_id:
                                capital_delete_dialog.close()
                                return
                            try:
                                deleted = await asyncio.to_thread(
                                    db.delete_capital_transaction,
                                    transaction_id,
                                )
                                await asyncio.to_thread(
                                    workspace.portfolio.delete_from,
                                    deleted["timestamp"],
                                )
                                ledger_live_state["snapshots"] = (
                                    workspace.portfolio.list_for_chart()
                                )
                                capital_delete_select.value = None
                                capital_delete_dialog.close()
                                await refresh_all()
                                ui.notify(
                                    "Cash-flow entry deleted permanently.",
                                    type="positive",
                                )
                            except Exception as exc:
                                capital_delete_dialog.close()
                                ui.notify(str(exc), type="negative")

                        with ui.row().classes(
                            "w-full justify-end gap-3 mt-3"
                        ):
                            ui.button(
                                "Cancel",
                                on_click=capital_delete_dialog.close,
                            ).props("outline")
                            ui.button(
                                "Delete permanently",
                                on_click=confirm_capital_deletion,
                                icon="delete_forever",
                            ).props("unelevated color=negative")

                def request_capital_deletion() -> None:
                    if state.get("execution_mode") != "paper":
                        ui.notify(
                            "Virtual cash-flow deletion is available only in "
                            "Paper mode.",
                            type="warning",
                        )
                        return
                    transaction_id = capital_delete_select.value
                    if not transaction_id:
                        ui.notify(
                            "Select a deposit or withdrawal first.",
                            type="warning",
                        )
                        return
                    item = db.get_capital_transaction(transaction_id)
                    capital_delete_confirmation.set_text(
                        f"{item['label']} · {item['amount']} USDT · "
                        f"{item['timestamp']}"
                    )
                    capital_delete_dialog.open()

                ui.button(
                    "Delete selected entry",
                    on_click=request_capital_deletion,
                    icon="delete",
                ).props("unelevated color=negative")

            ui.label("INTEGRATIONS").classes(
                "text-lg font-bold text-green-400 mt-6"
            )
            user_blofin_credentials_panel()
            user_telegram_panel()
            page_timer(5.0, user_telegram_panel.refresh)
            user_price_alerts_panel()

    render_footer()


@app.on_startup
async def start_monitor_service() -> None:
    install_asyncio_exception_filter()
    monitor_service.start()
    await telegram_service.start()


@app.on_shutdown
async def stop_monitor_service() -> None:
    await monitor_service.stop()
    await telegram_service.stop()


ui.run(
    title="Position Control",
    favicon=str(ACIDBYTE_ICON_FILE),
    dark=True,
    reload=False,
    storage_secret=STORAGE_SECRET,
)

from __future__ import annotations

import asyncio
import os
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

import plotly.graph_objects as go
from fastapi import Request
from nicegui import app, ui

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
from telegram_bot import (
    TelegramBotService,
    TelegramConfig,
    TelegramStore,
)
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

LOGIN_DISCLAIMER = 'This platform does not provide financial advice. Trades recorded on the platform are virtual records only and are not real market trades or exchange orders. Position Control is solely a personal-use tool for position planning, risk calculations, trade journaling, and keeping a personal trade order book. Use of the platform is entirely at your own responsibility and risk. By logging in, you confirm that you understand and accept full responsibility for your use of the platform. AcidByte is not liable for your decisions, actions, real trades, losses, damages, or any other consequences arising from your use of the platform. You remain solely responsible for your own financial decisions and any real trades you place.'

app.add_static_files("/assets", str(ASSETS_DIR))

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
        return secret_path.read_text(encoding="utf-8").strip()

    generated = secrets.token_urlsafe(48)
    secret_path.write_text(generated + "\n", encoding="utf-8")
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
telegram_service = TelegramBotService(
    telegram_store,
    TelegramConfig.from_environment(),
    auth_store=auth_store,
    email_sender=email_sender,
    workspace_manager=workspace_manager,
    market=market,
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


def chart_figure(
    symbol: str,
    interval: str,
    trade: dict | None = None,
    calculation: dict | None = None,
    trades_snapshot: list[dict] | None = None,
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


def portfolio_yield_figure(
    db_instance: TradeDatabase,
    live_state: dict[str, object],
) -> go.Figure:
    """
    Build a cash-flow-adjusted portfolio performance chart.

    Realized return comes from trade-close events. Deposits/withdrawals appear
    as markers but do not count as trading return. Live samples persist in the
    user's workspace and survive browser restarts.
    """
    history = db_instance.portfolio_history()
    snapshots_raw = list(live_state.get("snapshots", []))

    snapshots_by_time = {
        str(item["timestamp"]): item
        for item in snapshots_raw
        if isinstance(item, dict) and item.get("timestamp")
    }
    snapshots = sorted(
        snapshots_by_time.values(),
        key=lambda item: str(item["timestamp"]),
    )

    historical_x = [point.get("timestamp") for point in history]
    historical_yield = [
        float(point.get("yield_pct", 0))
        for point in history
    ]
    historical_capital = [
        float(point.get("capital", 0))
        for point in history
    ]
    historical_labels = [
        point.get("label", "Event")
        for point in history
    ]
    historical_types = [
        point.get("event_type", "trade")
        for point in history
    ]
    historical_cashflows = [
        float(point.get("cash_flow", 0))
        for point in history
    ]

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=historical_x,
            y=historical_yield,
            mode="lines+markers",
            name="Realized return",
            line=dict(color="#90a4ae", dash="dot", width=2),
            marker=dict(
                size=[
                    10 if event_type == "capital" else 7
                    for event_type in historical_types
                ],
                symbol=[
                    "diamond"
                    if event_type == "capital"
                    else "circle"
                    for event_type in historical_types
                ],
            ),
            customdata=list(
                zip(
                    historical_capital,
                    historical_labels,
                    historical_types,
                    historical_cashflows,
                )
            ),
            hovertemplate=(
                "%{x}<br>"
                "Realized return: %{y:.3f}%<br>"
                "Capital: %{customdata[0]:,.2f} USDT<br>"
                "%{customdata[1]}<br>"
                "Type: %{customdata[2]}<br>"
                "Cash flow: %{customdata[3]:+,.2f} USDT"
                "<extra></extra>"
            ),
            connectgaps=False,
        )
    )

    live_yield_values: list[float] = []
    unrealized_values: list[float] = []
    if snapshots:
        live_x = [snapshot["timestamp"] for snapshot in snapshots]
        live_yield_values = [
            float(snapshot["live_yield_pct"])
            for snapshot in snapshots
        ]
        unrealized_values = [
            float(snapshot["unrealized_pnl"])
            for snapshot in snapshots
        ]
        equity = [
            float(snapshot["live_equity"])
            for snapshot in snapshots
        ]

        fig.add_trace(
            go.Scatter(
                x=live_x,
                y=live_yield_values,
                mode="lines+markers" if len(snapshots) == 1 else "lines",
                name="Live return",
                line=dict(color=GREEN, width=3),
                marker=dict(size=7),
                customdata=list(zip(equity, unrealized_values)),
                hovertemplate=(
                    "%{x}<br>"
                    "Live return: %{y:.3f}%<br>"
                    "Equity: %{customdata[0]:,.2f} USDT<br>"
                    "Unrealized: %{customdata[1]:+,.2f} USDT"
                    "<extra></extra>"
                ),
                connectgaps=False,
            )
        )
        fig.add_trace(
            go.Scatter(
                x=live_x,
                y=unrealized_values,
                mode="lines+markers" if len(snapshots) == 1 else "lines",
                name="Unrealized PnL",
                yaxis="y2",
                line=dict(color="#4fc3f7", width=2),
                marker=dict(size=6),
                hovertemplate=(
                    "%{x}<br>"
                    "Unrealized PnL: %{y:+,.2f} USDT"
                    "<extra></extra>"
                ),
                connectgaps=False,
            )
        )

    yield_range = _axis_range(
        historical_yield + live_yield_values,
        0.25,
    )
    pnl_range = _axis_range(unrealized_values, 1.0)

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
        margin=dict(l=15, r=20, t=88, b=30),
        title=(
            "Portfolio performance · cash-flow-adjusted return "
            "+ persistent live PnL"
        ),
        font=dict(color="#dfffea"),
        hovermode="x unified",
        legend=dict(
            orientation="h",
            y=1.18,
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
            title="Time-weighted return (%)",
            range=yield_range,
            fixedrange=False,
        ),
        yaxis2=dict(
            title="Unrealized PnL (USDT)",
            overlaying="y",
            side="right",
            showgrid=False,
            range=pnl_range,
            fixedrange=False,
        ),
        uirevision=f"portfolio-{db_instance.path}",
        datarevision=len(snapshots),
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
            "Open stop risk",
            f"{money(account['open_stop_risk'])} USDT",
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



def render_trades_table(
    db_instance: TradeDatabase,
    live_state: dict[str, object],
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
    ui.label(
        f"{len(rows)} trade{'s' if len(rows) != 1 else ''} in ledger"
        f" · {open_count} open"
    ).classes("text-xs text-gray-400 mb-2")

    if not rows:
        with ui.card().classes(
            "w-full p-5 border border-dashed border-green-900"
        ):
            ui.label("No trades found for this account.").classes(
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
            ("entry", "Entry"),
            ("mark", "Mark"),
            ("stop", "Stop"),
            ("target", "Target"),
            ("qty", "Quantity"),
            ("unrealized", "Unrealized"),
            ("tp_estimate", "TP estimate"),
            ("exit", "Exit"),
            ("pnl", "PnL"),
            ("reason", "Reason"),
            ("edited", "Edited"),
        )
    ]

    ledger_table = ui.table(
        columns=columns,
        rows=rows,
        row_key="trade_id",
    ).classes("w-full trade-ledger-table")
    ledger_table.props(
        "dense flat bordered wrap-cells "
        "rows-per-page-options='[5,10,20,50]'"
    )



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
def index() -> None:
    # NiceGUI 3 requires all page-specific UI creation to happen inside
    # a page function when @ui.page is used.
    apply_theme()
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
        "snapshots": workspace.portfolio.list(),
    }

    # Refreshable wrappers are created per page/client. Keeping them local
    # prevents one user's refresh from touching another user's UI instance.
    @ui.refreshable
    def user_metrics() -> None:
        render_metrics(db, ledger_live_state)

    @ui.refreshable
    def user_live_portfolio_metrics() -> None:
        render_live_portfolio_metrics(db, ledger_live_state)

    @ui.refreshable
    def user_trades_table() -> None:
        render_trades_table(db, ledger_live_state)

    @ui.refreshable
    def user_capital_ledger() -> None:
        rows = []
        for item in reversed(db.list_capital_transactions()):
            rows.append(
                {
                    "time": item["timestamp"],
                    "type": item["kind"],
                    "amount": item["amount"],
                    "note": item.get("note") or "—",
                    "capital_after": item[
                        "realized_capital_after"
                    ],
                }
            )
        ui.aggrid(
            {
                "columnDefs": [
                    {
                        "field": key,
                        "headerName": key.replace("_", " ").title(),
                        "sortable": True,
                        "resizable": True,
                    }
                    for key in (
                        "time",
                        "type",
                        "amount",
                        "note",
                        "capital_after",
                    )
                ],
                "rowData": rows,
            },
            theme="balham-dark",
        ).classes("w-full h-72")

    @ui.refreshable
    def user_telegram_panel() -> None:
        with ui.card().classes("w-full max-w-2xl p-5"):
            ui.label("TELEGRAM NOTIFICATIONS").classes(
                "text-lg font-bold text-green-400"
            )
            ui.label(
                "Connect a private Telegram chat to receive automatic "
                "messages when a virtual trade reaches stop loss or "
                "take profit. This works even while you are logged out."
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
                "SL/TP notifications",
                value=connection.notifications_enabled,
            )

            def change_notification_state(event) -> None:
                telegram_store.set_notifications_enabled(
                    user.id,
                    bool(event.value),
                )
                ui.notify(
                    "Telegram notifications updated.",
                    type="positive",
                )

            notifications_toggle.on(
                "update:model-value",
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

    saved = settings_store.load()
    state = {
        **saved,
        "calculation_preview": None,
        "symbol_syncing": False,
    }
    symbol_inputs = []
    watchlist_live_state: dict[str, object] = {
        "rows": {},
        "last_update": None,
        "error": None,
    }
    watchlist_refresh_lock = asyncio.Lock()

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
    with ui.row().classes("w-full items-center justify-between gap-3"):
        with ui.row().classes("items-center gap-3"):
            render_acidbyte_brand_mark()
            with ui.column().classes("gap-0"):
                ui.label("POSITION CONTROL").classes(
                    "text-2xl font-bold text-green-400"
                )
                ui.label(
                    "Worst-case risk sizing · automatic 1m candle exits"
                ).classes("text-gray-400")
        with ui.row().classes("items-center gap-2"):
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
    user_metrics()

    async def choose_watchlist_symbol(ticker: str) -> None:
        await set_shared_symbol(ticker)
        watchlist_panel.refresh()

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
                                ui.label("OPEN TRADES").classes(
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
                            f"Unrealized {unrealized:+,.2f} USDT"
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
                open_trades = db.list_trades("open")
                trades_by_symbol: dict[str, list[dict]] = {}
                for trade_item in open_trades:
                    trades_by_symbol.setdefault(
                        trade_item["symbol"],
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

                    unrealized = Decimal("0")
                    matching_trades = trades_by_symbol.get(
                        ticker,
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

                    rows[ticker] = {
                        "ticker": ticker,
                        "price": quote.last_price,
                        "change_pct": quote.price_change_pct,
                        "high": quote.high_price,
                        "low": quote.low_price,
                        "quote_volume": quote.quote_volume,
                        "open_trade_count": len(matching_trades),
                        "unrealized_pnl": unrealized,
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
                        f"{len(tickers)} symbols · 10-second refresh"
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
                open_trade_options = {
                    t["id"]: (
                        f"{t['symbol']} · {t['side']} · "
                        f"{t['id'][:8]}"
                    )
                    for t in db.list_trades("open")
                }
                restored_highlight = state.get(
                    "highlight_trade_id"
                )
                if restored_highlight not in open_trade_options:
                    restored_highlight = None
                    persist(highlight_trade_id=None)

                trade_select = ui.select(
                    open_trade_options,
                    value=restored_highlight,
                    label="Highlight open trade",
                    clearable=True,
                ).props("outlined dense")
                price_label = ui.label("Price: —").classes("metric")
            plot = ui.plotly(
                chart_figure(
                    state["symbol"],
                    state["interval"],
                    trades_snapshot=db.list_trades(),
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
            refresh_status = ui.label(
                "Auto refresh: every 10 seconds · exits use completed 1m candles"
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
                        else None
                    )
                    preview = None if selected else state.get("calculation_preview")
                    if preview and preview.get("symbol") != state["symbol"]:
                        preview = None

                    trade_snapshot = db.list_trades()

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
            ui.timer(
                0.5,
                persist_chart_preferences,
                once=True,
            )

            portfolio_refresh_lock = asyncio.Lock()
            ledger_editor_hooks: dict[str, object] = {}

            async def refresh_live_portfolio() -> None:
                async with portfolio_refresh_lock:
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
                    snapshots = list(
                        ledger_live_state.get("snapshots", [])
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
                    snapshots.append(live_snapshot)
                    # Keep responsive 10-second session data while the
                    # persistent store records one point per minute.
                    ledger_live_state["snapshots"] = snapshots[-10_080:]
                    workspace.portfolio.append(
                        summary,
                        timestamp=now,
                    )

                    user_metrics.refresh()
                    user_live_portfolio_metrics.refresh()
                    user_trades_table.refresh()
                    portfolio_plot.figure = portfolio_yield_figure(db, ledger_live_state)
                    portfolio_plot.update()

                    missing = summary["missing_symbols"]
                    if missing:
                        portfolio_status.set_text(
                            "Live graph is using cached/partial marks; missing: "
                            + ", ".join(missing)
                        )
                    else:
                        portfolio_status.set_text(
                            f"Updated {datetime.now().strftime('%H:%M:%S')} · "
                            "10-second live updates · 1-minute samples persist per user"
                        )

            async def refresh_all() -> None:
                # Pull the newest account/trade state from MariaDB first.
                # This includes changes made by the background scanner or
                # another active browser session.
                refresh_repository = getattr(db, "refresh", None)
                if callable(refresh_repository):
                    await asyncio.to_thread(refresh_repository)

                user_metrics.refresh()
                await refresh_watchlist()
                await refresh_live_portfolio()

                open_options = {
                    t["id"]: f"{t['symbol']} · {t['side']} · {t['id'][:8]}"
                    for t in db.list_trades("open")
                }
                if trade_select.value not in open_options:
                    trade_select.value = None
                    persist(highlight_trade_id=None)
                trade_select.options = open_options
                trade_select.update()

                refresh_editor_options = ledger_editor_hooks.get(
                    "refresh_options"
                )
                if callable(refresh_editor_options):
                    refresh_editor_options()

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
            ui.timer(10.0, refresh_all)

        with ui.tab_panel(trade_tab):
            with ui.card().classes("w-full max-w-3xl p-6"):
                symbol_i = ui.input(
                    "Ticker",
                    value=state["symbol"],
                ).props("outlined")
                symbol_inputs.append(symbol_i)
                side_i = ui.toggle(["long", "short"], value=state["trade_side"])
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

                async def fill_actual_price() -> None:
                    try:
                        selected_symbol = symbol_i.value.strip().upper()
                        if not selected_symbol:
                            raise ValueError("Enter a symbol first.")

                        live_price = await asyncio.to_thread(
                            market.last_price,
                            selected_symbol,
                        )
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
                        entry_price=entry_i.value,
                        stop_loss=stop_i.value,
                        take_profit=target_i.value,
                        max_loss_pct=risk_i.value,
                        quantity_step=step_i.value,
                        leverage=leverage_i.value,
                    )

                for component in (
                    side_i,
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
                with result_panel:
                    ui.label(
                        "Calculate to place the position, risk zone, target zone, "
                        "and sizing details directly on the market chart."
                    ).classes("text-sm text-gray-400")

                def show_result_cards(result: dict) -> None:
                    result_panel.clear()
                    cards = [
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
                        result = db.calculate_position(
                            entry_price=entry_i.value,
                            stop_loss=stop_i.value,
                            max_loss_pct=risk_i.value,
                            side=side_i.value,
                            quantity_step=step_i.value or None,
                            leverage=leverage_i.value,
                            take_profit=target_i.value or None,
                        )
                        preview_data = {
                            **result,
                            "symbol": symbol_i.value.strip().upper(),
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

                async def save_trade() -> None:
                    try:
                        persist_trade_form()
                        trade = db.open_trade(
                            symbol=symbol_i.value,
                            side=side_i.value,
                            entry_price=entry_i.value,
                            stop_loss=stop_i.value,
                            take_profit=target_i.value or None,
                            max_loss_pct=risk_i.value,
                            quantity_step=step_i.value or None,
                            leverage=leverage_i.value,
                        )
                        state["calculation_preview"] = None
                        user_metrics.refresh()
                        await refresh_live_portfolio()

                        open_options = {
                            t["id"]: (
                                f"{t['symbol']} · {t['side']} · {t['id'][:8]}"
                            )
                            for t in db.list_trades("open")
                        }
                        trade_select.options = open_options
                        trade_select.value = trade["id"]
                        trade_select.update()
                        await set_shared_symbol(
                            trade["symbol"],
                            refresh=False,
                            clear_overlay=False,
                        )
                        await refresh_chart()
                        select_tab("Market chart")

                        ui.notify(
                            f"Opened {trade['symbol']} · "
                            f"risk {trade['risk_amount']} USDT",
                            type="positive",
                        )
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

                with ui.row():
                    ui.button(
                        "Calculate and preview",
                        on_click=calculate,
                        icon="calculate",
                    ).props("outline")
                    ui.button(
                        "Open trade",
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

            ui.label("LIVE PORTFOLIO YIELD").classes(
                "text-xl font-bold text-green-400"
            )
            ui.label(
                "Realized history plus current unrealized PnL from all open "
                "positions. Prices and the graph refresh every 10 seconds."
            ).classes("text-sm text-gray-400")
            user_live_portfolio_metrics()
            portfolio_plot = ui.plotly(
                portfolio_yield_figure(db, ledger_live_state)
            ).classes("w-full")
            portfolio_status = ui.label(
                "Waiting for the first live portfolio update..."
            ).classes("text-xs text-gray-400")
            ui.separator().classes("my-3")
            ui.label("TRADE ENTRIES").classes(
                "text-lg font-bold text-green-400"
            )
            user_trades_table()

            with ui.card().classes("w-full max-w-4xl p-5 mt-4"):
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

            # Populate the ledger automatically when the tab is created.
            ui.timer(0.5, refresh_all, once=True)

        with ui.tab_panel(account_tab):
            ui.label("CAPITAL ACCOUNT").classes(
                "text-xl font-bold text-green-400"
            )
            ui.label(
                "Deposits and withdrawals are virtual cash-flow events. "
                "They change available capital but are not counted as "
                "trading profit."
            ).classes("text-sm text-gray-400")

            account_summary = db.account_summary()
            with ui.row().classes("w-full gap-4 flex-wrap"):
                for label, value in (
                    (
                        "Starting capital",
                        f"{money(account_summary['initial_capital'])} USDT",
                    ),
                    (
                        "Total deposits",
                        f"{money(account_summary['total_deposits'])} USDT",
                    ),
                    (
                        "Total withdrawals",
                        f"{money(account_summary['total_withdrawals'])} USDT",
                    ),
                    (
                        "Current realized capital",
                        f"{money(account_summary['realized_capital'])} USDT",
                    ),
                ):
                    with ui.card().classes("grow min-w-44 p-4"):
                        ui.label(label).classes("caption")
                        ui.label(value).classes("metric")

            with ui.card().classes("w-full max-w-2xl p-5"):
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
                        workspace.portfolio.append(
                            summary,
                            timestamp=now,
                            force=True,
                        )
                        ledger_live_state["snapshots"] = (
                            workspace.portfolio.list()
                        )
                        ledger_live_state["summary"] = summary
                        user_metrics.refresh()
                        user_live_portfolio_metrics.refresh()
                        user_capital_ledger.refresh()
                        portfolio_plot.figure = portfolio_yield_figure(
                            db,
                            ledger_live_state,
                        )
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

            ui.label("CAPITAL TRANSACTIONS").classes(
                "text-lg font-bold text-green-400 mt-4"
            )
            user_capital_ledger()

            ui.label("INTEGRATIONS").classes(
                "text-lg font-bold text-green-400 mt-6"
            )
            user_telegram_panel()
            ui.timer(5.0, user_telegram_panel.refresh)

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

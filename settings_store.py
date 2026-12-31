from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class DashboardSettings:
    """Atomic local JSON storage for persistent dashboard preferences."""

    VERSION = 1

    DEFAULTS: dict[str, Any] = {
        "symbol": "BTCUSDT",
        "watchlist": ["BTCUSDT"],
        "interval": "5m",
        "liquidity_mode": "Order book",
        "liquidity_bins": 48,
        "show_liquidity": True,
        "liquidity_scale": "Chart aligned",
        "liquidity_width_pct": 30,
        "active_tab": "Market chart",
        "highlight_trade_id": None,
        "trade_side": "long",
        "order_type": "market",
        "execution_mode": "paper",
        "account_history_from": None,
        "portfolio_chart_mode": "portfolio_size",
        "margin_mode": "cross",
        "position_mode": "net_mode",
        "reduce_only": False,
        "tp_trigger_price_type": "last",
        "sl_trigger_price_type": "last",
        "entry_price": 60000.0,
        "stop_loss": 59000.0,
        "take_profit": 62000.0,
        "max_loss_pct": 1.0,
        "quantity_step": "0.00001",
        "leverage": 1.0,
    }

    INTERVALS = {
        "1m",
        "5m",
        "15m",
        "1h",
        "4h",
        "1d",
        "1w",
        "1M",
    }
    LIQUIDITY_MODES = {"Order book", "Candle volume"}
    LIQUIDITY_BINS = {24, 36, 48, 64, 96}
    LIQUIDITY_SCALES = {"Chart aligned"}
    LIQUIDITY_WIDTHS = {22, 26, 30, 34, 38}
    TABS = {"Market chart", "New trade", "Trade ledger", "Account"}
    SIDES = {"long", "short"}
    ORDER_TYPES = {"market", "limit", "post_only", "ioc", "fok"}
    EXECUTION_MODES = {"paper", "blofin_live"}
    PORTFOLIO_CHART_MODES = {"portfolio_size", "gain_pct"}
    MARGIN_MODES = {"cross", "isolated"}
    POSITION_MODES = {"net_mode", "long_short_mode"}
    TRIGGER_PRICE_TYPES = {"last", "mark", "index"}
    MAX_WATCHLIST_SIZE = 20

    def __init__(self, path: str | Path = "ui_settings.json") -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._settings = self._load_from_disk()

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def _positive_float(
        value: Any,
        default: float,
        *,
        minimum: float = 0.0,
    ) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        if number < minimum:
            return default
        return number

    @staticmethod
    def _optional_positive_float(
        value: Any,
        default: float | None,
    ) -> float | None:
        if value in (None, ""):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        return number if number > 0 else default

    @classmethod
    def _normalize(cls, raw: Any) -> dict[str, Any]:
        source = raw if isinstance(raw, dict) else {}
        defaults = cls.DEFAULTS

        symbol = str(source.get("symbol", defaults["symbol"]))
        symbol = (
            symbol.replace("/", "")
            .replace("-", "")
            .replace("_", "")
            .strip()
            .upper()
        )
        if (
            not symbol.isalnum()
            or not 5 <= len(symbol) <= 24
        ):
            symbol = defaults["symbol"]


        raw_watchlist = source.get(
            "watchlist",
            defaults["watchlist"],
        )
        if not isinstance(raw_watchlist, list):
            raw_watchlist = defaults["watchlist"]

        watchlist: list[str] = []
        for raw_symbol in raw_watchlist:
            item = (
                str(raw_symbol)
                .replace("/", "")
                .replace("-", "")
                .replace("_", "")
                .strip()
                .upper()
            )
            if (
                item.isalnum()
                and 5 <= len(item) <= 24
                and item not in watchlist
            ):
                watchlist.append(item)
            if len(watchlist) >= cls.MAX_WATCHLIST_SIZE:
                break

        interval = source.get("interval")
        if interval not in cls.INTERVALS:
            interval = defaults["interval"]

        liquidity_mode = source.get("liquidity_mode")
        if liquidity_mode not in cls.LIQUIDITY_MODES:
            liquidity_mode = defaults["liquidity_mode"]

        try:
            liquidity_bins = int(source.get("liquidity_bins"))
        except (TypeError, ValueError):
            liquidity_bins = defaults["liquidity_bins"]
        if liquidity_bins not in cls.LIQUIDITY_BINS:
            liquidity_bins = defaults["liquidity_bins"]

        show_liquidity = source.get(
            "show_liquidity",
            defaults["show_liquidity"],
        )
        if not isinstance(show_liquidity, bool):
            show_liquidity = defaults["show_liquidity"]

        # Older versions could persist an independent order-book scale.
        # Liquidity is now always aligned to the candle price axis.
        liquidity_scale = "Chart aligned"

        try:
            liquidity_width_pct = int(
                source.get("liquidity_width_pct")
            )
        except (TypeError, ValueError):
            liquidity_width_pct = defaults["liquidity_width_pct"]
        if liquidity_width_pct not in cls.LIQUIDITY_WIDTHS:
            liquidity_width_pct = defaults["liquidity_width_pct"]

        active_tab = source.get("active_tab")
        if active_tab not in cls.TABS:
            active_tab = defaults["active_tab"]

        highlight_trade_id = source.get("highlight_trade_id")
        if highlight_trade_id in ("", None):
            highlight_trade_id = None
        elif not isinstance(highlight_trade_id, str):
            highlight_trade_id = None

        trade_side = source.get("trade_side")
        if trade_side not in cls.SIDES:
            trade_side = defaults["trade_side"]

        order_type = source.get("order_type")
        if order_type not in cls.ORDER_TYPES:
            order_type = defaults["order_type"]

        execution_mode = source.get("execution_mode")
        if execution_mode not in cls.EXECUTION_MODES:
            execution_mode = defaults["execution_mode"]

        account_history_from_raw = source.get(
            "account_history_from",
            defaults["account_history_from"],
        )
        if account_history_from_raw in (None, ""):
            account_history_from = None
        else:
            try:
                account_history_from = datetime.strptime(
                    str(account_history_from_raw),
                    "%Y-%m-%d",
                ).date().isoformat()
            except (TypeError, ValueError):
                account_history_from = None

        portfolio_chart_mode = source.get(
            "portfolio_chart_mode",
            defaults["portfolio_chart_mode"],
        )
        if portfolio_chart_mode not in cls.PORTFOLIO_CHART_MODES:
            portfolio_chart_mode = defaults["portfolio_chart_mode"]

        margin_mode = source.get("margin_mode")
        if margin_mode not in cls.MARGIN_MODES:
            margin_mode = defaults["margin_mode"]

        position_mode = source.get("position_mode")
        if position_mode not in cls.POSITION_MODES:
            position_mode = defaults["position_mode"]

        reduce_only = source.get("reduce_only", defaults["reduce_only"])
        if not isinstance(reduce_only, bool):
            reduce_only = defaults["reduce_only"]

        tp_trigger_price_type = source.get("tp_trigger_price_type")
        if tp_trigger_price_type not in cls.TRIGGER_PRICE_TYPES:
            tp_trigger_price_type = defaults["tp_trigger_price_type"]

        sl_trigger_price_type = source.get("sl_trigger_price_type")
        if sl_trigger_price_type not in cls.TRIGGER_PRICE_TYPES:
            sl_trigger_price_type = defaults["sl_trigger_price_type"]

        quantity_step = str(
            source.get("quantity_step", defaults["quantity_step"])
        ).strip()
        try:
            if float(quantity_step) <= 0:
                raise ValueError
        except (TypeError, ValueError):
            quantity_step = defaults["quantity_step"]

        return {
            "symbol": symbol,
            "watchlist": watchlist,
            "interval": interval,
            "liquidity_mode": liquidity_mode,
            "liquidity_bins": liquidity_bins,
            "show_liquidity": show_liquidity,
            "liquidity_scale": liquidity_scale,
            "liquidity_width_pct": liquidity_width_pct,
            "active_tab": active_tab,
            "highlight_trade_id": highlight_trade_id,
            "trade_side": trade_side,
            "order_type": order_type,
            "execution_mode": execution_mode,
            "account_history_from": account_history_from,
            "portfolio_chart_mode": portfolio_chart_mode,
            "margin_mode": margin_mode,
            "position_mode": position_mode,
            "reduce_only": reduce_only,
            "tp_trigger_price_type": tp_trigger_price_type,
            "sl_trigger_price_type": sl_trigger_price_type,
            "entry_price": cls._positive_float(
                source.get("entry_price"),
                defaults["entry_price"],
                minimum=0.00000001,
            ),
            "stop_loss": cls._positive_float(
                source.get("stop_loss"),
                defaults["stop_loss"],
                minimum=0.00000001,
            ),
            "take_profit": cls._optional_positive_float(
                source.get("take_profit"),
                defaults["take_profit"],
            ),
            "max_loss_pct": cls._positive_float(
                source.get("max_loss_pct"),
                defaults["max_loss_pct"],
                minimum=0.00000001,
            ),
            "quantity_step": quantity_step,
            "leverage": cls._positive_float(
                source.get("leverage"),
                defaults["leverage"],
                minimum=1.0,
            ),
        }

    def _load_from_disk(self) -> dict[str, Any]:
        if not self.path.exists():
            return copy.deepcopy(self.DEFAULTS)

        try:
            with self.path.open("r", encoding="utf-8") as file:
                payload = json.load(file)
        except (OSError, json.JSONDecodeError):
            return copy.deepcopy(self.DEFAULTS)

        if isinstance(payload, dict) and "settings" in payload:
            payload = payload["settings"]
        return self._normalize(payload)

    def load(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._settings)

    def update(self, **changes: Any) -> dict[str, Any]:
        with self._lock:
            merged = {**self._settings, **changes}
            self._settings = self._normalize(merged)
            self._save_locked()
            return copy.deepcopy(self._settings)

    def replace(self, settings: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._settings = self._normalize(settings)
            self._save_locked()
            return copy.deepcopy(self._settings)

    def reset(self) -> dict[str, Any]:
        with self._lock:
            self._settings = copy.deepcopy(self.DEFAULTS)
            self._save_locked()
            return copy.deepcopy(self._settings)

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.VERSION,
            "updated_at": self._utc_now(),
            "settings": self._settings,
        }

        temporary_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_name = temporary.name
                json.dump(
                    payload,
                    temporary,
                    indent=2,
                    ensure_ascii=False,
                )
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())

            os.replace(temporary_name, self.path)
        finally:
            if temporary_name and os.path.exists(temporary_name):
                os.unlink(temporary_name)

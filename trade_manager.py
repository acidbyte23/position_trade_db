from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from pathlib import Path
from typing import Any, Literal

Side = Literal["long", "short"]
TradeStatus = Literal[
    "pending", "open", "closed", "cancelled", "rejected"
]
OrderType = Literal["market", "limit", "post_only", "ioc", "fok"]


class TradeDatabaseError(Exception):
    """Base exception for trade-database errors."""


class TradeNotFoundError(TradeDatabaseError):
    """Raised when a requested trade ID does not exist."""


class TradeAlreadyClosedError(TradeDatabaseError):
    """Raised when an already-closed trade is closed again."""


class TradeNotPendingError(TradeDatabaseError):
    """Raised when a non-pending trade is filled as a limit order."""


class InsufficientRiskCapitalError(TradeDatabaseError):
    """Raised when open-trade stop risk consumes all available capital."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_utc_datetime(value: Any, name: str = "timestamp") -> datetime:
    """Parse an ISO-8601 value and normalize it to timezone-aware UTC."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an ISO-8601 datetime.") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _decimal(value: Any, name: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a valid number.") from exc

    if not number.is_finite():
        raise ValueError(f"{name} must be finite.")
    return number


def _positive_decimal(value: Any, name: str) -> Decimal:
    number = _decimal(value, name)
    if number <= 0:
        raise ValueError(f"{name} must be greater than zero.")
    return number


def _non_negative_decimal(value: Any, name: str) -> Decimal:
    number = _decimal(value, name)
    if number < 0:
        raise ValueError(f"{name} cannot be negative.")
    return number


def _decimal_string(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _normalize_side(side: str) -> Side:
    normalized = side.strip().lower()
    if normalized not in {"long", "short"}:
        raise ValueError("side must be 'long' or 'short'.")
    return normalized  # type: ignore[return-value]


def _normalize_order_type(order_type: str) -> OrderType:
    normalized = str(order_type).strip().lower()
    if normalized not in {"market", "limit", "post_only", "ioc", "fok"}:
        raise ValueError(
            "order_type must be market, limit, post_only, ioc, or fok."
        )
    return normalized  # type: ignore[return-value]


def _normalize_choice(value: str, name: str, allowed: set[str]) -> str:
    normalized = str(value or "").strip().lower()
    if normalized not in allowed:
        raise ValueError(
            f"{name} must be one of: {', '.join(sorted(allowed))}."
        )
    return normalized


def _round_down_to_step(value: Decimal, step: Decimal) -> Decimal:
    step_count = (value / step).to_integral_value(rounding=ROUND_DOWN)
    return step_count * step


class TradeDatabase:
    """
    JSON-backed position calculator and trade ledger.

    Capital model
    -------------
    realized_capital:
        Initial capital plus net PnL from closed trades.

    open_stop_risk:
        Sum of the stored stop-loss risk for all open trades.

    sizing_capital:
        realized_capital - open_stop_risk

    New positions are calculated from sizing_capital. This means every open
    trade is treated as if it will hit its stop loss before a new position is
    sized.
    """

    SCHEMA_VERSION = 1

    def __init__(
        self,
        path: str | Path = "trade_db.json",
        *,
        initial_capital: Any | None = None,
        currency: str = "USD",
    ) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

        if self.path.exists():
            self._state = self._load()
            self._validate_state()
        else:
            if initial_capital is None:
                raise ValueError(
                    "initial_capital is required when creating a new database."
                )

            capital = _positive_decimal(initial_capital, "initial_capital")
            now = _utc_now()
            self._state: dict[str, Any] = {
                "schema_version": self.SCHEMA_VERSION,
                "created_at": now,
                "updated_at": now,
                "account": {
                    "currency": currency.strip().upper() or "USD",
                    "initial_capital": _decimal_string(capital),
                    "realized_capital": _decimal_string(capital),
                    "realized_pnl": "0",
                },
                "trades": [],
                "capital_transactions": [],
            }
            self._save()

    def _load(self) -> dict[str, Any]:
        try:
            with self.path.open("r", encoding="utf-8") as file:
                state = json.load(file)
        except json.JSONDecodeError as exc:
            raise TradeDatabaseError(
                f"Invalid JSON database: {self.path}"
            ) from exc
        except OSError as exc:
            raise TradeDatabaseError(
                f"Could not read database: {self.path}"
            ) from exc

        if not isinstance(state, dict):
            raise TradeDatabaseError("The JSON root must be an object.")
        return state

    def _validate_state(self) -> None:
        if self._state.get("schema_version") != self.SCHEMA_VERSION:
            raise TradeDatabaseError(
                f"Unsupported schema version: "
                f"{self._state.get('schema_version')!r}"
            )

        account = self._state.get("account")
        trades = self._state.get("trades")
        if not isinstance(account, dict):
            raise TradeDatabaseError("Missing account object.")
        if not isinstance(trades, list):
            raise TradeDatabaseError("trades must be a list.")

        transactions = self._state.setdefault(
            "capital_transactions",
            [],
        )
        if not isinstance(transactions, list):
            raise TradeDatabaseError(
                "capital_transactions must be a list."
            )

        _positive_decimal(account.get("initial_capital"), "initial_capital")
        _decimal(account.get("realized_capital"), "realized_capital")
        _decimal(account.get("realized_pnl"), "realized_pnl")

    def _save(self) -> None:
        """Write through a temporary file, then atomically replace the DB."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._state["updated_at"] = _utc_now()

        temporary_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary_file:
                temporary_name = temporary_file.name
                json.dump(
                    self._state,
                    temporary_file,
                    indent=2,
                    ensure_ascii=False,
                )
                temporary_file.write("\n")
                temporary_file.flush()
                os.fsync(temporary_file.fileno())

            os.replace(temporary_name, self.path)
        except OSError as exc:
            raise TradeDatabaseError(
                f"Could not write database: {self.path}"
            ) from exc
        finally:
            if temporary_name and os.path.exists(temporary_name):
                os.unlink(temporary_name)

    def _find_trade_mutable(self, trade_id: str) -> dict[str, Any]:
        for trade in self._state["trades"]:
            if trade.get("id") == trade_id:
                return trade
        raise TradeNotFoundError(f"Trade not found: {trade_id}")

    def _open_stop_risk_decimal(self) -> Decimal:
        return sum(
            (
                _decimal(trade["risk_amount"], "risk_amount")
                for trade in self._state["trades"]
                if trade.get("status") in {"pending", "open"}
            ),
            Decimal("0"),
        )

    def _realized_capital_decimal(self) -> Decimal:
        return _decimal(
            self._state["account"]["realized_capital"],
            "realized_capital",
        )

    def _sizing_capital_decimal(self) -> Decimal:
        return (
            self._realized_capital_decimal()
            - self._open_stop_risk_decimal()
        )




    def _capital_transactions_sorted(self) -> list[dict[str, Any]]:
        return sorted(
            self._state.get("capital_transactions", []),
            key=lambda item: (
                item.get("timestamp") or "",
                item.get("id") or "",
            ),
        )

    def _rebuild_account_from_ledger(self) -> None:
        """Recalculate account totals and stored running balances."""
        account = self._state["account"]
        running_capital = _decimal(
            account["initial_capital"],
            "initial_capital",
        )
        realized_pnl = Decimal("0")

        events: list[tuple[str, str, str, dict[str, Any]]] = []
        for transaction in self._state.get(
            "capital_transactions",
            [],
        ):
            events.append(
                (
                    str(transaction.get("timestamp") or ""),
                    str(transaction.get("id") or ""),
                    "capital",
                    transaction,
                )
            )
        for trade in self._state["trades"]:
            if trade.get("status") != "closed":
                continue
            events.append(
                (
                    str(
                        trade.get("closed_at")
                        or trade.get("opened_at")
                        or self._state.get("created_at")
                        or ""
                    ),
                    str(trade.get("id") or ""),
                    "trade",
                    trade,
                )
            )

        for _timestamp, _event_id, event_type, item in sorted(events):
            before = running_capital
            if event_type == "capital":
                delta = _decimal(
                    item["signed_amount"],
                    "signed_amount",
                )
            else:
                delta = _decimal(item.get("net_pnl", "0"), "net_pnl")
                realized_pnl += delta

            after = before + delta
            if after <= 0:
                raise ValueError(
                    "This deletion would make the account capital zero or "
                    "negative in the remaining account history."
                )

            if event_type == "capital":
                item["realized_capital_before"] = _decimal_string(before)
                item["realized_capital_after"] = _decimal_string(after)
            else:
                item["realized_capital_after_close"] = (
                    _decimal_string(after)
                )
            running_capital = after

        open_stop_risk = self._open_stop_risk_decimal()
        if running_capital - open_stop_risk <= 0:
            raise InsufficientRiskCapitalError(
                "This deletion would consume capital reserved for "
                "open-trade stop risk."
            )

        account["realized_capital"] = _decimal_string(running_capital)
        account["realized_pnl"] = _decimal_string(realized_pnl)


    def _portfolio_events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for item in self._capital_transactions_sorted():
            events.append(
                {
                    "timestamp": item["timestamp"],
                    "event_type": "capital",
                    "id": item["id"],
                    "label": item.get("label") or item["kind"].title(),
                    "signed_amount": _decimal(
                        item["signed_amount"],
                        "signed_amount",
                    ),
                    "symbol": None,
                    "trade_id": None,
                }
            )

        for item in self._state["trades"]:
            if item.get("status") != "closed":
                continue
            events.append(
                {
                    "timestamp": (
                        item.get("closed_at")
                        or item.get("opened_at")
                        or self._state.get("created_at")
                    ),
                    "event_type": "trade",
                    "id": item.get("id"),
                    "label": (
                        f"{item.get('symbol', 'Trade')} "
                        f"{str(item.get('id', ''))[:8]}"
                    ),
                    "net_pnl": _decimal(
                        item.get("net_pnl", "0"),
                        "net_pnl",
                    ),
                    "symbol": item.get("symbol"),
                    "trade_id": item.get("id"),
                }
            )

        return sorted(
            events,
            key=lambda item: (
                item.get("timestamp") or "",
                item.get("id") or "",
            ),
        )

    def _realized_return_factor(self) -> Decimal:
        initial = _decimal(
            self._state["account"]["initial_capital"],
            "initial_capital",
        )
        running_capital = initial
        factor = Decimal("1")

        for event in self._portfolio_events():
            if event["event_type"] == "capital":
                running_capital += event["signed_amount"]
                continue

            before = running_capital
            after = before + event["net_pnl"]
            if before > 0:
                factor *= after / before
            running_capital = after

        return factor

    def calculate_position(
        self,
        *,
        entry_price: Any,
        stop_loss: Any,
        max_loss_pct: Any,
        side: str,
        quantity_step: Any | None = None,
        leverage: Any | None = None,
        max_leverage: Any | None = None,
        take_profit: Any | None = None,
        sizing_capital_override: Any | None = None,
        capital_source: str = "paper",
    ) -> dict[str, Any]:
        """
        Calculate a stop-risk-sized position using a selected leverage.

        Stop distance and maximum account loss determine quantity. The selected
        leverage determines required margin, not the permitted stop-loss risk.
        When a take-profit is supplied, gross return estimates are included.
        """
        with self._lock:
            normalized_side = _normalize_side(side)
            entry = _positive_decimal(entry_price, "entry_price")
            stop = _positive_decimal(stop_loss, "stop_loss")
            risk_pct = _positive_decimal(max_loss_pct, "max_loss_pct")

            if risk_pct > 100:
                raise ValueError("max_loss_pct cannot exceed 100.")

            if normalized_side == "long" and stop >= entry:
                raise ValueError(
                    "For a long trade, stop_loss must be below entry_price."
                )
            if normalized_side == "short" and stop <= entry:
                raise ValueError(
                    "For a short trade, stop_loss must be above entry_price."
                )

            target: Decimal | None = None
            if take_profit not in (None, ""):
                target = _positive_decimal(take_profit, "take_profit")
                if normalized_side == "long" and target <= entry:
                    raise ValueError(
                        "For a long trade, take_profit must be above "
                        "entry_price."
                    )
                if normalized_side == "short" and target >= entry:
                    raise ValueError(
                        "For a short trade, take_profit must be below "
                        "entry_price."
                    )

            selected_leverage_raw = (
                leverage
                if leverage is not None
                else max_leverage
                if max_leverage is not None
                else Decimal("1")
            )
            selected_leverage = _positive_decimal(
                selected_leverage_raw,
                "leverage",
            )
            if selected_leverage < Decimal("1"):
                raise ValueError("leverage must be at least 1.")

            if sizing_capital_override is None:
                realized_capital = self._realized_capital_decimal()
                open_stop_risk = self._open_stop_risk_decimal()
                sizing_capital = realized_capital - open_stop_risk
                normalized_capital_source = "paper"
            else:
                # An exchange's available equity already reflects its held
                # margin and open-order reservations. Do not subtract the
                # unrelated virtual ledger's stop risk from that balance.
                sizing_capital = _positive_decimal(
                    sizing_capital_override,
                    "sizing_capital_override",
                )
                realized_capital = sizing_capital
                open_stop_risk = Decimal("0")
                normalized_capital_source = str(
                    capital_source or "external"
                ).strip().lower()

            if sizing_capital <= 0:
                raise InsufficientRiskCapitalError(
                    "No positive sizing capital remains after assuming every "
                    "open trade hits its stop loss."
                )

            stop_distance = abs(entry - stop)
            stop_distance_pct = stop_distance / entry * Decimal("100")
            requested_risk_amount = (
                sizing_capital * risk_pct / Decimal("100")
            )

            # Maximum loss at the stop determines quantity.
            quantity = requested_risk_amount / stop_distance

            quantity_step_decimal: Decimal | None = None
            if quantity_step is not None:
                quantity_step_decimal = _positive_decimal(
                    quantity_step,
                    "quantity_step",
                )
                quantity = _round_down_to_step(
                    quantity,
                    quantity_step_decimal,
                )

            if quantity <= 0:
                raise ValueError(
                    "Calculated quantity is zero. Reduce quantity_step or "
                    "increase sizing capital/risk."
                )

            notional = quantity * entry
            actual_risk_amount = quantity * stop_distance
            actual_risk_pct = (
                actual_risk_amount / sizing_capital * Decimal("100")
            )

            margin_required = notional / selected_leverage
            margin_usage_pct = (
                margin_required / sizing_capital * Decimal("100")
            )

            account_exposure_multiple = notional / sizing_capital
            minimum_leverage_required = max(
                Decimal("1"),
                account_exposure_multiple,
            )
            position_affordable = margin_required <= sizing_capital

            target_distance: Decimal | None = None
            target_distance_pct: Decimal | None = None
            estimated_tp_gross_pnl: Decimal | None = None
            estimated_tp_return_on_margin_pct: Decimal | None = None
            estimated_tp_return_on_sizing_capital_pct: Decimal | None = None
            estimated_tp_reward_to_risk: Decimal | None = None
            estimated_sizing_capital_at_tp: Decimal | None = None
            estimated_realized_capital_at_tp: Decimal | None = None

            if target is not None:
                target_distance = (
                    target - entry
                    if normalized_side == "long"
                    else entry - target
                )
                target_distance_pct = (
                    target_distance / entry * Decimal("100")
                )
                estimated_tp_gross_pnl = target_distance * quantity
                estimated_tp_return_on_margin_pct = (
                    estimated_tp_gross_pnl
                    / margin_required
                    * Decimal("100")
                )
                estimated_tp_return_on_sizing_capital_pct = (
                    estimated_tp_gross_pnl
                    / sizing_capital
                    * Decimal("100")
                )
                estimated_tp_reward_to_risk = (
                    estimated_tp_gross_pnl / actual_risk_amount
                )
                estimated_sizing_capital_at_tp = (
                    sizing_capital + estimated_tp_gross_pnl
                )
                estimated_realized_capital_at_tp = (
                    realized_capital + estimated_tp_gross_pnl
                )

            capital_after_all_open_stops_and_new_stop = (
                sizing_capital - actual_risk_amount
            )

            def optional_decimal_string(value: Decimal | None) -> str | None:
                return _decimal_string(value) if value is not None else None

            return {
                "side": normalized_side,
                "capital_source": normalized_capital_source,
                "realized_capital": _decimal_string(realized_capital),
                "existing_open_stop_risk": _decimal_string(open_stop_risk),
                "sizing_capital": _decimal_string(sizing_capital),
                "entry_price": _decimal_string(entry),
                "stop_loss": _decimal_string(stop),
                "take_profit": optional_decimal_string(target),
                "stop_distance": _decimal_string(stop_distance),
                "stop_distance_pct": _decimal_string(stop_distance_pct),
                "target_distance": optional_decimal_string(target_distance),
                "target_distance_pct": optional_decimal_string(
                    target_distance_pct
                ),
                "requested_max_loss_pct": _decimal_string(risk_pct),
                "requested_risk_amount": _decimal_string(
                    requested_risk_amount
                ),
                "quantity": _decimal_string(quantity),
                "quantity_step": (
                    _decimal_string(quantity_step_decimal)
                    if quantity_step_decimal is not None
                    else None
                ),
                "notional": _decimal_string(notional),
                "risk_amount": _decimal_string(actual_risk_amount),
                "actual_risk_pct": _decimal_string(actual_risk_pct),
                "selected_leverage": _decimal_string(selected_leverage),
                "margin_required": _decimal_string(margin_required),
                "margin_usage_pct": _decimal_string(margin_usage_pct),
                "minimum_leverage_required": _decimal_string(
                    minimum_leverage_required
                ),
                "position_affordable": position_affordable,
                "account_exposure_multiple": _decimal_string(
                    account_exposure_multiple
                ),
                "estimated_tp_gross_pnl": optional_decimal_string(
                    estimated_tp_gross_pnl
                ),
                "estimated_tp_return_on_margin_pct": optional_decimal_string(
                    estimated_tp_return_on_margin_pct
                ),
                "estimated_tp_return_on_sizing_capital_pct": (
                    optional_decimal_string(
                        estimated_tp_return_on_sizing_capital_pct
                    )
                ),
                "estimated_tp_reward_to_risk": optional_decimal_string(
                    estimated_tp_reward_to_risk
                ),
                "estimated_sizing_capital_at_tp": optional_decimal_string(
                    estimated_sizing_capital_at_tp
                ),
                "estimated_realized_capital_at_tp": optional_decimal_string(
                    estimated_realized_capital_at_tp
                ),
                # Backwards-compatible fields for existing JSON/UI consumers.
                "max_leverage": _decimal_string(selected_leverage),
                "leverage_used": _decimal_string(selected_leverage),
                "leverage_capped": not position_affordable,
                "capital_after_all_stops": _decimal_string(
                    capital_after_all_open_stops_and_new_stop
                ),
            }

    def open_trade(
        self,
        *,
        symbol: str,
        entry_price: Any,
        stop_loss: Any,
        max_loss_pct: Any,
        side: str,
        quantity_step: Any | None = None,
        leverage: Any | None = None,
        max_leverage: Any | None = None,
        take_profit: Any | None = None,
        notes: str | None = None,
        metadata: dict[str, Any] | None = None,
        order_type: str = "market",
        current_market_price: Any | None = None,
        margin_mode: str = "cross",
        position_mode: str = "net_mode",
        reduce_only: bool = False,
        tp_trigger_price_type: str = "last",
        sl_trigger_price_type: str = "last",
        execution_mode: str = "paper",
    ) -> dict[str, Any]:
        """Persist a market position or a risk-reserved limit order."""
        with self._lock:
            symbol_normalized = symbol.strip().upper()
            if not symbol_normalized:
                raise ValueError("symbol cannot be empty.")

            order_type_normalized = _normalize_order_type(order_type)
            execution_mode_normalized = _normalize_choice(
                execution_mode,
                "execution_mode",
                {"paper"},
            )
            margin_mode_normalized = _normalize_choice(
                margin_mode,
                "margin_mode",
                {"cross", "isolated"},
            )
            position_mode_normalized = _normalize_choice(
                position_mode,
                "position_mode",
                {"net_mode", "long_short_mode"},
            )
            tp_trigger_type = _normalize_choice(
                tp_trigger_price_type,
                "tp_trigger_price_type",
                {"last", "mark", "index"},
            )
            sl_trigger_type = _normalize_choice(
                sl_trigger_price_type,
                "sl_trigger_price_type",
                {"last", "mark", "index"},
            )
            tp_decimal = None
            if take_profit is not None:
                tp_decimal = _positive_decimal(take_profit, "take_profit")
                side_normalized = _normalize_side(side)
                entry_decimal = _positive_decimal(entry_price, "entry_price")
                if side_normalized == "long" and tp_decimal <= entry_decimal:
                    raise ValueError("For a long trade, take_profit must be above entry_price.")
                if side_normalized == "short" and tp_decimal >= entry_decimal:
                    raise ValueError("For a short trade, take_profit must be below entry_price.")

            calculation = self.calculate_position(
                entry_price=entry_price,
                stop_loss=stop_loss,
                max_loss_pct=max_loss_pct,
                side=side,
                quantity_step=quantity_step,
                leverage=leverage,
                max_leverage=max_leverage,
                take_profit=tp_decimal,
            )

            if not calculation["position_affordable"]:
                raise ValueError(
                    "Selected leverage is too low for the risk-sized position. "
                    f"Use at least "
                    f"{calculation['minimum_leverage_required']}x leverage."
                )

            placed_at = _utc_now()
            is_market = order_type_normalized == "market"
            entry_decimal = _positive_decimal(
                calculation["entry_price"],
                "entry_price",
            )
            market_price_decimal = (
                _positive_decimal(
                    current_market_price,
                    "current_market_price",
                )
                if current_market_price is not None
                else None
            )
            side_normalized = calculation["side"]
            marketable = bool(
                market_price_decimal is not None
                and (
                    market_price_decimal <= entry_decimal
                    if side_normalized == "long"
                    else market_price_decimal >= entry_decimal
                )
            )

            if is_market:
                initial_status = "open"
            elif order_type_normalized == "post_only" and marketable:
                initial_status = "rejected"
            elif order_type_normalized in {"ioc", "fok"}:
                initial_status = "open" if marketable else "cancelled"
            elif marketable:
                initial_status = "open"
            else:
                initial_status = "pending"

            immediately_filled = initial_status == "open"
            cancelled = initial_status == "cancelled"
            rejected = initial_status == "rejected"
            position_side = (
                "net"
                if position_mode_normalized == "net_mode"
                else side_normalized
            )
            requested_quantity = calculation["quantity"]
            trade = {
                "id": str(uuid.uuid4()),
                "symbol": symbol_normalized,
                "side": calculation["side"],
                "status": initial_status,
                "order_type": order_type_normalized,
                "execution_mode": execution_mode_normalized,
                "limit_price": (
                    None
                    if is_market
                    else calculation["entry_price"]
                ),
                "client_order_id": uuid.uuid4().hex[:32],
                "exchange_order_id": None,
                "margin_mode": margin_mode_normalized,
                "position_mode": position_mode_normalized,
                "position_side": position_side,
                "reduce_only": bool(reduce_only),
                "tp_trigger_price_type": tp_trigger_type,
                "sl_trigger_price_type": sl_trigger_type,
                "order_placed_at": placed_at,
                "filled_at": placed_at if immediately_filled else None,
                "fill_source": (
                    "immediate_market"
                    if is_market
                    else "immediate_marketable_order"
                    if immediately_filled
                    else None
                ),
                "fill_candle_open_time": None,
                "fill_candle_close_time": None,
                "requested_quantity": requested_quantity,
                "original_quantity": requested_quantity,
                "filled_quantity": (
                    requested_quantity if immediately_filled else "0"
                ),
                "remaining_quantity": (
                    requested_quantity
                    if initial_status == "pending"
                    else "0"
                ),
                "average_fill_price": (
                    calculation["entry_price"]
                    if immediately_filled
                    else None
                ),
                "cancelled_at": placed_at if cancelled else None,
                "cancel_reason": (
                    f"{order_type_normalized}_not_immediately_fillable"
                    if cancelled
                    else None
                ),
                "rejected_at": placed_at if rejected else None,
                "rejection_reason": (
                    "post_only_would_take_liquidity"
                    if rejected
                    else None
                ),
                "entry_price": calculation["entry_price"],
                "stop_loss": calculation["stop_loss"],
                "take_profit": (_decimal_string(tp_decimal) if tp_decimal is not None else None),
                "quantity": calculation["quantity"],
                "notional": calculation["notional"],
                "risk_amount": calculation["risk_amount"],
                "actual_risk_pct": calculation["actual_risk_pct"],
                "requested_max_loss_pct": calculation[
                    "requested_max_loss_pct"
                ],
                "stop_distance": calculation["stop_distance"],
                "stop_distance_pct": calculation["stop_distance_pct"],
                "quantity_step": calculation["quantity_step"],
                "selected_leverage": calculation[
                    "selected_leverage"
                ],
                "margin_required": calculation["margin_required"],
                "margin_usage_pct": calculation["margin_usage_pct"],
                "minimum_leverage_required": calculation[
                    "minimum_leverage_required"
                ],
                "position_affordable": calculation[
                    "position_affordable"
                ],
                "account_exposure_multiple": calculation[
                    "account_exposure_multiple"
                ],
                "estimated_tp_gross_pnl": calculation[
                    "estimated_tp_gross_pnl"
                ],
                "estimated_tp_return_on_margin_pct": calculation[
                    "estimated_tp_return_on_margin_pct"
                ],
                "estimated_tp_return_on_sizing_capital_pct": calculation[
                    "estimated_tp_return_on_sizing_capital_pct"
                ],
                "estimated_tp_reward_to_risk": calculation[
                    "estimated_tp_reward_to_risk"
                ],
                "estimated_sizing_capital_at_tp": calculation[
                    "estimated_sizing_capital_at_tp"
                ],
                # Backwards-compatible names retained in stored trades.
                "max_leverage": calculation["selected_leverage"],
                "leverage_used": calculation["selected_leverage"],
                "leverage_capped": False,
                "realized_capital_at_open": calculation[
                    "realized_capital"
                ],
                "open_stop_risk_before": calculation[
                    "existing_open_stop_risk"
                ],
                "sizing_capital_at_open": calculation["sizing_capital"],
                "capital_after_all_stops": calculation[
                    "capital_after_all_stops"
                ],
                # MariaDB requires opened_at. For a pending order this holds
                # the placement timestamp and is replaced by the fill time.
                "opened_at": placed_at,
                "exit_price": None,
                "gross_pnl": None,
                "fees": "0",
                "net_pnl": None,
                "closed_at": None,
                "detected_at": None,
                "close_reason": None,
                "close_source": None,
                "trigger_candle_open_time": None,
                "trigger_candle_close_time": None,
                "last_monitored_candle_close_time_ms": None,
                "last_monitor_check_at": None,
                "realized_capital_after_close": None,
                "notes": notes,
                "metadata": metadata or {},
            }

            self._state["trades"].append(trade)
            self._save()
            return copy.deepcopy(trade)

    def fill_limit_order(
        self,
        trade_id: str,
        *,
        filled_at: str | None = None,
        fill_source: str = "automatic_1m",
        fill_candle_open_time: str | None = None,
        fill_candle_close_time: str | None = None,
        monitor_checkpoint_ms: int | None = None,
    ) -> dict[str, Any]:
        """Activate a pending limit order at its configured limit price."""
        with self._lock:
            trade = self._find_trade_mutable(trade_id)
            if trade.get("status") != "pending":
                raise TradeNotPendingError(
                    f"Trade {trade_id} is not a pending limit order."
                )
            if trade.get("order_type") not in {
                "limit", "post_only"
            }:
                raise TradeNotPendingError(
                    f"Trade {trade_id} is not a fillable pending order."
                )

            actual_filled_at = filled_at or _utc_now()
            normalized = _parse_utc_datetime(
                actual_filled_at,
                "filled_at",
            ).isoformat()
            # Orders persisted before the exchange-ready quantity fields were
            # introduced only contain ``quantity``. Treat that value as the
            # original/requested amount and backfill the newer audit fields
            # when the legacy order fills.
            requested_quantity = _decimal_string(
                _positive_decimal(
                    trade.get("requested_quantity")
                    or trade.get("original_quantity")
                    or trade.get("quantity"),
                    "requested_quantity",
                )
            )
            trade.update(
                {
                    "status": "open",
                    "opened_at": normalized,
                    "filled_at": normalized,
                    "fill_source": str(fill_source),
                    "fill_candle_open_time": fill_candle_open_time,
                    "fill_candle_close_time": fill_candle_close_time,
                    "last_monitored_candle_close_time_ms": (
                        int(monitor_checkpoint_ms)
                        if monitor_checkpoint_ms is not None
                        else None
                    ),
                    "last_monitor_check_at": _utc_now(),
                    "requested_quantity": requested_quantity,
                    "original_quantity": requested_quantity,
                    "filled_quantity": requested_quantity,
                    "remaining_quantity": "0",
                    "average_fill_price": trade["entry_price"],
                }
            )
            self._save()
            return copy.deepcopy(trade)

    def cancel_pending_order(
        self,
        trade_id: str,
        *,
        reason: str = "user_cancelled",
    ) -> dict[str, Any]:
        """Cancel a pending virtual order while preserving its audit row."""
        with self._lock:
            trade = self._find_trade_mutable(trade_id)
            if trade.get("status") != "pending":
                raise TradeDatabaseError(
                    "Only a pending order can be cancelled."
                )
            now = _utc_now()
            trade.update(
                {
                    "status": "cancelled",
                    "cancelled_at": now,
                    "cancel_reason": str(reason or "user_cancelled"),
                    "remaining_quantity": "0",
                    "last_monitor_check_at": now,
                }
            )
            self._save()
            return copy.deepcopy(trade)


    def edit_open_trade(
        self,
        trade_id: str,
        *,
        entry_price: Any,
        stop_loss: Any,
        take_profit: Any | None = None,
        edit_reason: str = "manual ledger correction",
    ) -> dict[str, Any]:
        """
        Correct the price levels of an open trade.

        The stored quantity and side are intentionally preserved. This is a
        ledger correction, not a new position-size calculation. All derived
        notional, stop-risk, margin, and take-profit estimates are recalculated
        from the corrected prices.

        Closed trades cannot be edited through this method because changing a
        closed entry would require rebuilding realized PnL history.
        """
        with self._lock:
            trade = self._find_trade_mutable(trade_id)
            if trade.get("status") != "open":
                raise TradeAlreadyClosedError(
                    "Only open trades can be edited from the trade ledger."
                )

            entry = _positive_decimal(entry_price, "entry_price")
            stop = _positive_decimal(stop_loss, "stop_loss")
            target = (
                None
                if take_profit in (None, "")
                else _positive_decimal(take_profit, "take_profit")
            )
            side = _normalize_side(trade["side"])

            if side == "long":
                if stop >= entry:
                    raise ValueError(
                        "For a long trade, stop_loss must be below "
                        "entry_price."
                    )
                if target is not None and target <= entry:
                    raise ValueError(
                        "For a long trade, take_profit must be above "
                        "entry_price."
                    )
            else:
                if stop <= entry:
                    raise ValueError(
                        "For a short trade, stop_loss must be above "
                        "entry_price."
                    )
                if target is not None and target >= entry:
                    raise ValueError(
                        "For a short trade, take_profit must be below "
                        "entry_price."
                    )

            quantity = _positive_decimal(
                trade["quantity"],
                "quantity",
            )
            leverage = _positive_decimal(
                trade.get("selected_leverage")
                or trade.get("leverage_used")
                or "1",
                "selected_leverage",
            )
            sizing_capital_at_open = _positive_decimal(
                trade.get("sizing_capital_at_open")
                or self._realized_capital_decimal(),
                "sizing_capital_at_open",
            )

            previous_risk = _non_negative_decimal(
                trade.get("risk_amount", "0"),
                "risk_amount",
            )
            other_open_risk = (
                self._open_stop_risk_decimal() - previous_risk
            )

            stop_distance = abs(entry - stop)
            stop_distance_pct = (
                stop_distance / entry * Decimal("100")
            )
            risk_amount = quantity * stop_distance

            current_realized = self._realized_capital_decimal()
            current_capital_after_stops = (
                current_realized - other_open_risk - risk_amount
            )
            if current_capital_after_stops <= 0:
                raise InsufficientRiskCapitalError(
                    "The corrected stop risk would consume all currently "
                    "available capital."
                )

            notional = quantity * entry
            actual_risk_pct = (
                risk_amount
                / sizing_capital_at_open
                * Decimal("100")
            )
            margin_required = notional / leverage
            margin_usage_pct = (
                margin_required
                / sizing_capital_at_open
                * Decimal("100")
            )
            account_exposure_multiple = (
                notional / sizing_capital_at_open
            )
            minimum_leverage_required = max(
                Decimal("1"),
                account_exposure_multiple,
            )
            position_affordable = (
                margin_required <= sizing_capital_at_open
            )

            estimated_tp_gross_pnl: Decimal | None = None
            estimated_tp_return_on_margin_pct: Decimal | None = None
            estimated_tp_return_on_sizing_capital_pct: Decimal | None = None
            estimated_tp_reward_to_risk: Decimal | None = None
            estimated_sizing_capital_at_tp: Decimal | None = None

            if target is not None:
                target_distance = (
                    target - entry
                    if side == "long"
                    else entry - target
                )
                estimated_tp_gross_pnl = (
                    target_distance * quantity
                )
                estimated_tp_return_on_margin_pct = (
                    estimated_tp_gross_pnl
                    / margin_required
                    * Decimal("100")
                )
                estimated_tp_return_on_sizing_capital_pct = (
                    estimated_tp_gross_pnl
                    / sizing_capital_at_open
                    * Decimal("100")
                )
                estimated_tp_reward_to_risk = (
                    estimated_tp_gross_pnl / risk_amount
                )
                estimated_sizing_capital_at_tp = (
                    sizing_capital_at_open
                    + estimated_tp_gross_pnl
                )

            old_values = {
                "entry_price": trade.get("entry_price"),
                "stop_loss": trade.get("stop_loss"),
                "take_profit": trade.get("take_profit"),
                "notional": trade.get("notional"),
                "risk_amount": trade.get("risk_amount"),
            }
            corrected_at = _utc_now()
            new_values = {
                "entry_price": _decimal_string(entry),
                "stop_loss": _decimal_string(stop),
                "take_profit": (
                    _decimal_string(target)
                    if target is not None
                    else None
                ),
                "notional": _decimal_string(notional),
                "risk_amount": _decimal_string(risk_amount),
            }

            metadata = copy.deepcopy(trade.get("metadata") or {})
            edit_history = list(metadata.get("edit_history") or [])
            edit_history.append(
                {
                    "edited_at": corrected_at,
                    "reason": (
                        str(edit_reason).strip()
                        or "manual ledger correction"
                    ),
                    "old": old_values,
                    "new": new_values,
                    "quantity_preserved": trade["quantity"],
                }
            )
            metadata["edit_history"] = edit_history

            levels_changed = (
                old_values["stop_loss"] != new_values["stop_loss"]
                or old_values["take_profit"]
                != new_values["take_profit"]
            )

            def optional_string(
                value: Decimal | None,
            ) -> str | None:
                return (
                    _decimal_string(value)
                    if value is not None
                    else None
                )

            trade.update(
                {
                    **new_values,
                    "stop_distance": _decimal_string(
                        stop_distance
                    ),
                    "stop_distance_pct": _decimal_string(
                        stop_distance_pct
                    ),
                    "actual_risk_pct": _decimal_string(
                        actual_risk_pct
                    ),
                    "margin_required": _decimal_string(
                        margin_required
                    ),
                    "margin_usage_pct": _decimal_string(
                        margin_usage_pct
                    ),
                    "minimum_leverage_required": _decimal_string(
                        minimum_leverage_required
                    ),
                    "position_affordable": position_affordable,
                    "account_exposure_multiple": _decimal_string(
                        account_exposure_multiple
                    ),
                    "estimated_tp_gross_pnl": optional_string(
                        estimated_tp_gross_pnl
                    ),
                    "estimated_tp_return_on_margin_pct": (
                        optional_string(
                            estimated_tp_return_on_margin_pct
                        )
                    ),
                    "estimated_tp_return_on_sizing_capital_pct": (
                        optional_string(
                            estimated_tp_return_on_sizing_capital_pct
                        )
                    ),
                    "estimated_tp_reward_to_risk": optional_string(
                        estimated_tp_reward_to_risk
                    ),
                    "estimated_sizing_capital_at_tp": (
                        optional_string(
                            estimated_sizing_capital_at_tp
                        )
                    ),
                    "capital_after_all_stops": _decimal_string(
                        current_capital_after_stops
                    ),
                    "leverage_capped": not position_affordable,
                    "corrected_at": corrected_at,
                    "last_edit_reason": (
                        str(edit_reason).strip()
                        or "manual ledger correction"
                    ),
                    "metadata": metadata,
                }
            )

            # A changed SL or TP must be replayed from the opening candle.
            # Otherwise the monitor could skip historical candles that now
            # trigger one of the corrected levels.
            if levels_changed:
                trade[
                    "last_monitored_candle_close_time_ms"
                ] = None
                trade["last_monitor_check_at"] = None

            self._save()
            return copy.deepcopy(trade)

    def close_trade(
        self,
        trade_id: str,
        *,
        exit_price: Any,
        fees: Any = 0,
        close_reason: str = "manual",
        close_source: str = "manual",
        closed_at: str | None = None,
        trigger_candle_open_time: str | None = None,
        trigger_candle_close_time: str | None = None,
    ) -> dict[str, Any]:
        """
        Close a trade and apply its actual net PnL to realized capital.

        Long gross PnL:
            (exit - entry) * quantity

        Short gross PnL:
            (entry - exit) * quantity
        """
        with self._lock:
            trade = self._find_trade_mutable(trade_id)
            if trade["status"] == "closed":
                raise TradeAlreadyClosedError(
                    f"Trade {trade_id} is already closed."
                )
            if trade["status"] != "open":
                raise TradeDatabaseError(
                    "A pending limit order must fill before it can close."
                )

            exit_decimal = _positive_decimal(exit_price, "exit_price")
            fees_decimal = _non_negative_decimal(fees, "fees")
            entry = _decimal(trade["entry_price"], "entry_price")
            quantity = _decimal(trade["quantity"], "quantity")

            if trade["side"] == "long":
                gross_pnl = (exit_decimal - entry) * quantity
            else:
                gross_pnl = (entry - exit_decimal) * quantity

            net_pnl = gross_pnl - fees_decimal
            account = self._state["account"]
            realized_capital = _decimal(
                account["realized_capital"],
                "realized_capital",
            )
            realized_pnl = _decimal(
                account["realized_pnl"],
                "realized_pnl",
            )
            new_realized_capital = realized_capital + net_pnl

            detected_at = _utc_now()
            actual_closed_at = closed_at or detected_at

            # Validate/normalize custom historical close timestamps.
            try:
                parsed_closed_at = datetime.fromisoformat(
                    actual_closed_at
                )
                if parsed_closed_at.tzinfo is None:
                    parsed_closed_at = parsed_closed_at.replace(
                        tzinfo=timezone.utc
                    )
                # Preserve millisecond/microsecond precision so an
                # historical exit marker aligns with the exact candle close.
                actual_closed_at = parsed_closed_at.isoformat()
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "closed_at must be an ISO-8601 datetime."
                ) from exc

            trade.update(
                {
                    "status": "closed",
                    "exit_price": _decimal_string(exit_decimal),
                    "gross_pnl": _decimal_string(gross_pnl),
                    "fees": _decimal_string(fees_decimal),
                    "net_pnl": _decimal_string(net_pnl),
                    "closed_at": actual_closed_at,
                    "detected_at": detected_at,
                    "close_reason": close_reason,
                    "close_source": close_source,
                    "trigger_candle_open_time": (
                        trigger_candle_open_time
                    ),
                    "trigger_candle_close_time": (
                        trigger_candle_close_time
                    ),
                    "realized_capital_after_close": _decimal_string(
                        new_realized_capital
                    ),
                }
            )

            account["realized_capital"] = _decimal_string(
                new_realized_capital
            )
            account["realized_pnl"] = _decimal_string(
                realized_pnl + net_pnl
            )

            self._save()
            return copy.deepcopy(trade)


    def delete_trade(self, trade_id: str) -> dict[str, Any]:
        """Permanently delete an open or closed trade."""
        with self._lock:
            backup = copy.deepcopy(self._state)
            trade = self._find_trade_mutable(trade_id)
            deleted = copy.deepcopy(trade)
            try:
                self._state["trades"] = [
                    item
                    for item in self._state["trades"]
                    if item.get("id") != trade_id
                ]
                self._rebuild_account_from_ledger()
                self._save()
            except Exception:
                self._state = backup
                raise
            return deleted


    def update_trade_monitor_checkpoint(
        self,
        trade_id: str,
        candle_close_time_ms: int,
    ) -> dict[str, Any]:
        """
        Persist the newest completed 1m candle already checked for a trade.

        This prevents rescanning the complete trade history every ten seconds
        while still allowing an offline period to be replayed after restart.
        """
        with self._lock:
            trade = self._find_trade_mutable(trade_id)
            if trade.get("status") not in {"pending", "open"}:
                return copy.deepcopy(trade)

            checkpoint = int(candle_close_time_ms)
            previous = trade.get(
                "last_monitored_candle_close_time_ms"
            )
            if previous not in (None, ""):
                checkpoint = max(checkpoint, int(previous))

            trade[
                "last_monitored_candle_close_time_ms"
            ] = checkpoint
            trade["last_monitor_check_at"] = _utc_now()
            self._save()
            return copy.deepcopy(trade)


    def adjust_capital(
        self,
        *,
        kind: str,
        amount: Any,
        note: str = "",
    ) -> dict[str, Any]:
        """
        Record a virtual deposit or withdrawal.

        Cash flows change account capital but never realized trading PnL.
        Withdrawals cannot consume capital currently reserved by open-trade
        stop risk.
        """
        normalized_kind = str(kind).strip().lower()
        if normalized_kind not in {"deposit", "withdrawal"}:
            raise ValueError(
                "kind must be 'deposit' or 'withdrawal'."
            )
        value = _positive_decimal(amount, "amount")
        signed = (
            value
            if normalized_kind == "deposit"
            else -value
        )

        with self._lock:
            account = self._state["account"]
            realized = self._realized_capital_decimal()
            stop_risk = self._open_stop_risk_decimal()
            new_realized = realized + signed

            if new_realized <= 0:
                raise ValueError(
                    "A withdrawal cannot reduce capital to zero or below."
                )
            if new_realized - stop_risk <= 0:
                raise InsufficientRiskCapitalError(
                    "This withdrawal would consume capital reserved for "
                    "open-trade stop risk."
                )

            transaction = {
                "id": uuid.uuid4().hex,
                "timestamp": _utc_now(),
                "kind": normalized_kind,
                "amount": _decimal_string(value),
                "signed_amount": _decimal_string(signed),
                "note": str(note or "").strip(),
                "label": (
                    "Virtual deposit"
                    if normalized_kind == "deposit"
                    else "Virtual withdrawal"
                ),
                "realized_capital_before": _decimal_string(realized),
                "realized_capital_after": _decimal_string(new_realized),
            }
            self._state.setdefault(
                "capital_transactions",
                [],
            ).append(transaction)
            account["realized_capital"] = _decimal_string(
                new_realized
            )
            self._save()
            return copy.deepcopy(transaction)

    def list_capital_transactions(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(
                self._capital_transactions_sorted()
            )

    def list_capital_ledger(self) -> list[dict[str, Any]]:
        """Return initial capital first, followed by cash-flow entries."""
        with self._lock:
            initial = self._state["account"]["initial_capital"]
            initial_row = {
                "id": "initial-capital",
                "timestamp": self._state.get("created_at") or "",
                "kind": "initial",
                "amount": initial,
                "signed_amount": initial,
                "note": "Account starting balance",
                "label": "Initial capital",
                "realized_capital_before": "0",
                "realized_capital_after": initial,
                "deletable": False,
            }
            transactions = copy.deepcopy(
                self._capital_transactions_sorted()
            )
            for transaction in transactions:
                transaction["deletable"] = True
            return [initial_row, *transactions]

    def get_capital_transaction(
        self,
        transaction_id: str,
    ) -> dict[str, Any]:
        with self._lock:
            for transaction in self._state.get(
                "capital_transactions",
                [],
            ):
                if transaction.get("id") == transaction_id:
                    return copy.deepcopy(transaction)
        raise TradeDatabaseError(
            f"Capital transaction not found: {transaction_id}"
        )

    def delete_capital_transaction(
        self,
        transaction_id: str,
    ) -> dict[str, Any]:
        """Delete a deposit/withdrawal and rebuild account balances."""
        with self._lock:
            backup = copy.deepcopy(self._state)
            deleted: dict[str, Any] | None = None
            remaining: list[dict[str, Any]] = []
            for transaction in self._state.get(
                "capital_transactions",
                [],
            ):
                if transaction.get("id") == transaction_id:
                    deleted = copy.deepcopy(transaction)
                else:
                    remaining.append(transaction)
            if deleted is None:
                raise TradeDatabaseError(
                    "Capital transaction not found: "
                    f"{transaction_id}"
                )

            try:
                self._state["capital_transactions"] = remaining
                self._rebuild_account_from_ledger()
                self._save()
            except Exception:
                self._state = backup
                raise
            return deleted

    def get_trade(self, trade_id: str) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._find_trade_mutable(trade_id))

    def list_trades(
        self,
        status: TradeStatus | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if status is not None and status not in {
                "pending", "open", "closed", "cancelled", "rejected"
            }:
                raise ValueError(
                    "status must be pending, open, closed, cancelled, "
                    "rejected, or None."
                )

            trades = self._state["trades"]
            if status is not None:
                trades = [
                    trade
                    for trade in trades
                    if trade.get("status") == status
                ]
            return copy.deepcopy(trades)


    def portfolio_history(self) -> list[dict[str, Any]]:
        """
        Return cash-flow-adjusted performance points.

        Deposits and withdrawals change capital but do not count as return.
        Closed-trade PnL compounds a time-weighted return factor.
        """
        with self._lock:
            initial_capital = _decimal(
                self._state["account"]["initial_capital"],
                "initial_capital",
            )
            running_capital = initial_capital
            factor = Decimal("1")
            points: list[dict[str, Any]] = [
                {
                    "sequence": 0,
                    "timestamp": self._state.get("created_at"),
                    "event_type": "initial",
                    "label": "Starting capital",
                    "trade_id": None,
                    "symbol": None,
                    "net_pnl": "0",
                    "cash_flow": _decimal_string(initial_capital),
                    "capital": _decimal_string(initial_capital),
                    "yield_pct": "0",
                }
            ]

            for sequence, event in enumerate(
                self._portfolio_events(),
                start=1,
            ):
                if event["event_type"] == "capital":
                    running_capital += event["signed_amount"]
                    net_pnl = Decimal("0")
                    cash_flow = event["signed_amount"]
                else:
                    before = running_capital
                    net_pnl = event["net_pnl"]
                    running_capital += net_pnl
                    if before > 0:
                        factor *= running_capital / before
                    cash_flow = Decimal("0")

                points.append(
                    {
                        "sequence": sequence,
                        "timestamp": event["timestamp"],
                        "event_type": event["event_type"],
                        "label": event["label"],
                        "trade_id": event.get("trade_id"),
                        "symbol": event.get("symbol"),
                        "net_pnl": _decimal_string(net_pnl),
                        "cash_flow": _decimal_string(cash_flow),
                        "capital": _decimal_string(running_capital),
                        "yield_pct": _decimal_string(
                            (factor - Decimal("1"))
                            * Decimal("100")
                        ),
                    }
                )

            return copy.deepcopy(points)

    def mark_to_market_at(
        self,
        timestamp: Any,
        prices: dict[str, Any],
    ) -> dict[str, Any]:
        """Calculate portfolio equity exactly as it existed at ``timestamp``.

        Closed trades are considered open before their historical ``closed_at``
        value. Capital transactions and realized PnL are applied only when
        their event timestamp is at or before the requested instant. This makes
        the same domain calculation usable by both the live dashboard and the
        offline candle backfill service.
        """
        as_of = _parse_utc_datetime(timestamp)
        normalized_prices = {
            str(symbol).strip().upper(): _positive_decimal(
                price,
                f"price[{symbol}]",
            )
            for symbol, price in prices.items()
        }

        with self._lock:
            account = self._state["account"]
            initial_capital = _decimal(
                account["initial_capital"],
                "initial_capital",
            )
            realized_capital = initial_capital
            realized_factor = Decimal("1")
            net_cash_flow = Decimal("0")

            for event in self._portfolio_events():
                event_time = _parse_utc_datetime(
                    event["timestamp"],
                    "portfolio event timestamp",
                )
                if event_time > as_of:
                    break
                if event["event_type"] == "capital":
                    realized_capital += event["signed_amount"]
                    net_cash_flow += event["signed_amount"]
                    continue

                before = realized_capital
                realized_capital += event["net_pnl"]
                if before > 0:
                    realized_factor *= realized_capital / before

            active_trades: list[dict[str, Any]] = []
            for trade in self._state["trades"]:
                if trade.get("status") in {
                    "pending", "cancelled", "rejected"
                }:
                    continue
                opened_at = _parse_utc_datetime(
                    trade["opened_at"],
                    "trade opened_at",
                )
                if opened_at > as_of:
                    continue
                closed_raw = trade.get("closed_at")
                if closed_raw not in (None, ""):
                    closed_at = _parse_utc_datetime(
                        closed_raw,
                        "trade closed_at",
                    )
                    if closed_at <= as_of:
                        continue
                active_trades.append(trade)

            total_unrealized = Decimal("0")
            missing_symbols: set[str] = set()
            trade_marks: list[dict[str, Any]] = []
            for trade in active_trades:
                symbol = str(trade["symbol"]).upper()
                mark = normalized_prices.get(symbol)
                if mark is None:
                    missing_symbols.add(symbol)
                    trade_marks.append(
                        {
                            "trade_id": trade["id"],
                            "symbol": symbol,
                            "mark_price": None,
                            "unrealized_pnl": None,
                            "return_on_margin_pct": None,
                        }
                    )
                    continue

                entry = _decimal(trade["entry_price"], "entry_price")
                quantity = _decimal(trade["quantity"], "quantity")
                pnl = (
                    (mark - entry) * quantity
                    if trade["side"] == "long"
                    else (entry - mark) * quantity
                )
                total_unrealized += pnl

                margin_raw = trade.get("margin_required")
                return_on_margin_pct: Decimal | None = None
                if margin_raw not in (None, ""):
                    margin = _positive_decimal(
                        margin_raw,
                        "margin_required",
                    )
                    return_on_margin_pct = (
                        pnl / margin * Decimal("100")
                    )

                trade_marks.append(
                    {
                        "trade_id": trade["id"],
                        "symbol": symbol,
                        "mark_price": _decimal_string(mark),
                        "unrealized_pnl": _decimal_string(pnl),
                        "return_on_margin_pct": (
                            _decimal_string(return_on_margin_pct)
                            if return_on_margin_pct is not None
                            else None
                        ),
                    }
                )

            live_equity = realized_capital + total_unrealized
            realized_yield_pct = (
                realized_factor - Decimal("1")
            ) * Decimal("100")
            live_factor = realized_factor
            if realized_capital > 0:
                live_factor *= live_equity / realized_capital
            live_yield_pct = (
                live_factor - Decimal("1")
            ) * Decimal("100")

            return {
                "timestamp": as_of.isoformat(timespec="seconds"),
                "initial_capital": _decimal_string(initial_capital),
                "realized_capital": _decimal_string(realized_capital),
                "net_cash_flow": _decimal_string(net_cash_flow),
                "realized_yield_pct": _decimal_string(
                    realized_yield_pct
                ),
                "unrealized_pnl": _decimal_string(total_unrealized),
                "live_equity": _decimal_string(live_equity),
                "live_yield_pct": _decimal_string(live_yield_pct),
                "open_trade_count": len(active_trades),
                "priced_trade_count": sum(
                    mark["mark_price"] is not None
                    for mark in trade_marks
                ),
                "missing_symbols": sorted(missing_symbols),
                "trades": copy.deepcopy(trade_marks),
            }

    def mark_to_market(
        self,
        prices: dict[str, Any],
    ) -> dict[str, Any]:
        """Calculate current unrealized PnL using the historical-safe model."""
        return self.mark_to_market_at(_utc_now(), prices)

    def account_summary(self) -> dict[str, Any]:
        with self._lock:
            account = self._state["account"]
            initial_capital = _decimal(
                account["initial_capital"],
                "initial_capital",
            )
            realized_capital = self._realized_capital_decimal()
            open_stop_risk = self._open_stop_risk_decimal()
            sizing_capital = realized_capital - open_stop_risk
            realized_pnl = _decimal(
                account["realized_pnl"],
                "realized_pnl",
            )

            open_trades = [
                trade
                for trade in self._state["trades"]
                if trade.get("status") == "open"
            ]
            closed_trades = [
                trade
                for trade in self._state["trades"]
                if trade.get("status") == "closed"
            ]
            pending_trades = [
                trade
                for trade in self._state["trades"]
                if trade.get("status") == "pending"
            ]

            realized_return_pct = (
                self._realized_return_factor() - Decimal("1")
            ) * Decimal("100")
            transactions = self._state.get(
                "capital_transactions",
                [],
            )
            total_deposits = sum(
                (
                    _decimal(item["amount"], "amount")
                    for item in transactions
                    if item.get("kind") == "deposit"
                ),
                Decimal("0"),
            )
            total_withdrawals = sum(
                (
                    _decimal(item["amount"], "amount")
                    for item in transactions
                    if item.get("kind") == "withdrawal"
                ),
                Decimal("0"),
            )
            open_stop_risk_pct = (
                open_stop_risk / realized_capital * Decimal("100")
                if realized_capital > 0
                else None
            )

            return {
                "currency": account["currency"],
                "initial_capital": _decimal_string(initial_capital),
                "realized_capital": _decimal_string(realized_capital),
                "total_deposits": _decimal_string(total_deposits),
                "total_withdrawals": _decimal_string(
                    total_withdrawals
                ),
                "net_cash_flow": _decimal_string(
                    total_deposits - total_withdrawals
                ),
                "realized_pnl": _decimal_string(realized_pnl),
                "realized_return_pct": _decimal_string(
                    realized_return_pct
                ),
                "open_trade_count": len(open_trades),
                "pending_order_count": len(pending_trades),
                "closed_trade_count": len(closed_trades),
                "open_stop_risk": _decimal_string(open_stop_risk),
                "open_stop_risk_pct_of_realized_capital": (
                    _decimal_string(open_stop_risk_pct)
                    if open_stop_risk_pct is not None
                    else None
                ),
                "sizing_capital": _decimal_string(sizing_capital),
            }

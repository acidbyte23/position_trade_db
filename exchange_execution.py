from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any

from sqlalchemy import insert, select, update

from blofin_private import BloFinPrivateClient
from database import AppDatabase, exchange_orders
from exchange_credentials import ExchangeCredentialStore
from market_data_blofin import BloFinFuturesMarketData, FuturesInstrument


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _compact_symbol(symbol: str) -> str:
    return str(symbol or "").replace("-", "").replace("/", "").upper()


@dataclass(frozen=True)
class LiveOrderPreview:
    symbol: str
    inst_id: str
    trade_side: str
    order_side: str
    position_side: str
    margin_mode: str
    order_type: str
    reduce_only: bool
    base_quantity: Decimal
    contracts: Decimal
    effective_base_quantity: Decimal
    price: Decimal | None
    stop_loss: Decimal | None
    take_profit: Decimal | None
    leverage: Decimal
    contract_value: Decimal
    min_contracts: Decimal
    lot_contracts: Decimal


class ExchangeExecutionError(RuntimeError):
    pass


class ExchangeOrderStore:
    def __init__(self, database: AppDatabase) -> None:
        self.database = database

    def create_submitting(self, *, user_id: str, preview: LiveOrderPreview, client_order_id: str) -> str:
        local_id = uuid.uuid4().hex
        with self.database.begin() as connection:
            connection.execute(insert(exchange_orders).values(
                id=local_id,
                user_id=str(user_id),
                exchange="blofin",
                environment="live",
                client_order_id=client_order_id,
                exchange_order_id=None,
                symbol=preview.symbol,
                inst_id=preview.inst_id,
                trade_side=preview.trade_side,
                order_side=preview.order_side,
                position_side=preview.position_side,
                margin_mode=preview.margin_mode,
                order_type=preview.order_type,
                reduce_only=preview.reduce_only,
                base_quantity=preview.effective_base_quantity,
                contracts=preview.contracts,
                price=preview.price,
                stop_loss=preview.stop_loss,
                take_profit=preview.take_profit,
                leverage=preview.leverage,
                status="submitting",
                submitted_at=None,
                updated_at=_now(),
                raw_response=None,
                last_error=None,
            ))
        return local_id

    def mark_submitted(self, local_id: str, response: dict[str, Any]) -> None:
        with self.database.begin() as connection:
            connection.execute(update(exchange_orders).where(
                exchange_orders.c.id == str(local_id)
            ).values(
                exchange_order_id=str(response.get("orderId") or "") or None,
                status="submitted",
                submitted_at=_now(),
                updated_at=_now(),
                raw_response=response,
                last_error=None,
            ))

    def mark_failed(self, local_id: str, error: str) -> None:
        with self.database.begin() as connection:
            connection.execute(update(exchange_orders).where(
                exchange_orders.c.id == str(local_id)
            ).values(status="rejected", updated_at=_now(), last_error=str(error)[:2000]))


class BloFinExecutionService:
    def __init__(
        self,
        database: AppDatabase,
        credential_store: ExchangeCredentialStore,
        market: BloFinFuturesMarketData | None = None,
    ) -> None:
        self.database = database
        self.credential_store = credential_store
        self.market = market or BloFinFuturesMarketData()
        self.orders = ExchangeOrderStore(database)

    def _client(self, user_id: str) -> BloFinPrivateClient:
        if os.getenv("BLOFIN_LIVE_TRADING_SERVER_ENABLED", "0").strip() not in {"1", "true", "TRUE", "yes", "YES"}:
            raise ExchangeExecutionError(
                "Server-side BloFin LIVE trading is disabled. Set BLOFIN_LIVE_TRADING_SERVER_ENABLED=1 and restart the app."
            )
        credentials = self.credential_store.get_credentials(
            user_id=str(user_id), exchange="blofin", environment="live"
        )
        if credentials is None:
            raise ExchangeExecutionError("No BloFin LIVE credentials are saved.")
        if not credentials.trading_enabled:
            raise ExchangeExecutionError(
                "BloFin LIVE trading is disabled in Account settings."
            )
        if "TRADE" not in credentials.permissions:
            raise ExchangeExecutionError("The BloFin API key has no TRADE permission.")
        return BloFinPrivateClient(
            api_key=credentials.api_key,
            api_secret=credentials.api_secret,
            passphrase=credentials.passphrase,
            environment="live",
        )

    @staticmethod
    def _position_side(trade_side: str, position_mode: str) -> str:
        return trade_side if str(position_mode) == "long_short_mode" else "net"

    def preview_order(
        self,
        *,
        symbol: str,
        trade_side: str,
        position_mode: str,
        margin_mode: str,
        order_type: str,
        reduce_only: bool,
        base_quantity: Decimal | str,
        price: Decimal | str | None,
        stop_loss: Decimal | str | None,
        take_profit: Decimal | str | None,
        leverage: Decimal | str,
    ) -> LiveOrderPreview:
        side = str(trade_side).strip().lower()
        if side not in {"long", "short"}:
            raise ValueError("Trade side must be long or short.")
        instrument = self.market.instrument(symbol)
        requested_leverage = Decimal(str(leverage))
        if requested_leverage != requested_leverage.to_integral_value():
            raise ExchangeExecutionError(
                "BloFin live leverage must be a whole-number multiplier."
            )
        if (
            requested_leverage <= 0
            or requested_leverage > instrument.max_leverage
        ):
            raise ExchangeExecutionError(
                f"Leverage must be between 1 and BloFin maximum "
                f"{instrument.max_leverage}x for {instrument.inst_id}."
            )
        contracts = instrument.base_quantity_to_contracts(base_quantity)
        if contracts < instrument.min_size_contracts:
            raise ExchangeExecutionError(
                f"Calculated size is below BloFin minimum of {instrument.min_size_contracts} contracts."
            )
        effective_base = instrument.contracts_to_base_quantity(contracts)
        def aligned(value):
            if value in (None, ""):
                return None
            raw = Decimal(str(value))
            steps = (raw / instrument.tick_size).to_integral_value(rounding=ROUND_DOWN)
            return steps * instrument.tick_size
        price_value = aligned(price)
        stop_value = aligned(stop_loss)
        target_value = aligned(take_profit)
        return LiveOrderPreview(
            symbol=_compact_symbol(symbol), inst_id=instrument.inst_id,
            trade_side=side, order_side="buy" if side == "long" else "sell",
            position_side=self._position_side(side, position_mode),
            margin_mode=str(margin_mode), order_type=str(order_type),
            reduce_only=bool(reduce_only), base_quantity=Decimal(str(base_quantity)),
            contracts=contracts, effective_base_quantity=effective_base,
            price=price_value,
            stop_loss=stop_value, take_profit=target_value,
            leverage=requested_leverage, contract_value=instrument.contract_value,
            min_contracts=instrument.min_size_contracts,
            lot_contracts=instrument.lot_size_contracts,
        )

    def submit_order(
        self,
        *,
        user_id: str,
        preview: LiveOrderPreview,
        tp_trigger_price_type: str = "last",
        sl_trigger_price_type: str = "last",
    ) -> dict[str, Any]:
        client = self._client(user_id)
        client_order_id = ("pc" + uuid.uuid4().hex)[:32]
        local_id = self.orders.create_submitting(
            user_id=user_id, preview=preview, client_order_id=client_order_id
        )
        try:
            expected_mode = "long_short_mode" if preview.position_side in {"long", "short"} else "net_mode"
            actual_mode = client.position_mode()
            if actual_mode != expected_mode:
                raise ExchangeExecutionError(
                    f"BloFin account position mode is {actual_mode}, but the order is configured for {expected_mode}. Change the calculator mode or BloFin account mode first."
                )
            client.set_leverage(
                inst_id=preview.inst_id,
                leverage=preview.leverage,
                margin_mode=preview.margin_mode,
                position_side=preview.position_side,
            )
            response = client.place_order(
                inst_id=preview.inst_id,
                margin_mode=preview.margin_mode,
                position_side=preview.position_side,
                side=preview.order_side,
                order_type=preview.order_type,
                size=str(preview.contracts),
                price=preview.price,
                reduce_only=preview.reduce_only,
                client_order_id=client_order_id,
                take_profit=preview.take_profit,
                stop_loss=preview.stop_loss,
                tp_trigger_price_type=tp_trigger_price_type,
                sl_trigger_price_type=sl_trigger_price_type,
            )
            self.orders.mark_submitted(local_id, response)
            return {"local_id": local_id, "client_order_id": client_order_id, **response}
        except Exception as exc:
            self.orders.mark_failed(local_id, str(exc))
            raise

    def cancel_order(self, *, user_id: str, order_id: str, inst_id: str | None = None) -> dict[str, Any]:
        return self._client(user_id).cancel_order(order_id=order_id, inst_id=inst_id)

    def close_position(
        self,
        *,
        user_id: str,
        inst_id: str,
        margin_mode: str,
        position_side: str,
        trade_side: str,
        contracts: Decimal | str,
    ) -> dict[str, Any]:
        client = self._client(user_id)
        return client.close_position_market(
            inst_id=inst_id,
            margin_mode=margin_mode,
            position_side=position_side,
            side=trade_side,
            size=str(abs(Decimal(str(contracts)))),
            client_order_id=("pcclose" + uuid.uuid4().hex)[:32],
        )

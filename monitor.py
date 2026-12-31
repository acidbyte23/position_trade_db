from __future__ import annotations

import argparse
import asyncio
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Iterable

from market_data import BinanceSpotMarketData, Candle
from trade_manager import (
    TradeAlreadyClosedError,
    TradeDatabase,
    TradeNotPendingError,
)


def candle_exit(
    trade: dict,
    candle: Candle,
) -> tuple[Decimal, str] | None:
    entry = Decimal(trade["entry_price"])
    stop = Decimal(trade["stop_loss"])
    target = (
        Decimal(trade["take_profit"])
        if trade.get("take_profit")
        else None
    )
    side = trade["side"]

    stop_hit = (
        candle.low <= stop
        if side == "long"
        else candle.high >= stop
    )
    target_hit = bool(
        target is not None
        and (
            candle.high >= target
            if side == "long"
            else candle.low <= target
        )
    )

    # OHLC data cannot reveal intrabar order. If stop and target were both
    # touched in one candle, use the conservative stop-loss result.
    if stop_hit:
        return stop, "stop_loss"
    if target_hit and target is not None:
        return target, "take_profit"
    return None


def limit_order_touched(trade: dict, candle: Candle) -> bool:
    """Return whether a completed candle traded through the limit price."""
    limit_price = Decimal(
        str(trade.get("limit_price") or trade["entry_price"])
    )
    return (
        candle.low <= limit_price
        if trade["side"] == "long"
        else candle.high >= limit_price
    )


def market_limit_touched(trade: dict, market_price: Decimal) -> bool:
    """Return whether a live quote makes the pending limit marketable."""
    limit_price = Decimal(
        str(trade.get("limit_price") or trade["entry_price"])
    )
    return (
        market_price <= limit_price
        if trade["side"] == "long"
        else market_price >= limit_price
    )


def _iso_to_ms(value: str) -> int:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


class TradeMonitor:
    def __init__(
        self,
        db: TradeDatabase,
        market: BinanceSpotMarketData | None = None,
        logger: Callable[[str], None] = print,
    ) -> None:
        self.db = db
        self.market = market or BinanceSpotMarketData()
        self.logger = logger
        self.last_filled: list[dict] = []

    def _candles_for_trade(
        self,
        trade: dict,
        *,
        now_ms: int,
    ) -> tuple[Iterable[Candle], int, bool]:
        opened_ms = _iso_to_ms(trade["opened_at"])
        checkpoint = trade.get(
            "last_monitored_candle_close_time_ms"
        )

        # startTime is based on candle open time. Starting at the exact trade
        # timestamp naturally skips a partially elapsed candle which may
        # contain price movement from before the trade existed.
        start_ms = (
            int(checkpoint) + 1
            if checkpoint not in (None, "")
            else opened_ms
        )

        is_historical_backfill = (
            now_ms - start_ms >= 3 * 60_000
        )

        if hasattr(self.market, "iter_candles_between"):
            candles = self.market.iter_candles_between(
                trade["symbol"],
                "1m",
                start_time_ms=start_ms,
                end_time_ms=now_ms,
            )
        elif hasattr(self.market, "candles_between"):
            candles = self.market.candles_between(
                trade["symbol"],
                "1m",
                start_time_ms=start_ms,
                end_time_ms=now_ms,
            )
        else:
            # Backwards-compatible fallback for simple test/fake providers.
            candles = (
                candle
                for candle in self.market.candles(
                    trade["symbol"],
                    "1m",
                    limit=1000,
                )
                if candle.open_time_ms >= start_ms
                and candle.close_time_ms <= now_ms
            )

        return candles, start_ms, is_historical_backfill

    def check_once(
        self,
        *,
        now_ms: int | None = None,
    ) -> list[dict]:
        """
        Check all open trades against every unprocessed completed 1m candle.

        This is both the live monitor and the restart catch-up/backtest. If the
        application was offline for days, missed candles are paginated from
        Binance and replayed from oldest to newest.
        """
        closed: list[dict] = []
        filled: list[dict] = []
        self.last_filled = filled
        if now_ms is None:
            now_ms = int(
                datetime.now(timezone.utc).timestamp() * 1000
            )

        # Pending orders are replayed first. A fill becomes an open trade and
        # participates in the ordinary SL/TP pass below. The fill candle is
        # checkpointed because OHLC cannot reveal whether the order filled
        # before or after another level was touched within that candle.
        for trade in self.db.list_trades("pending"):
            latest_processed_close_ms: int | None = None
            try:
                candles, start_ms, is_backfill = self._candles_for_trade(
                    trade,
                    now_ms=now_ms,
                )
                for candle in candles:
                    if candle.close_time_ms > now_ms:
                        break
                    latest_processed_close_ms = candle.close_time_ms
                    if not limit_order_touched(trade, candle):
                        continue
                    source = (
                        "historical_1m_limit_fill"
                        if is_backfill
                        else "automatic_1m_limit_fill"
                    )
                    try:
                        filled_trade = self.db.fill_limit_order(
                            trade["id"],
                            filled_at=candle.close_time_iso,
                            fill_source=source,
                            fill_candle_open_time=candle.open_time_iso,
                            fill_candle_close_time=candle.close_time_iso,
                            monitor_checkpoint_ms=candle.close_time_ms,
                        )
                        filled.append(filled_trade)
                        self.logger(
                            f"Filled {trade['symbol']} limit order "
                            f"{trade['id'][:8]} at "
                            f"{filled_trade['entry_price']} on "
                            f"{candle.close_time_iso} ({source})"
                        )
                    except TradeNotPendingError:
                        pass
                    break
                else:
                    if latest_processed_close_ms is not None:
                        self.db.update_trade_monitor_checkpoint(
                            trade["id"],
                            latest_processed_close_ms,
                        )

                if (
                    latest_processed_close_ms is not None
                    and self.db.get_trade(trade["id"])["status"]
                    == "pending"
                ):
                    self.db.update_trade_monitor_checkpoint(
                        trade["id"],
                        latest_processed_close_ms,
                    )

                # Completed candles are authoritative for catch-up. If none
                # touched the order, a live quote also fills an already
                # marketable limit without waiting for the next minute close.
                if (
                    self.db.get_trade(trade["id"])["status"] == "pending"
                    and hasattr(self.market, "last_price")
                ):
                    try:
                        live_price = Decimal(
                            str(self.market.last_price(trade["symbol"]))
                        )
                        if market_limit_touched(trade, live_price):
                            filled_trade = self.db.fill_limit_order(
                                trade["id"],
                                fill_source="automatic_live_limit_fill",
                                monitor_checkpoint_ms=(
                                    latest_processed_close_ms
                                ),
                            )
                            filled.append(filled_trade)
                            self.logger(
                                f"Filled marketable {trade['symbol']} limit "
                                f"order {trade['id'][:8]} at "
                                f"{filled_trade['entry_price']} "
                                f"(live quote {live_price})"
                            )
                    except TradeNotPendingError:
                        pass
                    except Exception as exc:
                        self.logger(
                            f"Live limit check error for "
                            f"{trade['symbol']}: {exc}"
                        )

                if is_backfill and latest_processed_close_ms:
                    checked_minutes = max(
                        1,
                        (latest_processed_close_ms - start_ms) // 60_000,
                    )
                    self.logger(
                        f"Catch-up checked approximately {checked_minutes} "
                        f"minute candles for pending {trade['symbol']} "
                        f"{trade['id'][:8]}"
                    )
            except Exception as exc:
                self.logger(
                    f"Limit-order monitor error for "
                    f"{trade['symbol']}: {exc}"
                )

        for trade in self.db.list_trades("open"):
            latest_processed_close_ms: int | None = None

            try:
                candles, start_ms, is_backfill = (
                    self._candles_for_trade(
                        trade,
                        now_ms=now_ms,
                    )
                )

                for candle in candles:
                    if candle.close_time_ms > now_ms:
                        break

                    latest_processed_close_ms = (
                        candle.close_time_ms
                    )
                    result = candle_exit(trade, candle)
                    if result is None:
                        continue

                    exit_price, reason = result
                    source = (
                        "historical_1m_backfill"
                        if is_backfill
                        else "automatic_1m"
                    )

                    try:
                        closed_trade = self.db.close_trade(
                            trade["id"],
                            exit_price=str(exit_price),
                            close_reason=reason,
                            close_source=source,
                            closed_at=candle.close_time_iso,
                            trigger_candle_open_time=(
                                candle.open_time_iso
                            ),
                            trigger_candle_close_time=(
                                candle.close_time_iso
                            ),
                        )
                        closed.append(closed_trade)
                        self.logger(
                            f"Closed {trade['symbol']} "
                            f"{trade['id'][:8]} by {reason} at "
                            f"{exit_price} on "
                            f"{candle.close_time_iso} ({source})"
                        )
                    except TradeAlreadyClosedError:
                        pass
                    break
                else:
                    if latest_processed_close_ms is not None:
                        self.db.update_trade_monitor_checkpoint(
                            trade["id"],
                            latest_processed_close_ms,
                        )

                # A generator exits through break above when a trade closes;
                # only still-open trades receive a checkpoint.
                if (
                    latest_processed_close_ms is not None
                    and self.db.get_trade(trade["id"])["status"]
                    == "open"
                ):
                    self.db.update_trade_monitor_checkpoint(
                        trade["id"],
                        latest_processed_close_ms,
                    )

                if is_backfill and latest_processed_close_ms:
                    checked_minutes = max(
                        1,
                        (
                            latest_processed_close_ms
                            - start_ms
                        )
                        // 60_000,
                    )
                    self.logger(
                        f"Catch-up checked approximately "
                        f"{checked_minutes} minute candles for "
                        f"{trade['symbol']} {trade['id'][:8]}"
                    )

            except Exception as exc:
                self.logger(
                    f"Monitor error for {trade['symbol']}: {exc}"
                )

        return closed

    def run_forever(
        self,
        poll_seconds: float = 10.0,
    ) -> None:
        self.logger(
            "Monitoring and backfilling completed 1m candles "
            f"every {poll_seconds:g}s"
        )
        while True:
            self.check_once()
            time.sleep(poll_seconds)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the MariaDB-backed multi-user trade monitor."
    )
    parser.add_argument("--poll", type=float, default=10.0)
    args = parser.parse_args()

    from auth_store import AuthStore
    from database import AppDatabase
    from env_loader import load_env_file
    from multi_user_monitor import MultiUserMonitorService
    from shared_market_data import SharedMarketData
    from user_workspace import UserWorkspaceManager

    load_env_file()
    database = AppDatabase.from_environment()
    database.assert_schema_ready()
    auth = AuthStore(database)
    workspaces = UserWorkspaceManager(database)
    shared_market = SharedMarketData(BinanceSpotMarketData())
    service = MultiUserMonitorService(
        auth,
        workspaces,
        shared_market,
        poll_seconds=args.poll,
    )

    async def run_forever() -> None:
        print(
            f"Monitoring all initialized MariaDB accounts every "
            f"{args.poll:g}s",
            flush=True,
        )
        while True:
            await service.check_all_once()
            await asyncio.sleep(args.poll)

    asyncio.run(run_forever())


if __name__ == "__main__":
    main()

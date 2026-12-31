from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from trade_manager import TradeDatabase, _parse_utc_datetime


MINUTE_MS = 60_000


def _to_ms(value: Any) -> int:
    return int(_parse_utc_datetime(value).timestamp() * 1000)


def _minute_close_at_or_after(timestamp_ms: int) -> int:
    close_ms = (int(timestamp_ms) // MINUTE_MS) * MINUTE_MS + 59_999
    if close_ms < int(timestamp_ms):
        close_ms += MINUTE_MS
    return close_ms


def _minute_close_containing(timestamp_ms: int) -> int:
    return (int(timestamp_ms) // MINUTE_MS) * MINUTE_MS + 59_999


def _iso_from_ms(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(
        timestamp_ms / 1000,
        timezone.utc,
    ).isoformat(timespec="milliseconds")


def _bucket(value: Any) -> int:
    return _to_ms(value) // MINUTE_MS


@dataclass(frozen=True)
class PortfolioSyncResult:
    requested_points: int = 0
    written_points: int = 0
    skipped_missing_market: int = 0
    remaining_points: int = 0


class PortfolioHistoryService:
    """Reconstruct portfolio equity from ledger events and market candles.

    Portfolio samples are derived data. The account ledger and completed
    candles remain the source of truth, so browser presence never affects the
    graph and a restart can safely fill every missing minute again.
    """

    def __init__(
        self,
        market: Any,
        *,
        max_points_per_run: int = 2_000,
        logger: Callable[[str], None] = print,
    ) -> None:
        self.market = market
        self.max_points_per_run = max(1, int(max_points_per_run))
        self.logger = logger

    @staticmethod
    def _initial_row(db: TradeDatabase) -> dict[str, str]:
        first = db.portfolio_history()[0]
        return {
            "timestamp": str(first["timestamp"]),
            "live_equity": str(first["capital"]),
            "live_yield_pct": str(first["yield_pct"]),
            "unrealized_pnl": "0",
            "realized_capital": str(first["capital"]),
        }

    @staticmethod
    def _required_minutes(
        trades: list[dict[str, Any]],
        completed_until_ms: int,
    ) -> list[int]:
        required: set[int] = set()
        for trade in trades:
            if trade.get("status") in {
                "pending", "cancelled", "rejected"
            }:
                continue
            opened_ms = _to_ms(trade["opened_at"])
            start_close = _minute_close_at_or_after(opened_ms)
            closed_raw = trade.get("closed_at")
            interval_end = (
                min(_to_ms(closed_raw), completed_until_ms)
                if closed_raw not in (None, "")
                else completed_until_ms
            )
            if interval_end < opened_ms:
                continue

            # Include the minute containing a closure. At that sample the
            # historical calculation changes the position from unrealized to
            # realized, including manual closures that occur mid-minute.
            end_close = min(
                _minute_close_containing(interval_end),
                completed_until_ms,
            )
            current = start_close
            while current <= end_close:
                required.add(current)
                current += MINUTE_MS
        return sorted(required)

    @staticmethod
    def _trades_active_at(
        trades: list[dict[str, Any]],
        timestamp_ms: int,
    ) -> list[dict[str, Any]]:
        active: list[dict[str, Any]] = []
        for trade in trades:
            if trade.get("status") in {
                "pending", "cancelled", "rejected"
            }:
                continue
            if _to_ms(trade["opened_at"]) > timestamp_ms:
                continue
            closed_raw = trade.get("closed_at")
            if (
                closed_raw not in (None, "")
                and _to_ms(closed_raw) <= timestamp_ms
            ):
                continue
            active.append(trade)
        return active

    def _candle_prices(
        self,
        trades: list[dict[str, Any]],
        sample_times: list[int],
    ) -> dict[str, dict[int, Any]]:
        if not sample_times:
            return {}

        ranges: dict[str, tuple[int, int]] = {}
        wanted = set(sample_times)
        wanted_buckets = {item // MINUTE_MS for item in wanted}
        for timestamp_ms in sample_times:
            for trade in self._trades_active_at(trades, timestamp_ms):
                symbol = self.market.normalize_symbol(trade["symbol"])
                previous = ranges.get(symbol)
                if previous is None:
                    ranges[symbol] = (timestamp_ms, timestamp_ms)
                else:
                    ranges[symbol] = (
                        min(previous[0], timestamp_ms),
                        max(previous[1], timestamp_ms),
                    )

        result: dict[str, dict[int, Any]] = {}
        for symbol, (first_close, last_close) in ranges.items():
            start_open = (first_close // MINUTE_MS) * MINUTE_MS
            candles = self.market.candles_between(
                symbol,
                "1m",
                start_time_ms=start_open,
                end_time_ms=last_close,
            )
            result[symbol] = {
                candle.close_time_ms // MINUTE_MS: candle.close
                for candle in candles
                if candle.close_time_ms in wanted
                or candle.close_time_ms // MINUTE_MS
                in wanted_buckets
            }
        return result

    def sync_user(
        self,
        workspace: Any,
        *,
        completed_until_ms: int,
        force_timestamps: list[str] | None = None,
    ) -> PortfolioSyncResult:
        db: TradeDatabase = workspace.db
        refresh = getattr(db, "refresh", None)
        if callable(refresh):
            refresh()

        initial_row = self._initial_row(db)
        timestamp_loader = getattr(workspace.portfolio, "timestamps", None)
        if callable(timestamp_loader):
            snapshot_timestamps = list(timestamp_loader())
        else:
            snapshot_timestamps = [
                str(item["timestamp"])
                for item in workspace.portfolio.list()
            ]
        initial_timestamp = initial_row["timestamp"]
        if initial_timestamp not in snapshot_timestamps:
            workspace.portfolio.append(
                initial_row,
                timestamp=initial_timestamp,
                force=True,
            )
            snapshot_timestamps.append(initial_timestamp)

        trades = db.list_trades()
        required = self._required_minutes(trades, int(completed_until_ms))
        forced_buckets = {
            _minute_close_containing(_to_ms(timestamp)) // MINUTE_MS
            for timestamp in (force_timestamps or [])
        }
        existing_buckets = {
            _bucket(timestamp)
            for timestamp in snapshot_timestamps
            if timestamp != initial_timestamp
        }
        missing = [
            timestamp_ms
            for timestamp_ms in required
            if (
                timestamp_ms // MINUTE_MS not in existing_buckets
                or timestamp_ms // MINUTE_MS in forced_buckets
            )
        ]
        requested = len(missing)
        batch = missing[: self.max_points_per_run]
        prices_by_symbol = self._candle_prices(trades, batch)

        rows: list[dict[str, str]] = []
        skipped = 0
        for timestamp_ms in batch:
            active = self._trades_active_at(trades, timestamp_ms)
            prices: dict[str, Any] = {}
            for trade in active:
                normalized = self.market.normalize_symbol(trade["symbol"])
                price = prices_by_symbol.get(normalized, {}).get(
                    timestamp_ms // MINUTE_MS
                )
                if price is not None:
                    # TradeDatabase stores normalized user-facing symbols and
                    # performs its own case normalization.
                    prices[str(trade["symbol"])] = price

            timestamp = _iso_from_ms(timestamp_ms)
            summary = db.mark_to_market_at(timestamp, prices)
            if summary["missing_symbols"]:
                skipped += 1
                continue
            rows.append(
                {
                    "timestamp": timestamp,
                    "live_equity": str(summary["live_equity"]),
                    "live_yield_pct": str(summary["live_yield_pct"]),
                    "unrealized_pnl": str(summary["unrealized_pnl"]),
                    "realized_capital": str(summary["realized_capital"]),
                }
            )

        upsert_many = getattr(workspace.portfolio, "upsert_many", None)
        if callable(upsert_many):
            written = int(upsert_many(rows))
        else:
            written = 0
            for row in rows:
                if workspace.portfolio.append(
                    row,
                    timestamp=row["timestamp"],
                    force=True,
                ):
                    written += 1

        remaining = max(0, requested - len(batch)) + skipped
        return PortfolioSyncResult(
            requested_points=requested,
            written_points=written,
            skipped_missing_market=skipped,
            remaining_points=remaining,
        )

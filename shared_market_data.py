from __future__ import annotations

import copy
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Iterator, TypeVar

from market_data import (
    BinanceSpotMarketData,
    Candle,
    OrderBookSnapshot,
    Ticker24h,
)

T = TypeVar("T")


def _clone(value: T) -> T:
    """Return a safe caller-owned container while reusing immutable rows."""
    if isinstance(value, list):
        return list(value)  # type: ignore[return-value]
    if isinstance(value, dict):
        return dict(value)  # type: ignore[return-value]
    return copy.copy(value)


@dataclass
class _CacheEntry:
    value: Any
    expires_at: float
    stored_at: float


@dataclass
class _Flight:
    event: threading.Event = field(default_factory=threading.Event)
    value: Any = None
    error: BaseException | None = None


class _SingleFlightTTLCache:
    """
    Thread-safe TTL cache with request coalescing.

    The first caller performs the upstream request. Other callers requesting
    the same key wait for that result instead of issuing duplicate requests.
    """

    def __init__(self, maximum_entries: int = 4096) -> None:
        self.maximum_entries = max(128, int(maximum_entries))
        self._lock = threading.RLock()
        self._entries: OrderedDict[Any, _CacheEntry] = OrderedDict()
        self._flights: dict[Any, _Flight] = {}
        self.hits = 0
        self.misses = 0
        self.coalesced_waits = 0
        self.loads = 0

    def get_or_load(
        self,
        key: Any,
        *,
        ttl_seconds: float,
        loader: Callable[[], T],
    ) -> T:
        now = time.monotonic()
        owner = False

        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.expires_at > now:
                self.hits += 1
                self._entries.move_to_end(key)
                return _clone(entry.value)

            if entry is not None:
                self._entries.pop(key, None)

            flight = self._flights.get(key)
            if flight is None:
                flight = _Flight()
                self._flights[key] = flight
                self.misses += 1
                owner = True
            else:
                self.coalesced_waits += 1

        if not owner:
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            return _clone(flight.value)

        try:
            value = loader()
            stored_at = time.monotonic()
            with self._lock:
                self.loads += 1
                self._entries[key] = _CacheEntry(
                    value=value,
                    expires_at=stored_at + max(0.0, ttl_seconds),
                    stored_at=stored_at,
                )
                self._entries.move_to_end(key)
                while len(self._entries) > self.maximum_entries:
                    self._entries.popitem(last=False)
                flight.value = value
            return _clone(value)
        except BaseException as exc:
            with self._lock:
                flight.error = exc
            raise
        finally:
            with self._lock:
                self._flights.pop(key, None)
                flight.event.set()

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "hits": self.hits,
                "misses": self.misses,
                "coalesced_waits": self.coalesced_waits,
                "upstream_loads": self.loads,
                "entries": len(self._entries),
                "in_flight": len(self._flights),
            }


@dataclass
class _CandleRangeState:
    lock: threading.RLock = field(default_factory=threading.RLock)
    candles: dict[int, Candle] = field(default_factory=dict)
    covered: list[tuple[int, int]] = field(default_factory=list)
    last_access: float = field(default_factory=time.monotonic)


def _merge_intervals(
    intervals: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        previous_start, previous_end = merged[-1]
        if start <= previous_end + 1:
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return merged


def _missing_intervals(
    start: int,
    end: int,
    covered: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    if start > end:
        return []
    cursor = start
    missing: list[tuple[int, int]] = []
    for covered_start, covered_end in _merge_intervals(covered):
        if covered_end < cursor:
            continue
        if covered_start > end:
            break
        if covered_start > cursor:
            missing.append((cursor, min(end, covered_start - 1)))
        cursor = max(cursor, covered_end + 1)
        if cursor > end:
            break
    if cursor <= end:
        missing.append((cursor, end))
    return missing


class SharedMarketData:
    """
    Process-wide Binance market-data hub.

    All users share this one instance. Identical concurrent requests are
    coalesced and short-lived values are cached. Historical completed candles
    are cached by covered time range, allowing many user trade monitors to
    reuse one symbol fetch.

    This cache is process-local. Run one NiceGUI worker, or use an external
    shared cache/stream service when deploying multiple worker processes.
    """

    VALID_INTERVALS = BinanceSpotMarketData.VALID_INTERVALS

    def __init__(
        self,
        source: BinanceSpotMarketData | None = None,
        *,
        last_price_ttl: float | None = None,
        ticker_24h_ttl: float | None = None,
        candles_ttl: float | None = None,
        order_book_ttl: float | None = None,
    ) -> None:
        self.source = source or BinanceSpotMarketData()
        self.last_price_ttl = float(
            last_price_ttl
            if last_price_ttl is not None
            else os.getenv("MARKET_LAST_PRICE_TTL_SECONDS", "3")
        )
        self.ticker_24h_ttl = float(
            ticker_24h_ttl
            if ticker_24h_ttl is not None
            else os.getenv("MARKET_TICKER_24H_TTL_SECONDS", "15")
        )
        self.candles_ttl = float(
            candles_ttl
            if candles_ttl is not None
            else os.getenv("MARKET_CANDLES_TTL_SECONDS", "9")
        )
        self.order_book_ttl = float(
            order_book_ttl
            if order_book_ttl is not None
            else os.getenv("MARKET_ORDER_BOOK_TTL_SECONDS", "9")
        )

        self._cache = _SingleFlightTTLCache()
        self._range_states_lock = threading.RLock()
        self._range_states: dict[tuple[str, str], _CandleRangeState] = {}
        self._historical_upstream_calls = 0
        self._historical_cache_hits = 0

    @staticmethod
    def normalize_symbol(symbol: str) -> str:
        return BinanceSpotMarketData.normalize_symbol(symbol)

    def last_price(self, symbol: str) -> Decimal:
        normalized = self.normalize_symbol(symbol)
        return self._cache.get_or_load(
            ("last_price", normalized),
            ttl_seconds=self.last_price_ttl,
            loader=lambda: self.source.last_price(normalized),
        )

    def ticker_24h(self, symbol: str) -> Ticker24h:
        normalized = self.normalize_symbol(symbol)
        return self._cache.get_or_load(
            ("ticker_24h", normalized),
            ttl_seconds=self.ticker_24h_ttl,
            loader=lambda: self.source.ticker_24h(normalized),
        )

    def ticker_24h_many(
        self,
        symbols: list[str] | tuple[str, ...],
    ) -> dict[str, Ticker24h]:
        normalized: list[str] = []
        for symbol in symbols:
            item = self.normalize_symbol(symbol)
            if item and item not in normalized:
                normalized.append(item)
        if len(normalized) > 20:
            raise ValueError("A watchlist can contain at most 20 symbols.")

        # Per-symbol caching guarantees that overlapping watchlists reuse the
        # same upstream snapshot even when their complete symbol sets differ.
        results: dict[str, Ticker24h] = {}
        for symbol in normalized:
            try:
                results[symbol] = self.ticker_24h(symbol)
            except Exception:
                continue
        return results

    def order_book(
        self,
        symbol: str,
        limit: int = 1000,
    ) -> OrderBookSnapshot:
        normalized = self.normalize_symbol(symbol)
        return self._cache.get_or_load(
            ("order_book", normalized, int(limit)),
            ttl_seconds=self.order_book_ttl,
            loader=lambda: self.source.order_book(normalized, limit=limit),
        )

    def candles(
        self,
        symbol: str,
        interval: str,
        limit: int = 300,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> list[Candle]:
        normalized = self.normalize_symbol(symbol)

        if start_time_ms is not None and end_time_ms is not None:
            candles = self.candles_between(
                normalized,
                interval,
                start_time_ms=start_time_ms,
                end_time_ms=end_time_ms,
            )
            return candles[:limit]

        key = (
            "candles",
            normalized,
            interval,
            int(limit),
            start_time_ms,
            end_time_ms,
        )
        return self._cache.get_or_load(
            key,
            ttl_seconds=self.candles_ttl,
            loader=lambda: self.source.candles(
                normalized,
                interval,
                limit=limit,
                start_time_ms=start_time_ms,
                end_time_ms=end_time_ms,
            ),
        )

    def _range_state(
        self,
        symbol: str,
        interval: str,
    ) -> _CandleRangeState:
        key = (symbol, interval)
        with self._range_states_lock:
            return self._range_states.setdefault(key, _CandleRangeState())

    def candles_between(
        self,
        symbol: str,
        interval: str,
        *,
        start_time_ms: int,
        end_time_ms: int,
    ) -> list[Candle]:
        normalized = self.normalize_symbol(symbol)
        start = int(start_time_ms)
        end = int(end_time_ms)
        if start > end:
            return []

        state = self._range_state(normalized, interval)
        with state.lock:
            state.last_access = time.monotonic()
            missing = _missing_intervals(start, end, state.covered)
            if not missing:
                self._historical_cache_hits += 1

            for missing_start, missing_end in missing:
                self._historical_upstream_calls += 1
                fetched = list(
                    self.source.iter_candles_between(
                        normalized,
                        interval,
                        start_time_ms=missing_start,
                        end_time_ms=missing_end,
                    )
                )
                for candle in fetched:
                    state.candles[candle.open_time_ms] = candle
                # Mark the full requested segment covered, including empty
                # portions, so concurrent user monitors do not re-request it.
                state.covered = _merge_intervals(
                    state.covered + [(missing_start, missing_end)]
                )

            return [
                candle
                for _, candle in sorted(state.candles.items())
                if candle.open_time_ms >= start
                and candle.close_time_ms <= end
            ]

    def iter_candles_between(
        self,
        symbol: str,
        interval: str,
        *,
        start_time_ms: int,
        end_time_ms: int,
    ) -> Iterator[Candle]:
        return iter(
            self.candles_between(
                symbol,
                interval,
                start_time_ms=start_time_ms,
                end_time_ms=end_time_ms,
            )
        )

    def prefetch_candles_between(
        self,
        symbol: str,
        interval: str,
        *,
        start_time_ms: int,
        end_time_ms: int,
    ) -> int:
        return len(
            self.candles_between(
                symbol,
                interval,
                start_time_ms=start_time_ms,
                end_time_ms=end_time_ms,
            )
        )

    def cache_stats(self) -> dict[str, Any]:
        stats: dict[str, Any] = self._cache.stats()
        with self._range_states_lock:
            stats.update(
                {
                    "historical_symbols": len(self._range_states),
                    "historical_upstream_calls": self._historical_upstream_calls,
                    "historical_cache_hits": self._historical_cache_hits,
                    "timestamp": datetime.now(timezone.utc).isoformat(
                        timespec="seconds"
                    ),
                }
            )
        return stats

    def clear_transient_cache(self) -> None:
        self._cache.clear()

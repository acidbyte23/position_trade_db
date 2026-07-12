import concurrent.futures
import threading
import time
import unittest
from decimal import Decimal

from market_data import Candle, OrderBookSnapshot, Ticker24h
from shared_market_data import SharedMarketData


class FakeSource:
    VALID_INTERVALS = {"1m", "5m"}

    def __init__(self):
        self.lock = threading.Lock()
        self.last_price_calls = 0
        self.candle_calls = 0
        self.order_book_calls = 0
        self.ticker_calls = 0
        self.range_calls = 0

    @staticmethod
    def normalize_symbol(symbol):
        return symbol.replace("/", "").replace("-", "").upper()

    def last_price(self, symbol):
        with self.lock:
            self.last_price_calls += 1
        time.sleep(0.03)
        return Decimal("100")

    def ticker_24h(self, symbol):
        with self.lock:
            self.ticker_calls += 1
        time.sleep(0.01)
        return Ticker24h(
            symbol=symbol,
            last_price=Decimal("100"),
            price_change=Decimal("1"),
            price_change_pct=Decimal("1"),
            open_price=Decimal("99"),
            high_price=Decimal("101"),
            low_price=Decimal("98"),
            base_volume=Decimal("10"),
            quote_volume=Decimal("1000"),
            close_time_ms=1000,
        )

    def order_book(self, symbol, limit=1000):
        with self.lock:
            self.order_book_calls += 1
        time.sleep(0.02)
        return OrderBookSnapshot(
            last_update_id=1,
            bids=((Decimal("99"), Decimal("1")),),
            asks=((Decimal("101"), Decimal("1")),),
            fetched_at_iso="2026-01-01T00:00:00+00:00",
        )

    def candles(
        self,
        symbol,
        interval,
        limit=300,
        *,
        start_time_ms=None,
        end_time_ms=None,
    ):
        with self.lock:
            self.candle_calls += 1
        time.sleep(0.02)
        return [self._candle(0)]

    def iter_candles_between(
        self,
        symbol,
        interval,
        *,
        start_time_ms,
        end_time_ms,
    ):
        with self.lock:
            self.range_calls += 1
        time.sleep(0.02)
        minute = (start_time_ms // 60_000) * 60_000
        while minute + 59_999 <= end_time_ms:
            if minute >= start_time_ms:
                yield self._candle(minute)
            minute += 60_000

    @staticmethod
    def _candle(open_ms):
        return Candle(
            open_time_ms=open_ms,
            close_time_ms=open_ms + 59_999,
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=Decimal("1"),
        )


class SharedMarketDataTests(unittest.TestCase):
    def test_one_upstream_price_call_for_many_users(self):
        source = FakeSource()
        market = SharedMarketData(
            source,
            last_price_ttl=30,
        )

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=20
        ) as executor:
            values = list(
                executor.map(
                    lambda _: market.last_price("BTCUSDT"),
                    range(100),
                )
            )

        self.assertEqual(values, [Decimal("100")] * 100)
        self.assertEqual(source.last_price_calls, 1)
        self.assertGreater(
            market.cache_stats()["coalesced_waits"],
            0,
        )

    def test_current_candles_and_order_book_are_shared(self):
        source = FakeSource()
        market = SharedMarketData(
            source,
            candles_ttl=30,
            order_book_ttl=30,
        )

        for _ in range(20):
            market.candles("BTCUSDT", "5m", limit=300)
            market.order_book("BTCUSDT", limit=1000)

        self.assertEqual(source.candle_calls, 1)
        self.assertEqual(source.order_book_calls, 1)

    def test_overlapping_watchlists_cache_per_ticker(self):
        source = FakeSource()
        market = SharedMarketData(
            source,
            ticker_24h_ttl=30,
        )

        first = market.ticker_24h_many(
            ["BTCUSDT", "ETHUSDT"]
        )
        second = market.ticker_24h_many(
            ["BTCUSDT", "SOLUSDT"]
        )

        self.assertEqual(set(first), {"BTCUSDT", "ETHUSDT"})
        self.assertEqual(set(second), {"BTCUSDT", "SOLUSDT"})
        self.assertEqual(source.ticker_calls, 3)

    def test_historical_range_is_reused_for_many_users(self):
        source = FakeSource()
        market = SharedMarketData(source)

        market.prefetch_candles_between(
            "BTCUSDT",
            "1m",
            start_time_ms=0,
            end_time_ms=299_999,
        )
        for start in (0, 60_000, 120_000, 180_000):
            rows = market.candles_between(
                "BTCUSDT",
                "1m",
                start_time_ms=start,
                end_time_ms=299_999,
            )
            self.assertTrue(rows)

        self.assertEqual(source.range_calls, 1)

    def test_different_symbols_have_independent_requests(self):
        source = FakeSource()
        market = SharedMarketData(source, last_price_ttl=30)

        market.last_price("BTCUSDT")
        market.last_price("ETHUSDT")
        market.last_price("BTCUSDT")

        self.assertEqual(source.last_price_calls, 2)


if __name__ == "__main__":
    unittest.main()

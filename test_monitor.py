import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from market_data import Candle
from monitor import TradeMonitor, candle_exit
from trade_manager import TradeDatabase


def candle_at(
    minute_open_ms: int,
    *,
    low: str = "98",
    high: str = "102",
    close: str = "101",
) -> Candle:
    return Candle(
        open_time_ms=minute_open_ms,
        close_time_ms=minute_open_ms + 59_999,
        open=Decimal("100"),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        volume=Decimal("1"),
    )


class FakeHistoricalMarket:
    def __init__(self, candles):
        self._candles = sorted(
            candles,
            key=lambda item: item.open_time_ms,
        )
        self.requests = []

    def iter_candles_between(
        self,
        symbol,
        interval,
        *,
        start_time_ms,
        end_time_ms,
    ):
        self.requests.append(
            (symbol, interval, start_time_ms, end_time_ms)
        )
        for item in self._candles:
            if (
                item.open_time_ms >= start_time_ms
                and item.close_time_ms <= end_time_ms
            ):
                yield item


class MonitorTests(unittest.TestCase):
    def test_long_stop(self):
        trade = {
            "side": "long",
            "entry_price": "100",
            "stop_loss": "99",
            "take_profit": "103",
        }
        candle = candle_at(
            1_700_000_000_000,
            low="98",
            high="102",
        )
        self.assertEqual(
            candle_exit(trade, candle),
            (Decimal("99"), "stop_loss"),
        )

    def test_long_target(self):
        trade = {
            "side": "long",
            "entry_price": "100",
            "stop_loss": "99",
            "take_profit": "103",
        }
        candle = candle_at(
            1_700_000_000_000,
            low="100",
            high="104",
        )
        self.assertEqual(
            candle_exit(trade, candle),
            (Decimal("103"), "take_profit"),
        )

    def test_stop_wins_ambiguous_candle(self):
        trade = {
            "side": "long",
            "entry_price": "100",
            "stop_loss": "99",
            "take_profit": "103",
        }
        candle = candle_at(
            1_700_000_000_000,
            low="98",
            high="104",
        )
        self.assertEqual(
            candle_exit(trade, candle),
            (Decimal("99"), "stop_loss"),
        )

    def create_trade(
        self,
        db: TradeDatabase,
        *,
        opened_at: str,
    ) -> dict:
        trade = db.open_trade(
            symbol="BTCUSDT",
            side="long",
            entry_price="100",
            stop_loss="99",
            take_profit="103",
            max_loss_pct="1",
        )
        db._state["trades"][0]["opened_at"] = opened_at
        db._save()
        return trade

    def test_historical_backfill_closes_at_first_trigger(self):
        with tempfile.TemporaryDirectory() as temp:
            db = TradeDatabase(
                Path(temp) / "db.json",
                initial_capital="10000",
            )
            opened = datetime(
                2020, 1, 1, 0, 0,
                tzinfo=timezone.utc,
            )
            trade = self.create_trade(
                db,
                opened_at=opened.isoformat(),
            )
            base = int(opened.timestamp() * 1000)
            candles = [
                candle_at(
                    base + 60_000,
                    low="100",
                    high="102",
                ),
                candle_at(
                    base + 120_000,
                    low="100",
                    high="104",
                ),
                candle_at(
                    base + 180_000,
                    low="98",
                    high="102",
                ),
            ]
            market = FakeHistoricalMarket(candles)

            closed = TradeMonitor(
                db,
                market,
                logger=lambda _: None,
            ).check_once()

            self.assertEqual(len(closed), 1)
            result = db.get_trade(trade["id"])
            self.assertEqual(result["status"], "closed")
            self.assertEqual(
                result["close_reason"],
                "take_profit",
            )
            self.assertEqual(
                result["close_source"],
                "historical_1m_backfill",
            )
            self.assertEqual(
                result["closed_at"],
                candles[1].close_time_iso,
            )
            self.assertEqual(
                result["trigger_candle_close_time"],
                candles[1].close_time_iso,
            )
            self.assertIsNotNone(result["detected_at"])

    def test_no_trigger_persists_checkpoint(self):
        with tempfile.TemporaryDirectory() as temp:
            db = TradeDatabase(
                Path(temp) / "db.json",
                initial_capital="10000",
            )
            opened = datetime(
                2020, 1, 1, 0, 0,
                tzinfo=timezone.utc,
            )
            trade = self.create_trade(
                db,
                opened_at=opened.isoformat(),
            )
            base = int(opened.timestamp() * 1000)
            candles = [
                candle_at(
                    base + 60_000,
                    low="99.5",
                    high="102",
                ),
                candle_at(
                    base + 120_000,
                    low="99.2",
                    high="102.5",
                ),
            ]
            market = FakeHistoricalMarket(candles)
            monitor = TradeMonitor(
                db,
                market,
                logger=lambda _: None,
            )

            closed = monitor.check_once()

            self.assertEqual(closed, [])
            result = db.get_trade(trade["id"])
            self.assertEqual(result["status"], "open")
            self.assertEqual(
                result[
                    "last_monitored_candle_close_time_ms"
                ],
                candles[-1].close_time_ms,
            )

            # A second run begins after the saved checkpoint rather than at
            # the original trade-open timestamp.
            monitor.check_once()
            self.assertGreaterEqual(
                market.requests[-1][2],
                candles[-1].close_time_ms + 1,
            )

    def test_partial_opening_candle_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as temp:
            db = TradeDatabase(
                Path(temp) / "db.json",
                initial_capital="10000",
            )
            minute_open = datetime(
                2020, 1, 1, 0, 0,
                tzinfo=timezone.utc,
            )
            opened_mid_candle = minute_open.replace(
                second=30,
            )
            trade = self.create_trade(
                db,
                opened_at=opened_mid_candle.isoformat(),
            )
            base = int(minute_open.timestamp() * 1000)
            market = FakeHistoricalMarket(
                [
                    candle_at(
                        base,
                        low="98",
                        high="102",
                    ),
                    candle_at(
                        base + 60_000,
                        low="100",
                        high="102",
                    ),
                ]
            )

            closed = TradeMonitor(
                db,
                market,
                logger=lambda _: None,
            ).check_once()

            self.assertEqual(closed, [])
            self.assertEqual(
                db.get_trade(trade["id"])["status"],
                "open",
            )


if __name__ == "__main__":
    unittest.main()

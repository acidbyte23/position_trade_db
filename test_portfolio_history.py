import tempfile
import unittest
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from portfolio_history import PortfolioHistoryService
from portfolio_store import PortfolioSnapshotStore
from trade_manager import TradeDatabase


@dataclass(frozen=True)
class FakeCandle:
    open_time_ms: int
    close_time_ms: int
    close: Decimal


class FakeHistoricalMarket:
    @staticmethod
    def normalize_symbol(symbol):
        return str(symbol).replace("-", "").replace("/", "").upper()

    def candles_between(
        self,
        symbol,
        interval,
        *,
        start_time_ms,
        end_time_ms,
    ):
        rows = []
        open_ms = (start_time_ms // 60_000) * 60_000
        while open_ms + 59_999 <= end_time_ms:
            rows.append(
                FakeCandle(
                    open_time_ms=open_ms,
                    close_time_ms=open_ms + 59_999,
                    close=Decimal("101")
                    + Decimal(open_ms // 60_000),
                )
            )
            open_ms += 60_000
        return rows


class PortfolioHistoryServiceTests(unittest.TestCase):
    def test_offline_minutes_are_reconstructed_and_restart_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            db = TradeDatabase(
                Path(temp) / "trades.json",
                initial_capital="1000",
            )
            db._state["created_at"] = "1970-01-01T00:00:00+00:00"
            trade = db.open_trade(
                symbol="BTCUSDT",
                side="long",
                entry_price="100",
                stop_loss="99",
                max_loss_pct="1",
            )
            db._state["trades"][0]["opened_at"] = (
                "1970-01-01T00:00:10+00:00"
            )
            db._save()
            workspace = SimpleNamespace(
                db=db,
                portfolio=PortfolioSnapshotStore(
                    Path(temp) / "portfolio.json",
                    minimum_interval_seconds=0,
                ),
            )
            service = PortfolioHistoryService(
                FakeHistoricalMarket(),
                max_points_per_run=100,
                logger=lambda _: None,
            )

            first = service.sync_user(
                workspace,
                completed_until_ms=179_999,
            )
            second = service.sync_user(
                workspace,
                completed_until_ms=179_999,
            )

            rows = workspace.portfolio.list()
            self.assertEqual(first.written_points, 3)
            self.assertEqual(second.written_points, 0)
            self.assertEqual(len(rows), 4)  # initial + three closed minutes
            self.assertEqual(rows[0]["live_equity"], "1000")
            self.assertGreater(
                Decimal(rows[-1]["live_equity"]),
                Decimal("1000"),
            )
            self.assertEqual(db.get_trade(trade["id"])["status"], "open")

    def test_closure_minute_changes_unrealized_into_realized(self):
        with tempfile.TemporaryDirectory() as temp:
            db = TradeDatabase(
                Path(temp) / "trades.json",
                initial_capital="1000",
            )
            db._state["created_at"] = "1970-01-01T00:00:00+00:00"
            trade = db.open_trade(
                symbol="BTCUSDT",
                side="long",
                entry_price="100",
                stop_loss="99",
                max_loss_pct="1",
            )
            db._state["trades"][0]["opened_at"] = (
                "1970-01-01T00:00:10+00:00"
            )
            db._save()
            db.close_trade(
                trade["id"],
                exit_price="103",
                closed_at="1970-01-01T00:01:59.999000+00:00",
            )
            portfolio = PortfolioSnapshotStore(
                Path(temp) / "portfolio.json",
                minimum_interval_seconds=0,
            )
            # Simulate a point written before delayed SL/TP detection. The
            # monitor must force-repair the closure minute after it resolves.
            portfolio.append(
                {
                    "live_equity": "1005",
                    "live_yield_pct": "0.5",
                    "unrealized_pnl": "5",
                    "realized_capital": "1000",
                },
                timestamp="1970-01-01T00:01:59+00:00",
                force=True,
            )
            workspace = SimpleNamespace(
                db=db,
                portfolio=portfolio,
            )
            service = PortfolioHistoryService(
                FakeHistoricalMarket(),
                max_points_per_run=100,
                logger=lambda _: None,
            )

            service.sync_user(
                workspace,
                completed_until_ms=119_999,
                force_timestamps=[
                    "1970-01-01T00:01:59.999000+00:00"
                ],
            )
            rows = workspace.portfolio.list()

            self.assertGreater(Decimal(rows[-2]["unrealized_pnl"]), 0)
            self.assertEqual(Decimal(rows[-1]["unrealized_pnl"]), 0)
            self.assertGreater(
                Decimal(rows[-1]["realized_capital"]),
                Decimal("1000"),
            )


if __name__ == "__main__":
    unittest.main()

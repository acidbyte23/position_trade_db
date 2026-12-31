import tempfile
import unittest
from pathlib import Path

from portfolio_store import PortfolioSnapshotStore


class PortfolioSnapshotStoreTests(unittest.TestCase):
    def test_snapshot_persists_and_throttles(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "snapshots.json"
            store = PortfolioSnapshotStore(
                path,
                minimum_interval_seconds=60,
            )
            summary = {
                "live_equity": "101",
                "live_yield_pct": "1",
                "unrealized_pnl": "1",
                "realized_capital": "100",
            }
            self.assertTrue(
                store.append(
                    summary,
                    timestamp="2026-01-01T00:00:00+00:00",
                )
            )
            self.assertFalse(
                store.append(
                    summary,
                    timestamp="2026-01-01T00:00:10+00:00",
                )
            )
            self.assertEqual(
                len(PortfolioSnapshotStore(path).list()),
                1,
            )

    def test_force_records_cashflow_event(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = PortfolioSnapshotStore(
                Path(temp) / "snapshots.json",
                minimum_interval_seconds=60,
            )
            summary = {
                "live_equity": "100",
                "live_yield_pct": "0",
                "unrealized_pnl": "0",
                "realized_capital": "100",
            }
            store.append(
                summary,
                timestamp="2026-01-01T00:00:00+00:00",
            )
            self.assertTrue(
                store.append(
                    summary,
                    timestamp="2026-01-01T00:00:10+00:00",
                    force=True,
                )
            )
            self.assertEqual(len(store.list()), 2)

    def test_delete_from_removes_affected_samples(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = PortfolioSnapshotStore(
                Path(temp) / "snapshots.json",
                minimum_interval_seconds=0,
            )
            summary = {
                "live_equity": "100",
                "live_yield_pct": "0",
                "unrealized_pnl": "0",
                "realized_capital": "100",
            }
            for day in (1, 2, 3):
                store.append(
                    summary,
                    timestamp=(
                        f"2026-01-0{day}T00:00:00+00:00"
                    ),
                    force=True,
                )
            self.assertEqual(
                store.delete_from(
                    "2026-01-02T00:00:00+00:00"
                ),
                2,
            )
            self.assertEqual(len(store.list()), 1)


if __name__ == "__main__":
    unittest.main()

import unittest
from decimal import Decimal

from auth_store import AuthStore
from database import AppDatabase
from mariadb_stores import (
    MariaDBDashboardSettings,
    MariaDBPortfolioSnapshotStore,
    MariaDBTradeDatabase,
)


class MariaDBStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database = AppDatabase.sqlite()
        self.user = AuthStore(self.database).ensure_user(
            "sql@example.com"
        )

    def tearDown(self) -> None:
        self.database.dispose()

    def test_trade_state_survives_repository_recreation(self) -> None:
        first = MariaDBTradeDatabase(
            self.database,
            self.user.id,
            initial_capital="1000",
            currency="USDT",
        )
        first.open_trade(
            symbol="BTCUSDT",
            side="long",
            entry_price="100",
            stop_loss="99",
            max_loss_pct="1",
        )

        reloaded = MariaDBTradeDatabase(
            self.database,
            self.user.id,
        )
        self.assertEqual(len(reloaded.list_trades("open")), 1)
        self.assertEqual(
            Decimal(reloaded.account_summary()["initial_capital"]),
            Decimal("1000"),
        )

    def test_execution_mode_is_isolated_per_user(self) -> None:
        other = AuthStore(self.database).ensure_user("other@example.com")
        first_settings = MariaDBDashboardSettings(
            self.database,
            self.user.id,
        )
        other_settings = MariaDBDashboardSettings(
            self.database,
            other.id,
        )
        first_settings.update(execution_mode="blofin_live")
        other_settings.update(execution_mode="paper")

        self.assertEqual(
            MariaDBDashboardSettings(
                self.database,
                self.user.id,
            ).load()["execution_mode"],
            "blofin_live",
        )
        self.assertEqual(
            MariaDBDashboardSettings(
                self.database,
                other.id,
            ).load()["execution_mode"],
            "paper",
        )


    def test_trade_correction_survives_repository_recreation(self) -> None:
        first = MariaDBTradeDatabase(
            self.database,
            self.user.id,
            initial_capital="1000",
            currency="USDT",
        )
        trade = first.open_trade(
            symbol="BTCUSDT",
            side="long",
            entry_price="100",
            stop_loss="99",
            max_loss_pct="1",
        )
        first.edit_open_trade(
            trade["id"],
            entry_price="101",
            stop_loss="99",
            edit_reason="SQL persistence test",
        )

        reloaded = MariaDBTradeDatabase(
            self.database,
            self.user.id,
        )
        corrected = reloaded.get_trade(trade["id"])
        self.assertEqual(
            Decimal(corrected["entry_price"]),
            Decimal("101"),
        )
        self.assertEqual(
            corrected["metadata"]["edit_history"][-1]["reason"],
            "SQL persistence test",
        )

    def test_settings_are_isolated_by_user(self) -> None:
        second = AuthStore(self.database).ensure_user(
            "other@example.com"
        )
        first_settings = MariaDBDashboardSettings(
            self.database,
            self.user.id,
        )
        second_settings = MariaDBDashboardSettings(
            self.database,
            second.id,
        )
        first_settings.update(symbol="ETHUSDT")
        self.assertEqual(first_settings.load()["symbol"], "ETHUSDT")
        self.assertEqual(second_settings.load()["symbol"], "BTCUSDT")

    def test_portfolio_samples_are_persistent(self) -> None:
        store = MariaDBPortfolioSnapshotStore(
            self.database,
            self.user.id,
            minimum_interval_seconds=0,
        )
        store.append(
            {
                "live_equity": "1010",
                "live_yield_pct": "1",
                "unrealized_pnl": "10",
                "realized_capital": "1000",
            },
            timestamp="2026-01-01T00:00:00+00:00",
        )
        reloaded = MariaDBPortfolioSnapshotStore(
            self.database,
            self.user.id,
        )
        self.assertEqual(len(reloaded.list()), 1)
        self.assertEqual(reloaded.list()[0]["live_equity"], "1010")

    def test_trade_and_cashflow_deletions_persist(self) -> None:
        store = MariaDBTradeDatabase(
            self.database,
            self.user.id,
            initial_capital="1000",
        )
        trade = store.open_trade(
            symbol="BTCUSDT",
            side="long",
            entry_price="100",
            stop_loss="99",
            max_loss_pct="1",
            leverage="2",
        )
        deposit = store.adjust_capital(
            kind="deposit",
            amount="100",
        )
        store.delete_trade(trade["id"])
        store.delete_capital_transaction(deposit["id"])

        reloaded = MariaDBTradeDatabase(self.database, self.user.id)
        self.assertEqual(reloaded.list_trades(), [])
        self.assertEqual(reloaded.list_capital_transactions(), [])
        self.assertEqual(
            Decimal(reloaded.account_summary()["realized_capital"]),
            Decimal("1000"),
        )

    def test_mariadb_portfolio_delete_from(self) -> None:
        store = MariaDBPortfolioSnapshotStore(
            self.database,
            self.user.id,
            minimum_interval_seconds=0,
        )
        summary = {
            "live_equity": "1000",
            "live_yield_pct": "0",
            "unrealized_pnl": "0",
            "realized_capital": "1000",
        }
        store.append(
            summary,
            timestamp="2026-01-01T00:00:00+00:00",
            force=True,
        )
        store.append(
            summary,
            timestamp="2026-01-02T00:00:00+00:00",
            force=True,
        )
        removed = store.delete_from(
            "2026-01-02T00:00:00+00:00"
        )
        self.assertEqual(removed, 1)
        self.assertEqual(len(store.list()), 1)

    def test_bulk_upsert_is_idempotent_and_does_not_trim_history(self) -> None:
        store = MariaDBPortfolioSnapshotStore(
            self.database,
            self.user.id,
            minimum_interval_seconds=0,
            maximum_points=100,
        )
        rows = [
            {
                "timestamp": f"2026-01-01T00:{minute:02d}:00+00:00",
                "live_equity": str(1000 + minute),
                "live_yield_pct": str(minute),
                "unrealized_pnl": str(minute),
                "realized_capital": "1000",
            }
            for minute in range(60)
        ] + [
            {
                "timestamp": f"2026-01-01T01:{minute:02d}:00+00:00",
                "live_equity": str(1060 + minute),
                "live_yield_pct": str(60 + minute),
                "unrealized_pnl": str(60 + minute),
                "realized_capital": "1000",
            }
            for minute in range(60)
        ]

        self.assertEqual(store.upsert_many(rows), 120)
        rows[-1]["live_equity"] = "9999"
        self.assertEqual(store.upsert_many(rows[-1:]), 1)
        self.assertEqual(len(store.list()), 120)
        self.assertEqual(store.list()[-1]["live_equity"], "9999")


if __name__ == "__main__":
    unittest.main()

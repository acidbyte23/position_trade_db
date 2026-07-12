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


if __name__ == "__main__":
    unittest.main()

import tempfile
import unittest
from pathlib import Path

from auth_store import AuthStore
from database import AppDatabase
from user_workspace import UserWorkspaceManager, WorkspaceNotInitializedError


class UserWorkspaceTests(unittest.TestCase):
    def test_each_user_has_isolated_mariadb_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            database = AppDatabase.sqlite(Path(temp) / "app.sqlite3")
            auth = AuthStore(database)
            first_user = auth.ensure_user("one@example.com")
            second_user = auth.ensure_user("two@example.com")
            manager = UserWorkspaceManager(database, initial_capital="100")

            first = manager.initialize(
                first_user.id,
                first_user.email,
                starting_capital="100",
            )
            second = manager.initialize(
                second_user.id,
                second_user.email,
                starting_capital="250",
            )

            first.db.open_trade(
                symbol="BTCUSDT",
                side="long",
                entry_price="100",
                stop_loss="99",
                max_loss_pct="1",
            )
            first.settings.update(symbol="ETHUSDT")

            self.assertEqual(len(first.db.list_trades()), 1)
            self.assertEqual(second.db.list_trades(), [])
            self.assertEqual(first.settings.load()["symbol"], "ETHUSDT")
            self.assertEqual(second.settings.load()["symbol"], "BTCUSDT")

            # Re-open through a new manager to prove persistence and isolation.
            fresh = UserWorkspaceManager(database)
            first_reloaded = fresh.get(first_user.id, first_user.email)
            second_reloaded = fresh.get(second_user.id, second_user.email)
            self.assertEqual(len(first_reloaded.db.list_trades()), 1)
            self.assertEqual(second_reloaded.db.list_trades(), [])

    def test_workspace_id_rejects_path_traversal(self) -> None:
        database = AppDatabase.sqlite()
        manager = UserWorkspaceManager(database)
        with self.assertRaises(ValueError):
            manager.get("../other", "bad@example.com")


class UserOnboardingTests(unittest.TestCase):
    def test_new_user_requires_initialization(self) -> None:
        database = AppDatabase.sqlite()
        auth = AuthStore(database)
        user = auth.ensure_user("new@example.com")
        manager = UserWorkspaceManager(database)

        self.assertFalse(manager.is_initialized(user.id))
        with self.assertRaises(WorkspaceNotInitializedError):
            manager.get(user.id, user.email)

        workspace = manager.initialize(
            user.id,
            user.email,
            starting_capital="321.50",
        )
        self.assertEqual(
            workspace.db.account_summary()["initial_capital"],
            "321.5",
        )
        self.assertTrue(manager.is_initialized(user.id))


if __name__ == "__main__":
    unittest.main()

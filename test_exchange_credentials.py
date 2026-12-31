import unittest

from auth_store import AuthStore
from database import AppDatabase
from exchange_credentials import (
    CredentialDecryptionError,
    CredentialVaultConfigurationError,
    ExchangeCredentialStore,
)


class ExchangeCredentialStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database = AppDatabase.sqlite()
        self.user = AuthStore(self.database).ensure_user(
            "vault@example.com"
        )
        self.store = ExchangeCredentialStore(
            self.database,
            "a-strong-test-storage-secret-that-is-long-enough",
        )

    def tearDown(self) -> None:
        self.database.dispose()

    def test_rejects_weak_storage_secret(self) -> None:
        with self.assertRaises(CredentialVaultConfigurationError):
            ExchangeCredentialStore(self.database, "too-short")

    def test_credentials_are_encrypted_masked_and_disabled(self) -> None:
        summary = self.store.save_blofin(
            user_id=self.user.id,
            environment="demo",
            api_key="blofin-api-key-1234",
            api_secret="super-secret-value",
            passphrase="private-passphrase",
            permissions=["READ", "TRADE"],
        )
        self.assertEqual(summary.api_key_hint, "••••1234")
        self.assertFalse(summary.trading_enabled)

        with self.database.connect() as connection:
            row = connection.exec_driver_sql(
                "SELECT api_key_ciphertext, api_secret_ciphertext, "
                "passphrase_ciphertext FROM exchange_connections"
            ).mappings().one()
        self.assertNotIn("blofin-api-key", row["api_key_ciphertext"])
        self.assertNotIn("super-secret", row["api_secret_ciphertext"])
        self.assertNotIn("private-passphrase", row["passphrase_ciphertext"])

        credentials = self.store.get_credentials(
            user_id=self.user.id,
            exchange="blofin",
            environment="demo",
        )
        assert credentials is not None
        self.assertEqual(credentials.api_key, "blofin-api-key-1234")
        self.assertEqual(credentials.api_secret, "super-secret-value")
        self.assertFalse(credentials.trading_enabled)

    def test_new_storage_secret_cannot_decrypt_existing_values(self) -> None:
        self.store.save_blofin(
            user_id=self.user.id,
            environment="demo",
            api_key="blofin-api-key-1234",
            api_secret="super-secret-value",
            passphrase="private-passphrase",
        )
        other = ExchangeCredentialStore(
            self.database,
            "a-different-strong-storage-secret-for-the-test",
        )
        with self.assertRaises(CredentialDecryptionError):
            other.get_credentials(
                user_id=self.user.id,
                exchange="blofin",
                environment="demo",
            )

    def test_update_and_remove_connection(self) -> None:
        self.store.save_blofin(
            user_id=self.user.id,
            environment="demo",
            api_key="blofin-api-key-1234",
            api_secret="secret-one",
            passphrase="passphrase-one",
        )
        self.store.save_blofin(
            user_id=self.user.id,
            environment="demo",
            api_key="replacement-key-9876",
            api_secret="secret-two",
            passphrase="passphrase-two",
        )
        rows = self.store.list_for_user(self.user.id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].api_key_hint, "••••9876")
        self.assertTrue(
            self.store.delete_connection(
                user_id=self.user.id,
                exchange="blofin",
                environment="demo",
            )
        )
        self.assertEqual(self.store.list_for_user(self.user.id), [])

    def test_verification_updates_status_without_enabling_trading(self) -> None:
        self.store.save_blofin(
            user_id=self.user.id,
            environment="live",
            api_key="blofin-api-key-1234",
            api_secret="secret-one",
            passphrase="passphrase-one",
        )
        verified = self.store.mark_verified(
            user_id=self.user.id,
            exchange="blofin",
            environment="live",
            permissions=["READ", "TRADE"],
        )
        self.assertIsNotNone(verified.last_verified_at)
        self.assertEqual(verified.permissions, ("READ", "TRADE"))
        self.assertFalse(verified.trading_enabled)


if __name__ == "__main__":
    unittest.main()

class ExchangeCredentialTradingEnableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database = AppDatabase.sqlite()
        self.user = AuthStore(self.database).ensure_user("live-enable@example.com")
        self.store = ExchangeCredentialStore(
            self.database, "a-strong-test-storage-secret-that-is-long-enough"
        )
        self.store.save_blofin(
            user_id=self.user.id, environment="live",
            api_key="blofin-api-key-1234", api_secret="secret-one",
            passphrase="passphrase-one", permissions=["READ", "TRADE"],
        )

    def tearDown(self) -> None:
        self.database.dispose()

    def test_live_trading_requires_verification(self) -> None:
        with self.assertRaises(Exception):
            self.store.set_trading_enabled(
                user_id=self.user.id, exchange="blofin", environment="live", enabled=True
            )

    def test_verified_trade_key_can_enable_and_disable(self) -> None:
        self.store.mark_verified(
            user_id=self.user.id, exchange="blofin", environment="live",
            permissions=["READ", "TRADE"],
        )
        enabled = self.store.set_trading_enabled(
            user_id=self.user.id, exchange="blofin", environment="live", enabled=True
        )
        self.assertTrue(enabled.trading_enabled)
        disabled = self.store.set_trading_enabled(
            user_id=self.user.id, exchange="blofin", environment="live", enabled=False
        )
        self.assertFalse(disabled.trading_enabled)

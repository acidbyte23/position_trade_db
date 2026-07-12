import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from auth_store import (
    AuthStore,
    InvalidEmailError,
    InvalidMagicLinkError,
    MagicLinkRateLimitError,
    hash_token,
    normalize_email,
)


class AuthStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "auth.sqlite3"
        self.store = AuthStore(self.path)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_email_is_normalized(self) -> None:
        self.assertEqual(
            normalize_email("  Trader@Example.COM "),
            "trader@example.com",
        )
        with self.assertRaises(InvalidEmailError):
            normalize_email("not-an-email")


    def test_failed_delivery_token_can_be_revoked(self) -> None:
        request = self.store.request_magic_link(
            "delivery@example.com",
            minimum_interval_seconds=0,
        )
        self.assertTrue(
            self.store.revoke_magic_link(request.token)
        )
        with self.assertRaises(InvalidMagicLinkError):
            self.store.consume_magic_link(request.token)

    def test_magic_link_is_single_use(self) -> None:
        request = self.store.request_magic_link(
            "trader@example.com",
            minimum_interval_seconds=0,
        )
        user = self.store.consume_magic_link(request.token)
        self.assertEqual(user.email, "trader@example.com")

        with self.assertRaises(InvalidMagicLinkError):
            self.store.consume_magic_link(request.token)

    def test_only_token_hash_is_stored(self) -> None:
        request = self.store.request_magic_link(
            "trader@example.com",
            minimum_interval_seconds=0,
        )
        with sqlite3.connect(self.path) as connection:
            stored = connection.execute(
                "SELECT token_hash FROM magic_links"
            ).fetchone()[0]
        self.assertEqual(stored, hash_token(request.token))
        self.assertNotEqual(stored, request.token)

    def test_expired_token_is_rejected(self) -> None:
        request = self.store.request_magic_link(
            "trader@example.com",
            minimum_interval_seconds=0,
        )
        expired = (
            datetime.now(timezone.utc) - timedelta(minutes=1)
        ).isoformat()
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                "UPDATE magic_links SET expires_at = ?",
                (expired,),
            )
            connection.commit()

        with self.assertRaisesRegex(InvalidMagicLinkError, "expired"):
            self.store.consume_magic_link(request.token)

    def test_rate_limit(self) -> None:
        self.store.request_magic_link(
            "trader@example.com",
            minimum_interval_seconds=60,
        )
        with self.assertRaises(MagicLinkRateLimitError):
            self.store.request_magic_link(
                "trader@example.com",
                minimum_interval_seconds=60,
            )

    def test_accounts_are_distinct(self) -> None:
        first = self.store.ensure_user("one@example.com")
        second = self.store.ensure_user("two@example.com")
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(len(self.store.list_users()), 2)


if __name__ == "__main__":
    unittest.main()

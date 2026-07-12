import unittest
from datetime import datetime, timedelta, timezone

from auth_store import AuthStore
from database import AppDatabase
from mariadb_stores import MariaDBTradeDatabase
from telegram_bot import (
    BUTTON_ACCOUNT,
    BUTTON_DONATE,
    BUTTON_PORTFOLIO,
    BUTTON_TRADES,
    TelegramConfig,
    TelegramLinkError,
    TelegramStore,
    format_open_trade_messages,
    format_portfolio_status,
    format_trade_notification,
    telegram_donation_buttons,
    telegram_linked_menu,
    telegram_unlinked_menu,
)


class TelegramStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database = AppDatabase.sqlite()
        self.auth = AuthStore(self.database)
        self.user = self.auth.ensure_user("telegram@example.com")
        self.store = TelegramStore(self.database)

    def tearDown(self) -> None:
        self.database.dispose()

    def test_one_time_link_connects_private_chat(self) -> None:
        request = self.store.create_link_request(
            self.user.id,
            ttl_seconds=900,
        )
        connection = self.store.consume_link_token(
            request.token,
            chat_id=123456789,
            telegram_user_id=987654321,
            telegram_username="acidbyte_user",
            first_name="Acid",
        )
        self.assertEqual(connection.user_id, self.user.id)
        self.assertEqual(connection.chat_id, 123456789)
        self.assertTrue(connection.notifications_enabled)

        with self.assertRaises(TelegramLinkError):
            self.store.consume_link_token(
                request.token,
                chat_id=123456789,
                telegram_user_id=987654321,
                telegram_username="acidbyte_user",
                first_name="Acid",
            )

    def test_chat_cannot_link_to_two_accounts(self) -> None:
        other = self.auth.ensure_user("other-telegram@example.com")
        first = self.store.create_link_request(self.user.id)
        self.store.consume_link_token(
            first.token,
            chat_id=555,
            telegram_user_id=555,
            telegram_username=None,
            first_name="First",
        )
        second = self.store.create_link_request(other.id)
        with self.assertRaises(TelegramLinkError):
            self.store.consume_link_token(
                second.token,
                chat_id=555,
                telegram_user_id=555,
                telegram_username=None,
                first_name="Second",
            )

    def test_only_future_tp_sl_closures_are_enqueued(self) -> None:
        db = MariaDBTradeDatabase(
            self.database,
            self.user.id,
            initial_capital="1000",
        )
        old_trade = db.open_trade(
            symbol="BTCUSDT",
            side="long",
            entry_price="100",
            stop_loss="99",
            take_profit="105",
            max_loss_pct="1",
        )
        db.close_trade(
            old_trade["id"],
            exit_price="105",
            close_reason="take_profit",
            closed_at=(
                datetime.now(timezone.utc) - timedelta(minutes=10)
            ).isoformat(timespec="seconds"),
        )

        link = self.store.create_link_request(self.user.id)
        self.store.consume_link_token(
            link.token,
            chat_id=1001,
            telegram_user_id=1001,
            telegram_username="tester",
            first_name="Test",
        )

        new_trade = db.open_trade(
            symbol="ETHUSDT",
            side="short",
            entry_price="100",
            stop_loss="102",
            take_profit="95",
            max_loss_pct="1",
        )
        db.close_trade(
            new_trade["id"],
            exit_price="102",
            close_reason="stop_loss",
            closed_at=(
                datetime.now(timezone.utc) + timedelta(seconds=1)
            ).isoformat(timespec="seconds"),
        )

        self.assertEqual(
            self.store.enqueue_missing_trade_notifications(),
            1,
        )
        pending = self.store.list_pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].trade_id, new_trade["id"])
        self.assertEqual(pending[0].event_type, "stop_loss")

    def test_notification_message_contains_trade_result(self) -> None:
        message = format_trade_notification(
            {
                "id": "abcdef123456",
                "symbol": "BTCUSDT",
                "side": "long",
                "entry_price": "100",
                "exit_price": "105",
                "quantity": "2",
                "net_pnl": "10",
                "close_reason": "take_profit",
                "closed_at": "2026-01-01T00:00:00+00:00",
                "close_source": "automatic_1m",
            }
        )
        self.assertIn("TAKE PROFIT HIT", message)
        self.assertIn("BTCUSDT", message)
        self.assertIn("+10.00 USDT", message)


class TelegramConfigTests(unittest.TestCase):
    def test_disabled_without_credentials(self) -> None:
        config = TelegramConfig("", "")
        self.assertFalse(config.enabled)


class TelegramMenuAndOnboardingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database = AppDatabase.sqlite()
        self.auth = AuthStore(self.database)
        self.user = self.auth.ensure_user("bot-onboarding@example.com")
        self.store = TelegramStore(self.database)

    def tearDown(self) -> None:
        self.database.dispose()

    def test_persistent_menus_include_all_primary_actions(self) -> None:
        linked_text = {
            button["text"]
            for row in telegram_linked_menu(True)["keyboard"]
            for button in row
        }
        self.assertIn(BUTTON_PORTFOLIO, linked_text)
        self.assertIn(BUTTON_TRADES, linked_text)
        self.assertIn(BUTTON_DONATE, linked_text)
        unlinked_text = {
            button["text"]
            for row in telegram_unlinked_menu()["keyboard"]
            for button in row
        }
        self.assertIn(BUTTON_ACCOUNT, unlinked_text)
        self.assertIn(BUTTON_DONATE, unlinked_text)

    def test_donation_buttons_use_the_acidbyte_evm_address(self) -> None:
        markup = telegram_donation_buttons()
        urls = [
            button["url"]
            for row in markup["inline_keyboard"]
            for button in row
        ]
        self.assertTrue(
            any(
                "0x2dda5d9966dca1fb1cbf087296d3921626e553a6"
                in url
                for url in urls
            )
        )
        self.assertTrue(any("etherscan.io" in url for url in urls))
        self.assertTrue(any("bscscan.com" in url for url in urls))

    def test_email_magic_link_connects_chat_after_verification(self) -> None:
        request = self.auth.request_magic_link(
            "bot-onboarding@example.com",
            ttl_seconds=900,
            minimum_interval_seconds=0,
        )
        self.store.register_email_magic_link(
            raw_token=request.token,
            user_id=request.user.id,
            email=request.user.email,
            chat_id=777,
            telegram_user_id=888,
            telegram_username="new_user",
            first_name="New",
            expires_at=request.expires_at,
        )
        verified = self.auth.consume_magic_link(request.token)
        connection = self.store.complete_email_magic_link(
            request.token,
            verified.id,
        )
        self.assertIsNotNone(connection)
        assert connection is not None
        self.assertEqual(connection.chat_id, 777)
        self.assertEqual(connection.user_id, verified.id)
        self.assertIsNone(
            self.store.complete_email_magic_link(
                request.token,
                verified.id,
            )
        )

    def test_portfolio_and_trade_formatters(self) -> None:
        portfolio = format_portfolio_status(
            {
                "currency": "USDT",
                "realized_capital": "1050",
                "realized_pnl": "50",
                "open_stop_risk": "10",
                "open_stop_risk_pct_of_realized_capital": "0.95",
                "sizing_capital": "1040",
                "open_trade_count": 1,
            },
            {
                "live_equity": "1060",
                "unrealized_pnl": "10",
                "live_yield_pct": "6",
                "priced_trade_count": 1,
                "open_trade_count": 1,
                "missing_symbols": [],
            },
        )
        self.assertIn("PORTFOLIO STATUS", portfolio)
        self.assertIn("1,060.00 USDT", portfolio)

        messages = format_open_trade_messages(
            [
                {
                    "id": "abcdef123456",
                    "symbol": "BTCUSDT",
                    "side": "long",
                    "entry_price": "100",
                    "stop_loss": "95",
                    "take_profit": "110",
                    "quantity": "2",
                    "risk_amount": "10",
                }
            ],
            {
                "trades": [
                    {
                        "trade_id": "abcdef123456",
                        "mark_price": "103",
                        "unrealized_pnl": "6",
                    }
                ]
            },
        )
        self.assertEqual(len(messages), 1)
        self.assertIn("OPEN TRADES (1)", messages[0])
        self.assertIn("BTCUSDT", messages[0])
        self.assertIn("+6.00 USDT", messages[0])


if __name__ == "__main__":
    unittest.main()

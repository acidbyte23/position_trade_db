import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from auth_store import AuthStore
from blofin_private import BloFinAccountSnapshot
from database import AppDatabase
from mariadb_stores import MariaDBTradeDatabase
from price_alerts import PriceAlertStore
from telegram_bot import (
    classify_blofin_order_notification,
    classify_blofin_tpsl_history_notification,
    BUTTON_ACCOUNT,
    BUTTON_DONATE,
    BUTTON_PORTFOLIO,
    BUTTON_PRICE_ALERTS,
    BUTTON_TRADES,
    TelegramConfig,
    TelegramLinkError,
    TelegramStore,
    format_open_trade_messages,
    format_limit_fill_notification,
    format_blofin_exchange_notification,
    format_blofin_portfolio_status,
    format_blofin_position_messages,
    format_portfolio_status,
    format_price_alert_notification,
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

    def test_limit_fill_is_enqueued_once_after_linking(self) -> None:
        db = MariaDBTradeDatabase(
            self.database,
            self.user.id,
            initial_capital="1000",
        )
        link = self.store.create_link_request(self.user.id)
        self.store.consume_link_token(
            link.token,
            chat_id=1002,
            telegram_user_id=1002,
            telegram_username="limit_tester",
            first_name="Limit",
        )
        order = db.open_trade(
            symbol="BTCUSDT",
            side="long",
            order_type="limit",
            entry_price="95",
            stop_loss="90",
            take_profit="105",
            max_loss_pct="1",
            leverage="10",
        )
        db.fill_limit_order(
            order["id"],
            filled_at=(
                datetime.now(timezone.utc) + timedelta(seconds=1)
            ).isoformat(timespec="seconds"),
        )
        self.assertEqual(
            self.store.enqueue_missing_trade_notifications(),
            1,
        )
        self.assertEqual(
            self.store.enqueue_missing_trade_notifications(),
            0,
        )
        pending = self.store.list_pending()
        self.assertEqual(pending[0].event_type, "limit_filled")

    def test_limit_fill_message_contains_order_details(self) -> None:
        message = format_limit_fill_notification(
            {
                "id": "abcdef123456",
                "symbol": "ETHUSDT",
                "side": "short",
                "entry_price": "3500",
                "quantity": "0.2",
                "stop_loss": "3600",
                "take_profit": "3300",
                "filled_at": "2026-07-19T12:01:00+00:00",
            }
        )
        self.assertIn("LIMIT ORDER FILLED", message)
        self.assertIn("ETHUSDT", message)
        self.assertIn("3500", message)

    def test_blofin_exchange_outbox_is_deduplicated(self) -> None:
        self.assertTrue(
            self.store.enqueue_exchange_notification(
                user_id=self.user.id,
                exchange="blofin",
                environment="live",
                exchange_event_id="order:123",
                event_type="blofin_order_filled",
                payload={"orderId": "123", "state": "filled"},
            )
        )
        self.assertFalse(
            self.store.enqueue_exchange_notification(
                user_id=self.user.id,
                exchange="blofin",
                environment="live",
                exchange_event_id="order:123",
                event_type="blofin_order_filled",
                payload={"orderId": "123", "state": "filled"},
            )
        )
        pending = self.store.list_pending_exchange()
        self.assertEqual(len(pending), 1)
        self.store.mark_exchange_sent(pending[0].id)
        self.assertEqual(self.store.list_pending_exchange(), [])


    def test_price_alert_notification_formatter(self) -> None:
        store = PriceAlertStore(self.database)
        alert = store.create(
            user_id=self.user.id,
            symbol="SOLUSDT",
            direction="below",
            target_price="70",
            current_price="75",
            note="possible entry",
        )
        store.trigger_if_active(
            alert_id=alert.id,
            trigger_price="69.9",
            trigger_source="live_price",
        )
        triggered = store.get(self.user.id, alert.id)
        assert triggered is not None
        message = format_price_alert_notification(triggered)
        self.assertIn("PRICE ALERT HIT", message)
        self.assertIn("SOLUSDT", message)
        self.assertIn("possible entry", message)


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
        self.assertIn(BUTTON_PRICE_ALERTS, linked_text)
        self.assertIn(BUTTON_DONATE, linked_text)
        self.assertNotIn("🔔 Enable alerts", linked_text)
        self.assertNotIn("🔕 Disable alerts", linked_text)
        self.assertNotIn("🧪 Test alert", linked_text)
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

    def test_blofin_portfolio_position_and_alert_formatters(self) -> None:
        snapshot = BloFinAccountSnapshot(
            environment="live",
            currency="USDT",
            total_equity=Decimal("1100"),
            equity=Decimal("1095"),
            cash_balance=Decimal("1000"),
            available=Decimal("800"),
            available_equity=Decimal("805"),
            frozen=Decimal("100"),
            order_frozen=Decimal("95"),
            unrealized_pnl=Decimal("5"),
            isolated_equity=Decimal("0"),
            bonus=Decimal("0"),
            exchange_timestamp_ms=1700000000000,
            fetched_at="2026-07-19T00:00:00+00:00",
        )
        position = {
            "instId": "SOL-USDT",
            "positions": "2",
            "positionSide": "long",
            "averagePrice": "70",
            "markPrice": "72",
            "unrealizedPnl": "4",
            "leverage": "3",
        }
        portfolio = format_blofin_portfolio_status(
            snapshot,
            [position],
            [],
        )
        self.assertIn("BLOFIN PORTFOLIO STATUS", portfolio)
        self.assertIn("1,100.00 USD", portfolio)
        self.assertIn("Open positions: <b>1</b>", portfolio)
        messages = format_blofin_position_messages([position])
        self.assertIn("BLOFIN OPEN POSITIONS", messages[0])
        self.assertIn("SOL-USDT", messages[0])
        alert = format_blofin_exchange_notification(
            "blofin_take_profit",
            {
                "tpslId": "tp1",
                "instId": "SOL-USDT",
                "type": "tp",
                "state": "effective",
                "actualSize": "2",
                "tpTriggerPrice": "80",
            },
        )
        self.assertIn("BLOFIN TAKE PROFIT TRIGGERED", alert)


def test_blofin_profitable_short_stop_is_still_stop_loss(self) -> None:
    event_type = classify_blofin_order_notification(
        {
            "orderId": "sl-close-1",
            "instId": "BTC-USDT",
            "state": "filled",
            "orderCategory": "sl",
            "reduceOnly": "true",
            "positionSide": "net",
            "side": "buy",
            "averagePrice": "71000",
            "filledSize": "1",
            "pnl": "8.25",
        }
    )
    self.assertEqual(event_type, "blofin_stop_loss")

def test_blofin_tp_order_category_is_take_profit(self) -> None:
    self.assertEqual(
        classify_blofin_order_notification(
            {
                "orderId": "tp-close-1",
                "state": "filled",
                "orderCategory": "tp",
                "reduceOnly": "true",
                "pnl": "12",
            }
        ),
        "blofin_take_profit",
    )

def test_normal_reduce_only_close_is_not_mislabeled(self) -> None:
    self.assertIsNone(
        classify_blofin_order_notification(
            {
                "orderId": "manual-close",
                "state": "filled",
                "orderCategory": "normal",
                "reduceOnly": "true",
            }
        )
    )

def test_ambiguous_combined_tpsl_history_is_not_guessed(self) -> None:
    self.assertIsNone(
        classify_blofin_tpsl_history_notification(
            {
                "tpslId": "combined-1",
                "state": "effective",
                "tpTriggerPrice": "75000",
                "slTriggerPrice": "70000",
            }
        )
    )

def test_single_sl_tpsl_history_remains_supported(self) -> None:
    self.assertEqual(
        classify_blofin_tpsl_history_notification(
            {
                "tpslId": "sl-only",
                "state": "effective",
                "slTriggerPrice": "70000",
                "tpTriggerPrice": "",
            }
        ),
        "blofin_stop_loss",
    )


if __name__ == "__main__":
    unittest.main()

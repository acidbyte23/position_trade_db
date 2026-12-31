import unittest
from decimal import Decimal

from auth_store import AuthStore
from database import AppDatabase
from price_alerts import PriceAlertStore
from telegram_bot import TelegramBotService, TelegramConfig, TelegramStore


class PriceAlertStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database = AppDatabase.sqlite()
        self.auth = AuthStore(self.database)
        self.user = self.auth.ensure_user("price-alert@example.com")
        self.store = PriceAlertStore(self.database)

    def tearDown(self) -> None:
        self.database.dispose()

    def test_create_requires_target_on_requested_side(self) -> None:
        with self.assertRaises(ValueError):
            self.store.create(
                user_id=self.user.id,
                symbol="BTCUSDT",
                direction="above",
                target_price="99",
                current_price="100",
            )
        with self.assertRaises(ValueError):
            self.store.create(
                user_id=self.user.id,
                symbol="BTCUSDT",
                direction="below",
                target_price="101",
                current_price="100",
            )

    def test_trigger_is_one_shot_and_rearmable(self) -> None:
        alert = self.store.create(
            user_id=self.user.id,
            symbol="BTCUSDT",
            direction="above",
            target_price="110",
            current_price="100",
            note="entry watch",
        )
        self.assertTrue(
            self.store.trigger_if_active(
                alert_id=alert.id,
                trigger_price="110.5",
                trigger_source="live_price",
            )
        )
        self.assertFalse(
            self.store.trigger_if_active(
                alert_id=alert.id,
                trigger_price="111",
                trigger_source="live_price",
            )
        )
        pending = self.store.list_pending_delivery()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].status, "triggered")
        self.store.mark_delivered(alert.id)
        self.assertEqual(self.store.list_pending_delivery(), [])

        self.assertTrue(
            self.store.set_enabled(
                user_id=self.user.id,
                alert_id=alert.id,
                enabled=True,
                current_price="105",
            )
        )
        rearmed = self.store.get(self.user.id, alert.id)
        assert rearmed is not None
        self.assertEqual(rearmed.status, "active")
        self.assertEqual(rearmed.created_price, Decimal("105"))

    def test_delete_is_scoped_to_user(self) -> None:
        other = self.auth.ensure_user("other-price-alert@example.com")
        alert = self.store.create(
            user_id=self.user.id,
            symbol="ETHUSDT",
            direction="below",
            target_price="90",
            current_price="100",
        )
        self.assertFalse(
            self.store.delete(user_id=other.id, alert_id=alert.id)
        )
        self.assertTrue(
            self.store.delete(user_id=self.user.id, alert_id=alert.id)
        )


class _FakeMarket:
    def __init__(self, price: str) -> None:
        self.price = Decimal(price)

    def last_price(self, symbol: str) -> Decimal:
        return self.price

    def candles(self, symbol: str, interval: str, limit: int = 2):
        return []


class PriceAlertMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_connected_user_triggers_even_if_trade_alerts_disabled(self) -> None:
        database = AppDatabase.sqlite()
        try:
            auth = AuthStore(database)
            user = auth.ensure_user("monitor-price-alert@example.com")
            telegram = TelegramStore(database)
            request = telegram.create_link_request(user.id)
            telegram.consume_link_token(
                request.token,
                chat_id=991,
                telegram_user_id=991,
                telegram_username="monitor",
                first_name="Monitor",
            )
            telegram.set_notifications_enabled(user.id, False)
            alerts = PriceAlertStore(database)
            alert = alerts.create(
                user_id=user.id,
                symbol="BTCUSDT",
                direction="above",
                target_price="110",
                current_price="100",
            )
            market = _FakeMarket("111")
            service = TelegramBotService(
                telegram,
                TelegramConfig("", ""),
                market=market,
                price_alert_store=alerts,
            )
            self.assertEqual(await service._check_price_alerts(), 1)
            triggered = alerts.get(user.id, alert.id)
            assert triggered is not None
            self.assertEqual(triggered.status, "triggered")
        finally:
            database.dispose()


if __name__ == "__main__":
    unittest.main()

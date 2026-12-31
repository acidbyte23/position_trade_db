import os
import unittest
from decimal import Decimal

from auth_store import AuthStore
from database import AppDatabase
from exchange_credentials import ExchangeCredentialStore
from exchange_execution import BloFinExecutionService, ExchangeExecutionError
from market_data_blofin import FuturesInstrument


class FakeMarket:
    def instrument(self, symbol):
        return FuturesInstrument(
            inst_id="BTC-USDT", base_currency="BTC", quote_currency="USDT",
            settle_currency="USDT", contract_value=Decimal("0.001"),
            min_size_contracts=Decimal("1"), lot_size_contracts=Decimal("1"),
            tick_size=Decimal("0.1"), max_leverage=Decimal("50"),
            contract_type="linear", state="live",
        )


class ExchangeExecutionPreviewTests(unittest.TestCase):
    def setUp(self):
        self.db = AppDatabase.sqlite()
        self.user = AuthStore(self.db).ensure_user("exec@example.com")
        self.credentials = ExchangeCredentialStore(
            self.db, "a-strong-test-storage-secret-that-is-long-enough"
        )
        self.service = BloFinExecutionService(self.db, self.credentials, FakeMarket())

    def tearDown(self):
        self.db.dispose()

    def test_base_quantity_converts_to_contracts_and_prices_align(self):
        preview = self.service.preview_order(
            symbol="BTCUSDT", trade_side="long", position_mode="net_mode",
            margin_mode="cross", order_type="limit", reduce_only=False,
            base_quantity="0.0129", price="60000.17", stop_loss="59000.19",
            take_profit="62000.19", leverage="5",
        )
        self.assertEqual(preview.contracts, Decimal("12"))
        self.assertEqual(preview.effective_base_quantity, Decimal("0.012"))
        self.assertEqual(preview.price, Decimal("60000.1"))
        self.assertEqual(preview.stop_loss, Decimal("59000.1"))

    def test_exchange_max_leverage_is_enforced(self):
        with self.assertRaises(ExchangeExecutionError):
            self.service.preview_order(
                symbol="BTCUSDT", trade_side="long", position_mode="net_mode",
                margin_mode="cross", order_type="market", reduce_only=False,
                base_quantity="0.01", price=None, stop_loss="59000",
                take_profit=None, leverage="100",
            )

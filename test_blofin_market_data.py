from __future__ import annotations

import unittest
from datetime import datetime, timezone
from decimal import Decimal

from market_data_blofin import (
    BloFinFuturesMarketData,
    MarketDataError,
)


class FakeResponse:
    def __init__(self, payload, status_error=None):
        self.payload = payload
        self.status_error = status_error

    def raise_for_status(self):
        if self.status_error:
            raise self.status_error

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.headers = {}

    def get(self, url, params, timeout):
        path = "/" + url.split("/", 3)[-1]
        self.calls.append((path, dict(params), timeout))
        handler = self.routes[path]
        payload = handler(dict(params)) if callable(handler) else handler
        return FakeResponse(payload)


def ok(data):
    return {"code": "0", "msg": "success", "data": data}


class BloFinMarketDataTests(unittest.TestCase):
    def test_symbol_normalization(self):
        normalize = BloFinFuturesMarketData.normalize_symbol
        self.assertEqual(normalize("btcusdt"), "BTC-USDT")
        self.assertEqual(normalize("BTC/USDT"), "BTC-USDT")
        self.assertEqual(normalize("BTC-USDT"), "BTC-USDT")
        self.assertEqual(normalize("eth"), "ETH-USDT")

    def test_interval_mapping(self):
        self.assertEqual(
            BloFinFuturesMarketData.normalize_interval("4h"),
            "4H",
        )
        self.assertEqual(
            BloFinFuturesMarketData.normalize_interval("1M"),
            "1M",
        )
        with self.assertRaises(ValueError):
            BloFinFuturesMarketData.normalize_interval("7m")

    def test_candles_are_sorted_and_base_volume_is_used(self):
        rows = [
            [
                "1703484300000", "101", "103", "100", "102",
                "250", "0.250", "25.5", "0",
            ],
            [
                "1703484240000", "100", "102", "99", "101",
                "100", "0.100", "10.1", "1",
            ],
        ]
        session = FakeSession({
            "/api/v1/market/candles": ok(rows),
        })
        market = BloFinFuturesMarketData(session=session)
        candles = market.candles("BTCUSDT", "1m", limit=300)

        self.assertEqual(len(candles), 2)
        self.assertLess(
            candles[0].open_time_ms,
            candles[1].open_time_ms,
        )
        self.assertEqual(candles[0].volume, Decimal("0.100"))
        self.assertTrue(candles[0].confirmed)
        self.assertFalse(candles[1].confirmed)
        self.assertEqual(
            session.calls[0][1]["instId"],
            "BTC-USDT",
        )
        self.assertEqual(session.calls[0][1]["bar"], "1m")

    def test_month_close_uses_next_calendar_month(self):
        opened = datetime(
            2026, 12, 1, tzinfo=timezone.utc
        )
        following = datetime(
            2027, 1, 1, tzinfo=timezone.utc
        )
        result = BloFinFuturesMarketData._next_open_time_ms(
            int(opened.timestamp() * 1000),
            "1M",
        )
        self.assertEqual(
            result,
            int(following.timestamp() * 1000),
        )

    def test_ticker_last_price(self):
        session = FakeSession({
            "/api/v1/market/tickers": ok([
                {"instId": "BTC-USDT", "last": "61234.5"}
            ]),
        })
        market = BloFinFuturesMarketData(session=session)
        self.assertEqual(
            market.last_price("BTCUSDT"),
            Decimal("61234.5"),
        )

    def test_order_book_contracts_are_converted_to_base_quantity(self):
        routes = {
            "/api/v1/market/books": ok([
                {
                    "bids": [["60000", "20"]],
                    "asks": [["60001", "30"]],
                    "ts": "1700000000000",
                }
            ]),
            "/api/v1/market/instruments": ok([
                {
                    "instId": "BTC-USDT",
                    "baseCurrency": "BTC",
                    "quoteCurrency": "USDT",
                    "settleCurrency": "USDT",
                    "contractValue": "0.001",
                    "minSize": "0.1",
                    "lotSize": "0.1",
                    "tickSize": "0.1",
                    "maxLeverage": "150",
                    "contractType": "linear",
                    "state": "live",
                }
            ]),
        }
        market = BloFinFuturesMarketData(
            session=FakeSession(routes)
        )
        book = market.order_book("BTC-USDT", limit=5000)
        self.assertEqual(book.bids[0][1], Decimal("0.020"))
        self.assertEqual(book.asks[0][1], Decimal("0.030"))

    def test_base_quantity_to_contracts_rounds_to_lot_size(self):
        routes = {
            "/api/v1/market/instruments": ok([
                {
                    "instId": "BTC-USDT",
                    "baseCurrency": "BTC",
                    "quoteCurrency": "USDT",
                    "settleCurrency": "USDT",
                    "contractValue": "0.001",
                    "minSize": "0.1",
                    "lotSize": "0.1",
                    "tickSize": "0.1",
                    "maxLeverage": "150",
                    "contractType": "linear",
                    "state": "live",
                }
            ]),
        }
        market = BloFinFuturesMarketData(
            session=FakeSession(routes)
        )
        instrument = market.instrument("BTCUSDT")
        self.assertEqual(
            instrument.base_quantity_to_contracts("0.01234"),
            Decimal("12.3"),
        )

    def test_api_error_is_raised(self):
        session = FakeSession({
            "/api/v1/market/tickers": {
                "code": "51000",
                "msg": "bad instrument",
                "data": [],
            },
        })
        market = BloFinFuturesMarketData(session=session)
        with self.assertRaises(MarketDataError):
            market.last_price("NOTREAL")


if __name__ == "__main__":
    unittest.main()

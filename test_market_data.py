import json
import unittest
from decimal import Decimal

from market_data import BinanceSpotMarketData


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def get(self, url, *, params, timeout):
        self.calls.append(
            {
                "url": url,
                "params": params,
                "timeout": timeout,
            }
        )
        return FakeResponse(self.payload)


def ticker_payload(symbol, last, change_pct):
    return {
        "symbol": symbol,
        "priceChange": "1.5",
        "priceChangePercent": str(change_pct),
        "openPrice": "100",
        "highPrice": "110",
        "lowPrice": "90",
        "lastPrice": str(last),
        "volume": "123",
        "quoteVolume": "12500",
        "closeTime": 1710000000000,
    }


class MarketDataTickerTests(unittest.TestCase):
    def test_many_tickers_are_parsed_and_normalized(self):
        market = BinanceSpotMarketData()
        market.session = FakeSession(
            [
                ticker_payload("BTCUSDT", "101.5", "1.5"),
                ticker_payload("ETHUSDT", "2020", "-2.25"),
            ]
        )

        result = market.ticker_24h_many(
            ["btc/usdt", "ETH-USDT", "BTCUSDT"]
        )

        self.assertEqual(set(result), {"BTCUSDT", "ETHUSDT"})
        self.assertEqual(
            result["BTCUSDT"].last_price,
            Decimal("101.5"),
        )
        self.assertEqual(
            result["ETHUSDT"].price_change_pct,
            Decimal("-2.25"),
        )

        symbols_argument = market.session.calls[0]["params"]["symbols"]
        self.assertEqual(
            json.loads(symbols_argument),
            ["BTCUSDT", "ETHUSDT"],
        )

    def test_watchlist_batch_limit_is_enforced(self):
        market = BinanceSpotMarketData()
        symbols = [f"COIN{index}USDT" for index in range(21)]

        with self.assertRaisesRegex(ValueError, "at most 20"):
            market.ticker_24h_many(symbols)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

from dataclasses import dataclass
import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterator

import requests


@dataclass(frozen=True)
class Candle:
    open_time_ms: int
    close_time_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal

    @property
    def open_time_iso(self) -> str:
        return datetime.fromtimestamp(
            self.open_time_ms / 1000,
            timezone.utc,
        ).isoformat()

    @property
    def close_time_iso(self) -> str:
        return datetime.fromtimestamp(
            self.close_time_ms / 1000,
            timezone.utc,
        ).isoformat()


@dataclass(frozen=True)
class OrderBookSnapshot:
    last_update_id: int
    bids: tuple[tuple[Decimal, Decimal], ...]
    asks: tuple[tuple[Decimal, Decimal], ...]
    fetched_at_iso: str

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0][0] if self.asks else None


@dataclass(frozen=True)
class Ticker24h:
    symbol: str
    last_price: Decimal
    price_change: Decimal
    price_change_pct: Decimal
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    base_volume: Decimal
    quote_volume: Decimal
    close_time_ms: int


class BinanceSpotMarketData:
    BASE_URL = "https://api.binance.com"
    VALID_INTERVALS = {
        "1m", "3m", "5m", "15m", "30m",
        "1h", "2h", "4h", "6h", "8h", "12h",
        "1d", "3d", "1w", "1M",
    }

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": "position-trade-dashboard/1.0"}
        )

    @staticmethod
    def normalize_symbol(symbol: str) -> str:
        return (
            symbol.replace("/", "")
            .replace("-", "")
            .replace("_", "")
            .upper()
            .strip()
        )

    def candles(
        self,
        symbol: str,
        interval: str,
        limit: int = 300,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> list[Candle]:
        if interval not in self.VALID_INTERVALS:
            raise ValueError(
                f"Unsupported Binance interval: {interval}"
            )
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if (
            start_time_ms is not None
            and end_time_ms is not None
            and start_time_ms > end_time_ms
        ):
            raise ValueError(
                "start_time_ms cannot be after end_time_ms."
            )

        params: dict[str, int | str] = {
            "symbol": self.normalize_symbol(symbol),
            "interval": interval,
            "limit": limit,
        }
        if start_time_ms is not None:
            params["startTime"] = int(start_time_ms)
        if end_time_ms is not None:
            params["endTime"] = int(end_time_ms)

        response = self.session.get(
            f"{self.BASE_URL}/api/v3/klines",
            params=params,
            timeout=self.timeout,
        )
        response.raise_for_status()

        return [
            Candle(
                open_time_ms=int(row[0]),
                close_time_ms=int(row[6]),
                open=Decimal(row[1]),
                high=Decimal(row[2]),
                low=Decimal(row[3]),
                close=Decimal(row[4]),
                volume=Decimal(row[5]),
            )
            for row in response.json()
        ]

    def iter_candles_between(
        self,
        symbol: str,
        interval: str,
        *,
        start_time_ms: int,
        end_time_ms: int,
    ) -> Iterator[Candle]:
        """
        Yield every completed candle in chronological order.

        Binance returns at most 1000 klines per request, so long inactive
        periods are fetched page by page. The cursor advances from the close
        time of the last returned candle, preventing overlap.
        """
        if start_time_ms > end_time_ms:
            return

        cursor = int(start_time_ms)
        final_time = int(end_time_ms)
        previous_open_time: int | None = None

        while cursor <= final_time:
            batch = self.candles(
                symbol,
                interval,
                limit=1000,
                start_time_ms=cursor,
                end_time_ms=final_time,
            )
            if not batch:
                break

            advanced = False
            for candle in batch:
                if candle.open_time_ms < cursor:
                    continue
                if candle.close_time_ms > final_time:
                    return
                if (
                    previous_open_time is not None
                    and candle.open_time_ms <= previous_open_time
                ):
                    continue

                yield candle
                previous_open_time = candle.open_time_ms
                advanced = True

            next_cursor = batch[-1].close_time_ms + 1
            if not advanced or next_cursor <= cursor:
                break

            cursor = next_cursor
            if len(batch) < 1000:
                break

    def candles_between(
        self,
        symbol: str,
        interval: str,
        *,
        start_time_ms: int,
        end_time_ms: int,
    ) -> list[Candle]:
        return list(
            self.iter_candles_between(
                symbol,
                interval,
                start_time_ms=start_time_ms,
                end_time_ms=end_time_ms,
            )
        )


    def order_book(
        self,
        symbol: str,
        limit: int = 1000,
    ) -> OrderBookSnapshot:
        valid_limits = {5, 10, 20, 50, 100, 500, 1000, 5000}
        if limit not in valid_limits:
            raise ValueError(
                "Order-book limit must be one of "
                "5, 10, 20, 50, 100, 500, 1000, or 5000."
            )

        response = self.session.get(
            f"{self.BASE_URL}/api/v3/depth",
            params={
                "symbol": self.normalize_symbol(symbol),
                "limit": limit,
            },
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()

        return OrderBookSnapshot(
            last_update_id=int(payload["lastUpdateId"]),
            bids=tuple(
                (Decimal(price), Decimal(quantity))
                for price, quantity in payload.get("bids", [])
            ),
            asks=tuple(
                (Decimal(price), Decimal(quantity))
                for price, quantity in payload.get("asks", [])
            ),
            fetched_at_iso=datetime.now(
                timezone.utc
            ).isoformat(timespec="seconds"),
        )


    @staticmethod
    def _parse_ticker_24h(payload: dict) -> Ticker24h:
        return Ticker24h(
            symbol=str(payload["symbol"]).upper(),
            last_price=Decimal(payload["lastPrice"]),
            price_change=Decimal(payload["priceChange"]),
            price_change_pct=Decimal(payload["priceChangePercent"]),
            open_price=Decimal(payload["openPrice"]),
            high_price=Decimal(payload["highPrice"]),
            low_price=Decimal(payload["lowPrice"]),
            base_volume=Decimal(payload["volume"]),
            quote_volume=Decimal(payload["quoteVolume"]),
            close_time_ms=int(payload["closeTime"]),
        )

    def ticker_24h(self, symbol: str) -> Ticker24h:
        response = self.session.get(
            f"{self.BASE_URL}/api/v3/ticker/24hr",
            params={"symbol": self.normalize_symbol(symbol)},
            timeout=self.timeout,
        )
        response.raise_for_status()
        return self._parse_ticker_24h(response.json())

    def ticker_24h_many(
        self,
        symbols: list[str] | tuple[str, ...],
    ) -> dict[str, Ticker24h]:
        """
        Retrieve multiple 24-hour ticker snapshots in one request.

        The dashboard limits its watchlist to 20 symbols. If Binance rejects
        one combined request, this method falls back to isolated symbol calls
        so one stale/delisted ticker does not blank the complete watchlist.
        """
        normalized: list[str] = []
        for symbol in symbols:
            item = self.normalize_symbol(symbol)
            if item and item not in normalized:
                normalized.append(item)

        if not normalized:
            return {}
        if len(normalized) > 20:
            raise ValueError("A watchlist can contain at most 20 symbols.")

        try:
            response = self.session.get(
                f"{self.BASE_URL}/api/v3/ticker/24hr",
                params={
                    "symbols": json.dumps(
                        normalized,
                        separators=(",", ":"),
                    )
                },
                timeout=self.timeout,
            )
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict):
                payload = [payload]
            return {
                item.symbol: item
                for item in (
                    self._parse_ticker_24h(row)
                    for row in payload
                )
            }
        except Exception:
            results: dict[str, Ticker24h] = {}
            for symbol in normalized:
                try:
                    results[symbol] = self.ticker_24h(symbol)
                except Exception:
                    continue
            return results

    def last_price(self, symbol: str) -> Decimal:
        response = self.session.get(
            f"{self.BASE_URL}/api/v3/ticker/price",
            params={"symbol": self.normalize_symbol(symbol)},
            timeout=self.timeout,
        )
        response.raise_for_status()
        return Decimal(response.json()["price"])

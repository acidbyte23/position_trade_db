from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any, Iterator

import requests


class MarketDataError(RuntimeError):
    """Raised when a market-data response is invalid or unsuccessful."""


@dataclass(frozen=True)
class Candle:
    open_time_ms: int
    close_time_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    confirmed: bool = True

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
class FuturesInstrument:
    inst_id: str
    base_currency: str
    quote_currency: str
    settle_currency: str
    contract_value: Decimal
    min_size_contracts: Decimal
    lot_size_contracts: Decimal
    tick_size: Decimal
    max_leverage: Decimal
    contract_type: str
    state: str

    def contracts_to_base_quantity(
        self,
        contracts: Decimal | str | float,
    ) -> Decimal:
        if self.contract_type.lower() != "linear":
            raise MarketDataError(
                f"{self.inst_id} is not a linear contract; automatic base "
                "quantity conversion is not supported."
            )
        return Decimal(str(contracts)) * self.contract_value

    def base_quantity_to_contracts(
        self,
        base_quantity: Decimal | str | float,
        *,
        round_down: bool = True,
    ) -> Decimal:
        if self.contract_type.lower() != "linear":
            raise MarketDataError(
                f"{self.inst_id} is not a linear contract; automatic contract "
                "conversion is not supported."
            )
        quantity = Decimal(str(base_quantity))
        if quantity < 0:
            raise ValueError("base_quantity cannot be negative.")
        raw_contracts = quantity / self.contract_value
        if not round_down:
            return raw_contracts
        increments = (
            raw_contracts / self.lot_size_contracts
        ).to_integral_value(rounding=ROUND_DOWN)
        return increments * self.lot_size_contracts


class BloFinFuturesMarketData:
    """
    Public BloFin futures market-data adapter.

    The rest of Position Control can continue using its existing Candle and
    OrderBookSnapshot interfaces. BloFin contract quantities are converted to
    base-asset quantities before they enter the existing liquidity-profile
    calculations.

    No API key is required for these public endpoints.
    """

    BASE_URL = "https://openapi.blofin.com"

    # Dashboard-facing interval spelling -> BloFin REST bar spelling.
    INTERVAL_MAP = {
        "1m": "1m",
        "3m": "3m",
        "5m": "5m",
        "15m": "15m",
        "30m": "30m",
        "1h": "1H",
        "2h": "2H",
        "4h": "4H",
        "6h": "6H",
        "8h": "8H",
        "12h": "12H",
        "1d": "1D",
        "3d": "3D",
        "1w": "1W",
        "1M": "1M",
    }
    VALID_INTERVALS = set(INTERVAL_MAP)

    _FIXED_INTERVAL_MS = {
        "1m": 60_000,
        "3m": 3 * 60_000,
        "5m": 5 * 60_000,
        "15m": 15 * 60_000,
        "30m": 30 * 60_000,
        "1h": 60 * 60_000,
        "2h": 2 * 60 * 60_000,
        "4h": 4 * 60 * 60_000,
        "6h": 6 * 60 * 60_000,
        "8h": 8 * 60 * 60_000,
        "12h": 12 * 60 * 60_000,
        "1d": 24 * 60 * 60_000,
        "3d": 3 * 24 * 60 * 60_000,
        "1w": 7 * 24 * 60 * 60_000,
    }

    CANDLE_ENDPOINTS = {
        "trade": "/api/v1/market/candles",
        "mark": "/api/v1/market/mark-price-candles",
        "index": "/api/v1/market/index-candles",
    }

    def __init__(
        self,
        timeout: float | None = None,
        *,
        base_url: str | None = None,
        candle_source: str | None = None,
        session: requests.Session | None = None,
    ) -> None:
        configured_timeout = os.getenv(
            "BLOFIN_MARKET_TIMEOUT_SECONDS",
            "10",
        )
        self.timeout = float(
            timeout if timeout is not None else configured_timeout
        )
        self.base_url = (
            base_url
            or os.getenv("BLOFIN_API_BASE_URL")
            or self.BASE_URL
        ).rstrip("/")
        source = (
            candle_source
            or os.getenv("BLOFIN_CANDLE_SOURCE")
            or "trade"
        ).strip().lower()
        if source not in self.CANDLE_ENDPOINTS:
            raise ValueError(
                "BLOFIN_CANDLE_SOURCE must be trade, mark, or index."
            )
        self.candle_source = source
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "position-control-blofin/1.0",
                "Accept": "application/json",
            }
        )
        self._instrument_cache: dict[str, FuturesInstrument] = {}
        self._instrument_lock = threading.RLock()

    @staticmethod
    def normalize_symbol(symbol: str) -> str:
        raw = str(symbol or "").strip().upper()
        if not raw:
            raise ValueError("Symbol cannot be empty.")

        normalized_separators = (
            raw.replace("/", "-")
            .replace("_", "-")
            .replace(" ", "")
        )
        parts = [part for part in normalized_separators.split("-") if part]
        if len(parts) == 2:
            return f"{parts[0]}-{parts[1]}"
        if len(parts) > 2:
            raise ValueError(f"Invalid symbol: {symbol}")

        compact = "".join(parts)
        for quote in ("USDT", "USDC", "USD"):
            if compact.endswith(quote) and len(compact) > len(quote):
                return f"{compact[:-len(quote)]}-{quote}"

        # Position Control historically defaults to USDT symbols.
        return f"{compact}-USDT"

    @classmethod
    def normalize_interval(cls, interval: str) -> str:
        value = str(interval or "").strip()
        try:
            return cls.INTERVAL_MAP[value]
        except KeyError as exc:
            supported = ", ".join(cls.INTERVAL_MAP)
            raise ValueError(
                f"Unsupported BloFin interval: {interval}. "
                f"Supported intervals: {supported}"
            ) from exc

    def _get(
        self,
        path: str,
        params: dict[str, str | int] | None = None,
    ) -> Any:
        response = self.session.get(
            f"{self.base_url}{path}",
            params=params or {},
            timeout=self.timeout,
        )
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as exc:
            raise MarketDataError(
                f"BloFin returned non-JSON data for {path}."
            ) from exc

        if not isinstance(payload, dict):
            raise MarketDataError(
                f"BloFin returned an invalid response for {path}."
            )
        if str(payload.get("code")) != "0":
            raise MarketDataError(
                f"BloFin API error {payload.get('code')}: "
                f"{payload.get('msg') or 'unknown error'}"
            )
        return payload.get("data")

    @classmethod
    def _next_open_time_ms(
        cls,
        open_time_ms: int,
        interval: str,
    ) -> int:
        if interval != "1M":
            return open_time_ms + cls._FIXED_INTERVAL_MS[interval]

        opened = datetime.fromtimestamp(
            open_time_ms / 1000,
            timezone.utc,
        )
        if opened.month == 12:
            following = opened.replace(
                year=opened.year + 1,
                month=1,
                day=1,
                hour=0,
                minute=0,
                second=0,
                microsecond=0,
            )
        else:
            following = opened.replace(
                month=opened.month + 1,
                day=1,
                hour=0,
                minute=0,
                second=0,
                microsecond=0,
            )
        return int(following.timestamp() * 1000)

    def _parse_trade_candle(
        self,
        row: list[Any] | tuple[Any, ...],
        interval: str,
    ) -> Candle:
        if len(row) < 9:
            raise MarketDataError(
                "BloFin trade-candle response has fewer than 9 fields."
            )
        open_time_ms = int(row[0])
        return Candle(
            open_time_ms=open_time_ms,
            close_time_ms=(
                self._next_open_time_ms(open_time_ms, interval) - 1
            ),
            open=Decimal(str(row[1])),
            high=Decimal(str(row[2])),
            low=Decimal(str(row[3])),
            close=Decimal(str(row[4])),
            # Use base-currency volume rather than contract count so existing
            # volume-profile calculations keep the same unit semantics.
            volume=Decimal(str(row[6])),
            confirmed=str(row[8]) == "1",
        )

    def _parse_price_candle(
        self,
        row: list[Any] | tuple[Any, ...],
        interval: str,
    ) -> Candle:
        if len(row) < 6:
            raise MarketDataError(
                "BloFin price-candle response has fewer than 6 fields."
            )
        open_time_ms = int(row[0])
        return Candle(
            open_time_ms=open_time_ms,
            close_time_ms=(
                self._next_open_time_ms(open_time_ms, interval) - 1
            ),
            open=Decimal(str(row[1])),
            high=Decimal(str(row[2])),
            low=Decimal(str(row[3])),
            close=Decimal(str(row[4])),
            volume=Decimal("0"),
            confirmed=str(row[5]) == "1",
        )

    def _parse_candles(
        self,
        rows: Any,
        interval: str,
    ) -> list[Candle]:
        if rows is None:
            return []
        if not isinstance(rows, list):
            raise MarketDataError("BloFin candle data is not a list.")

        parser = (
            self._parse_trade_candle
            if self.candle_source == "trade"
            else self._parse_price_candle
        )
        candles = [parser(row, interval) for row in rows]
        candles.sort(key=lambda candle: candle.open_time_ms)
        return candles

    def _request_candles(
        self,
        symbol: str,
        interval: str,
        *,
        limit: int,
        after: int | None = None,
        before: int | None = None,
    ) -> list[Candle]:
        if not 1 <= int(limit) <= 1440:
            raise ValueError("limit must be between 1 and 1440.")

        params: dict[str, str | int] = {
            "instId": self.normalize_symbol(symbol),
            "bar": self.normalize_interval(interval),
            "limit": int(limit),
        }
        if after is not None:
            params["after"] = str(int(after))
        if before is not None:
            params["before"] = str(int(before))

        data = self._get(
            self.CANDLE_ENDPOINTS[self.candle_source],
            params,
        )
        return self._parse_candles(data, interval)

    def candles(
        self,
        symbol: str,
        interval: str,
        limit: int = 300,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> list[Candle]:
        if (
            start_time_ms is not None
            and end_time_ms is not None
            and int(start_time_ms) > int(end_time_ms)
        ):
            raise ValueError(
                "start_time_ms cannot be after end_time_ms."
            )

        request_limit = min(1440, max(1, int(limit)))
        after = (
            int(end_time_ms) + 1
            if end_time_ms is not None
            else None
        )
        candles = self._request_candles(
            symbol,
            interval,
            limit=request_limit,
            after=after,
        )

        if start_time_ms is not None:
            candles = [
                candle
                for candle in candles
                if candle.open_time_ms >= int(start_time_ms)
            ]
        if end_time_ms is not None:
            candles = [
                candle
                for candle in candles
                if candle.open_time_ms <= int(end_time_ms)
            ]
        return candles[-request_limit:]

    def iter_candles_between(
        self,
        symbol: str,
        interval: str,
        *,
        start_time_ms: int,
        end_time_ms: int,
    ) -> Iterator[Candle]:
        """
        Yield completed BloFin candles chronologically across any time span.

        BloFin returns newest-first and limits one response to 1440 candles.
        This method pages backwards with the `after` cursor, de-duplicates,
        filters incomplete candles, and finally yields oldest-first.
        """
        start = int(start_time_ms)
        end = int(end_time_ms)
        if start > end:
            return

        cursor_after = end + 1
        collected: dict[int, Candle] = {}
        previous_earliest: int | None = None

        while True:
            batch = self._request_candles(
                symbol,
                interval,
                limit=1440,
                after=cursor_after,
            )
            if not batch:
                break

            for candle in batch:
                if (
                    candle.confirmed
                    and candle.open_time_ms >= start
                    and candle.close_time_ms <= end
                ):
                    collected[candle.open_time_ms] = candle

            earliest = min(
                candle.open_time_ms for candle in batch
            )
            if earliest <= start:
                break
            if previous_earliest is not None and earliest >= previous_earliest:
                break
            if len(batch) < 1440:
                break

            previous_earliest = earliest
            cursor_after = earliest

        for open_time in sorted(collected):
            yield collected[open_time]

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

    def instrument(
        self,
        symbol: str,
        *,
        refresh: bool = False,
    ) -> FuturesInstrument:
        inst_id = self.normalize_symbol(symbol)
        with self._instrument_lock:
            if not refresh and inst_id in self._instrument_cache:
                return self._instrument_cache[inst_id]

        data = self._get(
            "/api/v1/market/instruments",
            {"instId": inst_id},
        )
        if not isinstance(data, list) or not data:
            raise MarketDataError(
                f"BloFin instrument not found: {inst_id}"
            )
        item = data[0]
        if not isinstance(item, dict):
            raise MarketDataError(
                f"BloFin returned invalid instrument data for {inst_id}."
            )

        instrument = FuturesInstrument(
            inst_id=str(item["instId"]),
            base_currency=str(item["baseCurrency"]),
            quote_currency=str(item["quoteCurrency"]),
            settle_currency=str(item.get("settleCurrency") or ""),
            contract_value=Decimal(str(item["contractValue"])),
            min_size_contracts=Decimal(str(item["minSize"])),
            lot_size_contracts=Decimal(str(item["lotSize"])),
            tick_size=Decimal(str(item["tickSize"])),
            max_leverage=Decimal(str(item["maxLeverage"])),
            contract_type=str(item.get("contractType") or "linear"),
            state=str(item.get("state") or ""),
        )
        with self._instrument_lock:
            self._instrument_cache[inst_id] = instrument
        return instrument

    def order_book(
        self,
        symbol: str,
        limit: int = 100,
    ) -> OrderBookSnapshot:
        # The dashboard historically requests up to 5000 Binance levels.
        # BloFin REST supports at most 100 per side, so preserve the interface
        # and safely clamp the exchange request.
        requested_size = max(1, min(100, int(limit)))
        inst_id = self.normalize_symbol(symbol)
        data = self._get(
            "/api/v1/market/books",
            {
                "instId": inst_id,
                "size": requested_size,
            },
        )
        if not isinstance(data, list) or not data:
            raise MarketDataError(
                f"No BloFin order book returned for {inst_id}."
            )
        item = data[0]
        if not isinstance(item, dict):
            raise MarketDataError(
                f"Invalid BloFin order book returned for {inst_id}."
            )

        instrument = self.instrument(inst_id)
        if instrument.contract_type.lower() != "linear":
            raise MarketDataError(
                f"Order-book conversion for {instrument.contract_type} "
                "contracts is not implemented."
            )

        def convert_levels(raw_levels: Any) -> tuple[tuple[Decimal, Decimal], ...]:
            levels: list[tuple[Decimal, Decimal]] = []
            for raw in raw_levels or []:
                if not isinstance(raw, (list, tuple)) or len(raw) < 2:
                    continue
                price = Decimal(str(raw[0]))
                contracts = Decimal(str(raw[1]))
                base_quantity = instrument.contracts_to_base_quantity(
                    contracts
                )
                levels.append((price, base_quantity))
            return tuple(levels)

        timestamp_ms = int(item.get("ts") or 0)
        fetched_at = (
            datetime.fromtimestamp(timestamp_ms / 1000, timezone.utc)
            if timestamp_ms > 0
            else datetime.now(timezone.utc)
        )

        return OrderBookSnapshot(
            last_update_id=timestamp_ms,
            bids=convert_levels(item.get("bids")),
            asks=convert_levels(item.get("asks")),
            fetched_at_iso=fetched_at.isoformat(timespec="seconds"),
        )

    def last_price(self, symbol: str) -> Decimal:
        inst_id = self.normalize_symbol(symbol)
        data = self._get(
            "/api/v1/market/tickers",
            {"instId": inst_id},
        )
        if not isinstance(data, list) or not data:
            raise MarketDataError(
                f"No BloFin ticker returned for {inst_id}."
            )
        return Decimal(str(data[0]["last"]))

    def mark_price(self, symbol: str) -> Decimal:
        inst_id = self.normalize_symbol(symbol)
        data = self._get(
            "/api/v1/market/mark-price",
            {"instId": inst_id},
        )
        if not isinstance(data, list) or not data:
            raise MarketDataError(
                f"No BloFin mark price returned for {inst_id}."
            )
        return Decimal(str(data[0]["markPrice"]))

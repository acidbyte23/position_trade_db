from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable
from urllib.parse import urlencode

import requests


class BloFinPrivateAPIError(RuntimeError):
    """Raised when an authenticated BloFin request cannot be completed."""


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise BloFinPrivateAPIError(
            f"BloFin returned an invalid {field}."
        ) from exc
    if not result.is_finite():
        raise BloFinPrivateAPIError(
            f"BloFin returned a non-finite {field}."
        )
    return result


@dataclass(frozen=True)
class BloFinAccountSnapshot:
    environment: str
    currency: str
    total_equity: Decimal
    equity: Decimal
    cash_balance: Decimal
    available: Decimal
    available_equity: Decimal
    frozen: Decimal
    order_frozen: Decimal
    unrealized_pnl: Decimal
    isolated_equity: Decimal
    bonus: Decimal
    exchange_timestamp_ms: int
    fetched_at: str


@dataclass(frozen=True)
class BloFinAPIKeyInfo:
    uid: str
    api_name: str
    read_only: bool
    bound_ips: tuple[str, ...]


class BloFinPrivateClient:
    """Authenticated BloFin futures account and trading client."""

    LIVE_BASE_URL = "https://openapi.blofin.com"
    DEMO_BASE_URL = "https://demo-trading-openapi.blofin.com"

    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str,
        passphrase: str,
        environment: str = "live",
        timeout: float = 10,
        session: requests.Session | None = None,
        timestamp_ms: Callable[[], int] | None = None,
        nonce_factory: Callable[[], str] | None = None,
    ) -> None:
        env = str(environment or "").strip().lower()
        if env not in {"demo", "live"}:
            raise ValueError("environment must be demo or live.")
        self.environment = env
        self.base_url = (
            self.LIVE_BASE_URL if env == "live" else self.DEMO_BASE_URL
        )
        self.api_key = str(api_key or "").strip()
        self.api_secret = str(api_secret or "").strip()
        self.passphrase = str(passphrase or "").strip()
        if not all((self.api_key, self.api_secret, self.passphrase)):
            raise ValueError("BloFin API key, secret, and passphrase are required.")
        self.timeout = float(timeout)
        self.session = session or requests.Session()
        self._timestamp_ms = timestamp_ms or (lambda: int(time.time() * 1000))
        self._nonce_factory = nonce_factory or (lambda: uuid.uuid4().hex)

    @staticmethod
    def signature(
        *,
        secret: str,
        request_path: str,
        method: str,
        timestamp: str,
        nonce: str,
        body: str = "",
    ) -> str:
        prehash = (
            f"{request_path}{method.upper()}{timestamp}{nonce}{body}"
        )
        hexadecimal = hmac.new(
            secret.encode("utf-8"),
            prehash.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest().encode("ascii")
        return base64.b64encode(hexadecimal).decode("ascii")

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        query = ""
        if params:
            query = "?" + urlencode(
                sorted((key, str(value)) for key, value in params.items())
            )
        request_path = path + query
        body_text = (
            json.dumps(body, separators=(",", ":"), ensure_ascii=False)
            if body is not None
            else ""
        )
        timestamp = str(self._timestamp_ms())
        nonce = str(self._nonce_factory())
        headers = {
            "ACCESS-KEY": self.api_key,
            "ACCESS-SIGN": self.signature(
                secret=self.api_secret,
                request_path=request_path,
                method=method,
                timestamp=timestamp,
                nonce=nonce,
                body=body_text,
            ),
            "ACCESS-TIMESTAMP": timestamp,
            "ACCESS-NONCE": nonce,
            "ACCESS-PASSPHRASE": self.passphrase,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "position-control-blofin-private/1.0",
        }
        try:
            response = self.session.request(
                method.upper(),
                self.base_url + request_path,
                headers=headers,
                data=body_text or None,
                timeout=self.timeout,
            )
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            raise BloFinPrivateAPIError(
                "BloFin could not be reached or rejected the HTTP request."
            ) from exc
        except ValueError as exc:
            raise BloFinPrivateAPIError(
                "BloFin returned a non-JSON response."
            ) from exc

        if not isinstance(payload, dict):
            raise BloFinPrivateAPIError("BloFin returned an invalid response.")
        if str(payload.get("code")) != "0":
            message = str(payload.get("msg") or "request rejected")[:240]
            raise BloFinPrivateAPIError(f"BloFin rejected the request: {message}")
        return payload.get("data")

    def api_key_info(self) -> BloFinAPIKeyInfo:
        data = self._request("GET", "/api/v1/user/query-apikey")
        if not isinstance(data, dict):
            raise BloFinPrivateAPIError(
                "BloFin returned invalid API-key information."
            )
        return BloFinAPIKeyInfo(
            uid=str(data.get("uid") or ""),
            api_name=str(data.get("apiName") or ""),
            read_only=str(data.get("readOnly", "1")) == "1",
            bound_ips=tuple(str(item) for item in (data.get("ips") or [])),
        )

    def futures_account_snapshot(
        self,
        *,
        currency: str = "USDT",
    ) -> BloFinAccountSnapshot:
        data = self._request(
            "GET",
            "/api/v1/account/balance",
            params={"productType": "USDT-FUTURES"},
        )
        if not isinstance(data, dict):
            raise BloFinPrivateAPIError(
                "BloFin returned an invalid futures balance."
            )
        requested_currency = str(currency).strip().upper()
        details = data.get("details")
        if not isinstance(details, list):
            raise BloFinPrivateAPIError(
                "BloFin futures balance did not contain asset details."
            )
        detail = next(
            (
                item
                for item in details
                if isinstance(item, dict)
                and str(item.get("currency", "")).upper()
                == requested_currency
            ),
            None,
        )
        if detail is None:
            raise BloFinPrivateAPIError(
                f"BloFin returned no {requested_currency} futures balance."
            )
        timestamp_ms = int(str(detail.get("ts") or data.get("ts") or "0"))
        if timestamp_ms <= 0:
            raise BloFinPrivateAPIError(
                "BloFin returned an invalid account timestamp."
            )
        return BloFinAccountSnapshot(
            environment=self.environment,
            currency=requested_currency,
            total_equity=_decimal(data.get("totalEquity", "0"), "total equity"),
            equity=_decimal(detail.get("equity", "0"), "equity"),
            cash_balance=_decimal(detail.get("balance", "0"), "cash balance"),
            available=_decimal(detail.get("available", "0"), "available balance"),
            available_equity=_decimal(
                detail.get("availableEquity", "0"), "available equity"
            ),
            frozen=_decimal(detail.get("frozen", "0"), "frozen balance"),
            order_frozen=_decimal(
                detail.get("orderFrozen", "0"), "order-frozen balance"
            ),
            unrealized_pnl=_decimal(
                detail.get("unrealizedPnl")
                or detail.get("isolatedUnrealizedPnl")
                or "0",
                "unrealized PnL",
            ),
            isolated_equity=_decimal(
                detail.get("isolatedEquity", "0"), "isolated equity"
            ),
            bonus=_decimal(detail.get("bonus", "0"), "bonus"),
            exchange_timestamp_ms=timestamp_ms,
            fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

    def _list_response(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        data = self._request("GET", path, params=params)
        if not isinstance(data, list) or not all(
            isinstance(item, dict) for item in data
        ):
            raise BloFinPrivateAPIError(
                f"BloFin returned an invalid list for {path}."
            )
        return [dict(item) for item in data]

    def positions(self) -> list[dict[str, Any]]:
        """Return exchange-authoritative open futures positions."""
        return self._list_response("/api/v1/account/positions")

    def active_orders(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return all currently incomplete regular futures orders."""
        return self._list_response(
            "/api/v1/trade/orders-pending",
            params={"limit": max(1, min(int(limit), 100))},
        )

    def order_history(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return completed futures orders for reliable fill detection."""
        return self._list_response(
            "/api/v1/trade/orders-history",
            params={"limit": max(1, min(int(limit), 100))},
        )

    def active_tpsl_orders(
        self,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return all currently untriggered futures TP/SL orders."""
        return self._list_response(
            "/api/v1/trade/orders-tpsl-pending",
            params={"limit": max(1, min(int(limit), 100))},
        )

    def tpsl_order_history(
        self,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return triggered/cancelled futures TP/SL order history."""
        return self._list_response(
            "/api/v1/trade/orders-tpsl-history",
            params={"limit": max(1, min(int(limit), 100))},
        )

    @staticmethod
    def _history_timestamp_ms(item: dict[str, Any]) -> int | None:
        """
        Return the position-history timestamp used by the AcidByte filter.

        `updateTime` is the authoritative close/update column shown in the UI.
        `createTime` is only a defensive fallback for malformed legacy rows.
        """
        for field in ("updateTime", "createTime"):
            raw = item.get(field)
            if raw in (None, ""):
                continue
            try:
                value = int(str(raw))
            except (TypeError, ValueError):
                continue
            if value < 10_000_000_000:
                value *= 1000
            return value
        return None

    def position_history(
        self,
        *,
        limit: int = 100,
        begin: int | str | None = None,
        end: int | str | None = None,
        all_pages: bool = False,
        max_pages: int = 50,
        updated_since: int | str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Return closed/partially closed futures positions.

        BloFin supports historyId pagination. AcidByte's user-facing date
        filter is intentionally based on the documented `updateTime`, because
        that is also the timestamp displayed in the Account History table.

        When `updated_since` is supplied, the request deliberately does NOT
        send BloFin's `begin` parameter. The exchange's begin-filter behavior
        can differ from the displayed position update/close time. Instead,
        newest-first pages are fetched and filtered locally by `updateTime`.
        """
        page_size = max(1, min(int(limit), 100))

        updated_since_ms: int | None = None
        if updated_since not in (None, ""):
            try:
                updated_since_ms = int(str(updated_since))
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "updated_since must be a Unix timestamp in milliseconds."
                ) from exc
            if updated_since_ms < 10_000_000_000:
                updated_since_ms *= 1000

        base_params: dict[str, Any] = {"limit": page_size}

        # Keep begin/end for backwards compatibility and explicit callers,
        # but never combine API begin with AcidByte's updateTime filter.
        if updated_since_ms is None:
            if begin not in (None, ""):
                base_params["begin"] = str(begin)
            if end not in (None, ""):
                base_params["end"] = str(end)

        if not all_pages and updated_since_ms is None:
            return self._list_response(
                "/api/v1/account/positions-history",
                params=base_params,
            )

        results: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        after: str | None = None

        for _ in range(max(1, int(max_pages))):
            params = dict(base_params)
            if after:
                params["after"] = after

            page = self._list_response(
                "/api/v1/account/positions-history",
                params=params,
            )
            if not page:
                break

            page_timestamps: list[int] = []
            added = 0

            for item in page:
                timestamp_ms = self._history_timestamp_ms(item)
                if timestamp_ms is not None:
                    page_timestamps.append(timestamp_ms)

                if (
                    updated_since_ms is not None
                    and timestamp_ms is not None
                    and timestamp_ms < updated_since_ms
                ):
                    continue

                # If a rare malformed row has no timestamp, keep it only when
                # no date filter is active. A filtered view must be deterministic.
                if updated_since_ms is not None and timestamp_ms is None:
                    continue

                history_id = str(item.get("historyId") or "")
                dedupe_key = history_id or repr(sorted(item.items()))
                if dedupe_key in seen_ids:
                    continue
                seen_ids.add(dedupe_key)
                results.append(item)
                added += 1

            # BloFin returns newest first. Once this page reaches the selected
            # date boundary, all following pages are older and can be skipped.
            if (
                updated_since_ms is not None
                and page_timestamps
                and min(page_timestamps) < updated_since_ms
            ):
                break

            if len(page) < page_size:
                break

            next_after = str(page[-1].get("historyId") or "")
            if not next_after or next_after == after:
                break

            # Without a timestamp boundary, zero newly-added rows means the
            # pagination cursor is cycling/duplicating.
            if updated_since_ms is None and added == 0:
                break

            after = next_after

        return results

    def position_mode(self) -> str:
        data = self._request("GET", "/api/v1/account/position-mode")
        if not isinstance(data, dict):
            raise BloFinPrivateAPIError("BloFin returned invalid position-mode data.")
        mode = str(data.get("positionMode") or "")
        if mode not in {"net_mode", "long_short_mode"}:
            raise BloFinPrivateAPIError("BloFin returned an unknown position mode.")
        return mode

    def set_position_mode(self, position_mode: str) -> str:
        mode = str(position_mode)
        if mode not in {"net_mode", "long_short_mode"}:
            raise ValueError("position_mode must be net_mode or long_short_mode.")
        data = self._request("POST", "/api/v1/account/set-position-mode", body={"positionMode": mode})
        if not isinstance(data, dict):
            raise BloFinPrivateAPIError("BloFin returned invalid position-mode data.")
        return str(data.get("positionMode") or mode)

    @staticmethod
    def _leverage_api_string(
        leverage: str | int | Decimal,
    ) -> str:
        """
        Return BloFin leverage in its canonical whole-number string form.

        NiceGUI commonly gives values such as 3.0 even when the control has an
        integer step. BloFin's leverage endpoint expects strings such as "3",
        not the UI representation "3.0".
        """
        try:
            value = Decimal(str(leverage))
        except Exception as exc:
            raise ValueError("Leverage must be a valid whole number.") from exc
        if not value.is_finite() or value < 1:
            raise ValueError("Leverage must be at least 1x.")
        integral = value.to_integral_value()
        if value != integral:
            raise ValueError(
                "BloFin leverage must be a whole-number multiplier."
            )
        return format(integral, "f")

    def set_leverage(
        self,
        *,
        inst_id: str,
        leverage: str | int | Decimal,
        margin_mode: str,
        position_side: str = "net",
    ) -> dict[str, Any]:
        margin_mode_value = str(margin_mode).strip().lower()
        position_side_value = str(position_side).strip().lower()
        if margin_mode_value not in {"cross", "isolated"}:
            raise ValueError("margin_mode must be cross or isolated.")

        body: dict[str, Any] = {
            "instId": str(inst_id),
            "leverage": self._leverage_api_string(leverage),
            "marginMode": margin_mode_value,
        }
        # BloFin only requires positionSide here for isolated margin while the
        # account is in long/short (hedge) mode.
        if (
            margin_mode_value == "isolated"
            and position_side_value in {"long", "short"}
        ):
            body["positionSide"] = position_side_value

        data = self._request(
            "POST",
            "/api/v1/account/set-leverage",
            body=body,
        )
        if not isinstance(data, dict):
            raise BloFinPrivateAPIError(
                "BloFin returned invalid leverage data."
            )
        return dict(data)

    @staticmethod
    def _single_order_result(data: Any, action: str) -> dict[str, Any]:
        item = data[0] if isinstance(data, list) and data else data
        if not isinstance(item, dict):
            raise BloFinPrivateAPIError(f"BloFin returned invalid {action} data.")
        if str(item.get("code", "0")) != "0":
            raise BloFinPrivateAPIError(
                f"BloFin rejected the {action}: {item.get('msg') or 'unknown error'}"
            )
        return dict(item)

    def place_order(
        self,
        *,
        inst_id: str,
        margin_mode: str,
        position_side: str,
        side: str,
        order_type: str,
        size: str | int | Decimal,
        price: str | int | Decimal | None = None,
        reduce_only: bool = False,
        client_order_id: str | None = None,
        take_profit: str | int | Decimal | None = None,
        stop_loss: str | int | Decimal | None = None,
        tp_trigger_price_type: str = "last",
        sl_trigger_price_type: str = "last",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "instId": str(inst_id),
            "marginMode": str(margin_mode),
            "positionSide": str(position_side),
            "side": str(side),
            "orderType": str(order_type),
            "size": str(size),
            "reduceOnly": "true" if reduce_only else "false",
        }
        if str(order_type) != "market":
            if price in (None, ""):
                raise ValueError("A non-market BloFin order requires a price.")
            body["price"] = str(price)
        if client_order_id:
            body["clientOrderId"] = str(client_order_id)[:32]
        if take_profit not in (None, ""):
            body.update({
                "tpTriggerPrice": str(take_profit),
                "tpOrderPrice": "-1",
                "tpTriggerPriceType": str(tp_trigger_price_type),
            })
        if stop_loss not in (None, ""):
            body.update({
                "slTriggerPrice": str(stop_loss),
                "slOrderPrice": "-1",
                "slTriggerPriceType": str(sl_trigger_price_type),
            })
        data = self._request("POST", "/api/v1/trade/order", body=body)
        return self._single_order_result(data, "order")

    def cancel_order(
        self,
        *,
        order_id: str,
        inst_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"orderId": str(order_id)}
        if inst_id:
            body["instId"] = str(inst_id)
        if client_order_id:
            body["clientOrderId"] = str(client_order_id)[:32]
        data = self._request("POST", "/api/v1/trade/cancel-order", body=body)
        return self._single_order_result(data, "cancellation")

    def close_position_market(
        self,
        *,
        inst_id: str,
        margin_mode: str,
        position_side: str,
        side: str,
        size: str | int | Decimal,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        close_side = "sell" if str(side).lower() in {"long", "buy"} else "buy"
        return self.place_order(
            inst_id=inst_id,
            margin_mode=margin_mode,
            position_side=position_side,
            side=close_side,
            order_type="market",
            size=size,
            reduce_only=True,
            client_order_id=client_order_id,
        )


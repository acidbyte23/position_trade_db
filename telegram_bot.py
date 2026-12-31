from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

from auth_store import AuthStore, MagicLinkRateLimitError
from blofin_private import BloFinAccountSnapshot, BloFinPrivateClient
from email_sender import MagicLinkEmailSender
from exchange_credentials import ExchangeCredentialStore
from price_alerts import PriceAlertRecord, PriceAlertStore, normalize_symbol
from user_workspace import UserWorkspaceManager, WorkspaceNotInitializedError

import requests
from sqlalchemy import delete, insert, select, update

from database import (
    AppDatabase,
    telegram_bot_state,
    telegram_connections,
    telegram_exchange_outbox,
    telegram_link_tokens,
    telegram_notification_outbox,
    trades,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return (value or _utc_now()).astimezone(timezone.utc).isoformat(
        timespec="seconds"
    )


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class TelegramError(RuntimeError):
    pass


class TelegramNotConfiguredError(TelegramError):
    pass


class TelegramLinkError(TelegramError):
    pass


@dataclass(frozen=True)
class TelegramConfig:
    bot_token: str
    bot_username: str
    link_ttl_seconds: int = 900
    poll_timeout_seconds: int = 25
    delivery_interval_seconds: float = 5.0
    blofin_poll_interval_seconds: float = 10.0
    price_alert_poll_interval_seconds: float = 5.0
    website_url: str = "http://127.0.0.1:8080"
    magic_link_ttl_minutes: int = 15
    magic_link_min_interval_seconds: int = 60
    onboarding_ttl_seconds: int = 900

    @classmethod
    def from_environment(cls) -> "TelegramConfig":
        return cls(
            bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            bot_username=os.getenv("TELEGRAM_BOT_USERNAME", "")
            .strip()
            .lstrip("@"),
            link_ttl_seconds=max(
                60,
                int(os.getenv("TELEGRAM_LINK_TTL_SECONDS", "900")),
            ),
            poll_timeout_seconds=max(
                1,
                min(
                    50,
                    int(os.getenv("TELEGRAM_POLL_TIMEOUT_SECONDS", "25")),
                ),
            ),
            delivery_interval_seconds=max(
                1.0,
                float(
                    os.getenv(
                        "TELEGRAM_DELIVERY_INTERVAL_SECONDS",
                        "5",
                    )
                ),
            ),
            blofin_poll_interval_seconds=max(
                5.0,
                float(
                    os.getenv(
                        "TELEGRAM_BLOFIN_POLL_INTERVAL_SECONDS",
                        "10",
                    )
                ),
            ),
            price_alert_poll_interval_seconds=max(
                2.0,
                float(
                    os.getenv(
                        "TELEGRAM_PRICE_ALERT_POLL_INTERVAL_SECONDS",
                        "5",
                    )
                ),
            ),
            website_url=os.getenv(
                "APP_BASE_URL",
                "http://127.0.0.1:8080",
            ).strip().rstrip("/"),
            magic_link_ttl_minutes=max(
                1,
                int(os.getenv("MAGIC_LINK_TTL_MINUTES", "15")),
            ),
            magic_link_min_interval_seconds=max(
                0,
                int(
                    os.getenv(
                        "MAGIC_LINK_MIN_INTERVAL_SECONDS",
                        "60",
                    )
                ),
            ),
            onboarding_ttl_seconds=max(
                300,
                int(
                    os.getenv(
                        "TELEGRAM_ONBOARDING_TTL_SECONDS",
                        "900",
                    )
                ),
            ),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.bot_username)


@dataclass(frozen=True)
class TelegramConnectionRecord:
    user_id: str
    chat_id: int
    telegram_user_id: int | None
    telegram_username: str | None
    first_name: str | None
    linked_at: str
    notifications_enabled: bool


@dataclass(frozen=True)
class TelegramLinkRequest:
    token: str
    expires_at: str


@dataclass(frozen=True)
class TelegramOutboxRecord:
    id: int
    user_id: str
    trade_id: str
    event_type: str
    payload: dict[str, Any]
    attempts: int


@dataclass(frozen=True)
class TelegramExchangeOutboxRecord:
    id: int
    user_id: str
    exchange: str
    environment: str
    exchange_event_id: str
    event_type: str
    payload: dict[str, Any]
    attempts: int


class TelegramStore:
    """MariaDB persistence for Telegram linking and reliable delivery."""

    OFFSET_KEY = "telegram_get_updates_offset"

    def __init__(self, database: AppDatabase) -> None:
        self.database = database
        self._lock = threading.RLock()

    @staticmethod
    def _connection_from_row(row: Any) -> TelegramConnectionRecord:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        return TelegramConnectionRecord(
            user_id=str(mapping["user_id"]),
            chat_id=int(mapping["chat_id"]),
            telegram_user_id=(
                int(mapping["telegram_user_id"])
                if mapping["telegram_user_id"] is not None
                else None
            ),
            telegram_username=(
                str(mapping["telegram_username"])
                if mapping["telegram_username"] is not None
                else None
            ),
            first_name=(
                str(mapping["first_name"])
                if mapping["first_name"] is not None
                else None
            ),
            linked_at=str(mapping["linked_at"]),
            notifications_enabled=bool(mapping["notifications_enabled"]),
        )

    def create_link_request(
        self,
        user_id: str,
        *,
        ttl_seconds: int = 900,
    ) -> TelegramLinkRequest:
        if ttl_seconds < 60:
            raise ValueError("Telegram link TTL must be at least 60 seconds.")

        token = secrets.token_urlsafe(24)
        token_hash = _hash_token(token)
        now = _utc_now()
        expires = now + timedelta(seconds=ttl_seconds)

        with self._lock, self.database.begin() as connection:
            connection.execute(
                update(telegram_link_tokens)
                .where(
                    (telegram_link_tokens.c.user_id == str(user_id))
                    & (telegram_link_tokens.c.consumed_at.is_(None))
                )
                .values(consumed_at=_iso(now))
            )
            connection.execute(
                insert(telegram_link_tokens).values(
                    token_hash=token_hash,
                    user_id=str(user_id),
                    created_at=_iso(now),
                    expires_at=_iso(expires),
                    consumed_at=None,
                )
            )

        return TelegramLinkRequest(token=token, expires_at=_iso(expires))

    def consume_link_token(
        self,
        token: str,
        *,
        chat_id: int,
        telegram_user_id: int | None,
        telegram_username: str | None,
        first_name: str | None,
    ) -> TelegramConnectionRecord:
        if not token or len(token) < 20:
            raise TelegramLinkError(
                "This Telegram connection link is invalid or expired."
            )

        token_hash = _hash_token(token)
        now = _utc_now()

        with self._lock, self.database.begin() as connection:
            row = connection.execute(
                select(telegram_link_tokens).where(
                    telegram_link_tokens.c.token_hash == token_hash
                )
            ).mappings().first()
            if row is None:
                raise TelegramLinkError(
                    "This Telegram connection link is invalid or expired."
                )
            if row["consumed_at"] is not None:
                raise TelegramLinkError(
                    "This Telegram connection link has already been used."
                )
            if _parse_iso(str(row["expires_at"])) <= now:
                connection.execute(
                    update(telegram_link_tokens)
                    .where(telegram_link_tokens.c.token_hash == token_hash)
                    .values(consumed_at=_iso(now))
                )
                raise TelegramLinkError(
                    "This Telegram connection link has expired."
                )

            user_id = str(row["user_id"])
            existing_chat = connection.execute(
                select(telegram_connections.c.user_id).where(
                    telegram_connections.c.chat_id == int(chat_id)
                )
            ).first()
            if (
                existing_chat is not None
                and str(existing_chat.user_id) != user_id
            ):
                raise TelegramLinkError(
                    "This Telegram chat is already connected to another "
                    "Position Control account."
                )

            existing_user = connection.execute(
                select(telegram_connections.c.user_id).where(
                    telegram_connections.c.user_id == user_id
                )
            ).first()
            values = {
                "chat_id": int(chat_id),
                "telegram_user_id": (
                    int(telegram_user_id)
                    if telegram_user_id is not None
                    else None
                ),
                "telegram_username": (
                    str(telegram_username)[:64]
                    if telegram_username
                    else None
                ),
                "first_name": (
                    str(first_name)[:128] if first_name else None
                ),
                "linked_at": _iso(now),
                "notifications_enabled": True,
            }
            if existing_user is None:
                connection.execute(
                    insert(telegram_connections).values(
                        user_id=user_id,
                        **values,
                    )
                )
            else:
                connection.execute(
                    update(telegram_connections)
                    .where(telegram_connections.c.user_id == user_id)
                    .values(**values)
                )

            connection.execute(
                update(telegram_link_tokens)
                .where(telegram_link_tokens.c.token_hash == token_hash)
                .values(consumed_at=_iso(now))
            )

        result = self.get_connection(user_id)
        if result is None:
            raise TelegramLinkError(
                "Telegram was linked but the connection could not be read."
            )
        return result

    def get_connection(
        self,
        user_id: str,
    ) -> TelegramConnectionRecord | None:
        with self.database.connect() as connection:
            row = connection.execute(
                select(telegram_connections).where(
                    telegram_connections.c.user_id == str(user_id)
                )
            ).mappings().first()
        return self._connection_from_row(row) if row is not None else None

    def get_connection_by_chat(
        self,
        chat_id: int,
    ) -> TelegramConnectionRecord | None:
        with self.database.connect() as connection:
            row = connection.execute(
                select(telegram_connections).where(
                    telegram_connections.c.chat_id == int(chat_id)
                )
            ).mappings().first()
        return self._connection_from_row(row) if row is not None else None

    def list_enabled_connections(self) -> list[TelegramConnectionRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                select(telegram_connections).where(
                    telegram_connections.c.notifications_enabled == True  # noqa: E712
                )
            ).mappings().all()
        return [self._connection_from_row(row) for row in rows]

    def list_all_connections(self) -> list[TelegramConnectionRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                select(telegram_connections)
            ).mappings().all()
        return [self._connection_from_row(row) for row in rows]

    @staticmethod
    def blofin_alert_state_key(user_id: str) -> str:
        digest = hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()
        return f"blofin_alert_init:{digest[:32]}"

    def set_notifications_enabled(
        self,
        user_id: str,
        enabled: bool,
    ) -> bool:
        values: dict[str, Any] = {
            "notifications_enabled": bool(enabled)
        }
        # Re-enabling starts a new notification window. Trades which closed
        # while notifications were disabled are deliberately not backfilled.
        if enabled:
            values["linked_at"] = _iso()
        with self.database.begin() as connection:
            result = connection.execute(
                update(telegram_connections)
                .where(telegram_connections.c.user_id == str(user_id))
                .values(**values)
            )
        if enabled:
            self.delete_state(self.blofin_alert_state_key(user_id))
        return bool(result.rowcount)

    def disconnect_user(self, user_id: str) -> bool:
        with self.database.begin() as connection:
            result = connection.execute(
                delete(telegram_connections).where(
                    telegram_connections.c.user_id == str(user_id)
                )
            )
        return bool(result.rowcount)

    def disconnect_chat(self, chat_id: int) -> bool:
        with self.database.begin() as connection:
            result = connection.execute(
                delete(telegram_connections).where(
                    telegram_connections.c.chat_id == int(chat_id)
                )
            )
        return bool(result.rowcount)

    def get_update_offset(self) -> int:
        with self.database.connect() as connection:
            row = connection.execute(
                select(telegram_bot_state.c.state_value).where(
                    telegram_bot_state.c.state_key == self.OFFSET_KEY
                )
            ).first()
        return int(row.state_value) if row is not None else 0

    def set_update_offset(self, offset: int) -> None:
        with self.database.begin() as connection:
            existing = connection.execute(
                select(telegram_bot_state.c.state_key).where(
                    telegram_bot_state.c.state_key == self.OFFSET_KEY
                )
            ).first()
            values = {
                "state_value": str(int(offset)),
                "updated_at": _iso(),
            }
            if existing is None:
                connection.execute(
                    insert(telegram_bot_state).values(
                        state_key=self.OFFSET_KEY,
                        **values,
                    )
                )
            else:
                connection.execute(
                    update(telegram_bot_state)
                    .where(telegram_bot_state.c.state_key == self.OFFSET_KEY)
                    .values(**values)
                )


    @staticmethod
    def _chat_state_key(chat_id: int) -> str:
        return f"telegram_chat:{int(chat_id)}"

    @staticmethod
    def _magic_state_key(token_hash: str) -> str:
        return f"telegram_magic:{token_hash[:40]}"

    def get_state(self, key: str) -> str | None:
        with self.database.connect() as connection:
            row = connection.execute(
                select(telegram_bot_state.c.state_value).where(
                    telegram_bot_state.c.state_key == str(key)
                )
            ).first()
        return str(row.state_value) if row is not None else None

    def set_state(self, key: str, value: str) -> None:
        with self.database.begin() as connection:
            existing = connection.execute(
                select(telegram_bot_state.c.state_key).where(
                    telegram_bot_state.c.state_key == str(key)
                )
            ).first()
            values = {
                "state_value": str(value),
                "updated_at": _iso(),
            }
            if existing is None:
                connection.execute(
                    insert(telegram_bot_state).values(
                        state_key=str(key),
                        **values,
                    )
                )
            else:
                connection.execute(
                    update(telegram_bot_state)
                    .where(telegram_bot_state.c.state_key == str(key))
                    .values(**values)
                )

    def delete_state(self, key: str) -> None:
        with self.database.begin() as connection:
            connection.execute(
                delete(telegram_bot_state).where(
                    telegram_bot_state.c.state_key == str(key)
                )
            )

    def begin_email_onboarding(
        self,
        *,
        chat_id: int,
        telegram_user_id: int | None,
        telegram_username: str | None,
        first_name: str | None,
        ttl_seconds: int,
    ) -> None:
        expires = _utc_now() + timedelta(seconds=max(300, ttl_seconds))
        payload = {
            "state": "awaiting_email",
            "chat_id": int(chat_id),
            "telegram_user_id": telegram_user_id,
            "telegram_username": telegram_username,
            "first_name": first_name,
            "expires_at": _iso(expires),
        }
        self.set_state(
            self._chat_state_key(chat_id),
            json.dumps(payload),
        )

    def get_email_onboarding(
        self,
        chat_id: int,
    ) -> dict[str, Any] | None:
        raw = self.get_state(self._chat_state_key(chat_id))
        if not raw:
            return None
        try:
            payload = dict(json.loads(raw))
            if _parse_iso(str(payload["expires_at"])) <= _utc_now():
                self.delete_state(self._chat_state_key(chat_id))
                return None
            return payload
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            self.delete_state(self._chat_state_key(chat_id))
            return None

    def cancel_email_onboarding(self, chat_id: int) -> None:
        self.delete_state(self._chat_state_key(chat_id))

    def register_email_magic_link(
        self,
        *,
        raw_token: str,
        user_id: str,
        email: str,
        chat_id: int,
        telegram_user_id: int | None,
        telegram_username: str | None,
        first_name: str | None,
        expires_at: str,
    ) -> None:
        token_hash = _hash_token(raw_token)
        payload = {
            "state": "email_sent",
            "token_hash": token_hash,
            "user_id": str(user_id),
            "email": str(email),
            "chat_id": int(chat_id),
            "telegram_user_id": telegram_user_id,
            "telegram_username": telegram_username,
            "first_name": first_name,
            "expires_at": str(expires_at),
        }
        serialized = json.dumps(payload)
        self.set_state(self._magic_state_key(token_hash), serialized)
        self.set_state(self._chat_state_key(chat_id), serialized)

    def discard_email_magic_link(self, raw_token: str, chat_id: int) -> None:
        token_hash = _hash_token(raw_token)
        self.delete_state(self._magic_state_key(token_hash))
        self.delete_state(self._chat_state_key(chat_id))

    def connect_verified_chat(
        self,
        *,
        user_id: str,
        chat_id: int,
        telegram_user_id: int | None,
        telegram_username: str | None,
        first_name: str | None,
    ) -> TelegramConnectionRecord:
        now = _utc_now()
        with self._lock, self.database.begin() as connection:
            existing_chat = connection.execute(
                select(telegram_connections.c.user_id).where(
                    telegram_connections.c.chat_id == int(chat_id)
                )
            ).first()
            if (
                existing_chat is not None
                and str(existing_chat.user_id) != str(user_id)
            ):
                raise TelegramLinkError(
                    "This Telegram chat is already connected to another "
                    "Position Control account."
                )

            existing_user = connection.execute(
                select(telegram_connections.c.user_id).where(
                    telegram_connections.c.user_id == str(user_id)
                )
            ).first()
            values = {
                "chat_id": int(chat_id),
                "telegram_user_id": (
                    int(telegram_user_id)
                    if telegram_user_id is not None
                    else None
                ),
                "telegram_username": (
                    str(telegram_username)[:64]
                    if telegram_username
                    else None
                ),
                "first_name": (
                    str(first_name)[:128] if first_name else None
                ),
                "linked_at": _iso(now),
                "notifications_enabled": True,
            }
            if existing_user is None:
                connection.execute(
                    insert(telegram_connections).values(
                        user_id=str(user_id),
                        **values,
                    )
                )
            else:
                connection.execute(
                    update(telegram_connections)
                    .where(
                        telegram_connections.c.user_id == str(user_id)
                    )
                    .values(**values)
                )

        result = self.get_connection(str(user_id))
        if result is None:
            raise TelegramLinkError(
                "Telegram was linked but the connection could not be read."
            )
        return result

    def complete_email_magic_link(
        self,
        raw_token: str,
        verified_user_id: str,
    ) -> TelegramConnectionRecord | None:
        if not raw_token:
            return None
        token_hash = _hash_token(raw_token)
        key = self._magic_state_key(token_hash)
        raw = self.get_state(key)
        if not raw:
            return None
        try:
            payload = dict(json.loads(raw))
            if str(payload.get("token_hash")) != token_hash:
                return None
            if str(payload.get("user_id")) != str(verified_user_id):
                return None
            if _parse_iso(str(payload["expires_at"])) <= _utc_now():
                self.delete_state(key)
                self.delete_state(
                    self._chat_state_key(int(payload["chat_id"]))
                )
                return None
            connection = self.connect_verified_chat(
                user_id=str(verified_user_id),
                chat_id=int(payload["chat_id"]),
                telegram_user_id=(
                    int(payload["telegram_user_id"])
                    if payload.get("telegram_user_id") is not None
                    else None
                ),
                telegram_username=payload.get("telegram_username"),
                first_name=payload.get("first_name"),
            )
            self.delete_state(key)
            self.delete_state(
                self._chat_state_key(connection.chat_id)
            )
            return connection
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            self.delete_state(key)
            return None

    def enqueue_missing_trade_notifications(self) -> int:
        """Queue unsent limit fills and SL/TP closures after linking."""
        queued = 0
        with self._lock, self.database.begin() as connection:
            candidates = connection.execute(
                select(
                    trades.c.id,
                    trades.c.user_id,
                    trades.c.status,
                    trades.c.closed_at,
                    trades.c.payload,
                    telegram_connections.c.linked_at,
                )
                .select_from(
                    trades.join(
                        telegram_connections,
                        trades.c.user_id == telegram_connections.c.user_id,
                    )
                )
                .where(
                    telegram_connections.c.notifications_enabled == True  # noqa: E712
                )
                .order_by(trades.c.opened_at, trades.c.id)
            ).mappings().all()

            for row in candidates:
                payload = dict(row["payload"] or {})
                linked_at = str(row["linked_at"])
                events: list[str] = []
                filled_at = str(payload.get("filled_at") or "")
                if (
                    payload.get("order_type") in {
                        "limit", "post_only", "ioc", "fok"
                    }
                    and filled_at
                    and filled_at >= linked_at
                ):
                    events.append("limit_filled")

                reason = str(payload.get("close_reason") or "")
                closed_at = str(row["closed_at"] or "")
                if (
                    row["status"] == "closed"
                    and reason in {"stop_loss", "take_profit"}
                    and closed_at
                    and closed_at >= linked_at
                ):
                    events.append(reason)

                for event_type in events:
                    existing = connection.execute(
                        select(telegram_notification_outbox.c.id).where(
                            (telegram_notification_outbox.c.user_id == str(row["user_id"]))
                            & (telegram_notification_outbox.c.trade_id == str(row["id"]))
                            & (telegram_notification_outbox.c.event_type == event_type)
                        )
                    ).first()
                    if existing is not None:
                        continue

                    connection.execute(
                        insert(telegram_notification_outbox).values(
                            user_id=str(row["user_id"]),
                            trade_id=str(row["id"]),
                            event_type=event_type,
                            payload=payload,
                            created_at=_iso(),
                            sent_at=None,
                            attempts=0,
                            last_error=None,
                        )
                    )
                    queued += 1
        return queued

    def list_pending(self, *, limit: int = 100) -> list[TelegramOutboxRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                select(telegram_notification_outbox)
                .where(telegram_notification_outbox.c.sent_at.is_(None))
                .order_by(
                    telegram_notification_outbox.c.created_at,
                    telegram_notification_outbox.c.id,
                )
                .limit(max(1, int(limit)))
            ).mappings().all()

        return [
            TelegramOutboxRecord(
                id=int(row["id"]),
                user_id=str(row["user_id"]),
                trade_id=str(row["trade_id"]),
                event_type=str(row["event_type"]),
                payload=dict(row["payload"] or {}),
                attempts=int(row["attempts"] or 0),
            )
            for row in rows
        ]

    def mark_sent(self, outbox_id: int) -> None:
        with self.database.begin() as connection:
            connection.execute(
                update(telegram_notification_outbox)
                .where(telegram_notification_outbox.c.id == int(outbox_id))
                .values(
                    sent_at=_iso(),
                    attempts=telegram_notification_outbox.c.attempts + 1,
                    last_error=None,
                )
            )

    def mark_failed(self, outbox_id: int, error: str) -> None:
        with self.database.begin() as connection:
            connection.execute(
                update(telegram_notification_outbox)
                .where(telegram_notification_outbox.c.id == int(outbox_id))
                .values(
                    attempts=telegram_notification_outbox.c.attempts + 1,
                    last_error=str(error)[:2000],
                )
            )

    def mark_cancelled(self, outbox_id: int, reason: str) -> None:
        with self.database.begin() as connection:
            connection.execute(
                update(telegram_notification_outbox)
                .where(telegram_notification_outbox.c.id == int(outbox_id))
                .values(
                    sent_at=_iso(),
                    attempts=telegram_notification_outbox.c.attempts + 1,
                    last_error=f"cancelled: {str(reason)[:1900]}",
                )
            )

    def enqueue_exchange_notification(
        self,
        *,
        user_id: str,
        exchange: str,
        environment: str,
        exchange_event_id: str,
        event_type: str,
        payload: dict[str, Any],
        deliver: bool = True,
    ) -> bool:
        """Persist one deduplicated exchange event for reliable delivery."""
        with self._lock, self.database.begin() as connection:
            existing = connection.execute(
                select(telegram_exchange_outbox.c.id).where(
                    (telegram_exchange_outbox.c.user_id == str(user_id))
                    & (telegram_exchange_outbox.c.exchange == str(exchange))
                    & (
                        telegram_exchange_outbox.c.environment
                        == str(environment)
                    )
                    & (
                        telegram_exchange_outbox.c.exchange_event_id
                        == str(exchange_event_id)
                    )
                    & (
                        telegram_exchange_outbox.c.event_type
                        == str(event_type)
                    )
                )
            ).first()
            if existing is not None:
                return False
            now = _iso()
            connection.execute(
                insert(telegram_exchange_outbox).values(
                    user_id=str(user_id),
                    exchange=str(exchange),
                    environment=str(environment),
                    exchange_event_id=str(exchange_event_id)[:128],
                    event_type=str(event_type),
                    payload=dict(payload),
                    created_at=now,
                    sent_at=None if deliver else now,
                    attempts=0,
                    last_error=None if deliver else "baseline: not delivered",
                )
            )
        return True

    def list_pending_exchange(
        self,
        *,
        limit: int = 100,
    ) -> list[TelegramExchangeOutboxRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                select(telegram_exchange_outbox)
                .where(telegram_exchange_outbox.c.sent_at.is_(None))
                .order_by(
                    telegram_exchange_outbox.c.created_at,
                    telegram_exchange_outbox.c.id,
                )
                .limit(max(1, int(limit)))
            ).mappings().all()
        return [
            TelegramExchangeOutboxRecord(
                id=int(row["id"]),
                user_id=str(row["user_id"]),
                exchange=str(row["exchange"]),
                environment=str(row["environment"]),
                exchange_event_id=str(row["exchange_event_id"]),
                event_type=str(row["event_type"]),
                payload=dict(row["payload"] or {}),
                attempts=int(row["attempts"] or 0),
            )
            for row in rows
        ]

    def mark_exchange_sent(self, outbox_id: int) -> None:
        with self.database.begin() as connection:
            connection.execute(
                update(telegram_exchange_outbox)
                .where(telegram_exchange_outbox.c.id == int(outbox_id))
                .values(
                    sent_at=_iso(),
                    attempts=telegram_exchange_outbox.c.attempts + 1,
                    last_error=None,
                )
            )

    def mark_exchange_failed(self, outbox_id: int, error: str) -> None:
        with self.database.begin() as connection:
            connection.execute(
                update(telegram_exchange_outbox)
                .where(telegram_exchange_outbox.c.id == int(outbox_id))
                .values(
                    attempts=telegram_exchange_outbox.c.attempts + 1,
                    last_error=str(error)[:2000],
                )
            )

    def mark_exchange_cancelled(self, outbox_id: int, reason: str) -> None:
        with self.database.begin() as connection:
            connection.execute(
                update(telegram_exchange_outbox)
                .where(telegram_exchange_outbox.c.id == int(outbox_id))
                .values(
                    sent_at=_iso(),
                    attempts=telegram_exchange_outbox.c.attempts + 1,
                    last_error=f"cancelled: {str(reason)[:1900]}",
                )
            )


class TelegramBotClient:
    """Minimal HTTPS client for the official Telegram Bot API."""

    def __init__(
        self,
        token: str,
        *,
        session: requests.Session | None = None,
    ) -> None:
        if not token:
            raise TelegramNotConfiguredError(
                "TELEGRAM_BOT_TOKEN is not configured."
            )
        self.session = session or requests.Session()
        self.base_url = f"https://api.telegram.org/bot{token}"
        self._request_lock = threading.Lock()

    def call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: tuple[float, float] = (5.0, 35.0),
    ) -> Any:
        with self._request_lock:
            response = self.session.post(
                f"{self.base_url}/{method}",
                json=payload or {},
                timeout=timeout,
            )
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise TelegramError(
                str(data.get("description") or "Telegram API request failed.")
            )
        return data.get("result")

    def get_me(self) -> dict[str, Any]:
        return dict(self.call("getMe"))

    def set_commands(self, commands: list[dict[str, str]]) -> bool:
        return bool(self.call("setMyCommands", {"commands": commands}))

    def get_updates(
        self,
        *,
        offset: int,
        timeout_seconds: int,
    ) -> list[dict[str, Any]]:
        result = self.call(
            "getUpdates",
            {
                "offset": int(offset),
                "timeout": int(timeout_seconds),
                "allowed_updates": ["message"],
            },
            timeout=(5.0, float(timeout_seconds) + 10.0),
        )
        return [dict(item) for item in result or []]

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": int(chat_id),
            "text": text,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return dict(self.call("sendMessage", payload))


DONATION_ADDRESS = "0x2dda5d9966dca1fb1cbf087296d3921626e553a6"

BUTTON_PORTFOLIO = "📊 Portfolio status"
BUTTON_TRADES = "📋 Open trades"
BUTTON_PRICE_ALERTS = "🎯 Price alerts"
BUTTON_ADD_PRICE_ALERT = "➕ Add price alert"
BUTTON_ALERT_ABOVE = "⬆️ Above"
BUTTON_ALERT_BELOW = "⬇️ Below"
BUTTON_MAIN_MENU = "↩️ Main menu"
BUTTON_ENABLE_ALERTS = "🔔 Enable alerts"
BUTTON_DISABLE_ALERTS = "🔕 Disable alerts"
BUTTON_TEST = "🧪 Test alert"
BUTTON_STATUS = "ℹ️ Connection status"
BUTTON_WEBSITE = "🌐 Open website"
BUTTON_DONATE = "☕ Donate"
BUTTON_HELP = "❓ Help"
BUTTON_DISCONNECT = "🔌 Disconnect"
BUTTON_ACCOUNT = "✉️ Create / log in"
BUTTON_CANCEL = "↩️ Cancel"


def telegram_linked_menu(notifications_enabled: bool) -> dict[str, Any]:
    # Alert preferences and test delivery remain available through commands
    # and the web Account page, but stay out of the compact chat keyboard.
    _ = notifications_enabled
    return {
        "keyboard": [
            [{"text": BUTTON_PORTFOLIO}, {"text": BUTTON_TRADES}],
            [{"text": BUTTON_PRICE_ALERTS}, {"text": BUTTON_STATUS}],
            [{"text": BUTTON_WEBSITE}, {"text": BUTTON_DONATE}],
            [{"text": BUTTON_HELP}, {"text": BUTTON_DISCONNECT}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
        "input_field_placeholder": "Choose an action",
    }


def telegram_price_alert_menu() -> dict[str, Any]:
    return {
        "keyboard": [
            [{"text": BUTTON_ADD_PRICE_ALERT}],
            [{"text": BUTTON_MAIN_MENU}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def telegram_price_alert_direction_menu() -> dict[str, Any]:
    return {
        "keyboard": [
            [{"text": BUTTON_ALERT_ABOVE}, {"text": BUTTON_ALERT_BELOW}],
            [{"text": BUTTON_CANCEL}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def telegram_unlinked_menu() -> dict[str, Any]:
    return {
        "keyboard": [
            [{"text": BUTTON_ACCOUNT}],
            [{"text": BUTTON_WEBSITE}, {"text": BUTTON_DONATE}],
            [{"text": BUTTON_HELP}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
        "input_field_placeholder": "Create or connect an account",
    }


def telegram_email_menu() -> dict[str, Any]:
    return {
        "keyboard": [[{"text": BUTTON_CANCEL}]],
        "resize_keyboard": True,
        "is_persistent": True,
        "one_time_keyboard": False,
        "input_field_placeholder": "Enter your email address",
    }


def telegram_remove_menu() -> dict[str, Any]:
    return {"remove_keyboard": True}


def telegram_website_button(url: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "Open Position Control", "url": url}]
        ]
    }


def telegram_donation_buttons() -> dict[str, Any]:
    """Explorer links for the shared ETH/BNB EVM donation address."""
    return {
        "inline_keyboard": [
            [
                {
                    "text": "View on Etherscan",
                    "url": (
                        "https://etherscan.io/address/"
                        f"{DONATION_ADDRESS}"
                    ),
                },
                {
                    "text": "View on BscScan",
                    "url": (
                        "https://bscscan.com/address/"
                        f"{DONATION_ADDRESS}"
                    ),
                },
            ]
        ]
    }


def _decimal_text(
    value: Any,
    *,
    signed: bool = False,
    places: int = 2,
) -> str:
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            raise InvalidOperation
    except (InvalidOperation, TypeError, ValueError):
        return html.escape(str(value if value is not None else "—"))
    return f"{number:+,.{places}f}" if signed else f"{number:,.{places}f}"


def _price_text(value: Any) -> str:
    if value in (None, ""):
        return "—"
    try:
        number = Decimal(str(value))
        magnitude = abs(number)
        places = 2 if magnitude >= 1000 else 4 if magnitude >= 1 else 8
        return f"{number:,.{places}f}".rstrip("0").rstrip(".")
    except (InvalidOperation, TypeError, ValueError):
        return html.escape(str(value))


def format_trade_notification(trade: dict[str, Any]) -> str:
    reason = str(trade.get("close_reason") or "")
    title = (
        "✅ TAKE PROFIT HIT"
        if reason == "take_profit"
        else "🛑 STOP LOSS HIT"
    )
    symbol = html.escape(str(trade.get("symbol") or "Unknown"))
    side = html.escape(str(trade.get("side") or "").upper())
    trade_id = html.escape(str(trade.get("id") or "")[:8])
    entry = html.escape(str(trade.get("entry_price") or "—"))
    exit_price = html.escape(str(trade.get("exit_price") or "—"))
    quantity = html.escape(str(trade.get("quantity") or "—"))
    net_pnl = _decimal_text(trade.get("net_pnl") or "0", signed=True)
    closed_at = html.escape(
        str(
            trade.get("trigger_candle_close_time")
            or trade.get("closed_at")
            or "—"
        )
    )
    source = html.escape(str(trade.get("close_source") or "automatic"))
    return (
        f"<b>{title}</b>\n\n"
        f"<b>{symbol} · {side}</b>\n"
        f"Trade: <code>{trade_id}</code>\n"
        f"Entry: <code>{entry}</code>\n"
        f"Exit: <code>{exit_price}</code>\n"
        f"Quantity: <code>{quantity}</code>\n"
        f"Net PnL: <b>{net_pnl} USDT</b>\n"
        f"Closed: {closed_at}\n"
        f"Source: {source}\n\n"
        "Virtual trade record only — not financial advice."
    )


def format_limit_fill_notification(trade: dict[str, Any]) -> str:
    symbol = html.escape(str(trade.get("symbol") or "Unknown"))
    side = html.escape(str(trade.get("side") or "").upper())
    trade_id = html.escape(str(trade.get("id") or "")[:8])
    entry = html.escape(str(trade.get("entry_price") or "—"))
    quantity = html.escape(str(trade.get("quantity") or "—"))
    stop = html.escape(str(trade.get("stop_loss") or "—"))
    target = html.escape(str(trade.get("take_profit") or "—"))
    filled_at = html.escape(str(trade.get("filled_at") or "—"))
    return (
        "<b>🔔 LIMIT ORDER FILLED</b>\n\n"
        f"<b>{symbol} · {side}</b>\n"
        f"Trade: <code>{trade_id}</code>\n"
        f"Fill price: <code>{entry}</code>\n"
        f"Quantity: <code>{quantity}</code>\n"
        f"Stop loss: <code>{stop}</code>\n"
        f"Take profit: <code>{target}</code>\n"
        f"Filled: {filled_at}\n\n"
        "The position is now active and monitored for SL/TP.\n"
        "Virtual trade record only — not financial advice."
    )


def format_portfolio_status(
    account: dict[str, Any],
    live: dict[str, Any],
) -> str:
    currency = html.escape(str(account.get("currency") or "USDT"))
    risk_pct = account.get("open_stop_risk_pct_of_realized_capital")
    risk_suffix = (
        f" ({_decimal_text(risk_pct)}%)"
        if risk_pct not in (None, "")
        else ""
    )
    lines = [
        "<b>📊 PORTFOLIO STATUS</b>",
        "",
        (
            "Realized capital: "
            f"<b>{_decimal_text(account.get('realized_capital'))} {currency}</b>"
        ),
        (
            "Live equity: "
            f"<b>{_decimal_text(live.get('live_equity'))} {currency}</b>"
        ),
        (
            "Realized PnL: "
            f"<b>{_decimal_text(account.get('realized_pnl'), signed=True)} {currency}</b>"
        ),
        (
            "Unrealized PnL: "
            f"<b>{_decimal_text(live.get('unrealized_pnl'), signed=True)} {currency}</b>"
        ),
        (
            "Portfolio yield: "
            f"<b>{_decimal_text(live.get('live_yield_pct'), signed=True)}%</b>"
        ),
        (
            "Reserved stop risk: "
            f"<b>{_decimal_text(account.get('open_stop_risk'))} {currency}</b>"
            f"{risk_suffix}"
        ),
        (
            "Sizing capital: "
            f"<b>{_decimal_text(account.get('sizing_capital'))} {currency}</b>"
        ),
        f"Open trades: <b>{account.get('open_trade_count', 0)}</b>",
        f"Pending limit orders: <b>{account.get('pending_order_count', 0)}</b>",
        (
            "Live prices: "
            f"{live.get('priced_trade_count', 0)}/"
            f"{live.get('open_trade_count', 0)} trades"
        ),
    ]
    missing = [html.escape(str(item)) for item in live.get("missing_symbols", [])]
    if missing:
        lines.append("Price unavailable: " + ", ".join(missing))
    lines.extend(["", "Virtual portfolio only — not financial advice."])
    return "\n".join(lines)


def format_open_trade_messages(
    trades: list[dict[str, Any]],
    live: dict[str, Any],
) -> list[str]:
    if not trades:
        return [
            "<b>📋 OPEN TRADES</b>\n\nThere are currently no open trades."
        ]
    marks = {
        str(item.get("trade_id")): item
        for item in live.get("trades", [])
        if isinstance(item, dict)
    }
    sections: list[str] = []
    for index, trade in enumerate(trades, start=1):
        mark = marks.get(str(trade.get("id")), {})
        target = trade.get("take_profit") or "—"
        unrealized = mark.get("unrealized_pnl")
        unrealized_text = (
            _decimal_text(unrealized, signed=True) + " USDT"
            if unrealized is not None
            else "price unavailable"
        )
        sections.append(
            "\n".join(
                [
                    (
                        f"<b>{index}. {html.escape(str(trade.get('symbol') or 'Unknown'))} "
                        f"· {html.escape(str(trade.get('side') or '').upper())}</b>"
                    ),
                    f"Trade: <code>{html.escape(str(trade.get('id') or '')[:8])}</code>",
                    f"Entry: <code>{_price_text(trade.get('entry_price'))}</code>",
                    f"Mark: <code>{_price_text(mark.get('mark_price'))}</code>",
                    f"Stop: <code>{_price_text(trade.get('stop_loss'))}</code>",
                    f"Target: <code>{_price_text(target)}</code>",
                    f"Quantity: <code>{html.escape(str(trade.get('quantity') or '—'))}</code>",
                    f"Stop risk: <b>{_decimal_text(trade.get('risk_amount'))} USDT</b>",
                    f"Unrealized: <b>{unrealized_text}</b>",
                ]
            )
        )
    messages: list[str] = []
    current = f"<b>📋 OPEN TRADES ({len(trades)})</b>\n\n"
    for section in sections:
        addition = section + "\n\n"
        if len(current) + len(addition) > 3800:
            messages.append(current.rstrip())
            current = "<b>📋 OPEN TRADES — continued</b>\n\n" + addition
        else:
            current += addition
    messages.append(current.rstrip())
    return messages


def format_blofin_portfolio_status(
    snapshot: BloFinAccountSnapshot,
    positions: list[dict[str, Any]],
    orders: list[dict[str, Any]],
) -> str:
    """Format an exchange-authoritative BloFin status for Telegram."""
    currency = html.escape(snapshot.currency)
    return "\n".join(
        [
            "<b>📊 BLOFIN PORTFOLIO STATUS</b>",
            "",
            (
                "Portfolio value: "
                f"<b>{_decimal_text(snapshot.total_equity)} USD</b>"
            ),
            (
                "Available equity: "
                f"<b>{_decimal_text(snapshot.available_equity)} "
                f"{currency}</b>"
            ),
            (
                "Cash balance: "
                f"<b>{_decimal_text(snapshot.cash_balance)} "
                f"{currency}</b>"
            ),
            (
                "Unrealized PnL: "
                f"<b>{_decimal_text(snapshot.unrealized_pnl, signed=True)} "
                f"{currency}</b>"
            ),
            (
                "Order margin frozen: "
                f"<b>{_decimal_text(snapshot.order_frozen)} "
                f"{currency}</b>"
            ),
            f"Open positions: <b>{len(positions)}</b>",
            f"Active orders: <b>{len(orders)}</b>",
            f"Fetched: {html.escape(snapshot.fetched_at)}",
            "",
            "BloFin LIVE exchange data — not financial advice.",
        ]
    )


def format_blofin_position_messages(
    positions: list[dict[str, Any]],
) -> list[str]:
    if not positions:
        return [
            "<b>📋 BLOFIN OPEN POSITIONS</b>\n\n"
            "There are currently no open BloFin positions."
        ]
    sections: list[str] = []
    for index, position in enumerate(positions, start=1):
        raw_size = Decimal(str(position.get("positions") or "0"))
        side = str(position.get("positionSide") or "net").lower()
        if side == "net":
            side = "short" if raw_size < 0 else "long"
        sections.append(
            "\n".join(
                [
                    (
                        f"<b>{index}. "
                        f"{html.escape(str(position.get('instId') or 'Unknown'))} "
                        f"· {html.escape(side.upper())}</b>"
                    ),
                    (
                        "Size: <code>"
                        f"{html.escape(format(abs(raw_size), 'f'))}</code>"
                    ),
                    (
                        "Average: <code>"
                        f"{_price_text(position.get('averagePrice'))}</code>"
                    ),
                    (
                        "Mark: <code>"
                        f"{_price_text(position.get('markPrice'))}</code>"
                    ),
                    (
                        "Unrealized: <b>"
                        f"{_decimal_text(position.get('unrealizedPnl'), signed=True)} "
                        "USDT</b>"
                    ),
                    (
                        "Leverage: <b>"
                        f"{html.escape(str(position.get('leverage') or '—'))}x</b>"
                    ),
                    (
                        "Liquidation: <code>"
                        f"{_price_text(position.get('liquidationPrice'))}</code>"
                    ),
                ]
            )
        )
    messages: list[str] = []
    current = f"<b>📋 BLOFIN OPEN POSITIONS ({len(positions)})</b>\n\n"
    for section in sections:
        addition = section + "\n\n"
        if len(current) + len(addition) > 3800:
            messages.append(current.rstrip())
            current = (
                "<b>📋 BLOFIN OPEN POSITIONS — continued</b>\n\n"
                + addition
            )
        else:
            current += addition
    messages.append(current.rstrip())
    return messages



def classify_blofin_order_notification(
    order: dict[str, Any],
) -> str | None:
    """
    Classify a completed BloFin order for Telegram.

    BloFin exposes the authoritative close reason on order history through
    `orderCategory`: normal, tp, sl, liquidation, etc. This is preferred over
    guessing from TP/SL trigger prices or from realized PnL.
    """
    state = str(order.get("state") or "").strip().lower()
    if state not in {"filled", "partially_canceled"}:
        return None

    category = str(
        order.get("orderCategory") or "normal"
    ).strip().lower()

    if category == "tp":
        return "blofin_take_profit"
    if category == "sl":
        return "blofin_stop_loss"

    if category in {
        "full_liquidation",
        "partial_liquidation",
        "liquidation",
        "adl",
    }:
        return None

    if str(order.get("reduceOnly") or "false").strip().lower() == "true":
        return None

    return "blofin_order_filled"


def classify_blofin_tpsl_history_notification(
    item: dict[str, Any],
) -> str | None:
    """
    Conservative compatibility fallback for dedicated TP/SL history.

    If both TP and SL are present, do not guess which one actually triggered.
    """
    if str(item.get("state") or "").strip().lower() != "effective":
        return None

    explicit = str(
        item.get("type")
        or item.get("tpslType")
        or item.get("orderCategory")
        or ""
    ).strip().lower()
    explicit_map = {
        "tp": "blofin_take_profit",
        "take_profit": "blofin_take_profit",
        "sl": "blofin_stop_loss",
        "stop_loss": "blofin_stop_loss",
    }
    if explicit in explicit_map:
        return explicit_map[explicit]

    tp_present = item.get("tpTriggerPrice") not in (None, "", "0", 0)
    sl_present = item.get("slTriggerPrice") not in (None, "", "0", 0)
    if tp_present and not sl_present:
        return "blofin_take_profit"
    if sl_present and not tp_present:
        return "blofin_stop_loss"
    return None


def format_blofin_exchange_notification(
    event_type: str,
    payload: dict[str, Any],
) -> str:
    titles = {
        "blofin_order_filled": "🔔 BLOFIN ORDER FILLED",
        "blofin_take_profit": "✅ BLOFIN TAKE PROFIT TRIGGERED",
        "blofin_stop_loss": "🛑 BLOFIN STOP LOSS TRIGGERED",
    }
    event_id = (
        payload.get("orderId")
        or payload.get("tpslId")
        or payload.get("clientOrderId")
        or "—"
    )
    timestamp = (
        payload.get("updateTime")
        or payload.get("triggerTime")
        or payload.get("createTime")
        or "—"
    )
    return "\n".join(
        [
            f"<b>{titles.get(event_type, '🔔 BLOFIN UPDATE')}</b>",
            "",
            (
                f"<b>{html.escape(str(payload.get('instId') or 'Unknown'))}"
                f" · {html.escape(str(payload.get('positionSide') or payload.get('side') or '').upper())}</b>"
            ),
            f"Event: <code>{html.escape(str(event_id))}</code>",
            f"State: <b>{html.escape(str(payload.get('state') or '—'))}</b>",
            (
                "Average/trigger price: <code>"
                f"{_price_text(payload.get('averagePrice') or payload.get('fillPrice') or payload.get('triggerPrice') or payload.get('tpTriggerPrice') or payload.get('slTriggerPrice'))}</code>"
            ),
            (
                "Filled/actual size: <code>"
                f"{html.escape(str(payload.get('filledSize') or payload.get('fillSize') or payload.get('actualSize') or '—'))}</code>"
            ),
            (
                "PnL: <b>"
                f"{_decimal_text(payload.get('pnl') or payload.get('fillPnl') or payload.get('realizedPnl') or '0', signed=True)} USDT</b>"
            ),
            f"Exchange time: {html.escape(str(timestamp))}",
            "",
            "Real BloFin exchange event — verify it in BloFin directly.",
        ]
    )


def format_price_alert_notification(alert: PriceAlertRecord) -> str:
    direction = "rose to/above" if alert.direction == "above" else "fell to/below"
    source = (alert.trigger_source or "live_price").replace("_", " ")
    note = (
        f"\nNote: {html.escape(alert.note)}"
        if alert.note
        else ""
    )
    return (
        "<b>🎯 PRICE ALERT HIT</b>\n\n"
        f"<b>{html.escape(alert.symbol)}</b> {direction} your level.\n"
        f"Target: <code>{alert.target_price}</code>\n"
        f"Observed: <code>{alert.triggered_price or alert.target_price}</code>\n"
        f"Source: {html.escape(source)}\n"
        f"Triggered: {html.escape(str(alert.triggered_at or '—'))}"
        f"{note}\n\n"
        "Price alert only — no exchange order was submitted."
    )


class TelegramBotService:
    """Bot menus, email onboarding, portfolio queries and SL/TP delivery."""

    def __init__(
        self,
        store: TelegramStore,
        config: TelegramConfig | None = None,
        *,
        client: TelegramBotClient | None = None,
        auth_store: AuthStore | None = None,
        email_sender: MagicLinkEmailSender | None = None,
        workspace_manager: UserWorkspaceManager | None = None,
        market: Any | None = None,
        exchange_credential_store: ExchangeCredentialStore | None = None,
        price_alert_store: PriceAlertStore | None = None,
    ) -> None:
        self.store = store
        self.config = config or TelegramConfig.from_environment()
        if client is not None:
            self.client = client
            self.poll_client = client
        elif self.config.enabled:
            # Keep long polling and outbound messages on separate HTTP
            # sessions so a pending getUpdates call never delays alerts or
            # menu responses.
            self.client = TelegramBotClient(self.config.bot_token)
            self.poll_client = TelegramBotClient(self.config.bot_token)
        else:
            self.client = None
            self.poll_client = None
        self.auth_store = auth_store
        self.email_sender = email_sender
        self.workspace_manager = workspace_manager
        self.market = market
        self.exchange_credential_store = exchange_credential_store
        self.price_alert_store = price_alert_store
        self._tasks: list[asyncio.Task] = []
        self._stopping = False
        self._last_blofin_poll_monotonic = 0.0
        self._last_price_alert_poll_monotonic = 0.0

    @property
    def enabled(self) -> bool:
        return self.config.enabled and self.client is not None

    def create_link_url(self, user_id: str) -> tuple[str, str]:
        if not self.enabled:
            raise TelegramNotConfiguredError(
                "Telegram notifications are not configured."
            )
        request = self.store.create_link_request(
            user_id,
            ttl_seconds=self.config.link_ttl_seconds,
        )
        return (
            f"https://t.me/{quote(self.config.bot_username)}"
            f"?start={quote(request.token)}",
            request.expires_at,
        )

    def complete_email_magic_link(
        self,
        raw_token: str,
        verified_user_id: str,
    ) -> TelegramConnectionRecord | None:
        try:
            return self.store.complete_email_magic_link(
                raw_token,
                verified_user_id,
            )
        except TelegramLinkError as exc:
            print(
                f"Telegram email-link completion failed: {exc}",
                flush=True,
            )
            return None

    async def send_link_confirmation(
        self,
        connection: TelegramConnectionRecord,
    ) -> None:
        if self.client is None:
            return
        await asyncio.to_thread(
            self.client.send_message,
            connection.chat_id,
            (
                "<b>Telegram connected</b>\n\n"
                "Your email was verified and this private chat is now linked "
                "to Position Control. Use the buttons below for the selected "
                "portfolio, open positions, and Paper + BloFin alerts."
            ),
            reply_markup=telegram_linked_menu(
                connection.notifications_enabled
            ),
        )

    async def send_test_message(self, user_id: str) -> None:
        if not self.enabled or self.client is None:
            raise TelegramNotConfiguredError(
                "Telegram notifications are not configured."
            )
        connection = self.store.get_connection(user_id)
        if connection is None:
            raise TelegramLinkError(
                "Connect Telegram before sending a test message."
            )
        await asyncio.to_thread(
            self.client.send_message,
            connection.chat_id,
            (
                "<b>Position Control test</b>\n\n"
                "Telegram notifications are working. You will receive a "
                "message when a virtual trade reaches stop loss or take profit."
            ),
            reply_markup=telegram_linked_menu(
                connection.notifications_enabled
            ),
        )

    async def _send(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = "HTML",
    ) -> None:
        if self.client is None:
            return
        await asyncio.to_thread(
            self.client.send_message,
            chat_id,
            text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )

    async def _send_unlinked_help(self, chat_id: int) -> None:
        await self._send(
            chat_id,
            (
                "<b>Position Control</b>\n\n"
                "Create or sign in to an account by pressing "
                f"<b>{html.escape(BUTTON_ACCOUNT)}</b>. The bot will ask for "
                "your email address and send a secure one-time login link. "
                "After you open that email link, this Telegram chat is "
                "connected automatically. You can also use "
                f"<b>{html.escape(BUTTON_DONATE)}</b> to support AcidByte."
            ),
            reply_markup=telegram_unlinked_menu(),
        )

    async def _send_linked_help(
        self,
        connection: TelegramConnectionRecord,
    ) -> None:
        await self._send(
            connection.chat_id,
            (
                "<b>Bot menu</b>\n\n"
                "/portfolio — selected Paper/BloFin portfolio status\n"
                "/trades — selected Paper/BloFin open positions\n"
                "/alerts — show price-level alerts\n"
                "/alert BTCUSDT above 70000 — create a one-shot price alert\n"
                "/delalert ID — delete a price alert\n"
                "/rearm ID — re-arm a triggered/disabled alert\n"
                "/alerts_on — enable Paper + BloFin fills and SL/TP alerts\n"
                "/alerts_off — disable all trade alerts\n"
                "/test — send a test alert\n"
                "/status — connection status\n"
                "/website — open the website\n"
                "/donate — support AcidByte using ETH/BNB EVM\n"
                "/disconnect — unlink Telegram"
            ),
            reply_markup=telegram_linked_menu(
                connection.notifications_enabled
            ),
        )

    async def _send_donation(
        self,
        chat_id: int,
        *,
        linked: bool,
    ) -> None:
        await self._send(
            chat_id,
            (
                "<b>☕ Support AcidByte</b>\n\n"
                "Donations can be sent on <b>Ethereum</b> or "
                "<b>BNB Smart Chain</b> using this EVM address:\n\n"
                f"<code>{DONATION_ADDRESS}</code>\n\n"
                "Only send assets that are compatible with the selected "
                "EVM network. Always verify the address before sending."
            ),
            reply_markup=telegram_donation_buttons(),
        )

        connection = (
            self.store.get_connection_by_chat(chat_id)
            if linked
            else None
        )
        await self._send(
            chat_id,
            "Thank you for supporting AcidByte.",
            reply_markup=(
                telegram_linked_menu(
                    connection.notifications_enabled
                )
                if connection is not None
                else telegram_unlinked_menu()
            ),
        )

    async def _send_website(self, chat_id: int, *, linked: bool) -> None:
        await self._send(
            chat_id,
            "Open Position Control in your browser:",
            reply_markup=telegram_website_button(self.config.website_url),
        )
        if linked:
            connection = self.store.get_connection_by_chat(chat_id)
            if connection is not None:
                await self._send(
                    chat_id,
                    "Use the menu below for another action.",
                    reply_markup=telegram_linked_menu(
                        connection.notifications_enabled
                    ),
                )
        else:
            await self._send(
                chat_id,
                "You can also create or connect your account here in Telegram.",
                reply_markup=telegram_unlinked_menu(),
            )

    async def _begin_email_onboarding(
        self,
        *,
        chat_id: int,
        sender: dict[str, Any],
    ) -> None:
        if self.auth_store is None or self.email_sender is None:
            await self._send(
                chat_id,
                "Account creation by Telegram is temporarily unavailable. "
                "Open the website to continue.",
                reply_markup=telegram_website_button(self.config.website_url),
            )
            return
        self.store.begin_email_onboarding(
            chat_id=chat_id,
            telegram_user_id=(
                int(sender["id"]) if sender.get("id") is not None else None
            ),
            telegram_username=sender.get("username"),
            first_name=sender.get("first_name"),
            ttl_seconds=self.config.onboarding_ttl_seconds,
        )
        await self._send(
            chat_id,
            (
                "<b>Enter your email address</b>\n\n"
                "A secure one-time login link will be sent to that address. "
                "Opening the link verifies the account and connects this "
                "Telegram chat automatically."
            ),
            reply_markup=telegram_email_menu(),
        )

    async def _process_email(
        self,
        *,
        chat_id: int,
        sender: dict[str, Any],
        email: str,
    ) -> None:
        if self.auth_store is None or self.email_sender is None:
            await self._send_unlinked_help(chat_id)
            return
        try:
            request = await asyncio.to_thread(
                self.auth_store.request_magic_link,
                email,
                ttl_seconds=self.config.magic_link_ttl_minutes * 60,
                minimum_interval_seconds=(
                    self.config.magic_link_min_interval_seconds
                ),
                request_ip=f"telegram:{chat_id}",
            )
        except (ValueError, MagicLinkRateLimitError) as exc:
            await self._send(
                chat_id,
                html.escape(str(exc)),
                parse_mode=None,
                reply_markup=telegram_email_menu(),
            )
            return
        except Exception:
            await self._send(
                chat_id,
                "The login link could not be created. Please try again later.",
                parse_mode=None,
                reply_markup=telegram_unlinked_menu(),
            )
            return

        link = (
            f"{self.config.website_url}/auth/verify?token="
            f"{quote(request.token)}"
        )
        self.store.register_email_magic_link(
            raw_token=request.token,
            user_id=request.user.id,
            email=request.user.email,
            chat_id=chat_id,
            telegram_user_id=(
                int(sender["id"]) if sender.get("id") is not None else None
            ),
            telegram_username=sender.get("username"),
            first_name=sender.get("first_name"),
            expires_at=request.expires_at,
        )
        try:
            delivery = await asyncio.to_thread(
                self.email_sender.send_magic_link,
                recipient=request.user.email,
                link=link,
                expires_minutes=self.config.magic_link_ttl_minutes,
            )
        except Exception:
            self.auth_store.revoke_magic_link(request.token)
            self.store.discard_email_magic_link(request.token, chat_id)
            await self._send(
                chat_id,
                "The email could not be sent. Please try again later.",
                parse_mode=None,
                reply_markup=telegram_unlinked_menu(),
            )
            return

        if delivery.mode != "smtp":
            await self._send(
                chat_id,
                "Email delivery is not enabled on this server. Please contact "
                "the site administrator or use the website.",
                parse_mode=None,
                reply_markup=telegram_website_button(self.config.website_url),
            )
            return

        await self._send(
            chat_id,
            (
                "<b>Check your email</b>\n\n"
                f"A one-time login link was sent to "
                f"<code>{html.escape(request.user.email)}</code>. Open it to "
                "verify your account and connect Telegram automatically."
            ),
            reply_markup=telegram_unlinked_menu(),
        )

    async def _load_live_account(
        self,
        user_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]] | None:
        if self.auth_store is None or self.workspace_manager is None:
            raise TelegramError("Portfolio commands are not configured.")
        user = await asyncio.to_thread(self.auth_store.get_user, user_id)
        if user is None:
            return None
        initialized = await asyncio.to_thread(
            self.workspace_manager.is_initialized,
            user_id,
        )
        if not initialized:
            return None
        workspace = await asyncio.to_thread(
            self.workspace_manager.get,
            user_id,
            user.email,
        )
        await asyncio.to_thread(workspace.db.refresh)
        open_trades = await asyncio.to_thread(
            workspace.db.list_trades,
            "open",
        )
        prices: dict[str, Any] = {}
        if self.market is not None:
            symbols = sorted({str(item["symbol"]) for item in open_trades})
            results = await asyncio.gather(
                *(
                    asyncio.to_thread(self.market.last_price, symbol)
                    for symbol in symbols
                ),
                return_exceptions=True,
            )
            for symbol, result in zip(symbols, results):
                if not isinstance(result, Exception):
                    prices[symbol] = result
        account = await asyncio.to_thread(workspace.db.account_summary)
        live = await asyncio.to_thread(workspace.db.mark_to_market, prices)
        return account, live, open_trades

    async def _selected_execution_mode(self, user_id: str) -> str | None:
        if self.auth_store is None or self.workspace_manager is None:
            raise TelegramError("Portfolio commands are not configured.")
        user = await asyncio.to_thread(self.auth_store.get_user, user_id)
        if user is None:
            return None
        initialized = await asyncio.to_thread(
            self.workspace_manager.is_initialized,
            user_id,
        )
        if not initialized:
            return None
        workspace = await asyncio.to_thread(
            self.workspace_manager.get,
            user_id,
            user.email,
        )
        settings = await asyncio.to_thread(workspace.settings.refresh)
        return str(settings.get("execution_mode") or "paper")

    def _blofin_client(self, user_id: str) -> BloFinPrivateClient:
        if self.exchange_credential_store is None:
            raise TelegramError("BloFin account access is not configured.")
        credentials = self.exchange_credential_store.get_credentials(
            user_id=user_id,
            exchange="blofin",
            environment="live",
        )
        if credentials is None:
            raise TelegramError(
                "No BloFin LIVE API connection is saved for this account."
            )
        return BloFinPrivateClient(
            api_key=credentials.api_key,
            api_secret=credentials.api_secret,
            passphrase=credentials.passphrase,
            environment=credentials.environment,
        )

    async def _load_blofin_account(
        self,
        user_id: str,
    ) -> tuple[
        BloFinAccountSnapshot,
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        def load() -> tuple[
            BloFinAccountSnapshot,
            list[dict[str, Any]],
            list[dict[str, Any]],
        ]:
            client = self._blofin_client(user_id)
            return (
                client.futures_account_snapshot(),
                client.positions(),
                client.active_orders(),
            )

        return await asyncio.to_thread(load)

    @staticmethod
    def _price_alert_state_key(chat_id: int) -> str:
        return f"price_alert_draft:{int(chat_id)}"

    async def _send_price_alerts(
        self,
        connection: TelegramConnectionRecord,
    ) -> None:
        if self.price_alert_store is None:
            raise TelegramError("Price alerts are not configured.")
        alerts = await asyncio.to_thread(
            self.price_alert_store.list_user,
            connection.user_id,
            limit=50,
        )
        if not alerts:
            text = (
                "<b>🎯 Price alerts</b>\n\n"
                "No price alerts yet. Press Add price alert or use:\n"
                "<code>/alert BTCUSDT above 70000</code>\n"
                "<code>/alert BTCUSDT below 60000</code>"
            )
        else:
            lines = ["<b>🎯 Price alerts</b>", ""]
            for item in alerts[:20]:
                icon = {
                    "active": "🟢",
                    "triggered": "✅",
                    "disabled": "⚪",
                }.get(item.status, "•")
                arrow = "≥" if item.direction == "above" else "≤"
                lines.append(
                    f"{icon} <code>{item.id[:8]}</code> "
                    f"{html.escape(item.symbol)} {arrow} "
                    f"<code>{item.target_price}</code> · {item.status}"
                )
                if item.note:
                    lines.append(f"   {html.escape(item.note)}")
            if len(alerts) > 20:
                lines.append(f"\nShowing 20 of {len(alerts)} alerts.")
            lines.extend(
                [
                    "",
                    "Delete: <code>/delalert ID</code>",
                    "Re-arm: <code>/rearm ID</code>",
                ]
            )
            text = "\n".join(lines)
        await self._send(
            connection.chat_id,
            text,
            reply_markup=telegram_price_alert_menu(),
        )

    async def _begin_price_alert(
        self,
        connection: TelegramConnectionRecord,
    ) -> None:
        if self.price_alert_store is None or self.market is None:
            raise TelegramError("Price alerts are not configured.")
        self.store.set_state(
            self._price_alert_state_key(connection.chat_id),
            json.dumps({"step": "symbol"}),
        )
        await self._send(
            connection.chat_id,
            "Send the ticker for the alert, for example <code>BTCUSDT</code>.",
            reply_markup=telegram_cancel_menu(),
        )

    async def _continue_price_alert(
        self,
        connection: TelegramConnectionRecord,
        text: str,
    ) -> bool:
        if self.price_alert_store is None or self.market is None:
            return False
        state_key = self._price_alert_state_key(connection.chat_id)
        raw = self.store.get_state(state_key)
        if not raw:
            return False
        try:
            state = json.loads(raw)
        except (TypeError, ValueError):
            self.store.delete_state(state_key)
            return False
        step = str(state.get("step") or "")
        if text == BUTTON_CANCEL or text == BUTTON_MAIN_MENU or text == "/cancel":
            self.store.delete_state(state_key)
            await self._send(
                connection.chat_id,
                "Price-alert creation cancelled.",
                parse_mode=None,
                reply_markup=telegram_linked_menu(
                    connection.notifications_enabled
                ),
            )
            return True
        if step == "symbol":
            try:
                symbol = normalize_symbol(text)
                current = await asyncio.to_thread(
                    self.market.last_price,
                    symbol,
                )
            except Exception as exc:
                await self._send(
                    connection.chat_id,
                    "Ticker could not be loaded: " + html.escape(str(exc)),
                    reply_markup=telegram_cancel_menu(),
                )
                return True
            state.update(
                {
                    "step": "direction",
                    "symbol": symbol,
                    "current_price": str(current),
                }
            )
            self.store.set_state(state_key, json.dumps(state))
            await self._send(
                connection.chat_id,
                (
                    f"<b>{html.escape(symbol)}</b> is currently "
                    f"<code>{current}</code>.\n\n"
                    "Should the alert fire above or below the current price?"
                ),
                reply_markup=telegram_price_alert_direction_menu(),
            )
            return True
        if step == "direction":
            direction_map = {
                BUTTON_ALERT_ABOVE: "above",
                BUTTON_ALERT_BELOW: "below",
                "above": "above",
                "below": "below",
            }
            direction = direction_map.get(text.strip().lower(), direction_map.get(text))
            if direction is None:
                await self._send(
                    connection.chat_id,
                    "Choose Above or Below.",
                    parse_mode=None,
                    reply_markup=telegram_price_alert_direction_menu(),
                )
                return True
            state.update({"step": "target", "direction": direction})
            self.store.set_state(state_key, json.dumps(state))
            await self._send(
                connection.chat_id,
                "Send the target price as a number.",
                parse_mode=None,
                reply_markup=telegram_cancel_menu(),
            )
            return True
        if step == "target":
            symbol = str(state.get("symbol") or "")
            direction = str(state.get("direction") or "")
            try:
                current = await asyncio.to_thread(
                    self.market.last_price,
                    symbol,
                )
                alert = await asyncio.to_thread(
                    self.price_alert_store.create,
                    user_id=connection.user_id,
                    symbol=symbol,
                    direction=direction,
                    target_price=text,
                    current_price=current,
                )
            except Exception as exc:
                await self._send(
                    connection.chat_id,
                    html.escape(str(exc)),
                    parse_mode=None,
                    reply_markup=telegram_cancel_menu(),
                )
                return True
            self.store.delete_state(state_key)
            arrow = "≥" if alert.direction == "above" else "≤"
            await self._send(
                connection.chat_id,
                (
                    "<b>Price alert armed</b>\n\n"
                    f"{html.escape(alert.symbol)} {arrow} "
                    f"<code>{alert.target_price}</code>\n"
                    f"Alert ID: <code>{alert.id[:8]}</code>"
                ),
                reply_markup=telegram_price_alert_menu(),
            )
            return True
        return False

    async def _create_price_alert_command(
        self,
        connection: TelegramConnectionRecord,
        argument: str,
    ) -> None:
        if self.price_alert_store is None or self.market is None:
            raise TelegramError("Price alerts are not configured.")
        parts = argument.split(maxsplit=3)
        if len(parts) < 3:
            await self._send(
                connection.chat_id,
                (
                    "Usage:\n"
                    "<code>/alert BTCUSDT above 70000</code>\n"
                    "<code>/alert BTCUSDT below 60000 optional note</code>"
                ),
                reply_markup=telegram_price_alert_menu(),
            )
            return
        symbol, direction, target = parts[:3]
        note = parts[3] if len(parts) == 4 else None
        try:
            symbol = normalize_symbol(symbol)
            current = await asyncio.to_thread(self.market.last_price, symbol)
            alert = await asyncio.to_thread(
                self.price_alert_store.create,
                user_id=connection.user_id,
                symbol=symbol,
                direction=direction,
                target_price=target,
                current_price=current,
                note=note,
            )
        except Exception as exc:
            await self._send(
                connection.chat_id,
                html.escape(str(exc)),
                parse_mode=None,
                reply_markup=telegram_price_alert_menu(),
            )
            return
        arrow = "≥" if alert.direction == "above" else "≤"
        await self._send(
            connection.chat_id,
            (
                "<b>Price alert armed</b>\n\n"
                f"{html.escape(alert.symbol)} {arrow} "
                f"<code>{alert.target_price}</code>\n"
                f"Current: <code>{current}</code>\n"
                f"Alert ID: <code>{alert.id[:8]}</code>"
            ),
            reply_markup=telegram_price_alert_menu(),
        )

    async def _delete_price_alert_command(
        self,
        connection: TelegramConnectionRecord,
        argument: str,
    ) -> None:
        if self.price_alert_store is None:
            raise TelegramError("Price alerts are not configured.")
        alert = self.price_alert_store.find_user_alert(
            connection.user_id,
            argument,
        )
        if alert is None:
            await self._send(
                connection.chat_id,
                "Price alert not found. Use /alerts to see alert IDs.",
                parse_mode=None,
                reply_markup=telegram_price_alert_menu(),
            )
            return
        self.price_alert_store.delete(
            user_id=connection.user_id,
            alert_id=alert.id,
        )
        await self._send(
            connection.chat_id,
            f"Deleted price alert {alert.id[:8]}.",
            parse_mode=None,
            reply_markup=telegram_price_alert_menu(),
        )

    async def _rearm_price_alert_command(
        self,
        connection: TelegramConnectionRecord,
        argument: str,
    ) -> None:
        if self.price_alert_store is None or self.market is None:
            raise TelegramError("Price alerts are not configured.")
        alert = self.price_alert_store.find_user_alert(
            connection.user_id,
            argument,
        )
        if alert is None:
            await self._send(
                connection.chat_id,
                "Price alert not found. Use /alerts to see alert IDs.",
                parse_mode=None,
                reply_markup=telegram_price_alert_menu(),
            )
            return
        try:
            current = await asyncio.to_thread(
                self.market.last_price,
                alert.symbol,
            )
            await asyncio.to_thread(
                self.price_alert_store.set_enabled,
                user_id=connection.user_id,
                alert_id=alert.id,
                enabled=True,
                current_price=current,
            )
        except Exception as exc:
            await self._send(
                connection.chat_id,
                html.escape(str(exc)),
                parse_mode=None,
                reply_markup=telegram_price_alert_menu(),
            )
            return
        await self._send(
            connection.chat_id,
            f"Re-armed price alert {alert.id[:8]}.",
            parse_mode=None,
            reply_markup=telegram_price_alert_menu(),
        )

    async def _send_portfolio(
        self,
        connection: TelegramConnectionRecord,
    ) -> None:
        try:
            selected_mode = await self._selected_execution_mode(
                connection.user_id
            )
            if selected_mode == "blofin_live":
                snapshot, positions, orders = await self._load_blofin_account(
                    connection.user_id
                )
                await self._send(
                    connection.chat_id,
                    format_blofin_portfolio_status(
                        snapshot,
                        positions,
                        orders,
                    ),
                    reply_markup=telegram_linked_menu(
                        connection.notifications_enabled
                    ),
                )
                return
            data = await self._load_live_account(connection.user_id)
        except Exception as exc:
            await self._send(
                connection.chat_id,
                "Portfolio status is temporarily unavailable: "
                + html.escape(str(exc)),
                parse_mode=None,
                reply_markup=telegram_linked_menu(
                    connection.notifications_enabled
                ),
            )
            return
        if data is None:
            await self._send(
                connection.chat_id,
                (
                    "Your account is verified, but the starting-capital setup "
                    "is not complete. Open the website to finish setup."
                ),
                parse_mode=None,
                reply_markup=telegram_website_button(self.config.website_url),
            )
            return
        account, live, _ = data
        await self._send(
            connection.chat_id,
            format_portfolio_status(account, live),
            reply_markup=telegram_linked_menu(
                connection.notifications_enabled
            ),
        )

    async def _send_open_trades(
        self,
        connection: TelegramConnectionRecord,
    ) -> None:
        try:
            selected_mode = await self._selected_execution_mode(
                connection.user_id
            )
            if selected_mode == "blofin_live":
                _, positions, _ = await self._load_blofin_account(
                    connection.user_id
                )
                messages = format_blofin_position_messages(positions)
                for index, message in enumerate(messages):
                    await self._send(
                        connection.chat_id,
                        message,
                        reply_markup=(
                            telegram_linked_menu(
                                connection.notifications_enabled
                            )
                            if index == len(messages) - 1
                            else None
                        ),
                    )
                return
            data = await self._load_live_account(connection.user_id)
        except Exception as exc:
            await self._send(
                connection.chat_id,
                "Open positions are temporarily unavailable: "
                + html.escape(str(exc)),
                parse_mode=None,
                reply_markup=telegram_linked_menu(
                    connection.notifications_enabled
                ),
            )
            return
        if data is None:
            await self._send(
                connection.chat_id,
                (
                    "Complete the starting-capital setup on the website before "
                    "using portfolio commands."
                ),
                parse_mode=None,
                reply_markup=telegram_website_button(self.config.website_url),
            )
            return
        _, live, open_trades = data
        messages = format_open_trade_messages(open_trades, live)
        for index, message in enumerate(messages):
            await self._send(
                connection.chat_id,
                message,
                reply_markup=(
                    telegram_linked_menu(connection.notifications_enabled)
                    if index == len(messages) - 1
                    else None
                ),
            )

    async def _handle_unlinked(
        self,
        *,
        chat_id: int,
        sender: dict[str, Any],
        text: str,
        command: str,
    ) -> None:
        state = self.store.get_email_onboarding(chat_id)
        if text == BUTTON_CANCEL or command == "/cancel":
            self.store.cancel_email_onboarding(chat_id)
            await self._send(
                chat_id,
                "Email entry cancelled.",
                parse_mode=None,
                reply_markup=telegram_unlinked_menu(),
            )
            return
        if command in {"/start", "/register", "/login"} or text == BUTTON_ACCOUNT:
            await self._begin_email_onboarding(chat_id=chat_id, sender=sender)
            return
        if command == "/website" or text == BUTTON_WEBSITE:
            await self._send_website(chat_id, linked=False)
            return
        if command == "/donate" or text == BUTTON_DONATE:
            await self._send_donation(chat_id, linked=False)
            return
        if command == "/help" or text == BUTTON_HELP:
            await self._send_unlinked_help(chat_id)
            return
        if state and state.get("state") == "awaiting_email" and not text.startswith("/"):
            await self._process_email(
                chat_id=chat_id,
                sender=sender,
                email=text,
            )
            return
        await self._send_unlinked_help(chat_id)

    async def _handle_linked(
        self,
        *,
        connection: TelegramConnectionRecord,
        text: str,
        command: str,
        argument: str = "",
    ) -> None:
        if await self._continue_price_alert(connection, text):
            return
        if text == BUTTON_MAIN_MENU:
            await self._send(
                connection.chat_id,
                "Main menu.",
                parse_mode=None,
                reply_markup=telegram_linked_menu(
                    connection.notifications_enabled
                ),
            )
            return
        if command == "/portfolio" or text == BUTTON_PORTFOLIO:
            await self._send_portfolio(connection)
            return
        if command == "/trades" or text == BUTTON_TRADES:
            await self._send_open_trades(connection)
            return
        if command == "/alerts" or text == BUTTON_PRICE_ALERTS:
            await self._send_price_alerts(connection)
            return
        if command == "/alert":
            await self._create_price_alert_command(connection, argument)
            return
        if text == BUTTON_ADD_PRICE_ALERT:
            await self._begin_price_alert(connection)
            return
        if command == "/delalert":
            await self._delete_price_alert_command(connection, argument)
            return
        if command == "/rearm":
            await self._rearm_price_alert_command(connection, argument)
            return
        if command == "/alerts_on" or text == BUTTON_ENABLE_ALERTS:
            self.store.set_notifications_enabled(connection.user_id, True)
            refreshed = self.store.get_connection(connection.user_id)
            assert refreshed is not None
            await self._send(
                connection.chat_id,
                "Paper and BloFin fill/TP/SL notifications are enabled.",
                parse_mode=None,
                reply_markup=telegram_linked_menu(True),
            )
            return
        if command == "/alerts_off" or text == BUTTON_DISABLE_ALERTS:
            self.store.set_notifications_enabled(connection.user_id, False)
            await self._send(
                connection.chat_id,
                "Paper and BloFin trade notifications are disabled.",
                parse_mode=None,
                reply_markup=telegram_linked_menu(False),
            )
            return
        if command == "/test" or text == BUTTON_TEST:
            await self.send_test_message(connection.user_id)
            return
        if command == "/status" or text == BUTTON_STATUS:
            state = "enabled" if connection.notifications_enabled else "disabled"
            price_alert_count = 0
            if self.price_alert_store is not None:
                price_alert_count = sum(
                    1
                    for item in await asyncio.to_thread(
                        self.price_alert_store.list_user,
                        connection.user_id,
                        limit=500,
                    )
                    if item.status == "active"
                )
            selected_mode = await self._selected_execution_mode(
                connection.user_id
            )
            mode_label = (
                "BloFin real API"
                if selected_mode == "blofin_live"
                else "Paper"
            )
            await self._send(
                connection.chat_id,
                (
                    "<b>Position Control status</b>\n\n"
                    f"Selected portfolio: <b>{mode_label}</b>\n"
                    f"Trade notifications: <b>{state}</b>\n"
                    f"Active price alerts: <b>{price_alert_count}</b>\n"
                    "Trade alert sources: <b>Paper + BloFin</b>\n"
                    f"Linked: {html.escape(connection.linked_at)}"
                ),
                reply_markup=telegram_linked_menu(
                    connection.notifications_enabled
                ),
            )
            return
        if command == "/website" or text == BUTTON_WEBSITE:
            await self._send_website(connection.chat_id, linked=True)
            return
        if command == "/donate" or text == BUTTON_DONATE:
            await self._send_donation(
                connection.chat_id,
                linked=True,
            )
            return
        if command == "/help" or text == BUTTON_HELP:
            await self._send_linked_help(connection)
            return
        if command == "/disconnect" or text == BUTTON_DISCONNECT:
            self.store.disconnect_chat(connection.chat_id)
            await self._send(
                connection.chat_id,
                (
                    "Telegram disconnected from Position Control. You can "
                    "create or connect an account again from the menu."
                ),
                parse_mode=None,
                reply_markup=telegram_unlinked_menu(),
            )
            return
        await self._send_linked_help(connection)

    async def _handle_update(self, update: dict[str, Any]) -> None:
        if self.client is None:
            return
        message = update.get("message")
        if not isinstance(message, dict):
            return
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        if str(chat.get("type") or "") != "private":
            return
        chat_id = int(chat["id"])
        text = str(message.get("text") or "").strip()
        command, _, argument = text.partition(" ")
        command = command.split("@", 1)[0].lower()
        argument = argument.strip()

        if command == "/start" and argument:
            try:
                connection = self.store.consume_link_token(
                    argument,
                    chat_id=chat_id,
                    telegram_user_id=(
                        int(sender["id"])
                        if sender.get("id") is not None
                        else None
                    ),
                    telegram_username=sender.get("username"),
                    first_name=sender.get("first_name"),
                )
                await self.send_link_confirmation(connection)
            except TelegramLinkError as exc:
                await self._send(
                    chat_id,
                    html.escape(str(exc)),
                    parse_mode=None,
                    reply_markup=telegram_unlinked_menu(),
                )
            return

        connection = self.store.get_connection_by_chat(chat_id)
        if connection is None:
            await self._handle_unlinked(
                chat_id=chat_id,
                sender=sender,
                text=text,
                command=command,
            )
            return
        await self._handle_linked(
            connection=connection,
            text=text,
            command=command,
            argument=argument,
        )

    async def _poll_loop(self) -> None:
        assert self.poll_client is not None
        offset = self.store.get_update_offset()
        while not self._stopping:
            try:
                updates = await asyncio.to_thread(
                    self.poll_client.get_updates,
                    offset=offset,
                    timeout_seconds=self.config.poll_timeout_seconds,
                )
                for update in updates:
                    update_id = int(update.get("update_id", 0))
                    await self._handle_update(update)
                    offset = max(offset, update_id + 1)
                    self.store.set_update_offset(offset)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"Telegram update error: {exc}", flush=True)
                await asyncio.sleep(5)

    async def _enqueue_blofin_notifications(self) -> int:
        """Poll real exchange history and enqueue only new BloFin events."""
        if self.exchange_credential_store is None:
            return 0
        now = asyncio.get_running_loop().time()
        if (
            now - self._last_blofin_poll_monotonic
            < self.config.blofin_poll_interval_seconds
        ):
            return 0
        self._last_blofin_poll_monotonic = now
        queued = 0
        connections = await asyncio.to_thread(
            self.store.list_enabled_connections
        )
        for connection in connections:
            try:
                def fetch_history() -> tuple[
                    list[dict[str, Any]],
                    list[dict[str, Any]],
                ]:
                    client = self._blofin_client(connection.user_id)
                    return (
                        client.order_history(),
                        client.tpsl_order_history(),
                    )

                orders, tpsl_orders = await asyncio.to_thread(fetch_history)
            except Exception as exc:
                print(
                    f"BloFin Telegram monitor error for user "
                    f"{connection.user_id}: {exc}",
                    flush=True,
                )
                continue

            state_key = self.store.blofin_alert_state_key(
                connection.user_id
            )
            initialized = bool(self.store.get_state(state_key))
            events: list[tuple[str, str, dict[str, Any]]] = []

            classified_order_ids: set[str] = set()

            for order in orders:
                event_type = classify_blofin_order_notification(order)
                if event_type is None:
                    continue
                order_id = str(
                    order.get("orderId")
                    or order.get("clientOrderId")
                    or ""
                )
                if not order_id:
                    continue

                classified_order_ids.add(order_id)
                events.append(
                    (
                        f"order:{order_id}",
                        event_type,
                        order,
                    )
                )

            # Compatibility fallback for API responses which expose an
            # explicit TP/SL side. Ambiguous combined TP+SL rows are skipped;
            # order history's `orderCategory=tp|sl` is authoritative.
            for tpsl in tpsl_orders:
                event_type = classify_blofin_tpsl_history_notification(
                    tpsl
                )
                if event_type is None:
                    continue
                tpsl_id = str(
                    tpsl.get("tpslId")
                    or tpsl.get("clientOrderId")
                    or ""
                )
                order_id = str(tpsl.get("orderId") or "")
                if order_id and order_id in classified_order_ids:
                    continue
                if tpsl_id:
                    events.append(
                        (f"tpsl:{tpsl_id}", event_type, tpsl)
                    )

            for event_id, event_type, payload in events:
                inserted = await asyncio.to_thread(
                    self.store.enqueue_exchange_notification,
                    user_id=connection.user_id,
                    exchange="blofin",
                    environment="live",
                    exchange_event_id=event_id,
                    event_type=event_type,
                    payload=payload,
                    deliver=initialized,
                )
                if inserted and initialized:
                    queued += 1

            if not initialized:
                self.store.set_state(state_key, _iso())
        return queued

    async def _check_price_alerts(self) -> int:
        if self.price_alert_store is None or self.market is None:
            return 0
        now = asyncio.get_running_loop().time()
        if (
            now - self._last_price_alert_poll_monotonic
            < self.config.price_alert_poll_interval_seconds
        ):
            return 0
        self._last_price_alert_poll_monotonic = now
        alerts = await asyncio.to_thread(self.price_alert_store.list_active)
        if not alerts:
            return 0

        connected_user_ids = {
            item.user_id
            for item in await asyncio.to_thread(
                self.store.list_all_connections
            )
        }
        alerts = [
            item for item in alerts if item.user_id in connected_user_ids
        ]
        if not alerts:
            return 0

        by_symbol: dict[str, list[PriceAlertRecord]] = {}
        for alert in alerts:
            by_symbol.setdefault(alert.symbol, []).append(alert)

        triggered = 0
        for symbol, items in by_symbol.items():
            try:
                current_price, candles = await asyncio.gather(
                    asyncio.to_thread(self.market.last_price, symbol),
                    asyncio.to_thread(self.market.candles, symbol, "1m", 2),
                )
            except Exception as exc:
                print(
                    f"Price-alert monitor error for {symbol}: {exc}",
                    flush=True,
                )
                continue

            for alert in items:
                hit = (
                    current_price >= alert.target_price
                    if alert.direction == "above"
                    else current_price <= alert.target_price
                )
                trigger_price = current_price
                source = "live_price"

                if not hit:
                    try:
                        created = _parse_iso(alert.created_at)
                        created_ms = int(created.timestamp() * 1000)
                        first_safe_candle_ms = (
                            (created_ms // 60_000) + 1
                        ) * 60_000
                        for candle in candles:
                            if candle.open_time_ms < first_safe_candle_ms:
                                continue
                            candle_hit = (
                                candle.high >= alert.target_price
                                if alert.direction == "above"
                                else candle.low <= alert.target_price
                            )
                            if candle_hit:
                                hit = True
                                trigger_price = alert.target_price
                                source = "1m_candle_touch"
                                break
                    except Exception:
                        pass

                if hit:
                    did_trigger = await asyncio.to_thread(
                        self.price_alert_store.trigger_if_active,
                        alert_id=alert.id,
                        trigger_price=trigger_price,
                        trigger_source=source,
                    )
                    if did_trigger:
                        triggered += 1
        return triggered

    async def _delivery_loop(self) -> None:
        assert self.client is not None
        while not self._stopping:
            try:
                await asyncio.to_thread(
                    self.store.enqueue_missing_trade_notifications
                )
                await self._enqueue_blofin_notifications()
                await self._check_price_alerts()

                if self.price_alert_store is not None:
                    alert_pending = await asyncio.to_thread(
                        self.price_alert_store.list_pending_delivery,
                        limit=100,
                    )
                    for alert in alert_pending:
                        connection = self.store.get_connection(alert.user_id)
                        if connection is None:
                            continue
                        try:
                            await asyncio.to_thread(
                                self.client.send_message,
                                connection.chat_id,
                                format_price_alert_notification(alert),
                                reply_markup=telegram_linked_menu(
                                    connection.notifications_enabled
                                ),
                            )
                            self.price_alert_store.mark_delivered(alert.id)
                        except Exception as exc:
                            self.price_alert_store.mark_failed(
                                alert.id, str(exc)
                            )

                pending = await asyncio.to_thread(
                    self.store.list_pending,
                    limit=100,
                )
                for item in pending:
                    connection = self.store.get_connection(item.user_id)
                    if connection is None or not connection.notifications_enabled:
                        self.store.mark_cancelled(
                            item.id,
                            "Telegram disconnected or notifications disabled",
                        )
                        continue
                    try:
                        await asyncio.to_thread(
                            self.client.send_message,
                            connection.chat_id,
                            (
                                format_limit_fill_notification(item.payload)
                                if item.event_type == "limit_filled"
                                else format_trade_notification(item.payload)
                            ),
                            reply_markup=telegram_linked_menu(True),
                        )
                        self.store.mark_sent(item.id)
                    except Exception as exc:
                        self.store.mark_failed(item.id, str(exc))

                exchange_pending = await asyncio.to_thread(
                    self.store.list_pending_exchange,
                    limit=100,
                )
                for item in exchange_pending:
                    connection = self.store.get_connection(item.user_id)
                    if (
                        connection is None
                        or not connection.notifications_enabled
                    ):
                        self.store.mark_exchange_cancelled(
                            item.id,
                            "Telegram disconnected or notifications disabled",
                        )
                        continue
                    try:
                        await asyncio.to_thread(
                            self.client.send_message,
                            connection.chat_id,
                            format_blofin_exchange_notification(
                                item.event_type,
                                item.payload,
                            ),
                            reply_markup=telegram_linked_menu(True),
                        )
                        self.store.mark_exchange_sent(item.id)
                    except Exception as exc:
                        self.store.mark_exchange_failed(item.id, str(exc))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"Telegram delivery error: {exc}", flush=True)
            await asyncio.sleep(self.config.delivery_interval_seconds)

    async def start(self) -> None:
        if not self.enabled or self._tasks:
            return
        assert self.client is not None
        self._stopping = False
        try:
            identity = await asyncio.to_thread(self.client.get_me)
            actual_username = str(identity.get("username") or "")
            if actual_username and actual_username.lower() != self.config.bot_username.lower():
                print(
                    "Telegram warning: TELEGRAM_BOT_USERNAME does not match "
                    f"the token bot (@{actual_username}).",
                    flush=True,
                )
            await asyncio.to_thread(
                self.client.set_commands,
                [
                    {"command": "portfolio", "description": "Show portfolio status"},
                    {"command": "trades", "description": "Show open trades"},
                    {"command": "alerts", "description": "Show price alerts"},
                    {"command": "alert", "description": "Create a price alert"},
                    {"command": "delalert", "description": "Delete a price alert"},
                    {"command": "rearm", "description": "Re-arm a price alert"},
                    {"command": "alerts_on", "description": "Enable trade alerts"},
                    {"command": "alerts_off", "description": "Disable trade alerts"},
                    {"command": "test", "description": "Send a test alert"},
                    {"command": "status", "description": "Show connection status"},
                    {"command": "website", "description": "Open Position Control"},
                    {"command": "donate", "description": "Support AcidByte"},
                    {"command": "register", "description": "Create or connect an account"},
                    {"command": "help", "description": "Show the bot menu"},
                    {"command": "disconnect", "description": "Disconnect Telegram"},
                ],
            )
        except Exception as exc:
            print(f"Telegram bot startup check failed: {exc}", flush=True)
        self._tasks = [
            asyncio.create_task(self._poll_loop()),
            asyncio.create_task(self._delivery_loop()),
        ]

    async def stop(self) -> None:
        if not self._tasks:
            return
        self._stopping = True
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._tasks = []

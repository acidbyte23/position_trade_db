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
from email_sender import MagicLinkEmailSender
from user_workspace import UserWorkspaceManager, WorkspaceNotInitializedError

import requests
from sqlalchemy import delete, insert, select, update

from database import (
    AppDatabase,
    telegram_bot_state,
    telegram_connections,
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
        """Queue all unsent SL/TP closures which happened after linking."""
        queued = 0
        with self._lock, self.database.begin() as connection:
            candidates = connection.execute(
                select(
                    trades.c.id,
                    trades.c.user_id,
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
                    (trades.c.status == "closed")
                    & (telegram_connections.c.notifications_enabled == True)  # noqa: E712
                    & (trades.c.closed_at.is_not(None))
                    & (trades.c.closed_at >= telegram_connections.c.linked_at)
                )
                .order_by(trades.c.closed_at, trades.c.id)
            ).mappings().all()

            for row in candidates:
                payload = dict(row["payload"] or {})
                reason = str(payload.get("close_reason") or "")
                if reason not in {"stop_loss", "take_profit"}:
                    continue

                existing = connection.execute(
                    select(telegram_notification_outbox.c.id).where(
                        (telegram_notification_outbox.c.user_id == str(row["user_id"]))
                        & (telegram_notification_outbox.c.trade_id == str(row["id"]))
                        & (telegram_notification_outbox.c.event_type == reason)
                    )
                ).first()
                if existing is not None:
                    continue

                connection.execute(
                    insert(telegram_notification_outbox).values(
                        user_id=str(row["user_id"]),
                        trade_id=str(row["id"]),
                        event_type=reason,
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
    alert_button = (
        BUTTON_DISABLE_ALERTS
        if notifications_enabled
        else BUTTON_ENABLE_ALERTS
    )
    return {
        "keyboard": [
            [{"text": BUTTON_PORTFOLIO}, {"text": BUTTON_TRADES}],
            [{"text": alert_button}, {"text": BUTTON_TEST}],
            [{"text": BUTTON_STATUS}, {"text": BUTTON_WEBSITE}],
            [{"text": BUTTON_DONATE}, {"text": BUTTON_HELP}],
            [{"text": BUTTON_DISCONNECT}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
        "input_field_placeholder": "Choose an action",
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
            "Open stop risk: "
            f"<b>{_decimal_text(account.get('open_stop_risk'))} {currency}</b>"
            f"{risk_suffix}"
        ),
        (
            "Sizing capital: "
            f"<b>{_decimal_text(account.get('sizing_capital'))} {currency}</b>"
        ),
        f"Open trades: <b>{account.get('open_trade_count', 0)}</b>",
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
        self._tasks: list[asyncio.Task] = []
        self._stopping = False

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
                "to Position Control. Use the buttons below for portfolio "
                "status, open trades and SL/TP notification settings."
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
                "/portfolio — live portfolio status\n"
                "/trades — open trades\n"
                "/alerts_on — enable SL/TP alerts\n"
                "/alerts_off — disable SL/TP alerts\n"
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

    async def _send_portfolio(
        self,
        connection: TelegramConnectionRecord,
    ) -> None:
        try:
            data = await self._load_live_account(connection.user_id)
        except Exception:
            await self._send(
                connection.chat_id,
                "Portfolio status is temporarily unavailable. Try again later.",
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
            data = await self._load_live_account(connection.user_id)
        except Exception:
            await self._send(
                connection.chat_id,
                "Open trades are temporarily unavailable. Try again later.",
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
    ) -> None:
        if command == "/portfolio" or text == BUTTON_PORTFOLIO:
            await self._send_portfolio(connection)
            return
        if command == "/trades" or text == BUTTON_TRADES:
            await self._send_open_trades(connection)
            return
        if command == "/alerts_on" or text == BUTTON_ENABLE_ALERTS:
            self.store.set_notifications_enabled(connection.user_id, True)
            refreshed = self.store.get_connection(connection.user_id)
            assert refreshed is not None
            await self._send(
                connection.chat_id,
                "SL/TP notifications are enabled.",
                parse_mode=None,
                reply_markup=telegram_linked_menu(True),
            )
            return
        if command == "/alerts_off" or text == BUTTON_DISABLE_ALERTS:
            self.store.set_notifications_enabled(connection.user_id, False)
            await self._send(
                connection.chat_id,
                "SL/TP notifications are disabled.",
                parse_mode=None,
                reply_markup=telegram_linked_menu(False),
            )
            return
        if command == "/test" or text == BUTTON_TEST:
            await self.send_test_message(connection.user_id)
            return
        if command == "/status" or text == BUTTON_STATUS:
            state = "enabled" if connection.notifications_enabled else "disabled"
            await self._send(
                connection.chat_id,
                (
                    "<b>Position Control status</b>\n\n"
                    f"SL/TP notifications: <b>{state}</b>\n"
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

    async def _delivery_loop(self) -> None:
        assert self.client is not None
        while not self._stopping:
            try:
                await asyncio.to_thread(
                    self.store.enqueue_missing_trade_notifications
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
                            format_trade_notification(item.payload),
                            reply_markup=telegram_linked_menu(True),
                        )
                        self.store.mark_sent(item.id)
                    except Exception as exc:
                        self.store.mark_failed(item.id, str(exc))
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
                    {"command": "alerts_on", "description": "Enable SL/TP alerts"},
                    {"command": "alerts_off", "description": "Disable SL/TP alerts"},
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

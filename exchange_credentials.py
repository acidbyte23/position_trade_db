from __future__ import annotations

import base64
import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, insert, select, update

from database import AppDatabase, exchange_connections


class ExchangeCredentialError(RuntimeError):
    """Base error for encrypted exchange credential storage."""


class CredentialVaultConfigurationError(ExchangeCredentialError):
    """Raised when the server encryption secret is not safe to use."""


class CredentialDecryptionError(ExchangeCredentialError):
    """Raised when stored ciphertext cannot be authenticated/decrypted."""


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class ExchangeConnectionSummary:
    id: str
    user_id: str
    exchange: str
    environment: str
    api_key_hint: str
    permissions: tuple[str, ...]
    trading_enabled: bool
    created_at: str
    updated_at: str
    last_verified_at: str | None


@dataclass(frozen=True)
class ExchangeCredentials:
    """Server-only decrypted credentials; never pass this object to the UI."""

    connection_id: str
    exchange: str
    environment: str
    api_key: str
    api_secret: str
    passphrase: str
    permissions: tuple[str, ...]
    trading_enabled: bool


class CredentialCipher:
    """Authenticated encryption derived from the server storage secret."""

    _CONTEXT = b"position-control:exchange-credentials:v1\x00"

    def __init__(self, storage_secret: str) -> None:
        secret = str(storage_secret or "").strip()
        placeholder = secret.lower().startswith(
            ("replace-", "change-", "your-", "example-")
        )
        if len(secret) < 32 or placeholder:
            raise CredentialVaultConfigurationError(
                "APP_STORAGE_SECRET must be a non-placeholder random secret "
                "of at least 32 characters before exchange credentials can "
                "be stored."
            )
        key = hashlib.sha256(self._CONTEXT + secret.encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(key))

    def encrypt(self, value: str) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            raise ValueError("Credential values cannot be empty.")
        return self._fernet.encrypt(normalized.encode("utf-8")).decode("ascii")

    def decrypt(self, value: str) -> str:
        try:
            return self._fernet.decrypt(
                str(value).encode("ascii")
            ).decode("utf-8")
        except (InvalidToken, UnicodeError, ValueError) as exc:
            raise CredentialDecryptionError(
                "Stored exchange credentials could not be decrypted. "
                "Check that APP_STORAGE_SECRET has not changed."
            ) from exc


class ExchangeCredentialStore:
    """Encrypted per-user exchange connection repository."""

    SUPPORTED_EXCHANGES = {"blofin"}
    SUPPORTED_ENVIRONMENTS = {"demo", "live"}
    SUPPORTED_PERMISSIONS = {"READ", "TRADE", "TRANSFER"}

    def __init__(self, database: AppDatabase, storage_secret: str) -> None:
        self.database = database
        self.cipher = CredentialCipher(storage_secret)

    @classmethod
    def _normalize_exchange(cls, value: str) -> str:
        result = str(value or "").strip().lower()
        if result not in cls.SUPPORTED_EXCHANGES:
            raise ValueError("Unsupported exchange.")
        return result

    @classmethod
    def _normalize_environment(cls, value: str) -> str:
        result = str(value or "").strip().lower()
        if result not in cls.SUPPORTED_ENVIRONMENTS:
            raise ValueError("Environment must be demo or live.")
        return result

    @classmethod
    def _normalize_permissions(
        cls,
        values: Iterable[str],
    ) -> tuple[str, ...]:
        normalized = tuple(
            sorted({str(item).strip().upper() for item in values})
        )
        if not normalized:
            normalized = ("READ",)
        unsupported = set(normalized) - cls.SUPPORTED_PERMISSIONS
        if unsupported:
            raise ValueError(
                "Unsupported API permissions: " + ", ".join(sorted(unsupported))
            )
        return normalized

    @staticmethod
    def _summary(row: Any) -> ExchangeConnectionSummary:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        return ExchangeConnectionSummary(
            id=str(mapping["id"]),
            user_id=str(mapping["user_id"]),
            exchange=str(mapping["exchange"]),
            environment=str(mapping["environment"]),
            api_key_hint=str(mapping["api_key_hint"]),
            permissions=tuple(mapping["permissions"] or []),
            trading_enabled=bool(mapping["trading_enabled"]),
            created_at=str(mapping["created_at"]),
            updated_at=str(mapping["updated_at"]),
            last_verified_at=(
                str(mapping["last_verified_at"])
                if mapping["last_verified_at"]
                else None
            ),
        )

    def save_blofin(
        self,
        *,
        user_id: str,
        environment: str,
        api_key: str,
        api_secret: str,
        passphrase: str,
        permissions: Iterable[str] = ("READ",),
    ) -> ExchangeConnectionSummary:
        normalized_user = str(user_id or "").strip()
        if not normalized_user:
            raise ValueError("user_id cannot be empty.")
        exchange = "blofin"
        env = self._normalize_environment(environment)
        normalized_permissions = self._normalize_permissions(permissions)
        key = str(api_key or "").strip()
        if len(key) < 8:
            raise ValueError("BloFin API key appears too short.")
        now = _iso_now()
        encrypted = {
            "api_key_ciphertext": self.cipher.encrypt(key),
            "api_secret_ciphertext": self.cipher.encrypt(api_secret),
            "passphrase_ciphertext": self.cipher.encrypt(passphrase),
            "api_key_hint": "••••" + key[-4:],
            "permissions": list(normalized_permissions),
            # Storing credentials never enables order placement.
            "trading_enabled": False,
            "updated_at": now,
            "last_verified_at": None,
        }

        with self.database.begin() as connection:
            existing = connection.execute(
                select(exchange_connections).where(
                    (exchange_connections.c.user_id == normalized_user)
                    & (exchange_connections.c.exchange == exchange)
                    & (exchange_connections.c.environment == env)
                )
            ).mappings().first()
            if existing is None:
                connection_id = str(uuid.uuid4())
                connection.execute(
                    insert(exchange_connections).values(
                        id=connection_id,
                        user_id=normalized_user,
                        exchange=exchange,
                        environment=env,
                        created_at=now,
                        **encrypted,
                    )
                )
            else:
                connection_id = str(existing["id"])
                connection.execute(
                    update(exchange_connections)
                    .where(exchange_connections.c.id == connection_id)
                    .values(**encrypted)
                )

            row = connection.execute(
                select(exchange_connections).where(
                    exchange_connections.c.id == connection_id
                )
            ).mappings().one()
        return self._summary(row)

    def list_for_user(self, user_id: str) -> list[ExchangeConnectionSummary]:
        with self.database.connect() as connection:
            rows = connection.execute(
                select(exchange_connections)
                .where(exchange_connections.c.user_id == str(user_id))
                .order_by(
                    exchange_connections.c.exchange,
                    exchange_connections.c.environment,
                )
            ).mappings().all()
        return [self._summary(row) for row in rows]

    def get_credentials(
        self,
        *,
        user_id: str,
        exchange: str,
        environment: str,
    ) -> ExchangeCredentials | None:
        venue = self._normalize_exchange(exchange)
        env = self._normalize_environment(environment)
        with self.database.connect() as connection:
            row = connection.execute(
                select(exchange_connections).where(
                    (exchange_connections.c.user_id == str(user_id))
                    & (exchange_connections.c.exchange == venue)
                    & (exchange_connections.c.environment == env)
                )
            ).mappings().first()
        if row is None:
            return None
        return ExchangeCredentials(
            connection_id=str(row["id"]),
            exchange=venue,
            environment=env,
            api_key=self.cipher.decrypt(row["api_key_ciphertext"]),
            api_secret=self.cipher.decrypt(row["api_secret_ciphertext"]),
            passphrase=self.cipher.decrypt(row["passphrase_ciphertext"]),
            permissions=tuple(row["permissions"] or []),
            trading_enabled=bool(row["trading_enabled"]),
        )

    def mark_verified(
        self,
        *,
        user_id: str,
        exchange: str,
        environment: str,
        permissions: Iterable[str] | None = None,
    ) -> ExchangeConnectionSummary:
        """Record a successful authenticated check without enabling trades."""
        venue = self._normalize_exchange(exchange)
        env = self._normalize_environment(environment)
        values: dict[str, Any] = {
            "last_verified_at": _iso_now(),
            "updated_at": _iso_now(),
        }
        if permissions is not None:
            normalized_permissions = self._normalize_permissions(permissions)
            values["permissions"] = list(normalized_permissions)
            if "TRADE" not in normalized_permissions:
                values["trading_enabled"] = False
        with self.database.begin() as connection:
            result = connection.execute(
                update(exchange_connections)
                .where(
                    (exchange_connections.c.user_id == str(user_id))
                    & (exchange_connections.c.exchange == venue)
                    & (exchange_connections.c.environment == env)
                )
                .values(**values)
            )
            if not result.rowcount:
                raise ExchangeCredentialError(
                    f"No saved {venue} {env} connection was found."
                )
            row = connection.execute(
                select(exchange_connections).where(
                    (exchange_connections.c.user_id == str(user_id))
                    & (exchange_connections.c.exchange == venue)
                    & (exchange_connections.c.environment == env)
                )
            ).mappings().one()
        return self._summary(row)


    def set_trading_enabled(
        self,
        *,
        user_id: str,
        exchange: str,
        environment: str,
        enabled: bool,
    ) -> ExchangeConnectionSummary:
        venue = self._normalize_exchange(exchange)
        env = self._normalize_environment(environment)
        with self.database.begin() as connection:
            row = connection.execute(
                select(exchange_connections).where(
                    (exchange_connections.c.user_id == str(user_id))
                    & (exchange_connections.c.exchange == venue)
                    & (exchange_connections.c.environment == env)
                )
            ).mappings().first()
            if row is None:
                raise ExchangeCredentialError("No saved exchange connection was found.")
            permissions = tuple(row["permissions"] or [])
            if enabled:
                if env != "live":
                    raise ExchangeCredentialError(
                        "The real-trading switch can only enable a LIVE connection."
                    )
                if not row["last_verified_at"]:
                    raise ExchangeCredentialError(
                        "Test and verify the LIVE connection before enabling trading."
                    )
                if "TRADE" not in permissions:
                    raise ExchangeCredentialError(
                        "This API key does not have TRADE permission."
                    )
            connection.execute(
                update(exchange_connections)
                .where(exchange_connections.c.id == row["id"])
                .values(trading_enabled=bool(enabled), updated_at=_iso_now())
            )
            updated_row = connection.execute(
                select(exchange_connections).where(
                    exchange_connections.c.id == row["id"]
                )
            ).mappings().one()
        return self._summary(updated_row)

    def delete_connection(
        self,
        *,
        user_id: str,
        exchange: str,
        environment: str,
    ) -> bool:
        venue = self._normalize_exchange(exchange)
        env = self._normalize_environment(environment)
        with self.database.begin() as connection:
            result = connection.execute(
                delete(exchange_connections).where(
                    (exchange_connections.c.user_id == str(user_id))
                    & (exchange_connections.c.exchange == venue)
                    & (exchange_connections.c.environment == env)
                )
            )
        return bool(result.rowcount)

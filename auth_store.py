from __future__ import annotations

import hashlib
import re
import secrets
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import delete, desc, insert, select, update
from sqlalchemy.exc import IntegrityError

from database import AppDatabase, magic_links, users

_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


class AuthError(RuntimeError):
    pass


class InvalidEmailError(AuthError):
    pass


class MagicLinkRateLimitError(AuthError):
    pass


class InvalidMagicLinkError(AuthError):
    pass


@dataclass(frozen=True)
class UserRecord:
    id: str
    email: str
    created_at: str
    last_login_at: str | None


@dataclass(frozen=True)
class MagicLinkRequest:
    token: str
    user: UserRecord
    expires_at: str


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def normalize_email(value: str) -> str:
    email = str(value or "").strip().lower()
    if len(email) > 254 or not _EMAIL_RE.fullmatch(email):
        raise InvalidEmailError("Enter a valid email address.")
    local, domain = email.rsplit("@", 1)
    if len(local) > 64 or not local or not domain:
        raise InvalidEmailError("Enter a valid email address.")
    return email


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class AuthStore:
    """MariaDB-backed users and single-use magic-link tokens."""

    def __init__(self, database: AppDatabase | str | Path) -> None:
        if isinstance(database, AppDatabase):
            self.database = database
        else:
            # Compatibility for the test suite and legacy tools only.
            self.database = AppDatabase.sqlite(database)
        self._lock = threading.RLock()

    @staticmethod
    def _user_from_mapping(row) -> UserRecord:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        return UserRecord(
            id=str(mapping["id"]),
            email=str(mapping["email"]),
            created_at=str(mapping["created_at"]),
            last_login_at=(
                str(mapping["last_login_at"])
                if mapping["last_login_at"] is not None
                else None
            ),
        )

    def _get_or_create_user(self, connection, email: str) -> UserRecord:
        row = connection.execute(
            select(
                users.c.id,
                users.c.email,
                users.c.created_at,
                users.c.last_login_at,
            ).where(users.c.email == email)
        ).first()
        if row is not None:
            return self._user_from_mapping(row)

        created_at = iso_utc(utc_now())
        user_id = uuid.uuid4().hex
        try:
            connection.execute(
                insert(users).values(
                    id=user_id,
                    email=email,
                    created_at=created_at,
                    last_login_at=None,
                )
            )
        except IntegrityError:
            row = connection.execute(
                select(
                    users.c.id,
                    users.c.email,
                    users.c.created_at,
                    users.c.last_login_at,
                ).where(users.c.email == email)
            ).first()
            if row is None:
                raise
            return self._user_from_mapping(row)
        return UserRecord(user_id, email, created_at, None)

    def ensure_user(self, email: str) -> UserRecord:
        normalized = normalize_email(email)
        with self._lock, self.database.begin() as connection:
            return self._get_or_create_user(connection, normalized)

    def import_user(
        self,
        *,
        user_id: str,
        email: str,
        created_at: str | None = None,
        last_login_at: str | None = None,
    ) -> UserRecord:
        normalized = normalize_email(email)
        created = created_at or iso_utc(utc_now())
        with self._lock, self.database.begin() as connection:
            existing = connection.execute(
                select(users).where(
                    (users.c.id == user_id) | (users.c.email == normalized)
                )
            ).first()
            if existing is None:
                connection.execute(
                    insert(users).values(
                        id=user_id,
                        email=normalized,
                        created_at=created,
                        last_login_at=last_login_at,
                    )
                )
                return UserRecord(
                    user_id,
                    normalized,
                    created,
                    last_login_at,
                )
            return self._user_from_mapping(existing)

    def request_magic_link(
        self,
        email: str,
        *,
        ttl_seconds: int = 900,
        minimum_interval_seconds: int = 60,
        request_ip: str | None = None,
    ) -> MagicLinkRequest:
        normalized = normalize_email(email)
        if ttl_seconds < 60:
            raise ValueError("ttl_seconds must be at least 60.")
        if minimum_interval_seconds < 0:
            raise ValueError(
                "minimum_interval_seconds cannot be negative."
            )

        now = utc_now()
        expires = now + timedelta(seconds=ttl_seconds)
        raw_token = secrets.token_urlsafe(32)
        token_digest = hash_token(raw_token)

        with self._lock, self.database.begin() as connection:
            user = self._get_or_create_user(connection, normalized)
            latest = connection.execute(
                select(magic_links.c.created_at)
                .where(magic_links.c.user_id == user.id)
                .order_by(desc(magic_links.c.created_at))
                .limit(1)
            ).first()
            if latest is not None and minimum_interval_seconds:
                created = datetime.fromisoformat(str(latest.created_at))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                remaining = minimum_interval_seconds - int(
                    (now - created).total_seconds()
                )
                if remaining > 0:
                    raise MagicLinkRateLimitError(
                        f"Please wait {remaining} seconds before requesting "
                        "another link."
                    )

            connection.execute(
                update(magic_links)
                .where(
                    (magic_links.c.user_id == user.id)
                    & (magic_links.c.consumed_at.is_(None))
                )
                .values(consumed_at=iso_utc(now))
            )
            connection.execute(
                insert(magic_links).values(
                    token_hash=token_digest,
                    user_id=user.id,
                    created_at=iso_utc(now),
                    expires_at=iso_utc(expires),
                    consumed_at=None,
                    request_ip=request_ip,
                )
            )

        return MagicLinkRequest(raw_token, user, iso_utc(expires))

    def revoke_magic_link(self, token: str) -> bool:
        if not token:
            return False
        token_digest = hash_token(token)
        with self.database.begin() as connection:
            result = connection.execute(
                update(magic_links)
                .where(
                    (magic_links.c.token_hash == token_digest)
                    & (magic_links.c.consumed_at.is_(None))
                )
                .values(consumed_at=iso_utc(utc_now()))
            )
        return bool(result.rowcount)

    def consume_magic_link(self, token: str) -> UserRecord:
        if not token or len(token) < 20:
            raise InvalidMagicLinkError(
                "The login link is invalid or expired."
            )

        token_digest = hash_token(token)
        now = utc_now()
        now_iso = iso_utc(now)

        with self._lock, self.database.begin() as connection:
            row = connection.execute(
                select(
                    magic_links.c.token_hash,
                    magic_links.c.expires_at,
                    magic_links.c.consumed_at,
                    users.c.id,
                    users.c.email,
                    users.c.created_at,
                    users.c.last_login_at,
                )
                .select_from(
                    magic_links.join(
                        users,
                        users.c.id == magic_links.c.user_id,
                    )
                )
                .where(magic_links.c.token_hash == token_digest)
            ).first()

            if row is None or row.consumed_at is not None:
                raise InvalidMagicLinkError(
                    "The login link is invalid or already used."
                )

            expires_at = datetime.fromisoformat(str(row.expires_at))
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if expires_at <= now:
                connection.execute(
                    update(magic_links)
                    .where(magic_links.c.token_hash == token_digest)
                    .values(consumed_at=now_iso)
                )
                raise InvalidMagicLinkError(
                    "The login link has expired."
                )

            connection.execute(
                update(magic_links)
                .where(magic_links.c.token_hash == token_digest)
                .values(consumed_at=now_iso)
            )
            connection.execute(
                update(users)
                .where(users.c.id == row.id)
                .values(last_login_at=now_iso)
            )

        return UserRecord(
            id=str(row.id),
            email=str(row.email),
            created_at=str(row.created_at),
            last_login_at=now_iso,
        )

    def get_user(self, user_id: str) -> UserRecord | None:
        with self.database.connect() as connection:
            row = connection.execute(
                select(
                    users.c.id,
                    users.c.email,
                    users.c.created_at,
                    users.c.last_login_at,
                ).where(users.c.id == user_id)
            ).first()
        return self._user_from_mapping(row) if row is not None else None

    def list_users(self) -> list[UserRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                select(
                    users.c.id,
                    users.c.email,
                    users.c.created_at,
                    users.c.last_login_at,
                ).order_by(users.c.created_at)
            ).all()
        return [self._user_from_mapping(row) for row in rows]

    def purge_expired_tokens(self) -> int:
        now_iso = iso_utc(utc_now())
        with self.database.begin() as connection:
            result = connection.execute(
                delete(magic_links).where(
                    (magic_links.c.expires_at < now_iso)
                    | (magic_links.c.consumed_at.is_not(None))
                )
            )
        return int(result.rowcount or 0)

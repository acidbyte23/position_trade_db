from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import select

from database import AppDatabase, accounts
from mariadb_stores import (
    MariaDBDashboardSettings,
    MariaDBPortfolioSnapshotStore,
    MariaDBTradeDatabase,
)


class WorkspaceNotInitializedError(RuntimeError):
    pass


@dataclass
class UserWorkspace:
    user_id: str
    email: str
    db: MariaDBTradeDatabase
    settings: MariaDBDashboardSettings
    portfolio: MariaDBPortfolioSnapshotStore


class UserWorkspaceManager:
    """Creates and caches isolated MariaDB-backed user workspaces."""

    def __init__(
        self,
        database: AppDatabase,
        *,
        initial_capital: str = "10000",
        currency: str = "USDT",
    ) -> None:
        self.database = database
        self.default_initial_capital = initial_capital
        self.currency = currency
        self._lock = threading.RLock()
        self._cache: dict[str, UserWorkspace] = {}

    @staticmethod
    def _validate_user_id(user_id: str) -> str:
        normalized = str(user_id).strip().lower()
        if not normalized or not normalized.isalnum() or len(normalized) > 64:
            raise ValueError("Invalid user id.")
        return normalized

    def is_initialized(self, user_id: str) -> bool:
        normalized = self._validate_user_id(user_id)
        with self.database.connect() as connection:
            row = connection.execute(
                select(accounts.c.initialized).where(
                    accounts.c.user_id == normalized
                )
            ).first()
        return bool(row and row.initialized)

    def initialize(
        self,
        user_id: str,
        email: str,
        *,
        starting_capital: str | int | float | Decimal,
    ) -> UserWorkspace:
        normalized_id = self._validate_user_id(user_id)
        try:
            capital = Decimal(str(starting_capital))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(
                "Starting capital must be a valid number."
            ) from exc
        if not capital.is_finite() or capital <= 0:
            raise ValueError(
                "Starting capital must be greater than zero."
            )

        with self._lock:
            if self.is_initialized(normalized_id):
                raise ValueError(
                    "This account already has a capital ledger."
                )
            MariaDBTradeDatabase(
                self.database,
                normalized_id,
                initial_capital=capital,
                currency=self.currency,
            )
            settings = MariaDBDashboardSettings(
                self.database,
                normalized_id,
            )
            settings.replace(settings.load())
            self._cache.pop(normalized_id, None)
            return self.get(normalized_id, email)

    def get(self, user_id: str, email: str) -> UserWorkspace:
        normalized_id = self._validate_user_id(user_id)
        with self._lock:
            cached = self._cache.get(normalized_id)
            if cached is not None:
                return cached
            if not self.is_initialized(normalized_id):
                raise WorkspaceNotInitializedError(
                    "Complete starting-capital setup first."
                )
            workspace = UserWorkspace(
                user_id=normalized_id,
                email=email,
                db=MariaDBTradeDatabase(
                    self.database,
                    normalized_id,
                ),
                settings=MariaDBDashboardSettings(
                    self.database,
                    normalized_id,
                ),
                portfolio=MariaDBPortfolioSnapshotStore(
                    self.database,
                    normalized_id,
                ),
            )
            self._cache[normalized_id] = workspace
            return workspace

    def import_legacy_files(
        self,
        user_id: str,
        email: str,
        *,
        trade_db_path: str | Path,
        settings_path: str | Path | None = None,
        portfolio_path: str | Path | None = None,
        overwrite: bool = False,
    ) -> UserWorkspace:
        """Import legacy file data into MariaDB for one existing user."""
        normalized_id = self._validate_user_id(user_id)
        trade_path = Path(trade_db_path)
        state = json.loads(trade_path.read_text(encoding="utf-8"))
        account = state.get("account", {})
        initial = account.get("initial_capital")
        if initial is None:
            raise ValueError("Legacy trade database has no initial capital.")

        with self._lock:
            if self.is_initialized(normalized_id) and not overwrite:
                raise ValueError(
                    "The MariaDB account already contains data."
                )
            database = MariaDBTradeDatabase(
                self.database,
                normalized_id,
                initial_capital=initial,
                currency=account.get("currency", self.currency),
            )
            database.import_state(state, overwrite=True)

            settings = MariaDBDashboardSettings(
                self.database,
                normalized_id,
            )
            if settings_path and Path(settings_path).exists():
                payload = json.loads(
                    Path(settings_path).read_text(encoding="utf-8")
                )
                settings.replace(payload.get("settings", payload))
            else:
                settings.replace(settings.load())

            portfolio = MariaDBPortfolioSnapshotStore(
                self.database,
                normalized_id,
                minimum_interval_seconds=0,
            )
            if portfolio_path and Path(portfolio_path).exists():
                payload = json.loads(
                    Path(portfolio_path).read_text(encoding="utf-8")
                )
                for item in payload.get("snapshots", []):
                    portfolio.append(
                        item,
                        timestamp=item.get("timestamp"),
                        force=True,
                    )

            self._cache.pop(normalized_id, None)
            return self.get(normalized_id, email)

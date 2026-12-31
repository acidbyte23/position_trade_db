from __future__ import annotations

import copy
import threading
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, insert, select, update

from database import (
    AppDatabase,
    accounts,
    capital_transactions,
    portfolio_snapshots,
    trades,
    user_settings,
)
from portfolio_store import _decimal_string, _parse_time
from settings_store import DashboardSettings
from trade_manager import (
    TradeDatabase,
    TradeDatabaseError,
    _decimal,
    _decimal_string as trade_decimal_string,
    _positive_decimal,
    _utc_now,
)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class MariaDBTradeDatabase(TradeDatabase):
    """
    TradeDatabase domain logic persisted in normalized MariaDB tables.

    The in-memory state keeps the original calculation API intact, while each
    save is committed as one SQL transaction to account, trade, and cash-flow
    tables. No live JSON database files are used.
    """

    def __init__(
        self,
        database: AppDatabase,
        user_id: str,
        *,
        initial_capital: Any | None = None,
        currency: str = "USDT",
    ) -> None:
        self.database = database
        self.user_id = str(user_id)
        self.path = f"mariadb://account/{self.user_id}"
        self._lock = threading.RLock()
        loaded = self._load_sql()
        if loaded is not None:
            self._state = loaded
            self._validate_state()
            return

        if initial_capital is None:
            raise ValueError(
                "initial_capital is required when creating a new account."
            )
        capital = _positive_decimal(initial_capital, "initial_capital")
        now = _utc_now()
        self._state = {
            "schema_version": self.SCHEMA_VERSION,
            "created_at": now,
            "updated_at": now,
            "account": {
                "currency": currency.strip().upper() or "USDT",
                "initial_capital": trade_decimal_string(capital),
                "realized_capital": trade_decimal_string(capital),
                "realized_pnl": "0",
            },
            "trades": [],
            "capital_transactions": [],
        }
        self._save()

    def _load_sql(self) -> dict[str, Any] | None:
        with self.database.connect() as connection:
            account_row = connection.execute(
                select(accounts).where(accounts.c.user_id == self.user_id)
            ).mappings().first()
            if account_row is None or not account_row["initialized"]:
                return None

            trade_rows = connection.execute(
                select(trades.c.payload)
                .where(trades.c.user_id == self.user_id)
                .order_by(trades.c.opened_at, trades.c.id)
            ).all()
            transaction_rows = connection.execute(
                select(capital_transactions.c.payload)
                .where(capital_transactions.c.user_id == self.user_id)
                .order_by(
                    capital_transactions.c.timestamp,
                    capital_transactions.c.id,
                )
            ).all()

        return {
            "schema_version": self.SCHEMA_VERSION,
            "created_at": str(account_row["created_at"]),
            "updated_at": str(account_row["updated_at"]),
            "account": {
                "currency": str(account_row["currency"]),
                "initial_capital": trade_decimal_string(
                    Decimal(account_row["initial_capital"])
                ),
                "realized_capital": trade_decimal_string(
                    Decimal(account_row["realized_capital"])
                ),
                "realized_pnl": trade_decimal_string(
                    Decimal(account_row["realized_pnl"])
                ),
            },
            "trades": [copy.deepcopy(row.payload) for row in trade_rows],
            "capital_transactions": [
                copy.deepcopy(row.payload) for row in transaction_rows
            ],
        }

    def refresh(self) -> None:
        with self._lock:
            loaded = self._load_sql()
            if loaded is None:
                raise TradeDatabaseError("Account is not initialized.")
            self._state = loaded
            self._validate_state()

    def _save(self) -> None:
        self._state["updated_at"] = _utc_now()
        account = self._state["account"]
        with self.database.begin() as connection:
            existing = connection.execute(
                select(accounts.c.user_id).where(
                    accounts.c.user_id == self.user_id
                )
            ).first()
            account_values = {
                "initialized": True,
                "currency": account["currency"],
                "initial_capital": Decimal(account["initial_capital"]),
                "realized_capital": Decimal(account["realized_capital"]),
                "realized_pnl": Decimal(account["realized_pnl"]),
                "created_at": self._state["created_at"],
                "updated_at": self._state["updated_at"],
            }
            if existing is None:
                connection.execute(
                    insert(accounts).values(
                        user_id=self.user_id,
                        **account_values,
                    )
                )
            else:
                connection.execute(
                    update(accounts)
                    .where(accounts.c.user_id == self.user_id)
                    .values(**account_values)
                )

            existing_trade_ids = {
                str(row.id)
                for row in connection.execute(
                    select(trades.c.id).where(
                        trades.c.user_id == self.user_id
                    )
                )
            }
            current_trade_ids: set[str] = set()
            for item in self._state["trades"]:
                trade_id = str(item["id"])
                current_trade_ids.add(trade_id)
                values = {
                    "symbol": item["symbol"],
                    "side": item["side"],
                    "status": item["status"],
                    "opened_at": item["opened_at"],
                    "closed_at": item.get("closed_at"),
                    "payload": copy.deepcopy(item),
                }
                if trade_id in existing_trade_ids:
                    connection.execute(
                        update(trades)
                        .where(
                            (trades.c.id == trade_id)
                            & (trades.c.user_id == self.user_id)
                        )
                        .values(**values)
                    )
                else:
                    connection.execute(
                        insert(trades).values(
                            id=trade_id,
                            user_id=self.user_id,
                            **values,
                        )
                    )
            stale_trade_ids = existing_trade_ids - current_trade_ids
            if stale_trade_ids:
                connection.execute(
                    delete(trades).where(
                        (trades.c.user_id == self.user_id)
                        & (trades.c.id.in_(stale_trade_ids))
                    )
                )

            existing_transaction_ids = {
                str(row.id)
                for row in connection.execute(
                    select(capital_transactions.c.id).where(
                        capital_transactions.c.user_id == self.user_id
                    )
                )
            }
            transactions = self._state.get("capital_transactions", [])
            current_transaction_ids: set[str] = set()
            for item in transactions:
                transaction_id = str(item["id"])
                current_transaction_ids.add(transaction_id)
                values = {
                    "timestamp": item["timestamp"],
                    "kind": item["kind"],
                    "amount": Decimal(item["amount"]),
                    "signed_amount": Decimal(item["signed_amount"]),
                    "payload": copy.deepcopy(item),
                }
                if transaction_id in existing_transaction_ids:
                    connection.execute(
                        update(capital_transactions)
                        .where(
                            (capital_transactions.c.id == transaction_id)
                            & (
                                capital_transactions.c.user_id
                                == self.user_id
                            )
                        )
                        .values(**values)
                    )
                else:
                    connection.execute(
                        insert(capital_transactions).values(
                            id=transaction_id,
                            user_id=self.user_id,
                            **values,
                        )
                    )
            stale_transaction_ids = (
                existing_transaction_ids - current_transaction_ids
            )
            if stale_transaction_ids:
                connection.execute(
                    delete(capital_transactions).where(
                        (capital_transactions.c.user_id == self.user_id)
                        & (
                            capital_transactions.c.id.in_(
                                stale_transaction_ids
                            )
                        )
                    )
                )

    def import_state(
        self,
        state: dict[str, Any],
        *,
        overwrite: bool = False,
    ) -> None:
        with self._lock:
            if self._load_sql() is not None and not overwrite:
                raise ValueError(
                    "The account already contains a trade ledger."
                )
            self._state = copy.deepcopy(state)
            self._state.setdefault("capital_transactions", [])
            self._validate_state()
            self._save()


class MariaDBDashboardSettings:
    """Per-user dashboard settings stored in MariaDB."""

    def __init__(self, database: AppDatabase, user_id: str) -> None:
        self.database = database
        self.user_id = str(user_id)
        self.path = f"mariadb://settings/{self.user_id}"
        self._lock = threading.RLock()
        self._settings = self._load()

    def _load(self) -> dict[str, Any]:
        with self.database.connect() as connection:
            row = connection.execute(
                select(user_settings.c.settings).where(
                    user_settings.c.user_id == self.user_id
                )
            ).first()
        if row is None:
            return copy.deepcopy(DashboardSettings.DEFAULTS)
        return DashboardSettings._normalize(row.settings)

    def load(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._settings)

    def refresh(self) -> dict[str, Any]:
        """Reload settings changed by another page or background consumer."""
        with self._lock:
            self._settings = self._load()
            return copy.deepcopy(self._settings)

    def update(self, **changes: Any) -> dict[str, Any]:
        with self._lock:
            self._settings = DashboardSettings._normalize(
                {**self._settings, **changes}
            )
            self._save()
            return copy.deepcopy(self._settings)

    def replace(self, settings: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._settings = DashboardSettings._normalize(settings)
            self._save()
            return copy.deepcopy(self._settings)

    def reset(self) -> dict[str, Any]:
        return self.replace(copy.deepcopy(DashboardSettings.DEFAULTS))

    def _save(self) -> None:
        with self.database.begin() as connection:
            existing = connection.execute(
                select(user_settings.c.user_id).where(
                    user_settings.c.user_id == self.user_id
                )
            ).first()
            values = {
                "settings": copy.deepcopy(self._settings),
                "updated_at": _iso_now(),
            }
            if existing is None:
                connection.execute(
                    insert(user_settings).values(
                        user_id=self.user_id,
                        **values,
                    )
                )
            else:
                connection.execute(
                    update(user_settings)
                    .where(user_settings.c.user_id == self.user_id)
                    .values(**values)
                )


class MariaDBPortfolioSnapshotStore:
    """Persistent per-user portfolio graph samples in MariaDB."""

    def __init__(
        self,
        database: AppDatabase,
        user_id: str,
        *,
        minimum_interval_seconds: int = 60,
        maximum_points: int = 20_000,
    ) -> None:
        self.database = database
        self.user_id = str(user_id)
        self.path = f"mariadb://portfolio/{self.user_id}"
        self.minimum_interval_seconds = max(
            0,
            int(minimum_interval_seconds),
        )
        # Retained for backwards-compatible construction only. MariaDB is the
        # durable source of the complete curve; old rows are no longer deleted
        # merely because a browser-oriented display limit was reached.
        self.maximum_points = max(100, int(maximum_points))
        self._lock = threading.RLock()

    def list(self) -> list[dict[str, str]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                select(
                    portfolio_snapshots.c.timestamp,
                    portfolio_snapshots.c.live_equity,
                    portfolio_snapshots.c.live_yield_pct,
                    portfolio_snapshots.c.unrealized_pnl,
                    portfolio_snapshots.c.realized_capital,
                )
                .where(portfolio_snapshots.c.user_id == self.user_id)
                .order_by(portfolio_snapshots.c.timestamp)
            ).all()
        return [
            {
                "timestamp": str(row.timestamp),
                "live_equity": _decimal_string(row.live_equity),
                "live_yield_pct": _decimal_string(row.live_yield_pct),
                "unrealized_pnl": _decimal_string(row.unrealized_pnl),
                "realized_capital": _decimal_string(row.realized_capital),
            }
            for row in rows
        ]

    def latest_timestamp(self) -> str | None:
        with self.database.connect() as connection:
            row = connection.execute(
                select(portfolio_snapshots.c.timestamp)
                .where(portfolio_snapshots.c.user_id == self.user_id)
                .order_by(portfolio_snapshots.c.timestamp.desc())
                .limit(1)
            ).first()
        return None if row is None else str(row.timestamp)

    def timestamps(self) -> list[str]:
        """Load only timestamps for lightweight gap detection."""
        with self.database.connect() as connection:
            rows = connection.execute(
                select(portfolio_snapshots.c.timestamp)
                .where(portfolio_snapshots.c.user_id == self.user_id)
                .order_by(portfolio_snapshots.c.timestamp)
            ).all()
        return [str(row.timestamp) for row in rows]

    def upsert_many(self, rows: list[dict[str, Any]]) -> int:
        """Insert or replace a batch atomically by user and timestamp."""
        if not rows:
            return 0

        normalized: list[dict[str, Any]] = []
        by_timestamp: dict[str, dict[str, Any]] = {}
        for row in rows:
            current_iso = _parse_time(
                str(row["timestamp"])
            ).isoformat(timespec="seconds")
            by_timestamp[current_iso] = {
                "user_id": self.user_id,
                "timestamp": current_iso,
                "live_equity": Decimal(str(row["live_equity"])),
                "live_yield_pct": Decimal(str(row["live_yield_pct"])),
                "unrealized_pnl": Decimal(str(row["unrealized_pnl"])),
                "realized_capital": Decimal(
                    str(row["realized_capital"])
                ),
            }
        normalized = list(by_timestamp.values())

        timestamps = [row["timestamp"] for row in normalized]
        with self._lock, self.database.begin() as connection:
            existing = {
                str(row.timestamp): int(row.id)
                for row in connection.execute(
                    select(
                        portfolio_snapshots.c.id,
                        portfolio_snapshots.c.timestamp,
                    ).where(
                        (portfolio_snapshots.c.user_id == self.user_id)
                        & portfolio_snapshots.c.timestamp.in_(timestamps)
                    )
                )
            }
            inserts: list[dict[str, Any]] = []
            for row in normalized:
                existing_id = existing.get(str(row["timestamp"]))
                if existing_id is None:
                    inserts.append(row)
                    continue
                values = dict(row)
                values.pop("user_id", None)
                values.pop("timestamp", None)
                connection.execute(
                    update(portfolio_snapshots)
                    .where(portfolio_snapshots.c.id == existing_id)
                    .values(**values)
                )
            if inserts:
                connection.execute(insert(portfolio_snapshots), inserts)
        return len(normalized)

    def list_for_chart(
        self,
        *,
        now: str | None = None,
    ) -> list[dict[str, str]]:
        """Return the complete timeline at progressively coarser resolution.

        Every one-minute point remains in MariaDB. Older display buckets retain
        first/last plus extrema for both return and unrealized PnL so long-range
        charts keep their spikes and drawdowns without sending millions of
        points to Plotly.
        """
        rows = self.list()
        if len(rows) < 2:
            return rows
        reference = _parse_time(now or _iso_now())

        def resolution_seconds(timestamp: str) -> int:
            age = max(
                0.0,
                (reference - _parse_time(timestamp)).total_seconds(),
            )
            if age <= 86_400:
                return 60
            if age <= 7 * 86_400:
                return 300
            if age <= 31 * 86_400:
                return 900
            if age <= 183 * 86_400:
                return 3_600
            if age <= 366 * 86_400:
                return 7_200
            return 28_800

        groups: dict[tuple[int, int], list[dict[str, str]]] = {}
        for row in rows:
            seconds = resolution_seconds(row["timestamp"])
            epoch = int(_parse_time(row["timestamp"]).timestamp())
            groups.setdefault((seconds, epoch // seconds), []).append(row)

        selected: dict[str, dict[str, str]] = {}
        for group in groups.values():
            ordered = sorted(group, key=lambda item: item["timestamp"])
            candidates = [ordered[0], ordered[-1]]
            candidates.extend(
                (
                    min(
                        ordered,
                        key=lambda item: Decimal(item["live_yield_pct"]),
                    ),
                    max(
                        ordered,
                        key=lambda item: Decimal(item["live_yield_pct"]),
                    ),
                    min(
                        ordered,
                        key=lambda item: Decimal(item["unrealized_pnl"]),
                    ),
                    max(
                        ordered,
                        key=lambda item: Decimal(item["unrealized_pnl"]),
                    ),
                )
            )
            for candidate in candidates:
                selected[candidate["timestamp"]] = candidate
        return [selected[key] for key in sorted(selected)]

    def append(
        self,
        summary: dict[str, Any],
        *,
        timestamp: str | None = None,
        force: bool = False,
    ) -> bool:
        current_time = _parse_time(timestamp or _iso_now())
        current_iso = current_time.isoformat(timespec="seconds")
        with self._lock, self.database.begin() as connection:
            latest = connection.execute(
                select(portfolio_snapshots.c.timestamp)
                .where(portfolio_snapshots.c.user_id == self.user_id)
                .order_by(portfolio_snapshots.c.timestamp.desc())
                .limit(1)
            ).first()
            if latest is not None and not force:
                previous = _parse_time(str(latest.timestamp))
                if (
                    current_time - previous
                ).total_seconds() < self.minimum_interval_seconds:
                    return False

            values = {
                "live_equity": Decimal(str(summary["live_equity"])),
                "live_yield_pct": Decimal(
                    str(summary["live_yield_pct"])
                ),
                "unrealized_pnl": Decimal(
                    str(summary["unrealized_pnl"])
                ),
                "realized_capital": Decimal(
                    str(summary["realized_capital"])
                ),
            }
            existing = connection.execute(
                select(portfolio_snapshots.c.id).where(
                    (portfolio_snapshots.c.user_id == self.user_id)
                    & (portfolio_snapshots.c.timestamp == current_iso)
                )
            ).first()
            if existing is None:
                connection.execute(
                    insert(portfolio_snapshots).values(
                        user_id=self.user_id,
                        timestamp=current_iso,
                        **values,
                    )
                )
            else:
                connection.execute(
                    update(portfolio_snapshots)
                    .where(portfolio_snapshots.c.id == existing.id)
                    .values(**values)
                )

        return True

    def delete_from(self, timestamp: str) -> int:
        """Delete this user's portfolio samples at or after a timestamp."""
        threshold = _parse_time(timestamp)
        with self._lock, self.database.begin() as connection:
            rows = connection.execute(
                select(
                    portfolio_snapshots.c.id,
                    portfolio_snapshots.c.timestamp,
                ).where(
                    portfolio_snapshots.c.user_id == self.user_id
                )
            ).all()
            delete_ids = [
                int(row.id)
                for row in rows
                if _parse_time(str(row.timestamp)) >= threshold
            ]
            if not delete_ids:
                return 0
            result = connection.execute(
                delete(portfolio_snapshots).where(
                    portfolio_snapshots.c.id.in_(delete_ids)
                )
            )
            return int(result.rowcount or 0)

    def clear(self) -> None:
        with self.database.begin() as connection:
            connection.execute(
                delete(portfolio_snapshots).where(
                    portfolio_snapshots.c.user_id == self.user_id
                )
            )

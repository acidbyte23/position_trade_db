#!/usr/bin/env python3
"""
Crypto Positions terminal monitor.

Read-only terminal dashboard for a MariaDB/MySQL-backed platform. It discovers
available tables and columns, then shows the metrics it can safely derive.

Environment variables:
    DB_HOST=127.0.0.1
    DB_PORT=3306
    DB_USER=crypto_monitor
    DB_PASSWORD=change-me
    DB_NAME=crypto_positions
    POLL_INTERVAL=5
    HEALTH_URLS=https://example.com/health,https://example.com/api/health

Optional:
    PLATFORM_PROCESS_MATCH=python app.py
    HIGH_RISK_THRESHOLD=70
    LATEST_USERS_LIMIT=10

Install:
    python -m pip install pymysql rich psutil requests

Examples:
    python platform_monitor.py
    python platform_monitor.py --once
    python platform_monitor.py --json --once
    python platform_monitor.py --interval 2
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable, Mapping, Sequence

try:
    import pymysql
    from pymysql.cursors import DictCursor
except ImportError as exc:
    raise SystemExit(
        "Missing dependency 'pymysql'. Install dependencies with:\n"
        "  python -m pip install pymysql rich psutil requests"
    ) from exc

try:
    import psutil
except ImportError:
    psutil = None

try:
    import requests
except ImportError:
    requests = None

try:
    from rich import box
    from rich.console import Console, Group
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False


VERSION = "1.1.0"
DEFAULT_INTERVAL = 5.0

TABLE_CANDIDATES: dict[str, tuple[str, ...]] = {
    "users": ("users", "user", "accounts", "account"),
    "sessions": (
        "sessions",
        "user_sessions",
        "auth_sessions",
        "login_sessions",
        "web_sessions",
    ),
    "login_events": (
        "login_events",
        "security_events",
        "auth_events",
        "authentication_events",
        "user_login_events",
    ),
    "trades": (
        "trades",
        "positions",
        "trade_positions",
        "active_trades",
        "user_trades",
    ),
    "deposits": ("deposits", "deposit", "user_deposits"),
    "withdrawals": ("withdrawals", "withdrawal", "user_withdrawals"),
    "portfolio_snapshots": (
        "portfolio_snapshots",
        "portfolio_history",
        "balance_snapshots",
    ),
    "telegram_connections": (
        "telegram_connections",
        "telegram_accounts",
        "telegram_users",
        "user_telegram",
    ),
    "email_tokens": (
        "email_login_tokens",
        "login_tokens",
        "verification_tokens",
        "email_tokens",
    ),
}

COLUMN_CANDIDATES: dict[str, tuple[str, ...]] = {
    "id": ("id", "user_id", "trade_id", "session_id"),
    "user_id": ("user_id", "userid", "account_id", "owner_id"),
    "created_at": (
        "created_at",
        "created",
        "registered_at",
        "registration_date",
        "signup_at",
        "opened_at",
        "timestamp",
        "occurred_at",
    ),
    "updated_at": ("updated_at", "updated", "modified_at", "last_update"),
    "last_login": (
        "last_login_at",
        "last_login",
        "last_seen_at",
        "last_seen",
        "last_active_at",
    ),
    "status": ("status", "state", "trade_status"),
    "active": ("active", "is_active", "enabled", "enable"),
    "completed": ("completed", "is_completed", "closed"),
    "opened_at": ("opened_at", "created_at", "open_time", "entry_time"),
    "closed_at": ("closed_at", "completed_at", "close_time", "exit_time"),
    "amount": (
        "amount",
        "value",
        "quantity",
        "size",
        "deposit_amount",
        "withdrawal_amount",
    ),
    "pnl": (
        "pnl",
        "profit",
        "profit_loss",
        "realized_pnl",
        "net_pnl",
        "result",
    ),
    "success": ("success", "is_successful", "successful"),
    "risk_score": ("risk_score", "score", "security_score"),
    "verification_required": (
        "verification_required",
        "requires_verification",
        "step_up_required",
    ),
    "ip_address": ("ip_address", "ip", "remote_ip"),
    "country": ("country", "country_code", "geo_country"),
    "expires_at": ("expires_at", "expiry", "expiration_date", "valid_until"),
    "revoked_at": ("revoked_at", "invalidated_at"),
    "connected": ("connected", "is_connected", "enabled", "active"),
    "email": ("email", "email_address"),
    "username": ("username", "name", "display_name"),
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        return float(value)
    except ValueError:
        return default


def env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def safe_identifier(identifier: str) -> str:
    """Quote a DB identifier that came from information_schema."""
    return "`" + identifier.replace("`", "``") + "`"


def human_number(value: Any, digits: int = 1) -> str:
    if value is None:
        return "n/a"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)

    sign = "-" if number < 0 else ""
    number = abs(number)
    units = ("", "K", "M", "B", "T")
    unit = units[0]
    for unit in units:
        if number < 1000 or unit == units[-1]:
            break
        number /= 1000

    if unit == "":
        if number.is_integer():
            return f"{sign}{int(number):,}"
        return f"{sign}{number:,.{digits}f}"
    return f"{sign}{number:,.{digits}f}{unit}"


def human_bytes(value: Any) -> str:
    if value is None:
        return "n/a"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)

    units = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")
    for unit in units:
        if abs(number) < 1024 or unit == units[-1]:
            return f"{number:,.1f} {unit}"
        number /= 1024
    return f"{number:,.1f} PiB"


def human_duration(seconds: Any) -> str:
    if seconds is None:
        return "n/a"
    try:
        total = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return str(seconds)
    days, total = divmod(total, 86400)
    hours, total = divmod(total, 3600)
    minutes, secs = divmod(total, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


@dataclass(slots=True)
class Config:
    host: str = field(default_factory=lambda: os.getenv("DB_HOST1", "127.0.0.1"))
    port: int = field(default_factory=lambda: env_int("DB_PORT1", 3306))
    user: str = field(default_factory=lambda: os.getenv("DB_USER1", "crypto_monitor"))
    password: str = field(default_factory=lambda: os.getenv("DB_PASSWORD1", "gbfx1be6x5g1df9g64g13fbt1D3hf4g1v6x3"))
    database: str = field(
        default_factory=lambda: os.getenv("DB_NAME1", "position_control")
    )
    interval: float = field(
        default_factory=lambda: env_float("POLL_INTERVAL", DEFAULT_INTERVAL)
    )
    connect_timeout: int = field(
        default_factory=lambda: env_int("DB_CONNECT_TIMEOUT", 5)
    )
    high_risk_threshold: int = field(
        default_factory=lambda: env_int("HIGH_RISK_THRESHOLD", 70)
    )
    latest_users_limit: int = field(
        default_factory=lambda: max(1, env_int("LATEST_USERS_LIMIT", 10))
    )
    health_urls: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            url.strip()
            for url in os.getenv("HEALTH_URLS", "").split(",")
            if url.strip()
        )
    )
    process_match: str = field(
        default_factory=lambda: os.getenv("PLATFORM_PROCESS_MATCH", "").strip()
    )


class DatabaseMonitor:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.connection: pymysql.Connection | None = None
        self.tables: dict[str, set[str]] = {}
        self.logical_tables: dict[str, str] = {}
        self.last_schema_refresh = 0.0
        self.last_questions: int | None = None
        self.last_questions_at: float | None = None

    def connect(self) -> None:
        self.close()
        self.connection = pymysql.connect(
            host=self.config.host,
            port=self.config.port,
            user=self.config.user,
            password=self.config.password,
            database=self.config.database,
            charset="utf8mb4",
            cursorclass=DictCursor,
            connect_timeout=self.config.connect_timeout,
            read_timeout=max(5, self.config.connect_timeout),
            write_timeout=max(5, self.config.connect_timeout),
            autocommit=True,
        )
        self.refresh_schema(force=True)

    def close(self) -> None:
        if self.connection is not None:
            try:
                self.connection.close()
            except Exception:
                pass
            self.connection = None

    def ensure_connection(self) -> None:
        if self.connection is None:
            self.connect()
            return
        try:
            self.connection.ping(reconnect=True)
        except Exception:
            self.connect()

    def query_one(
        self, sql: str, params: Sequence[Any] | None = None
    ) -> dict[str, Any]:
        self.ensure_connection()
        assert self.connection is not None
        with self.connection.cursor() as cursor:
            cursor.execute(sql, params or ())
            row = cursor.fetchone()
        return row or {}

    def query_all(
        self, sql: str, params: Sequence[Any] | None = None
    ) -> list[dict[str, Any]]:
        self.ensure_connection()
        assert self.connection is not None
        with self.connection.cursor() as cursor:
            cursor.execute(sql, params or ())
            rows = cursor.fetchall()
        return list(rows)

    def scalar(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        key: str = "value",
    ) -> Any:
        return self.query_one(sql, params).get(key)

    def refresh_schema(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self.last_schema_refresh < 300:
            return
        rows = self.query_all(
            """
            SELECT TABLE_NAME, COLUMN_NAME
            FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = %s
            ORDER BY TABLE_NAME, ORDINAL_POSITION
            """,
            (self.config.database,),
        )
        tables: dict[str, set[str]] = {}
        for row in rows:
            table_name = str(row["TABLE_NAME"])
            column_name = str(row["COLUMN_NAME"])
            tables.setdefault(table_name, set()).add(column_name)
        self.tables = tables
        self.logical_tables = {}
        lower_lookup = {name.lower(): name for name in tables}
        for logical_name, candidates in TABLE_CANDIDATES.items():
            for candidate in candidates:
                if candidate.lower() in lower_lookup:
                    self.logical_tables[logical_name] = lower_lookup[candidate.lower()]
                    break
        self.last_schema_refresh = now

    def table(self, logical_name: str) -> str | None:
        self.refresh_schema()
        return self.logical_tables.get(logical_name)

    def columns(self, table: str | None) -> set[str]:
        if table is None:
            return set()
        return self.tables.get(table, set())

    def column(self, table: str | None, logical_name: str) -> str | None:
        available = self.columns(table)
        lower_lookup = {name.lower(): name for name in available}
        for candidate in COLUMN_CANDIDATES[logical_name]:
            if candidate.lower() in lower_lookup:
                return lower_lookup[candidate.lower()]
        return None

    def count(self, table: str, where: str = "", params: Sequence[Any] = ()) -> int:
        sql = f"SELECT COUNT(*) AS value FROM {safe_identifier(table)}"
        if where:
            sql += f" WHERE {where}"
        value = self.scalar(sql, params)
        return int(value or 0)

    def sum_value(
        self,
        table: str,
        column: str,
        where: str = "",
        params: Sequence[Any] = (),
    ) -> float:
        sql = (
            f"SELECT COALESCE(SUM({safe_identifier(column)}), 0) AS value "
            f"FROM {safe_identifier(table)}"
        )
        if where:
            sql += f" WHERE {where}"
        value = self.scalar(sql, params)
        return float(value or 0)

    @staticmethod
    def truthy_condition(column: str) -> str:
        q = safe_identifier(column)
        return f"({q} = 1 OR LOWER(CAST({q} AS CHAR)) IN ('true','yes','active','enabled','connected'))"

    @staticmethod
    def falsy_condition(column: str) -> str:
        q = safe_identifier(column)
        return f"({q} = 0 OR LOWER(CAST({q} AS CHAR)) IN ('false','no','failed','disabled','disconnected'))"

    @staticmethod
    def status_condition(column: str, values: Iterable[str]) -> tuple[str, tuple[str, ...]]:
        values_tuple = tuple(values)
        placeholders = ",".join(["%s"] * len(values_tuple))
        q = safe_identifier(column)
        return f"LOWER(CAST({q} AS CHAR)) IN ({placeholders})", values_tuple

    def collect_users(self) -> OrderedDict[str, Any]:
        metrics: OrderedDict[str, Any] = OrderedDict()
        table = self.table("users")
        if not table:
            return metrics

        metrics["Total users"] = self.count(table)
        created = self.column(table, "created_at")
        if created:
            q = safe_identifier(created)
            metrics["New users (24h)"] = self.count(
                table, f"{q} >= UTC_TIMESTAMP() - INTERVAL 1 DAY"
            )
            metrics["New users (7d)"] = self.count(
                table, f"{q} >= UTC_TIMESTAMP() - INTERVAL 7 DAY"
            )

        active = self.column(table, "active")
        if active:
            metrics["Enabled users"] = self.count(
                table, self.truthy_condition(active)
            )

        last_login = self.column(table, "last_login")
        if last_login:
            q = safe_identifier(last_login)
            metrics["Active users (24h)"] = self.count(
                table, f"{q} >= UTC_TIMESTAMP() - INTERVAL 1 DAY"
            )
            metrics["Active users (7d)"] = self.count(
                table, f"{q} >= UTC_TIMESTAMP() - INTERVAL 7 DAY"
            )
        return metrics

    def collect_latest_users(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Return the newest user accounts using columns present in the schema."""
        table = self.table("users")
        if not table:
            return []

        limit = max(1, int(limit or self.config.latest_users_limit))
        field_candidates = (
            ("ID", "id"),
            ("Username", "username"),
            ("Email", "email"),
            ("Enabled", "active"),
            ("Registered", "created_at"),
            ("Last login", "last_login"),
        )

        selected: list[tuple[str, str]] = []
        seen_columns: set[str] = set()
        for display_name, logical_name in field_candidates:
            column = self.column(table, logical_name)
            if column and column not in seen_columns:
                selected.append((display_name, column))
                seen_columns.add(column)

        if not selected:
            return []

        select_parts = [
            f"{safe_identifier(column)} AS {safe_identifier(display_name)}"
            for display_name, column in selected
        ]

        created = self.column(table, "created_at")
        identifier = self.column(table, "id")
        order_columns: list[str] = []
        if created:
            order_columns.append(f"{safe_identifier(created)} DESC")
        if identifier and identifier != created:
            order_columns.append(f"{safe_identifier(identifier)} DESC")
        if not order_columns:
            order_columns.append(f"{safe_identifier(selected[0][1])} DESC")

        sql = (
            f"SELECT {', '.join(select_parts)} "
            f"FROM {safe_identifier(table)} "
            f"ORDER BY {', '.join(order_columns)} "
            "LIMIT %s"
        )
        return self.query_all(sql, (limit,))

    def collect_sessions(self) -> OrderedDict[str, Any]:
        metrics: OrderedDict[str, Any] = OrderedDict()
        table = self.table("sessions")
        if not table:
            return metrics

        metrics["Stored sessions"] = self.count(table)
        expires = self.column(table, "expires_at")
        revoked = self.column(table, "revoked_at")
        conditions: list[str] = []
        if expires:
            conditions.append(
                f"({safe_identifier(expires)} IS NULL OR "
                f"{safe_identifier(expires)} > UTC_TIMESTAMP())"
            )
        if revoked:
            conditions.append(f"{safe_identifier(revoked)} IS NULL")
        active = self.column(table, "active")
        if active:
            conditions.append(self.truthy_condition(active))
        if conditions:
            metrics["Active sessions"] = self.count(table, " AND ".join(conditions))

        user_id = self.column(table, "user_id")
        if user_id and conditions:
            q = safe_identifier(user_id)
            sql = (
                f"SELECT COUNT(DISTINCT {q}) AS value "
                f"FROM {safe_identifier(table)} "
                f"WHERE {' AND '.join(conditions)}"
            )
            metrics["Users online/session-active"] = int(self.scalar(sql) or 0)
        return metrics

    def collect_security(self) -> OrderedDict[str, Any]:
        metrics: OrderedDict[str, Any] = OrderedDict()
        table = self.table("login_events")
        if not table:
            return metrics

        created = self.column(table, "created_at")
        time_filter = ""
        if created:
            time_filter = (
                f"{safe_identifier(created)} >= UTC_TIMESTAMP() - INTERVAL 1 DAY"
            )

        metrics["Login events (24h)"] = self.count(table, time_filter) if time_filter else self.count(table)

        success = self.column(table, "success")
        if success:
            success_filter = self.truthy_condition(success)
            failure_filter = self.falsy_condition(success)
            if time_filter:
                success_filter = f"{time_filter} AND {success_filter}"
                failure_filter = f"{time_filter} AND {failure_filter}"
            metrics["Successful logins (24h)"] = self.count(table, success_filter)
            metrics["Failed logins (24h)"] = self.count(table, failure_filter)

        risk_score = self.column(table, "risk_score")
        if risk_score:
            where = (
                f"{safe_identifier(risk_score)} >= %s"
            )
            params: tuple[Any, ...] = (self.config.high_risk_threshold,)
            if time_filter:
                where = f"{time_filter} AND {where}"
            metrics[f"High-risk events (≥{self.config.high_risk_threshold})"] = (
                self.count(table, where, params)
            )

        verification = self.column(table, "verification_required")
        if verification:
            where = self.truthy_condition(verification)
            if time_filter:
                where = f"{time_filter} AND {where}"
            metrics["Extra verification required (24h)"] = self.count(table, where)

        ip_address = self.column(table, "ip_address")
        if ip_address:
            q = safe_identifier(ip_address)
            sql = f"SELECT COUNT(DISTINCT {q}) AS value FROM {safe_identifier(table)}"
            if time_filter:
                sql += f" WHERE {time_filter}"
            metrics["Unique IPs (24h)"] = int(self.scalar(sql) or 0)

        country = self.column(table, "country")
        if country:
            q = safe_identifier(country)
            sql = (
                f"SELECT COUNT(DISTINCT {q}) AS value "
                f"FROM {safe_identifier(table)} WHERE {q} IS NOT NULL"
            )
            if time_filter:
                sql += f" AND {time_filter}"
            metrics["Countries seen (24h)"] = int(self.scalar(sql) or 0)
        return metrics

    def collect_trades(self) -> OrderedDict[str, Any]:
        metrics: OrderedDict[str, Any] = OrderedDict()
        table = self.table("trades")
        if not table:
            return metrics

        metrics["Total trades"] = self.count(table)
        status = self.column(table, "status")
        active = self.column(table, "active")
        completed = self.column(table, "completed")

        if status:
            condition, params = self.status_condition(
                status, ("active", "open", "opened", "pending", "running")
            )
            metrics["Active/open trades"] = self.count(table, condition, params)
            condition, params = self.status_condition(
                status, ("closed", "completed", "resolved", "finished")
            )
            metrics["Completed trades"] = self.count(table, condition, params)
        elif active:
            metrics["Active/open trades"] = self.count(
                table, self.truthy_condition(active)
            )
        elif completed:
            metrics["Completed trades"] = self.count(
                table, self.truthy_condition(completed)
            )

        opened = self.column(table, "opened_at")
        if opened:
            q = safe_identifier(opened)
            metrics["Trades opened (24h)"] = self.count(
                table, f"{q} >= UTC_TIMESTAMP() - INTERVAL 1 DAY"
            )

        closed = self.column(table, "closed_at")
        if closed:
            q = safe_identifier(closed)
            metrics["Trades closed (24h)"] = self.count(
                table, f"{q} >= UTC_TIMESTAMP() - INTERVAL 1 DAY"
            )

        pnl = self.column(table, "pnl")
        if pnl:
            metrics["Total recorded P&L"] = self.sum_value(table, pnl)
            if closed:
                q = safe_identifier(closed)
                metrics["Realized P&L (24h)"] = self.sum_value(
                    table,
                    pnl,
                    f"{q} >= UTC_TIMESTAMP() - INTERVAL 1 DAY",
                )
        return metrics

    def collect_money_flow(self) -> OrderedDict[str, Any]:
        metrics: OrderedDict[str, Any] = OrderedDict()
        for logical_name, label in (
            ("deposits", "Deposits"),
            ("withdrawals", "Withdrawals"),
        ):
            table = self.table(logical_name)
            if not table:
                continue

            metrics[f"{label} total count"] = self.count(table)
            amount = self.column(table, "amount")
            created = self.column(table, "created_at")
            status = self.column(table, "status")
            if amount:
                metrics[f"{label} total amount"] = self.sum_value(table, amount)
                if created:
                    q = safe_identifier(created)
                    metrics[f"{label} amount (24h)"] = self.sum_value(
                        table,
                        amount,
                        f"{q} >= UTC_TIMESTAMP() - INTERVAL 1 DAY",
                    )
            if created:
                q = safe_identifier(created)
                metrics[f"{label} count (24h)"] = self.count(
                    table, f"{q} >= UTC_TIMESTAMP() - INTERVAL 1 DAY"
                )
            if status:
                condition, params = self.status_condition(
                    status, ("pending", "requested", "processing", "queued")
                )
                metrics[f"{label} pending"] = self.count(table, condition, params)
        return metrics

    def collect_integrations(self) -> OrderedDict[str, Any]:
        metrics: OrderedDict[str, Any] = OrderedDict()

        table = self.table("telegram_connections")
        if table:
            connected = self.column(table, "connected")
            if connected:
                metrics["Telegram connected"] = self.count(
                    table, self.truthy_condition(connected)
                )
            else:
                metrics["Telegram connection rows"] = self.count(table)

        table = self.table("email_tokens")
        if table:
            expires = self.column(table, "expires_at")
            if expires:
                q = safe_identifier(expires)
                metrics["Valid email tokens"] = self.count(
                    table, f"{q} > UTC_TIMESTAMP()"
                )
            else:
                metrics["Email token rows"] = self.count(table)

        table = self.table("portfolio_snapshots")
        if table:
            metrics["Portfolio snapshots"] = self.count(table)
            created = self.column(table, "created_at")
            if created:
                q = safe_identifier(created)
                metrics["Portfolio snapshots (24h)"] = self.count(
                    table, f"{q} >= UTC_TIMESTAMP() - INTERVAL 1 DAY"
                )
        return metrics

    def collect_database(self) -> OrderedDict[str, Any]:
        metrics: OrderedDict[str, Any] = OrderedDict()
        metrics["Database"] = self.config.database
        metrics["Discovered tables"] = len(self.tables)

        size_row = self.query_one(
            """
            SELECT
                COALESCE(SUM(DATA_LENGTH + INDEX_LENGTH), 0) AS bytes,
                COALESCE(SUM(TABLE_ROWS), 0) AS estimated_rows
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = %s
            """,
            (self.config.database,),
        )
        metrics["Database size"] = human_bytes(size_row.get("bytes"))
        metrics["Estimated rows"] = int(size_row.get("estimated_rows") or 0)

        try:
            variables = {
                row["Variable_name"]: row["Value"]
                for row in self.query_all(
                    """
                    SHOW GLOBAL STATUS
                    WHERE Variable_name IN (
                        'Threads_connected',
                        'Threads_running',
                        'Max_used_connections',
                        'Uptime',
                        'Questions',
                        'Slow_queries',
                        'Aborted_connects'
                    )
                    """
                )
            }
            metrics["DB connections"] = int(variables.get("Threads_connected", 0))
            metrics["DB threads running"] = int(variables.get("Threads_running", 0))
            metrics["DB max used connections"] = int(
                variables.get("Max_used_connections", 0)
            )
            metrics["DB uptime"] = human_duration(variables.get("Uptime"))
            metrics["Slow queries"] = int(variables.get("Slow_queries", 0))
            metrics["Aborted connects"] = int(variables.get("Aborted_connects", 0))

            questions = int(variables.get("Questions", 0))
            now = time.monotonic()
            if self.last_questions is not None and self.last_questions_at is not None:
                elapsed = now - self.last_questions_at
                if elapsed > 0 and questions >= self.last_questions:
                    metrics["Queries/sec"] = (
                        questions - self.last_questions
                    ) / elapsed
            self.last_questions = questions
            self.last_questions_at = now
        except Exception:
            metrics["DB status privilege"] = "limited"

        return metrics

    def collect_table_sizes(self, limit: int = 12) -> list[dict[str, Any]]:
        rows = self.query_all(
            """
            SELECT
                TABLE_NAME AS table_name,
                COALESCE(TABLE_ROWS, 0) AS estimated_rows,
                COALESCE(DATA_LENGTH + INDEX_LENGTH, 0) AS bytes
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = %s
            ORDER BY (DATA_LENGTH + INDEX_LENGTH) DESC, TABLE_NAME
            LIMIT %s
            """,
            (self.config.database, limit),
        )
        return rows

    def collect_all(self) -> dict[str, Any]:
        started = time.perf_counter()
        self.ensure_connection()
        self.refresh_schema()

        sections: OrderedDict[str, OrderedDict[str, Any]] = OrderedDict()
        collectors = (
            ("Users", self.collect_users),
            ("Sessions", self.collect_sessions),
            ("Security", self.collect_security),
            ("Trading", self.collect_trades),
            ("Money flow", self.collect_money_flow),
            ("Integrations", self.collect_integrations),
            ("Database", self.collect_database),
        )
        errors: list[str] = []
        for name, collector in collectors:
            try:
                values = collector()
                if values:
                    sections[name] = values
            except Exception as exc:
                errors.append(f"{name}: {type(exc).__name__}: {exc}")

        latest_users: list[dict[str, Any]] = []
        try:
            latest_users = self.collect_latest_users()
        except Exception as exc:
            errors.append(f"Latest users: {type(exc).__name__}: {exc}")

        elapsed_ms = (time.perf_counter() - started) * 1000
        return {
            "timestamp": utc_now(),
            "database_ok": True,
            "poll_ms": elapsed_ms,
            "sections": sections,
            "latest_users": latest_users,
            "table_sizes": self.collect_table_sizes(),
            "mapped_tables": self.logical_tables.copy(),
            "errors": errors,
        }


def collect_system(config: Config) -> OrderedDict[str, Any]:
    metrics: OrderedDict[str, Any] = OrderedDict()
    metrics["Host"] = socket.gethostname()
    metrics["OS"] = f"{platform.system()} {platform.release()}"
    metrics["Python"] = platform.python_version()

    if psutil is None:
        metrics["System metrics"] = "install psutil"
        return metrics

    metrics["CPU"] = psutil.cpu_percent(interval=None)
    virtual_memory = psutil.virtual_memory()
    metrics["RAM used"] = virtual_memory.percent
    metrics["RAM"] = f"{human_bytes(virtual_memory.used)} / {human_bytes(virtual_memory.total)}"
    disk = psutil.disk_usage("/")
    metrics["Disk used"] = disk.percent
    metrics["Disk"] = f"{human_bytes(disk.used)} / {human_bytes(disk.total)}"
    metrics["System uptime"] = human_duration(time.time() - psutil.boot_time())

    if config.process_match:
        matches: list[Any] = []
        needle = config.process_match.lower()
        for proc in psutil.process_iter(
            ["pid", "name", "cmdline", "cpu_percent", "memory_percent", "create_time"]
        ):
            try:
                cmdline = " ".join(proc.info.get("cmdline") or [])
                haystack = f"{proc.info.get('name', '')} {cmdline}".lower()
                if needle in haystack and proc.pid != os.getpid():
                    matches.append(proc.info)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        metrics["Matching app processes"] = len(matches)
        if matches:
            metrics["App process CPU"] = sum(
                float(item.get("cpu_percent") or 0) for item in matches
            )
            metrics["App process RAM"] = sum(
                float(item.get("memory_percent") or 0) for item in matches
            )
            oldest = min(float(item.get("create_time") or time.time()) for item in matches)
            metrics["App process uptime"] = human_duration(time.time() - oldest)
    return metrics


def collect_health_urls(config: Config) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if not config.health_urls:
        return results
    if requests is None:
        return [
            {
                "url": url,
                "ok": False,
                "status": "requests not installed",
                "latency_ms": None,
            }
            for url in config.health_urls
        ]

    for url in config.health_urls:
        started = time.perf_counter()
        try:
            response = requests.get(
                url,
                timeout=5,
                headers={"User-Agent": f"CryptoPositionsMonitor/{VERSION}"},
            )
            latency_ms = (time.perf_counter() - started) * 1000
            payload: Any = None
            content_type = response.headers.get("content-type", "")
            if "json" in content_type:
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
            results.append(
                {
                    "url": url,
                    "ok": response.ok,
                    "status": response.status_code,
                    "latency_ms": latency_ms,
                    "payload": payload,
                }
            )
        except Exception as exc:
            results.append(
                {
                    "url": url,
                    "ok": False,
                    "status": f"{type(exc).__name__}: {exc}",
                    "latency_ms": (time.perf_counter() - started) * 1000,
                }
            )
    return results


def status_style(value: Any, label: str = "") -> str:
    text = str(value).lower()
    key = label.lower()
    if any(word in key for word in ("failed", "high-risk", "aborted", "slow")):
        try:
            if float(value) > 0:
                return "bold red"
        except (TypeError, ValueError):
            pass
    if text in ("true", "online", "ok", "healthy"):
        return "bold green"
    if text in ("false", "offline", "error", "unhealthy"):
        return "bold red"
    return ""


def display_value(label: str, value: Any) -> str:
    if isinstance(value, float):
        lower = label.lower()
        if "cpu" in lower or "ram used" in lower or "disk used" in lower:
            return f"{value:.1f}%"
        if "latency" in lower or "poll" in lower:
            return f"{value:.1f} ms"
        if "p&l" in lower or "amount" in lower:
            return f"{value:,.8f}".rstrip("0").rstrip(".")
        return f"{value:,.2f}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def make_metric_table(title: str, metrics: Mapping[str, Any]) -> Any:
    table = Table(
        title=title,
        box=box.SIMPLE_HEAVY,
        expand=True,
        show_header=False,
        padding=(0, 1),
    )
    table.add_column("Metric", ratio=3, style="cyan")
    table.add_column("Value", ratio=2, justify="right")
    for label, value in metrics.items():
        rendered = display_value(label, value)
        table.add_row(label, Text(rendered, style=status_style(value, label)))
    return table


def make_dashboard(snapshot: dict[str, Any], config: Config) -> Any:
    sections: Mapping[str, Mapping[str, Any]] = snapshot.get("sections", {})
    system_metrics: Mapping[str, Any] = snapshot.get("system", {})
    health_urls: Sequence[Mapping[str, Any]] = snapshot.get("health_urls", ())

    header = Table.grid(expand=True)
    header.add_column(ratio=1)
    header.add_column(justify="right")
    db_status = "[bold green]ONLINE[/bold green]" if snapshot.get("database_ok") else "[bold red]OFFLINE[/bold red]"
    header.add_row(
        f"[bold]Crypto Positions Monitor[/bold]  v{VERSION}",
        f"DB {db_status}  |  Poll {snapshot.get('poll_ms', 0):.1f} ms",
    )
    header.add_row(
        f"{config.host}:{config.port}/{config.database}",
        snapshot["timestamp"].astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
    )

    renderables: list[Any] = [Panel(header, box=box.ROUNDED)]

    names = list(sections.keys())
    for index in range(0, len(names), 2):
        grid = Table.grid(expand=True)
        grid.add_column(ratio=1)
        grid.add_column(ratio=1)
        left_name = names[index]
        left = make_metric_table(left_name, sections[left_name])
        if index + 1 < len(names):
            right_name = names[index + 1]
            right = make_metric_table(right_name, sections[right_name])
        else:
            right = make_metric_table("System", system_metrics)
            system_metrics = {}
        grid.add_row(left, right)
        renderables.append(grid)

    if system_metrics:
        renderables.append(make_metric_table("System", system_metrics))

    latest_users = snapshot.get("latest_users") or []
    if latest_users:
        table = Table(
            title=f"Latest {len(latest_users)} users",
            box=box.SIMPLE_HEAVY,
            expand=True,
            show_lines=False,
        )
        columns = list(latest_users[0].keys())
        for column in columns:
            table.add_column(
                column,
                justify="right" if column == "ID" else "left",
                overflow="ellipsis" if column in ("Username", "Email") else "fold",
            )

        for user in latest_users:
            cells: list[Any] = []
            for column in columns:
                value = user.get(column)
                if isinstance(value, datetime):
                    rendered = value.astimezone().strftime("%Y-%m-%d %H:%M:%S")
                elif value is None:
                    rendered = "—"
                else:
                    rendered = str(value)

                if column == "Enabled":
                    normalized = rendered.lower()
                    if normalized in ("1", "true", "yes", "active", "enabled"):
                        cells.append(Text("yes", style="bold green"))
                    elif normalized in ("0", "false", "no", "disabled"):
                        cells.append(Text("no", style="dim"))
                    else:
                        cells.append(rendered)
                else:
                    cells.append(rendered)
            table.add_row(*cells)
        renderables.append(table)

    if health_urls:
        table = Table(title="HTTP health checks", box=box.SIMPLE_HEAVY, expand=True)
        table.add_column("Endpoint", overflow="fold")
        table.add_column("State", justify="center")
        table.add_column("HTTP", justify="right")
        table.add_column("Latency", justify="right")
        for item in health_urls:
            ok = bool(item.get("ok"))
            state = Text("OK" if ok else "FAIL", style="bold green" if ok else "bold red")
            table.add_row(
                str(item.get("url")),
                state,
                str(item.get("status")),
                (
                    f"{float(item['latency_ms']):.1f} ms"
                    if item.get("latency_ms") is not None
                    else "n/a"
                ),
            )
        renderables.append(table)

    table_sizes = snapshot.get("table_sizes") or []
    if table_sizes:
        table = Table(title="Largest database tables", box=box.SIMPLE_HEAVY, expand=True)
        table.add_column("Table")
        table.add_column("Estimated rows", justify="right")
        table.add_column("Size", justify="right")
        for row in table_sizes:
            table.add_row(
                str(row.get("table_name")),
                human_number(row.get("estimated_rows")),
                human_bytes(row.get("bytes")),
            )
        renderables.append(table)

    errors = snapshot.get("errors") or []
    if errors:
        error_text = "\n".join(f"• {error}" for error in errors)
        renderables.append(Panel(error_text, title="Partial collection errors", style="yellow"))

    footer = Text(
        f"Refresh: {config.interval:g}s  |  Ctrl+C to exit  |  "
        "All SQL issued by this monitor is read-only.",
        style="dim",
    )
    renderables.append(Panel(footer, box=box.ROUNDED))
    return Group(*renderables)


def render_plain(snapshot: dict[str, Any], config: Config) -> str:
    lines = [
        "=" * 80,
        f"Crypto Positions Monitor v{VERSION}",
        f"Time: {snapshot['timestamp'].astimezone().isoformat(timespec='seconds')}",
        f"Database: {config.host}:{config.port}/{config.database}",
        f"Status: {'ONLINE' if snapshot.get('database_ok') else 'OFFLINE'}",
        f"Poll time: {snapshot.get('poll_ms', 0):.1f} ms",
        "-" * 80,
    ]
    for section, metrics in snapshot.get("sections", {}).items():
        lines.append(f"[{section}]")
        for label, value in metrics.items():
            lines.append(f"  {label:<38} {display_value(label, value)}")
        lines.append("")
    lines.append("[System]")
    for label, value in snapshot.get("system", {}).items():
        lines.append(f"  {label:<38} {display_value(label, value)}")
    latest_users = snapshot.get("latest_users") or []
    if latest_users:
        lines.append(f"\n[Latest {len(latest_users)} users]")
        columns = list(latest_users[0].keys())
        lines.append("  " + " | ".join(columns))
        lines.append("  " + "-+-".join("-" * len(column) for column in columns))
        for user in latest_users:
            values: list[str] = []
            for column in columns:
                value = user.get(column)
                if isinstance(value, datetime):
                    values.append(value.astimezone().strftime("%Y-%m-%d %H:%M:%S"))
                elif value is None:
                    values.append("—")
                else:
                    values.append(str(value))
            lines.append("  " + " | ".join(values))

    if snapshot.get("health_urls"):
        lines.append("\n[HTTP health checks]")
        for item in snapshot["health_urls"]:
            lines.append(
                f"  {'OK' if item.get('ok') else 'FAIL':<5} "
                f"{item.get('status')} "
                f"{float(item.get('latency_ms') or 0):.1f} ms "
                f"{item.get('url')}"
            )
    if snapshot.get("errors"):
        lines.append("\n[Partial collection errors]")
        lines.extend(f"  {error}" for error in snapshot["errors"])
    lines.append("=" * 80)
    return "\n".join(lines)


def error_snapshot(exc: Exception, config: Config) -> dict[str, Any]:
    return {
        "timestamp": utc_now(),
        "database_ok": False,
        "poll_ms": 0.0,
        "sections": OrderedDict(
            {
                "Database error": OrderedDict(
                    {
                        "Type": type(exc).__name__,
                        "Message": str(exc),
                        "Target": f"{config.host}:{config.port}/{config.database}",
                    }
                )
            }
        ),
        "latest_users": [],
        "table_sizes": [],
        "mapped_tables": {},
        "errors": [],
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only terminal monitor for Crypto Positions."
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=None,
        help="Refresh interval in seconds.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Collect once and exit.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON instead of a dashboard.",
    )
    parser.add_argument(
        "--show-mapping",
        action="store_true",
        help="Show which real tables were mapped to logical platform entities.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {VERSION}",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    config = Config()
    if args.interval is not None:
        config.interval = max(0.5, args.interval)

    monitor = DatabaseMonitor(config)
    console = Console() if RICH_AVAILABLE else None

    def collect() -> dict[str, Any]:
        try:
            snapshot = monitor.collect_all()
        except Exception as exc:
            snapshot = error_snapshot(exc, config)
            monitor.close()
        snapshot["system"] = collect_system(config)
        snapshot["health_urls"] = collect_health_urls(config)
        if args.show_mapping:
            snapshot["sections"]["Detected schema mapping"] = OrderedDict(
                sorted(snapshot.get("mapped_tables", {}).items())
            )
        return snapshot

    try:
        if args.json:
            while True:
                snapshot = collect()
                print(json.dumps(json_safe(snapshot), indent=2, sort_keys=False))
                if args.once:
                    break
                time.sleep(config.interval)
            return 0

        if RICH_AVAILABLE:
            assert console is not None
            if args.once:
                console.print(make_dashboard(collect(), config))
                return 0

            with Live(
                make_dashboard(collect(), config),
                console=console,
                refresh_per_second=4,
                screen=True,
                transient=False,
            ) as live:
                while True:
                    started = time.monotonic()
                    snapshot = collect()
                    live.update(make_dashboard(snapshot, config), refresh=True)
                    delay = max(0.05, config.interval - (time.monotonic() - started))
                    time.sleep(delay)
        else:
            while True:
                snapshot = collect()
                if not args.once:
                    print("\033[2J\033[H", end="")
                print(render_plain(snapshot, config))
                if args.once:
                    break
                time.sleep(config.interval)
    except KeyboardInterrupt:
        return 0
    finally:
        monitor.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

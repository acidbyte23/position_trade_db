from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator
from contextlib import contextmanager

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    inspect,
)
from sqlalchemy.engine import Connection, Engine, URL
from sqlalchemy.pool import StaticPool

DECIMAL_PRECISION = 38
DECIMAL_SCALE = 18

metadata = MetaData()

users = Table(
    "users",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("email", String(254), nullable=False, unique=True),
    Column("created_at", String(40), nullable=False),
    Column("last_login_at", String(40)),
)

magic_links = Table(
    "magic_links",
    metadata,
    Column("token_hash", String(64), primary_key=True),
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("created_at", String(40), nullable=False),
    Column("expires_at", String(40), nullable=False),
    Column("consumed_at", String(40)),
    Column("request_ip", String(64)),
)
Index("idx_magic_links_user_created", magic_links.c.user_id, magic_links.c.created_at)
Index("idx_magic_links_expiry", magic_links.c.expires_at)

accounts = Table(
    "accounts",
    metadata,
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("initialized", Boolean, nullable=False, default=False),
    Column("currency", String(16), nullable=False),
    Column(
        "initial_capital",
        Numeric(DECIMAL_PRECISION, DECIMAL_SCALE),
        nullable=False,
    ),
    Column(
        "realized_capital",
        Numeric(DECIMAL_PRECISION, DECIMAL_SCALE),
        nullable=False,
    ),
    Column(
        "realized_pnl",
        Numeric(DECIMAL_PRECISION, DECIMAL_SCALE),
        nullable=False,
    ),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

trades = Table(
    "trades",
    metadata,
    Column("id", String(64), primary_key=True),
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("symbol", String(32), nullable=False),
    Column("side", String(8), nullable=False),
    Column("status", String(16), nullable=False),
    Column("opened_at", String(40), nullable=False),
    Column("closed_at", String(40)),
    Column("payload", JSON, nullable=False),
)
Index("idx_trades_user_status", trades.c.user_id, trades.c.status)
Index("idx_trades_symbol_status", trades.c.symbol, trades.c.status)
Index("idx_trades_user_opened", trades.c.user_id, trades.c.opened_at)

capital_transactions = Table(
    "capital_transactions",
    metadata,
    Column("id", String(64), primary_key=True),
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("timestamp", String(40), nullable=False),
    Column("kind", String(16), nullable=False),
    Column(
        "amount",
        Numeric(DECIMAL_PRECISION, DECIMAL_SCALE),
        nullable=False,
    ),
    Column(
        "signed_amount",
        Numeric(DECIMAL_PRECISION, DECIMAL_SCALE),
        nullable=False,
    ),
    Column("payload", JSON, nullable=False),
)
Index(
    "idx_capital_transactions_user_time",
    capital_transactions.c.user_id,
    capital_transactions.c.timestamp,
)

user_settings = Table(
    "user_settings",
    metadata,
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("settings", JSON, nullable=False),
    Column("updated_at", String(40), nullable=False),
)

portfolio_snapshots = Table(
    "portfolio_snapshots",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("timestamp", String(40), nullable=False),
    Column(
        "live_equity",
        Numeric(DECIMAL_PRECISION, DECIMAL_SCALE),
        nullable=False,
    ),
    Column(
        "live_yield_pct",
        Numeric(DECIMAL_PRECISION, DECIMAL_SCALE),
        nullable=False,
    ),
    Column(
        "unrealized_pnl",
        Numeric(DECIMAL_PRECISION, DECIMAL_SCALE),
        nullable=False,
    ),
    Column(
        "realized_capital",
        Numeric(DECIMAL_PRECISION, DECIMAL_SCALE),
        nullable=False,
    ),
    UniqueConstraint(
        "user_id",
        "timestamp",
        name="uq_portfolio_snapshot_user_timestamp",
    ),
)
Index(
    "idx_portfolio_snapshots_user_time",
    portfolio_snapshots.c.user_id,
    portfolio_snapshots.c.timestamp,
)

price_alerts = Table(
    "price_alerts",
    metadata,
    Column("id", String(64), primary_key=True),
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("symbol", String(32), nullable=False),
    Column("direction", String(8), nullable=False),
    Column(
        "target_price",
        Numeric(DECIMAL_PRECISION, DECIMAL_SCALE),
        nullable=False,
    ),
    Column(
        "created_price",
        Numeric(DECIMAL_PRECISION, DECIMAL_SCALE),
        nullable=False,
    ),
    Column("note", String(255)),
    Column("status", String(16), nullable=False),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
    Column("triggered_at", String(40)),
    Column(
        "triggered_price",
        Numeric(DECIMAL_PRECISION, DECIMAL_SCALE),
    ),
    Column("trigger_source", String(32)),
    Column("delivered_at", String(40)),
    Column("attempts", Integer, nullable=False, default=0),
    Column("last_error", Text),
)
Index(
    "idx_price_alerts_user_status",
    price_alerts.c.user_id,
    price_alerts.c.status,
)
Index(
    "idx_price_alerts_symbol_status",
    price_alerts.c.symbol,
    price_alerts.c.status,
)

exchange_connections = Table(
    "exchange_connections",
    metadata,
    Column("id", String(64), primary_key=True),
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("exchange", String(32), nullable=False),
    Column("environment", String(16), nullable=False),
    Column("api_key_ciphertext", Text, nullable=False),
    Column("api_secret_ciphertext", Text, nullable=False),
    Column("passphrase_ciphertext", Text, nullable=False),
    Column("api_key_hint", String(16), nullable=False),
    Column("permissions", JSON, nullable=False),
    Column("trading_enabled", Boolean, nullable=False, default=False),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
    Column("last_verified_at", String(40)),
    UniqueConstraint(
        "user_id",
        "exchange",
        "environment",
        name="uq_exchange_connection_user_venue_env",
    ),
)
Index(
    "idx_exchange_connections_user",
    exchange_connections.c.user_id,
)


exchange_orders = Table(
    "exchange_orders",
    metadata,
    Column("id", String(64), primary_key=True),
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("exchange", String(32), nullable=False),
    Column("environment", String(16), nullable=False),
    Column("client_order_id", String(32), nullable=False),
    Column("exchange_order_id", String(64)),
    Column("symbol", String(32), nullable=False),
    Column("inst_id", String(32), nullable=False),
    Column("trade_side", String(8), nullable=False),
    Column("order_side", String(8), nullable=False),
    Column("position_side", String(16), nullable=False),
    Column("margin_mode", String(16), nullable=False),
    Column("order_type", String(16), nullable=False),
    Column("reduce_only", Boolean, nullable=False, default=False),
    Column("base_quantity", Numeric(DECIMAL_PRECISION, DECIMAL_SCALE), nullable=False),
    Column("contracts", Numeric(DECIMAL_PRECISION, DECIMAL_SCALE), nullable=False),
    Column("price", Numeric(DECIMAL_PRECISION, DECIMAL_SCALE)),
    Column("stop_loss", Numeric(DECIMAL_PRECISION, DECIMAL_SCALE)),
    Column("take_profit", Numeric(DECIMAL_PRECISION, DECIMAL_SCALE)),
    Column("leverage", Numeric(DECIMAL_PRECISION, DECIMAL_SCALE), nullable=False),
    Column("status", String(24), nullable=False),
    Column("submitted_at", String(40)),
    Column("updated_at", String(40), nullable=False),
    Column("raw_response", JSON),
    Column("last_error", Text),
    UniqueConstraint(
        "user_id", "exchange", "environment", "client_order_id",
        name="uq_exchange_orders_client_id",
    ),
)
Index(
    "idx_exchange_orders_user_status",
    exchange_orders.c.user_id,
    exchange_orders.c.status,
)
Index(
    "idx_exchange_orders_exchange_id",
    exchange_orders.c.exchange_order_id,
)

telegram_connections = Table(
    "telegram_connections",
    metadata,
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("chat_id", BigInteger, nullable=False, unique=True),
    Column("telegram_user_id", BigInteger),
    Column("telegram_username", String(64)),
    Column("first_name", String(128)),
    Column("linked_at", String(40), nullable=False),
    Column(
        "notifications_enabled",
        Boolean,
        nullable=False,
        default=True,
    ),
)
Index(
    "idx_telegram_connections_chat",
    telegram_connections.c.chat_id,
    unique=True,
)

telegram_link_tokens = Table(
    "telegram_link_tokens",
    metadata,
    Column("token_hash", String(64), primary_key=True),
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("created_at", String(40), nullable=False),
    Column("expires_at", String(40), nullable=False),
    Column("consumed_at", String(40)),
)
Index(
    "idx_telegram_link_tokens_user_created",
    telegram_link_tokens.c.user_id,
    telegram_link_tokens.c.created_at,
)
Index(
    "idx_telegram_link_tokens_expiry",
    telegram_link_tokens.c.expires_at,
)

telegram_bot_state = Table(
    "telegram_bot_state",
    metadata,
    Column("state_key", String(64), primary_key=True),
    Column("state_value", Text, nullable=False),
    Column("updated_at", String(40), nullable=False),
)

telegram_notification_outbox = Table(
    "telegram_notification_outbox",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "trade_id",
        String(64),
        ForeignKey("trades.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("event_type", String(32), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("created_at", String(40), nullable=False),
    Column("sent_at", String(40)),
    Column("attempts", Integer, nullable=False, default=0),
    Column("last_error", Text),
    UniqueConstraint(
        "user_id",
        "trade_id",
        "event_type",
        name="uq_telegram_outbox_trade_event",
    ),
)
Index(
    "idx_telegram_outbox_pending",
    telegram_notification_outbox.c.sent_at,
    telegram_notification_outbox.c.created_at,
)

telegram_exchange_outbox = Table(
    "telegram_exchange_outbox",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column(
        "user_id",
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("exchange", String(32), nullable=False),
    Column("environment", String(16), nullable=False),
    Column("exchange_event_id", String(128), nullable=False),
    Column("event_type", String(32), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("created_at", String(40), nullable=False),
    Column("sent_at", String(40)),
    Column("attempts", Integer, nullable=False, default=0),
    Column("last_error", Text),
    UniqueConstraint(
        "user_id",
        "exchange",
        "environment",
        "exchange_event_id",
        "event_type",
        name="uq_telegram_exchange_event",
    ),
)
Index(
    "idx_telegram_exchange_outbox_pending",
    telegram_exchange_outbox.c.sent_at,
    telegram_exchange_outbox.c.created_at,
)


class DatabaseConfigurationError(RuntimeError):
    pass


@dataclass(frozen=True)
class DatabaseConfig:
    host: str = "127.0.0.1"
    port: int = 3306
    database: str = "position_control"
    user: str = "position_app"
    password: str = ""
    pool_size: int = 10
    max_overflow: int = 20
    pool_recycle_seconds: int = 1800

    @classmethod
    def from_environment(cls) -> "DatabaseConfig":
        return cls(
            host=os.getenv("DB_HOST", "127.0.0.1").strip(),
            port=int(os.getenv("DB_PORT", "3306")),
            database=os.getenv("DB_NAME", "position_control").strip(),
            user=os.getenv("DB_USER", "position_app").strip(),
            password=os.getenv("DB_PASSWORD", ""),
            pool_size=max(1, int(os.getenv("DB_POOL_SIZE", "10"))),
            max_overflow=max(0, int(os.getenv("DB_MAX_OVERFLOW", "20"))),
            pool_recycle_seconds=max(
                60,
                int(os.getenv("DB_POOL_RECYCLE_SECONDS", "1800")),
            ),
        )

    def validate(self) -> None:
        missing = []
        if not self.host:
            missing.append("DB_HOST")
        if not self.database:
            missing.append("DB_NAME")
        if not self.user:
            missing.append("DB_USER")
        if not self.password:
            missing.append("DB_PASSWORD")
        if missing:
            raise DatabaseConfigurationError(
                "Missing MariaDB configuration: " + ", ".join(missing)
                + ". Run setup_mariadb.py first."
            )

    def sqlalchemy_url(self) -> URL:
        self.validate()
        return URL.create(
            "mysql+pymysql",
            username=self.user,
            password=self.password,
            host=self.host,
            port=self.port,
            database=self.database,
            query={"charset": "utf8mb4"},
        )


class AppDatabase:
    """One shared SQLAlchemy engine for all application persistence."""

    REQUIRED_TABLES = {
        "users",
        "magic_links",
        "accounts",
        "trades",
        "capital_transactions",
        "user_settings",
        "portfolio_snapshots",
        "price_alerts",
        "exchange_connections",
        "exchange_orders",
        "telegram_connections",
        "telegram_link_tokens",
        "telegram_bot_state",
        "telegram_notification_outbox",
        "telegram_exchange_outbox",
    }

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    @classmethod
    def from_config(cls, config: DatabaseConfig) -> "AppDatabase":
        engine = create_engine(
            config.sqlalchemy_url(),
            pool_pre_ping=True,
            pool_recycle=config.pool_recycle_seconds,
            pool_size=config.pool_size,
            max_overflow=config.max_overflow,
            future=True,
        )
        return cls(engine)

    @classmethod
    def from_environment(cls) -> "AppDatabase":
        return cls.from_config(DatabaseConfig.from_environment())

    @classmethod
    def sqlite(cls, path: str | Path | None = None) -> "AppDatabase":
        if path is None:
            engine = create_engine(
                "sqlite+pysqlite:///:memory:",
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
                future=True,
            )
        else:
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            engine = create_engine(
                f"sqlite+pysqlite:///{target}",
                connect_args={"check_same_thread": False},
                future=True,
            )
        instance = cls(engine)
        instance.create_schema()
        return instance

    @contextmanager
    def begin(self) -> Iterator[Connection]:
        with self.engine.begin() as connection:
            yield connection

    @contextmanager
    def connect(self) -> Iterator[Connection]:
        with self.engine.connect() as connection:
            yield connection

    def create_schema(self) -> None:
        metadata.create_all(self.engine)

    def assert_schema_ready(self) -> None:
        present = set(inspect(self.engine).get_table_names())
        missing = sorted(self.REQUIRED_TABLES - present)
        if missing:
            raise DatabaseConfigurationError(
                "MariaDB is reachable, but application tables are missing: "
                + ", ".join(missing)
                + ". Run setup_mariadb.py with the MariaDB root account."
            )

    def dispose(self) -> None:
        self.engine.dispose()

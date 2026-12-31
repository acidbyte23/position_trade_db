from __future__ import annotations

from sqlalchemy import func, select

from database import (
    AppDatabase,
    accounts,
    capital_transactions,
    exchange_connections,
    exchange_orders,
    portfolio_snapshots,
    price_alerts,
    telegram_connections,
    telegram_notification_outbox,
    trades,
    users,
)
from env_loader import load_env_file


def count(connection, table) -> int:
    return int(connection.execute(select(func.count()).select_from(table)).scalar_one())


def main() -> None:
    load_env_file()
    database = AppDatabase.from_environment()
    database.assert_schema_ready()
    with database.connect() as connection:
        print("MariaDB connection: OK")
        print(f"Users: {count(connection, users)}")
        print(f"Initialized accounts: {count(connection, accounts)}")
        print(f"Trades: {count(connection, trades)}")
        print(
            "Capital transactions: "
            f"{count(connection, capital_transactions)}"
        )
        print(
            "Portfolio snapshots: "
            f"{count(connection, portfolio_snapshots)}"
        )
        print(
            "Price alerts: "
            f"{count(connection, price_alerts)}"
        )
        print(
            "Encrypted exchange connections: "
            f"{count(connection, exchange_connections)}"
        )
        print(
            "Exchange order audit rows: "
            f"{count(connection, exchange_orders)}"
        )
        print(
            "Telegram connections: "
            f"{count(connection, telegram_connections)}"
        )
        print(
            "Telegram notification outbox: "
            f"{count(connection, telegram_notification_outbox)}"
        )


if __name__ == "__main__":
    main()

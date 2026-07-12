from __future__ import annotations

import argparse
from pathlib import Path

from auth_store import AuthStore, normalize_email
from database import AppDatabase
from env_loader import load_env_file
from user_workspace import UserWorkspaceManager


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Import one legacy JSON trade database and optional settings/"
            "portfolio files into the configured MariaDB database."
        )
    )
    parser.add_argument("email")
    parser.add_argument("--trade-db", default="trade_db.json")
    parser.add_argument("--settings", default="ui_settings.json")
    parser.add_argument(
        "--portfolio",
        default="portfolio_snapshots.json",
    )
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    load_env_file()
    database = AppDatabase.from_environment()
    database.assert_schema_ready()
    auth = AuthStore(database)
    normalized = normalize_email(args.email)
    user = auth.ensure_user(normalized)
    workspaces = UserWorkspaceManager(database)

    settings_path = Path(args.settings)
    portfolio_path = Path(args.portfolio)
    workspace = workspaces.import_legacy_files(
        user.id,
        user.email,
        trade_db_path=args.trade_db,
        settings_path=(settings_path if settings_path.exists() else None),
        portfolio_path=(portfolio_path if portfolio_path.exists() else None),
        overwrite=args.overwrite,
    )

    print(f"Imported account: {workspace.email}")
    print(f"User ID: {workspace.user_id}")
    print(f"Trades: {len(workspace.db.list_trades())}")
    print(
        "Capital transactions: "
        f"{len(workspace.db.list_capital_transactions())}"
    )
    print(f"Portfolio samples: {len(workspace.portfolio.list())}")
    print("Request a fresh login link from /login.")


if __name__ == "__main__":
    main()

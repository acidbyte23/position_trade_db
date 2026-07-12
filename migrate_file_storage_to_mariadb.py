from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from auth_store import AuthStore
from database import AppDatabase
from env_loader import load_env_file
from user_workspace import UserWorkspaceManager


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Import all users and per-user JSON files from the previous "
            "file-backed release into MariaDB."
        )
    )
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    load_env_file()
    target = AppDatabase.from_environment()
    target.assert_schema_ready()
    auth = AuthStore(target)
    workspaces = UserWorkspaceManager(target)

    data_dir = Path(args.data_dir)
    legacy_auth = data_dir / "auth.sqlite3"
    users_dir = data_dir / "users"
    if not legacy_auth.exists():
        raise SystemExit(f"Legacy auth database not found: {legacy_auth}")

    with sqlite3.connect(legacy_auth) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT id, email, created_at, last_login_at FROM users"
        ).fetchall()

    imported = 0
    skipped = 0
    for row in rows:
        user = auth.import_user(
            user_id=row["id"],
            email=row["email"],
            created_at=row["created_at"],
            last_login_at=row["last_login_at"],
        )
        directory = users_dir / user.id
        trade_path = directory / "trade_db.json"
        if not trade_path.exists():
            print(f"Registered {user.email}; no trade database to import.")
            skipped += 1
            continue
        try:
            workspace = workspaces.import_legacy_files(
                user.id,
                user.email,
                trade_db_path=trade_path,
                settings_path=(
                    directory / "ui_settings.json"
                    if (directory / "ui_settings.json").exists()
                    else None
                ),
                portfolio_path=(
                    directory / "portfolio_snapshots.json"
                    if (directory / "portfolio_snapshots.json").exists()
                    else None
                ),
                overwrite=args.overwrite,
            )
            print(
                f"Imported {user.email}: "
                f"{len(workspace.db.list_trades())} trades, "
                f"{len(workspace.portfolio.list())} snapshots"
            )
            imported += 1
        except ValueError as exc:
            print(f"Skipped {user.email}: {exc}")
            skipped += 1

    print(f"Complete. Imported: {imported}; skipped: {skipped}.")
    print("Legacy files were not deleted.")


if __name__ == "__main__":
    main()

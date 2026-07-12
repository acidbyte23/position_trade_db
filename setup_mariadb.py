from __future__ import annotations

import argparse
import getpass
import os
import re
import secrets
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import URL

from database import AppDatabase

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_]+$")
_HOST_RE = re.compile(r"^[A-Za-z0-9_.:%-]+$")


def validate_identifier(value: str, label: str) -> str:
    value = value.strip()
    if not _IDENTIFIER_RE.fullmatch(value):
        raise ValueError(
            f"{label} may contain only letters, numbers, and underscores."
        )
    return value


def validate_host(value: str) -> str:
    value = value.strip()
    if not _HOST_RE.fullmatch(value):
        raise ValueError("Invalid MariaDB account host.")
    return value


def sql_account(user: str, host: str) -> str:
    # Both values have already passed strict allow-list validation.
    return f"'{user}'@'{host}'"


def update_env_file(path: Path, values: dict[str, str]) -> None:
    existing_lines = (
        path.read_text(encoding="utf-8").splitlines()
        if path.exists()
        else []
    )
    remaining = dict(values)
    output: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            output.append(line)
            continue
        key = line.split("=", 1)[0].strip()
        if key in remaining:
            output.append(f"{key}={remaining.pop(key)}")
        else:
            output.append(line)
    if output and output[-1] != "":
        output.append("")
    output.append("# MariaDB application connection")
    for key, value in remaining.items():
        output.append(f"{key}={value}")
    path.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Create the Position Control MariaDB database, schema, and "
            "restricted application account using the MariaDB root account."
        )
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3306)
    parser.add_argument("--root-user", default="root")
    parser.add_argument("--database", default="position_control")
    parser.add_argument("--app-user", default="position_app")
    parser.add_argument("--app-host", default="127.0.0.1")
    parser.add_argument("--app-password")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument(
        "--root-password-env",
        default="MARIADB_ROOT_PASSWORD",
        help="Optional environment variable containing the root password.",
    )
    args = parser.parse_args()

    database_name = validate_identifier(args.database, "Database name")
    app_user = validate_identifier(args.app_user, "Application user")
    root_user = validate_identifier(args.root_user, "Root user")
    app_host = validate_host(args.app_host)

    root_password = os.getenv(args.root_password_env)
    if root_password is None:
        root_password = getpass.getpass(
            f"MariaDB password for {root_user}@{args.host}: "
        )

    app_password = args.app_password or secrets.token_urlsafe(36)

    try:
        import pymysql
    except ImportError as exc:
        raise SystemExit(
            "PyMySQL is not installed. Run: pip install -r requirements.txt"
        ) from exc

    connection = pymysql.connect(
        host=args.host,
        port=args.port,
        user=root_user,
        password=root_password,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=15,
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f"CREATE DATABASE IF NOT EXISTS `{database_name}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
    finally:
        connection.close()

    root_url = URL.create(
        "mysql+pymysql",
        username=root_user,
        password=root_password,
        host=args.host,
        port=args.port,
        database=database_name,
        query={"charset": "utf8mb4"},
    )
    root_database = AppDatabase(
        create_engine(root_url, pool_pre_ping=True, future=True)
    )
    root_database.create_schema()
    root_database.dispose()

    connection = pymysql.connect(
        host=args.host,
        port=args.port,
        user=root_user,
        password=root_password,
        database=database_name,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=15,
    )
    try:
        with connection.cursor() as cursor:
            account = sql_account(app_user, app_host)
            cursor.execute(
                f"CREATE USER IF NOT EXISTS {account} IDENTIFIED BY %s",
                (app_password,),
            )
            cursor.execute(
                f"ALTER USER {account} IDENTIFIED BY %s",
                (app_password,),
            )
            cursor.execute(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON "
                f"`{database_name}`.* TO {account}"
            )
            cursor.execute("FLUSH PRIVILEGES")
            cursor.execute(f"SHOW GRANTS FOR {account}")
            grants = [row[0] for row in cursor.fetchall()]
    finally:
        connection.close()

    env_path = Path(args.env_file)
    update_env_file(
        env_path,
        {
            "DB_HOST": args.host,
            "DB_PORT": str(args.port),
            "DB_NAME": database_name,
            "DB_USER": app_user,
            "DB_PASSWORD": app_password,
            "DB_POOL_SIZE": "10",
            "DB_MAX_OVERFLOW": "20",
            "DB_POOL_RECYCLE_SECONDS": "1800",
        },
    )

    print("MariaDB setup complete.")
    print(f"Database: {database_name}")
    print(f"Application account: {app_user}@{app_host}")
    print(f"Configuration written to: {env_path.resolve()}")
    print("Granted privileges:")
    for grant in grants:
        print(f"  {grant}")
    print("The root password was not stored.")


if __name__ == "__main__":
    main()

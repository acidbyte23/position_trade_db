from __future__ import annotations

import argparse
import json
from typing import Any

from auth_store import AuthStore, normalize_email
from database import AppDatabase
from env_loader import load_env_file
from user_workspace import UserWorkspaceManager


def print_json(value: Any) -> None:
    print(json.dumps(value, indent=2))


def add_position_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--side", choices=("long", "short"), required=True)
    parser.add_argument("--entry", required=True)
    parser.add_argument("--stop", required=True)
    parser.add_argument("--risk-pct", required=True)
    parser.add_argument("--quantity-step")
    parser.add_argument("--leverage", default="1")
    parser.add_argument("--take-profit")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage one MariaDB-backed Position Control account."
    )
    parser.add_argument("--email", required=True)
    parser.add_argument(
        "--initial-capital",
        help="Create the account when it has not been initialized yet.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    calculate = commands.add_parser("calculate")
    add_position_arguments(calculate)

    open_trade = commands.add_parser("open")
    open_trade.add_argument("symbol")
    add_position_arguments(open_trade)
    open_trade.add_argument("--notes")

    close_trade = commands.add_parser("close")
    close_trade.add_argument("trade_id")
    close_trade.add_argument("--exit", required=True)
    close_trade.add_argument("--fees", default="0")

    list_trades = commands.add_parser("list")
    list_trades.add_argument("--status", choices=("open", "closed"))

    deposit = commands.add_parser("deposit")
    deposit.add_argument("amount")
    deposit.add_argument("--note", default="")

    withdrawal = commands.add_parser("withdraw")
    withdrawal.add_argument("amount")
    withdrawal.add_argument("--note", default="")

    commands.add_parser("summary")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    load_env_file()
    database = AppDatabase.from_environment()
    database.assert_schema_ready()
    auth = AuthStore(database)
    user = auth.ensure_user(normalize_email(args.email))
    manager = UserWorkspaceManager(database)

    if not manager.is_initialized(user.id):
        if args.initial_capital is None:
            raise SystemExit(
                "Account is not initialized. Supply --initial-capital once."
            )
        manager.initialize(
            user.id,
            user.email,
            starting_capital=args.initial_capital,
        )
    db = manager.get(user.id, user.email).db

    if args.command == "calculate":
        print_json(
            db.calculate_position(
                side=args.side,
                entry_price=args.entry,
                stop_loss=args.stop,
                max_loss_pct=args.risk_pct,
                quantity_step=args.quantity_step,
                leverage=args.leverage,
                take_profit=args.take_profit,
            )
        )
    elif args.command == "open":
        print_json(
            db.open_trade(
                symbol=args.symbol,
                side=args.side,
                entry_price=args.entry,
                stop_loss=args.stop,
                max_loss_pct=args.risk_pct,
                quantity_step=args.quantity_step,
                leverage=args.leverage,
                take_profit=args.take_profit,
                notes=args.notes,
            )
        )
    elif args.command == "close":
        print_json(
            db.close_trade(
                args.trade_id,
                exit_price=args.exit,
                fees=args.fees,
            )
        )
    elif args.command == "list":
        print_json(db.list_trades(args.status))
    elif args.command == "deposit":
        print_json(
            db.adjust_capital(
                kind="deposit",
                amount=args.amount,
                note=args.note,
            )
        )
    elif args.command == "withdraw":
        print_json(
            db.adjust_capital(
                kind="withdrawal",
                amount=args.amount,
                note=args.note,
            )
        )
    elif args.command == "summary":
        print_json(db.account_summary())


if __name__ == "__main__":
    main()

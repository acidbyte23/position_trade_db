from __future__ import annotations

from env_loader import load_env_file
from telegram_bot import TelegramBotClient, TelegramConfig


def main() -> None:
    load_env_file()
    config = TelegramConfig.from_environment()
    if not config.enabled:
        raise SystemExit(
            "Set TELEGRAM_BOT_TOKEN and TELEGRAM_BOT_USERNAME in .env."
        )

    identity = TelegramBotClient(config.bot_token).get_me()
    actual_username = str(identity.get("username") or "")
    print("Telegram Bot API: OK")
    print(f"Bot ID: {identity.get('id')}")
    print(f"Bot username: @{actual_username}")
    print(f"Configured username: @{config.bot_username}")
    if actual_username.lower() != config.bot_username.lower():
        raise SystemExit(
            "TELEGRAM_BOT_USERNAME does not match the supplied token."
        )


if __name__ == "__main__":
    main()

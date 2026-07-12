from __future__ import annotations

from env_loader import load_env_file
from email_sender import MagicLinkEmailSender


def main() -> None:
    load_env_file()
    sender = MagicLinkEmailSender()
    print(f"Mode: {sender.config.mode}")
    print(f"Configuration: {sender.config.description}")
    result = sender.test_connection()
    print(f"Connection test: {result}")


if __name__ == "__main__":
    main()

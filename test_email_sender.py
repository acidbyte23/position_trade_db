import tempfile
import unittest
from pathlib import Path

from email_sender import EmailConfig, MagicLinkEmailSender


class EmailSenderTests(unittest.TestCase):
    def test_console_mode_writes_development_link(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "links.log"
            sender = MagicLinkEmailSender(
                EmailConfig(
                    mode="console",
                    host="",
                    port=465,
                    username="",
                    password="",
                    sender="Position Control <no-reply@example.com>",
                    use_ssl=True,
                    starttls=False,
                    dev_log_path=log,
                    delivery_log_path=Path(temp) / "delivery.log",
                )
            )
            result = sender.send_magic_link(
                recipient="user@example.com",
                link="http://localhost/auth/verify?token=abc",
                expires_minutes=15,
            )
            content = log.read_text(encoding="utf-8")
            self.assertEqual(result.mode, "console")
            self.assertIn("user@example.com", content)
            self.assertIn("token=abc", content)


if __name__ == "__main__":
    unittest.main()

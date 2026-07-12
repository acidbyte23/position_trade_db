import unittest
from pathlib import Path


class DashboardBrandingTests(unittest.TestCase):
    def test_dashboard_contains_acidbyte_branding_and_footer(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        self.assertIn("acid-byte-logo.png", dashboard)
        self.assertIn("acid-byte-icon.png", dashboard)
        self.assertIn(
            "0x2dda5d9966dca1fb1cbf087296d3921626e553a6",
            dashboard,
        )
        self.assertIn("render_footer()", dashboard)
        self.assertIn("render_acidbyte_brand_mark()", dashboard)
        self.assertIn(
            "favicon=str(ACIDBYTE_ICON_FILE)",
            dashboard,
        )
        self.assertIn("apple-touch-icon", dashboard)
        self.assertIn("IMPORTANT DISCLAIMER", dashboard)
        self.assertIn(
            "This platform does not provide financial advice",
            dashboard,
        )
        self.assertIn(
            "are not real market trades or exchange orders",
            dashboard,
        )
        self.assertIn(
            "Use of the platform is entirely at your own responsibility and risk.",
            dashboard,
        )
        self.assertIn(
            "By logging in, you confirm that you understand and accept full responsibility",
            dashboard,
        )
        self.assertIn(
            "AcidByte is not liable for your decisions, actions, real trades, losses, damages",
            dashboard,
        )
        self.assertIn("ui.label(LOGIN_DISCLAIMER)", dashboard)
        self.assertIn(
            "refresh_repository = getattr(db_instance, \"refresh\", None)",
            dashboard,
        )
        self.assertIn("ledger_table = ui.table(", dashboard)
        self.assertIn("No trades found for this account.", dashboard)
        self.assertIn("trade-ledger-table", dashboard)
        self.assertNotIn(
            "email_sender.config.description",
            dashboard,
        )
        self.assertNotIn(
            "Delivery attempts are logged",
            dashboard,
        )
        self.assertNotIn(
            "SMTP accepted the message",
            dashboard,
        )
        self.assertIn(
            "Check your inbox for your one-time login link.",
            dashboard,
        )
        self.assertIn(
            "nicegui-reconnect-dialog",
            dashboard,
        )


    def test_manual_refresh_buttons_are_removed(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        self.assertNotIn('"Refresh now"', dashboard)
        self.assertNotIn('"Refresh ledger"', dashboard)
        self.assertIn("ui.timer(10.0, refresh_all)", dashboard)
        self.assertIn(
            "ui.timer(0.5, refresh_all, once=True)",
            dashboard,
        )


    def test_portfolio_chart_has_fixed_range_buttons(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        self.assertIn("def portfolio_range_selector()", dashboard)
        for label in ("1D", "1W", "1M", "6M", "1Y", "4Y", "ALL"):
            self.assertIn(f'"label": "{label}"', dashboard)
        self.assertIn(
            "rangeselector=portfolio_range_selector()",
            dashboard,
        )
        self.assertIn('uirevision=f"portfolio-', dashboard)


    def test_dashboard_contains_telegram_account_integration(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        self.assertIn("TELEGRAM NOTIFICATIONS", dashboard)
        self.assertIn('"Connect Telegram"', dashboard)
        self.assertIn('"Send test"', dashboard)
        self.assertIn('"Disconnect"', dashboard)
        self.assertIn("await telegram_service.start()", dashboard)
        self.assertIn("await telegram_service.stop()", dashboard)


    def test_telegram_service_receives_account_dependencies(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        self.assertIn("auth_store=auth_store", dashboard)
        self.assertIn("email_sender=email_sender", dashboard)
        self.assertIn("workspace_manager=workspace_manager", dashboard)
        self.assertIn("market=market", dashboard)
        self.assertIn("complete_email_magic_link", dashboard)


if __name__ == "__main__":
    unittest.main()

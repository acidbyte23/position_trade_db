import ast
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
        self.assertIn(
            '@app.get("/apple-touch-icon.png", include_in_schema=False)',
            dashboard,
        )
        self.assertIn(
            'requested = str(execution_mode_i.value or "paper")',
            dashboard,
        )
        self.assertIn(
            "bool(notifications_toggle.value)",
            dashboard,
        )
        self.assertNotIn("event.value", dashboard)
        self.assertIn(
            "execution_mode_i.on_value_change(execution_mode_changed)",
            dashboard,
        )
        self.assertIn(
            "notifications_toggle.on_value_change(",
            dashboard,
        )
        self.assertIn("def calculator_funding_source()", dashboard)
        self.assertIn("BLOFIN REAL API FUNDING", dashboard)
        self.assertIn("PAPER MODE FUNDING", dashboard)
        self.assertIn("BloFin unrealized ", dashboard)
        self.assertIn("Paper unrealized ", dashboard)
        self.assertIn(
            'position.get("unrealizedPnl")',
            dashboard,
        )
        self.assertIn(
            'blofin_account_state.get("positions")',
            dashboard,
        )
        self.assertIn("def canonical_watchlist_symbol", dashboard)
        self.assertIn(
            "exchange_credential_store=exchange_credential_store",
            dashboard,
        )
        self.assertIn(
            'persist(execution_mode=requested)',
            dashboard,
        )
        self.assertIn("saved = settings_store.refresh()", dashboard)
        self.assertIn("IMPORTANT DISCLAIMER", dashboard)
        self.assertIn(
            "This platform does not provide financial, investment, tax, or legal advice",
            dashboard,
        )
        self.assertIn(
            "BloFin Real API Mode is a separate, explicitly enabled mode",
            dashboard,
        )
        self.assertIn(
            "You are solely responsible for securing and permissioning your exchange API keys",
            dashboard,
        )
        self.assertIn(
            "By logging in or enabling an API connection, you accept full responsibility",
            dashboard,
        )
        self.assertIn(
            "AcidByte does not guarantee availability, execution, profitability, data accuracy, or loss prevention",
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
        self.assertIn("page_timer(10.0, refresh_all)", dashboard)
        self.assertIn(
            "page_timer(0.5, refresh_all, once=True)",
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

    def test_users_can_delete_trades_and_cashflows(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        self.assertIn("DELETE TRADE", dashboard)
        self.assertIn("Delete selected trade", dashboard)
        self.assertIn("db.delete_trade", dashboard)
        self.assertIn("ACCOUNT ACTIVITY", dashboard)
        self.assertIn(
            "shows deposits, withdrawals, and immutable initial capital",
            dashboard,
        )
        self.assertIn("Delete selected entry", dashboard)
        self.assertIn("db.delete_capital_transaction", dashboard)
        self.assertIn("workspace.portfolio.delete_from", dashboard)

    def test_open_trades_have_confirmed_market_close_action(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        self.assertIn('label="Close at market"', dashboard)
        self.assertIn("Confirm market close", dashboard)
        self.assertIn("source.last_price", dashboard)
        self.assertIn('close_reason="manual_market"', dashboard)
        self.assertIn(
            'close_source="dashboard_market_price"',
            dashboard,
        )
        self.assertIn(
            "submit an order to an exchange",
            dashboard,
        )

    def test_exchange_ready_calculator_and_blofin_vault_are_visible(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        for text in (
            "OPEN TRADES",
            "Post-only",
            "IOC",
            "FOK",
            "Reduce only",
            "Stop-loss trigger source",
            "Take-profit trigger source",
            "BLOFIN API CONNECTION",
            "Encrypt and save credentials",
            "APP_STORAGE_SECRET",
            "order placement disabled",
            "Test connection",
            "BloFin available equity",
            "refresh_blofin_account",
            "sizing_capital_override",
            '"Portfolio value"',
            "render_blofin_positions",
            "render_blofin_history",
            "blofin_equity_figure",
            "paper_only_components",
            "client.position_history(",
        ):
            self.assertIn(text, dashboard)
        index_page_position = dashboard.index(
            "def index(client: Client) -> None:"
        )
        toggle_position = dashboard.index(
            "execution_mode_i = ui.toggle", index_page_position
        )
        email_position = dashboard.index(
            "ui.label(user.email)", index_page_position
        )
        trade_panel_position = dashboard.index(
            "with ui.tab_panel(trade_tab)", index_page_position
        )
        self.assertLess(toggle_position, email_position)
        self.assertLess(email_position, trade_panel_position)


    def test_dashboard_contains_price_alert_interface(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        self.assertIn("PRICE ALERTS", dashboard)
        self.assertIn("Set price alert", dashboard)
        self.assertIn("price_alert_store.create", dashboard)
        self.assertIn("price_alert_store.set_enabled", dashboard)
        self.assertIn("price_alert_store.delete", dashboard)
        self.assertIn("price_alert_store=price_alert_store", dashboard)
        self.assertIn("user_price_alerts_panel.refresh()", dashboard)


    def test_capital_ledger_css_braces_are_escaped(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        self.assertIn(".capital-ledger-table {{", dashboard)
        self.assertIn(".capital-ledger-table table {{", dashboard)
        self.assertIn(".capital-ledger-table thead tr {{", dashboard)
        self.assertIn(".capital-ledger-table th {{", dashboard)
        self.assertNotIn(".capital-ledger-table {\n", dashboard)


    def test_price_alert_store_imports_before_initialization(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        import_pos = dashboard.find(
            "from price_alerts import PriceAlertStore"
        )
        use_pos = dashboard.find(
            "price_alert_store = PriceAlertStore(database)"
        )
        self.assertGreaterEqual(import_pos, 0)
        self.assertGreaterEqual(use_pos, 0)
        self.assertLess(import_pos, use_pos)


    def test_price_alert_symbol_normalizer_is_imported(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        self.assertIn(
            "from price_alerts import normalize_symbol as "
            "normalize_alert_symbol",
            dashboard,
        )
        self.assertIn("normalize_alert_symbol(", dashboard)


    def test_pending_price_alerts_are_passed_to_chart(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        self.assertIn(
            "price_alerts_snapshot=price_alert_store.list_user(",
            dashboard,
        )
        self.assertIn("symbol_active_alerts = [", dashboard)
        self.assertIn("ALERT ABOVE", dashboard)


    def test_price_alert_actions_refresh_chart_immediately(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        self.assertIn(
            'price_alert_ui_hooks["refresh_chart"] = refresh_chart',
            dashboard,
        )
        self.assertIn(
            "await refresh_price_alert_chart()",
            dashboard,
        )
        self.assertIn(
            "async def disable_alert() -> None:",
            dashboard,
        )
        self.assertIn(
            "async def delete_alert() -> None:",
            dashboard,
        )


    def test_blofin_history_is_not_given_position_close_callback(self) -> None:
        dashboard = (
            Path(__file__).with_name("dashboard.py")
            .read_text(encoding="utf-8")
        )
        tree = ast.parse(dashboard)
        bad_calls = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if not (
                isinstance(node.func, ast.Name)
                and node.func.id == "render_blofin_history"
            ):
                continue
            keyword_names = {
                keyword.arg
                for keyword in node.keywords
                if keyword.arg is not None
            }
            if "on_close_position" in keyword_names:
                bad_calls.append(node.lineno)
        self.assertEqual(bad_calls, [])


def test_live_trading_switch_keeps_nicegui_client_context(self) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    self.assertIn(
        "async def live_trading_changed(",
        dashboard,
    )
    self.assertIn(
        "await toggle_live_trading(bool(sw.value))",
        dashboard,
    )
    self.assertNotIn(
        "asyncio.create_task(\\n"
        "                                        toggle_live_trading",
        dashboard,
    )


def test_blofin_positions_are_rendered_on_market_chart(self) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    self.assertIn("def blofin_chart_positions(", dashboard)
    self.assertIn("blofin_positions_snapshot", dashboard)
    self.assertIn("BLOFIN {side} · E", dashboard)
    self.assertIn("BLOFIN MARK", dashboard)
    self.assertIn("BLOFIN LIQ", dashboard)
    self.assertIn(
        'blofin_account_state.get("positions") or []',
        dashboard,
    )

def test_blofin_chart_symbol_matching_accepts_hyphenated_instrument(self):
    from dashboard import blofin_chart_positions

    result = blofin_chart_positions(
        [
            {
                "positionId": "p1",
                "instId": "XRP-USDT",
                "positions": "-2",
                "positionSide": "net",
                "averagePrice": "1.2",
                "markPrice": "1.19",
                "liquidationPrice": "1.5",
                "unrealizedPnl": "0.02",
                "leverage": "3",
                "marginMode": "isolated",
            }
        ],
        "XRPUSDT",
    )
    self.assertEqual(len(result), 1)
    self.assertEqual(result[0]["side"], "short")
    self.assertEqual(str(result[0]["average_price"]), "1.2")


def test_blofin_tpsl_orders_are_drawn_on_market_chart(self) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    self.assertIn("def blofin_chart_tpsl_orders(", dashboard)
    self.assertIn('"tpsl_orders": []', dashboard)
    self.assertIn("client.active_tpsl_orders()", dashboard)
    self.assertIn("BLOFIN {kind}", dashboard)
    self.assertIn('"tpTriggerPrice"', dashboard)
    self.assertIn('"slTriggerPrice"', dashboard)
    self.assertIn("blofin_tpsl_snapshot", dashboard)


def test_page_timers_are_client_lifecycle_safe(self) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    self.assertIn("def index(client: Client)", dashboard)
    self.assertIn("with client:", dashboard)
    self.assertIn(
        "client.on_disconnect(pause_page_timers)",
        dashboard,
    )
    self.assertIn("client.on_delete(cancel_page_timers)", dashboard)
    self.assertIn("page_timer(10.0, refresh_all)", dashboard)
    self.assertIn(
        "page_timer(5.0, user_telegram_panel.refresh)",
        dashboard,
    )

def test_account_history_from_date_filter_is_available(self) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    self.assertIn('"ACCOUNT HISTORY FILTER"', dashboard)
    self.assertIn('"From date"', dashboard)
    self.assertIn('"All history"', dashboard)
    self.assertIn("account_history_from", dashboard)
    self.assertIn(
        "client.position_history(",
        dashboard,
    )
    self.assertIn(
        "all_pages=history_begin_ms is not None",
        dashboard,
    )


def test_blofin_history_uses_exchange_filter_without_second_local_filter(
    self,
) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    renderer_start = dashboard.index("def render_blofin_history(")
    renderer_end = dashboard.index(
        "\ndef render_blofin_positions(",
        renderer_start,
    )
    renderer = dashboard[renderer_start:renderer_end]
    self.assertIn("filtered_history = list(history)", renderer)
    self.assertNotIn(
        "_account_history_in_range(",
        renderer,
    )
    self.assertIn("Exchange-filtered from", renderer)

def test_history_date_is_described_as_per_user_mariadb_setting(self) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    self.assertIn(
        "stored in MariaDB per user and survives logout/restart",
        dashboard,
    )
    self.assertIn(
        "persist(account_history_from=normalized)",
        dashboard,
    )


def test_blofin_history_filter_uses_updated_since_not_api_begin(
    self,
) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    self.assertIn(
        "updated_since=history_updated_since_ms",
        dashboard,
    )
    self.assertNotIn(
        "begin=history_begin_ms",
        dashboard,
    )
    self.assertIn(
        "Filtered by BloFin Updated time from",
        dashboard,
    )
    self.assertIn(
        '"From date (saved per user)"',
        dashboard,
    )


def test_portfolio_graph_is_mode_separated_and_uses_saved_from_date(
    self,
) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    self.assertIn(
        "def selected_portfolio_figure() -> go.Figure:",
        dashboard,
    )
    self.assertIn(
        "from_date = state.get(\"account_history_from\")",
        dashboard,
    )
    self.assertIn(
        "BloFin-only historical + live equity",
        dashboard,
    )
    self.assertIn(
        "Paper-only history from the saved From date",
        dashboard,
    )
    self.assertIn(
        "def blofin_equity_history_points(",
        dashboard,
    )
    self.assertIn(
        "def blofin_equity_figure(",
        dashboard,
    )
    self.assertIn(
        "Paper data is never accepted by this function",
        dashboard,
    )
    self.assertIn(
        "all_pages=True",
        dashboard,
    )

def test_blofin_history_curve_uses_realized_pnl_and_fee_only(
    self,
) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    start = dashboard.index("def blofin_equity_history_points(")
    end = dashboard.index(
        "\ndef blofin_equity_figure(",
        start,
    )
    block = dashboard[start:end]
    self.assertIn(
        "realized_pnl = _blofin_decimal(item.get(\"realizedPnl\"))",
        block,
    )
    self.assertIn(
        "fee = _blofin_decimal(item.get(\"fee\"))",
        block,
    )
    self.assertIn(
        "net_delta = realized_pnl + fee",
        block,
    )
    self.assertNotIn("workspace.portfolio", block)
    self.assertNotIn("portfolio_snapshots", block)

def test_paper_figure_filters_history_and_snapshots_by_date(self) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    start = dashboard.index("def portfolio_yield_figure(")
    end = dashboard.index("\ndef render_metrics(", start)
    block = dashboard[start:end]
    self.assertIn(
        "_portfolio_in_date_range(",
        block,
    )
    self.assertIn(
        "from_date: str | None = None",
        block,
    )


def test_portfolio_chart_switch_is_persisted_and_mode_independent(
    self,
) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    self.assertIn(
        '"portfolio_size": "Portfolio size"',
        dashboard,
    )
    self.assertIn(
        '"gain_pct": "% gain since start"',
        dashboard,
    )
    self.assertIn(
        "persist(portfolio_chart_mode=requested)",
        dashboard,
    )
    self.assertIn(
        'state.get("portfolio_chart_mode")',
        dashboard,
    )
    self.assertIn(
        "chart_mode=chart_mode",
        dashboard,
    )

def test_gain_mode_rebases_from_first_point_in_from_date_range(
    self,
) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    self.assertIn(
        "def _first_portfolio_baseline(",
        dashboard,
    )
    self.assertIn(
        "def _gain_since_baseline(",
        dashboard,
    )
    self.assertIn(
        'mode == "gain_pct"',
        dashboard,
    )
    self.assertIn(
        "% gain since start",
        dashboard,
    )

def test_paper_and_blofin_chart_functions_remain_separate(self) -> None:
    dashboard = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    paper_start = dashboard.index("def portfolio_yield_figure(")
    paper_end = dashboard.index("\\ndef render_metrics(", paper_start)
    paper = dashboard[paper_start:paper_end]
    blofin_start = dashboard.index("def blofin_equity_figure(")
    blofin_end = dashboard.index(
        "\\ndef render_trades_table(",
        blofin_start,
    )
    blofin = dashboard[blofin_start:blofin_end]
    self.assertIn(
        "BloFin data is never accepted by this function",
        paper,
    )
    self.assertIn(
        "Paper data is never accepted by this function",
        blofin,
    )


if __name__ == "__main__":
    unittest.main()

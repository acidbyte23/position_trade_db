import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from trade_manager import (
    InsufficientRiskCapitalError,
    TradeAlreadyClosedError,
    TradeDatabase,
)


class TradeDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.db_path = (
            Path(self.temp_directory.name) / "trade_db.json"
        )
        self.db = TradeDatabase(
            self.db_path,
            initial_capital="10000",
        )

    def tearDown(self) -> None:
        self.temp_directory.cleanup()

    def test_first_position_uses_realized_capital(self) -> None:
        result = self.db.calculate_position(
            side="long",
            entry_price="100",
            stop_loss="98",
            max_loss_pct="1",
        )
        self.assertEqual(
            Decimal(result["sizing_capital"]),
            Decimal("10000"),
        )
        self.assertEqual(
            Decimal(result["risk_amount"]),
            Decimal("100"),
        )
        self.assertEqual(
            Decimal(result["quantity"]),
            Decimal("50"),
        )

    def test_external_available_equity_can_drive_position_sizing(self) -> None:
        self.db.open_trade(
            symbol="PAPER",
            side="long",
            entry_price="100",
            stop_loss="99",
            max_loss_pct="1",
        )
        result = self.db.calculate_position(
            side="long",
            entry_price="100",
            stop_loss="98",
            max_loss_pct="1",
            sizing_capital_override="2500",
            capital_source="blofin_live",
        )
        self.assertEqual(result["capital_source"], "blofin_live")
        self.assertEqual(result["sizing_capital"], "2500")
        self.assertEqual(result["existing_open_stop_risk"], "0")
        self.assertEqual(result["risk_amount"], "25")

    def test_open_trade_risk_reduces_next_sizing_capital(self) -> None:
        self.db.open_trade(
            symbol="FIRST",
            side="long",
            entry_price="100",
            stop_loss="98",
            max_loss_pct="1",
        )

        second = self.db.calculate_position(
            side="long",
            entry_price="50",
            stop_loss="49",
            max_loss_pct="1",
        )

        self.assertEqual(
            Decimal(second["existing_open_stop_risk"]),
            Decimal("100"),
        )
        self.assertEqual(
            Decimal(second["sizing_capital"]),
            Decimal("9900"),
        )
        self.assertEqual(
            Decimal(second["risk_amount"]),
            Decimal("99"),
        )
        self.assertEqual(
            Decimal(second["quantity"]),
            Decimal("99"),
        )

    def test_multiple_open_trades_compound_worst_case_capital(self) -> None:
        self.db.open_trade(
            symbol="ONE",
            side="long",
            entry_price="100",
            stop_loss="99",
            max_loss_pct="1",
        )
        self.db.open_trade(
            symbol="TWO",
            side="long",
            entry_price="100",
            stop_loss="99",
            max_loss_pct="1",
        )

        summary = self.db.account_summary()
        self.assertEqual(
            Decimal(summary["open_stop_risk"]),
            Decimal("199"),
        )
        self.assertEqual(
            Decimal(summary["sizing_capital"]),
            Decimal("9801"),
        )

    def test_close_profit_updates_realized_and_releases_risk(self) -> None:
        trade = self.db.open_trade(
            symbol="TEST",
            side="long",
            entry_price="100",
            stop_loss="98",
            max_loss_pct="1",
        )

        closed = self.db.close_trade(
            trade["id"],
            exit_price="105",
            fees="10",
        )

        self.assertEqual(
            Decimal(closed["gross_pnl"]),
            Decimal("250"),
        )
        self.assertEqual(
            Decimal(closed["net_pnl"]),
            Decimal("240"),
        )

        summary = self.db.account_summary()
        self.assertEqual(
            Decimal(summary["realized_capital"]),
            Decimal("10240"),
        )
        self.assertEqual(
            Decimal(summary["open_stop_risk"]),
            Decimal("0"),
        )
        self.assertEqual(
            Decimal(summary["sizing_capital"]),
            Decimal("10240"),
        )

    def test_close_at_stop_matches_previous_assumption(self) -> None:
        trade = self.db.open_trade(
            symbol="TEST",
            side="long",
            entry_price="100",
            stop_loss="98",
            max_loss_pct="1",
        )

        before_close = self.db.account_summary()
        self.assertEqual(
            Decimal(before_close["sizing_capital"]),
            Decimal("9900"),
        )

        self.db.close_trade(
            trade["id"],
            exit_price="98",
        )
        after_close = self.db.account_summary()

        self.assertEqual(
            Decimal(after_close["realized_capital"]),
            Decimal("9900"),
        )
        self.assertEqual(
            Decimal(after_close["sizing_capital"]),
            Decimal("9900"),
        )

    def test_short_trade_profit(self) -> None:
        trade = self.db.open_trade(
            symbol="SHORT",
            side="short",
            entry_price="100",
            stop_loss="102",
            max_loss_pct="1",
        )
        closed = self.db.close_trade(
            trade["id"],
            exit_price="95",
            fees="0",
        )
        self.assertEqual(
            Decimal(closed["net_pnl"]),
            Decimal("250"),
        )

    def test_quantity_step_rounds_down(self) -> None:
        result = self.db.calculate_position(
            side="long",
            entry_price="100",
            stop_loss="97",
            max_loss_pct="1",
            quantity_step="1",
        )
        self.assertEqual(
            Decimal(result["quantity"]),
            Decimal("33"),
        )
        self.assertLessEqual(
            Decimal(result["risk_amount"]),
            Decimal(result["requested_risk_amount"]),
        )



    def test_leverage_cannot_be_below_one(self) -> None:
        with self.assertRaisesRegex(
            ValueError,
            "leverage must be at least 1",
        ):
            self.db.calculate_position(
                side="long",
                entry_price="100",
                stop_loss="99",
                max_loss_pct="1",
                leverage="0.5",
            )

    def test_selected_leverage_changes_margin_not_risk_position(self) -> None:
        one_x = self.db.calculate_position(
            side="long",
            entry_price="100",
            stop_loss="98",
            max_loss_pct="1",
            leverage="1",
        )
        five_x = self.db.calculate_position(
            side="long",
            entry_price="100",
            stop_loss="98",
            max_loss_pct="1",
            leverage="5",
        )

        self.assertEqual(one_x["quantity"], five_x["quantity"])
        self.assertEqual(one_x["risk_amount"], five_x["risk_amount"])
        self.assertEqual(
            Decimal(one_x["margin_required"]),
            Decimal("5000"),
        )
        self.assertEqual(
            Decimal(five_x["margin_required"]),
            Decimal("1000"),
        )
        self.assertEqual(
            Decimal(five_x["selected_leverage"]),
            Decimal("5"),
        )

    def test_sample_uses_selected_three_x_leverage(self) -> None:
        small_db_path = (
            Path(self.temp_directory.name) / "small_trade_db.json"
        )
        small_db = TradeDatabase(
            small_db_path,
            initial_capital="100",
        )
        result = small_db.calculate_position(
            side="long",
            entry_price="60000",
            stop_loss="59000",
            max_loss_pct="1",
            quantity_step="0.00001",
            leverage="3",
        )

        self.assertEqual(Decimal(result["quantity"]), Decimal("0.001"))
        self.assertEqual(Decimal(result["notional"]), Decimal("60"))
        self.assertEqual(Decimal(result["risk_amount"]), Decimal("1"))
        self.assertEqual(
            Decimal(result["selected_leverage"]),
            Decimal("3"),
        )
        self.assertEqual(
            Decimal(result["margin_required"]),
            Decimal("20"),
        )
        self.assertTrue(result["position_affordable"])

    def test_calculation_reports_when_selected_leverage_is_too_low(self) -> None:
        result = self.db.calculate_position(
            side="long",
            entry_price="100",
            stop_loss="99.9",
            max_loss_pct="1",
            leverage="1",
        )

        self.assertFalse(result["position_affordable"])
        self.assertEqual(
            Decimal(result["minimum_leverage_required"]),
            Decimal("10"),
        )

    def test_open_trade_rejects_insufficient_leverage(self) -> None:
        with self.assertRaisesRegex(
            ValueError,
            "Selected leverage is too low",
        ):
            self.db.open_trade(
                symbol="TIGHT",
                side="long",
                entry_price="100",
                stop_loss="99.9",
                max_loss_pct="1",
                leverage="1",
            )


    def test_take_profit_estimate_for_long_position(self) -> None:
        small_db_path = (
            Path(self.temp_directory.name) / "tp_long.json"
        )
        small_db = TradeDatabase(
            small_db_path,
            initial_capital="100",
        )
        result = small_db.calculate_position(
            side="long",
            entry_price="60000",
            stop_loss="59000",
            take_profit="62000",
            max_loss_pct="1",
            quantity_step="0.00001",
            leverage="3",
        )
        self.assertEqual(
            Decimal(result["estimated_tp_gross_pnl"]),
            Decimal("2"),
        )
        self.assertEqual(
            Decimal(result["estimated_tp_return_on_margin_pct"]),
            Decimal("10"),
        )
        self.assertEqual(
            Decimal(result["estimated_tp_return_on_sizing_capital_pct"]),
            Decimal("2"),
        )
        self.assertEqual(
            Decimal(result["estimated_tp_reward_to_risk"]),
            Decimal("2"),
        )

    def test_take_profit_estimate_for_short_position(self) -> None:
        result = self.db.calculate_position(
            side="short",
            entry_price="100",
            stop_loss="102",
            take_profit="96",
            max_loss_pct="1",
            leverage="2",
        )
        self.assertEqual(
            Decimal(result["estimated_tp_gross_pnl"]),
            Decimal("200"),
        )
        self.assertEqual(
            Decimal(result["estimated_tp_reward_to_risk"]),
            Decimal("2"),
        )

    def test_invalid_take_profit_direction_is_rejected(self) -> None:
        with self.assertRaisesRegex(
            ValueError,
            "take_profit must be above",
        ):
            self.db.calculate_position(
                side="long",
                entry_price="100",
                stop_loss="99",
                take_profit="98",
                max_loss_pct="1",
            )

    def test_mark_to_market_combines_long_and_short(self) -> None:
        long_trade = self.db.open_trade(
            symbol="LONG",
            side="long",
            entry_price="100",
            stop_loss="98",
            max_loss_pct="1",
            leverage="1",
        )
        short_trade = self.db.open_trade(
            symbol="SHORT",
            side="short",
            entry_price="50",
            stop_loss="51",
            max_loss_pct="1",
            leverage="1",
        )
        summary = self.db.mark_to_market(
            {"LONG": "101", "SHORT": "49"}
        )
        expected = (
            Decimal(long_trade["quantity"])
            + Decimal(short_trade["quantity"])
        )
        self.assertEqual(
            Decimal(summary["unrealized_pnl"]),
            expected,
        )
        self.assertEqual(summary["priced_trade_count"], 2)
        self.assertEqual(summary["missing_symbols"], [])

    def test_mark_to_market_reports_missing_symbols(self) -> None:
        self.db.open_trade(
            symbol="MISSING",
            side="long",
            entry_price="100",
            stop_loss="99",
            max_loss_pct="1",
        )
        summary = self.db.mark_to_market({})
        self.assertEqual(summary["missing_symbols"], ["MISSING"])
        self.assertEqual(summary["priced_trade_count"], 0)

    def test_mark_to_market_at_reconstructs_closed_trade_history(self) -> None:
        trade = self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            entry_price="100",
            stop_loss="99",
            max_loss_pct="1",
        )
        self.db._state["created_at"] = "2026-01-01T00:00:00+00:00"
        self.db._state["trades"][0]["opened_at"] = (
            "2026-01-01T00:00:10+00:00"
        )
        self.db._save()
        self.db.close_trade(
            trade["id"],
            exit_price="103",
            closed_at="2026-01-01T00:02:59+00:00",
        )

        before_close = self.db.mark_to_market_at(
            "2026-01-01T00:01:59+00:00",
            {"BTCUSDT": "102"},
        )
        after_close = self.db.mark_to_market_at(
            "2026-01-01T00:02:59+00:00",
            {},
        )

        self.assertEqual(before_close["open_trade_count"], 1)
        self.assertGreater(
            Decimal(before_close["unrealized_pnl"]),
            Decimal("0"),
        )
        self.assertEqual(after_close["open_trade_count"], 0)
        self.assertEqual(Decimal(after_close["unrealized_pnl"]), 0)
        self.assertEqual(
            Decimal(after_close["realized_capital"]),
            Decimal(self.db.account_summary()["realized_capital"]),
        )

    def test_portfolio_history_tracks_closed_net_pnl(self) -> None:
        trade = self.db.open_trade(
            symbol="HISTORY",
            side="long",
            entry_price="100",
            stop_loss="98",
            max_loss_pct="1",
        )
        self.db.close_trade(
            trade["id"],
            exit_price="102",
            fees="5",
        )
        history = self.db.portfolio_history()
        self.assertEqual(len(history), 2)
        self.assertEqual(
            Decimal(history[-1]["capital"]),
            Decimal("10095"),
        )
        self.assertEqual(
            Decimal(history[-1]["yield_pct"]),
            Decimal("0.95"),
        )


    def test_historical_close_uses_event_time_and_detection_time(self) -> None:
        trade = self.db.open_trade(
            symbol="TEST",
            side="long",
            entry_price="100",
            stop_loss="99",
            max_loss_pct="1",
        )
        historical_time = "2025-01-02T03:04:59+00:00"
        closed = self.db.close_trade(
            trade["id"],
            exit_price="101",
            close_reason="take_profit",
            close_source="historical_1m_backfill",
            closed_at=historical_time,
            trigger_candle_open_time=(
                "2025-01-02T03:04:00+00:00"
            ),
            trigger_candle_close_time=historical_time,
        )

        self.assertEqual(
            closed["closed_at"],
            historical_time,
        )
        self.assertEqual(
            closed["close_source"],
            "historical_1m_backfill",
        )
        self.assertIsNotNone(closed["detected_at"])

    def test_dashboard_market_close_records_reason_and_source(self) -> None:
        trade = self.db.open_trade(
            symbol="BTCUSDT",
            side="short",
            entry_price="100",
            stop_loss="101",
            max_loss_pct="1",
        )
        closed = self.db.close_trade(
            trade["id"],
            exit_price="98",
            fees="0",
            close_reason="manual_market",
            close_source="dashboard_market_price",
        )

        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["exit_price"], "98")
        self.assertEqual(closed["close_reason"], "manual_market")
        self.assertEqual(
            closed["close_source"],
            "dashboard_market_price",
        )
        self.assertGreater(Decimal(closed["net_pnl"]), 0)


    def test_deposit_changes_capital_not_realized_pnl(self) -> None:
        before = self.db.account_summary()
        self.db.adjust_capital(
            kind="deposit",
            amount="250",
            note="Virtual top-up",
        )
        after = self.db.account_summary()

        self.assertEqual(
            Decimal(after["realized_capital"]),
            Decimal(before["realized_capital"]) + Decimal("250"),
        )
        self.assertEqual(
            Decimal(after["realized_pnl"]),
            Decimal(before["realized_pnl"]),
        )
        self.assertEqual(
            Decimal(after["total_deposits"]),
            Decimal("250"),
        )

    def test_withdrawal_cannot_consume_stop_risk(self) -> None:
        self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            entry_price="100",
            stop_loss="99",
            max_loss_pct="1",
        )
        summary = self.db.account_summary()
        sizing = Decimal(summary["sizing_capital"])

        with self.assertRaises(InsufficientRiskCapitalError):
            self.db.adjust_capital(
                kind="withdrawal",
                amount=str(sizing),
            )

    def test_cash_flow_does_not_create_portfolio_yield(self) -> None:
        self.db.adjust_capital(
            kind="deposit",
            amount="500",
        )
        history = self.db.portfolio_history()
        self.assertEqual(
            Decimal(history[-1]["yield_pct"]),
            Decimal("0"),
        )
        live = self.db.mark_to_market({})
        self.assertEqual(
            Decimal(live["live_yield_pct"]),
            Decimal("0"),
        )


    def test_edit_open_trade_corrects_entry_and_preserves_quantity(self) -> None:
        trade = self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            entry_price="100",
            stop_loss="98",
            take_profit="106",
            max_loss_pct="1",
            leverage="2",
        )
        original_quantity = Decimal(trade["quantity"])

        corrected = self.db.edit_open_trade(
            trade["id"],
            entry_price="101",
            stop_loss="98",
            take_profit="107",
            edit_reason="Wrong entry typed",
        )

        self.assertEqual(
            Decimal(corrected["quantity"]),
            original_quantity,
        )
        self.assertEqual(
            Decimal(corrected["entry_price"]),
            Decimal("101"),
        )
        self.assertEqual(
            Decimal(corrected["notional"]),
            original_quantity * Decimal("101"),
        )
        self.assertEqual(
            Decimal(corrected["risk_amount"]),
            original_quantity * Decimal("3"),
        )
        self.assertEqual(
            corrected["metadata"]["edit_history"][-1]["reason"],
            "Wrong entry typed",
        )

    def test_edit_open_trade_validates_direction(self) -> None:
        trade = self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            entry_price="100",
            stop_loss="98",
            max_loss_pct="1",
        )
        with self.assertRaises(ValueError):
            self.db.edit_open_trade(
                trade["id"],
                entry_price="97",
                stop_loss="98",
            )

    def test_closed_trade_cannot_be_edited(self) -> None:
        trade = self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            entry_price="100",
            stop_loss="98",
            max_loss_pct="1",
        )
        self.db.close_trade(trade["id"], exit_price="101")

        with self.assertRaises(TradeAlreadyClosedError):
            self.db.edit_open_trade(
                trade["id"],
                entry_price="99",
                stop_loss="98",
            )

    def test_editing_levels_resets_monitor_checkpoint(self) -> None:
        trade = self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            entry_price="100",
            stop_loss="98",
            take_profit="105",
            max_loss_pct="1",
        )
        self.db.update_trade_monitor_checkpoint(
            trade["id"],
            123456789,
        )

        corrected = self.db.edit_open_trade(
            trade["id"],
            entry_price="100",
            stop_loss="97",
            take_profit="106",
        )
        self.assertIsNone(
            corrected["last_monitored_candle_close_time_ms"]
        )
        self.assertIsNone(corrected["last_monitor_check_at"])

    def test_cannot_close_trade_twice(self) -> None:
        trade = self.db.open_trade(
            symbol="TEST",
            side="long",
            entry_price="100",
            stop_loss="99",
            max_loss_pct="1",
        )
        self.db.close_trade(trade["id"], exit_price="101")

        with self.assertRaises(TradeAlreadyClosedError):
            self.db.close_trade(trade["id"], exit_price="102")

    def test_capital_ledger_starts_with_initial_capital(self) -> None:
        deposit = self.db.adjust_capital(
            kind="deposit",
            amount="500",
        )
        rows = self.db.list_capital_ledger()
        self.assertEqual(rows[0]["kind"], "initial")
        self.assertFalse(rows[0]["deletable"])
        self.assertEqual(rows[1]["id"], deposit["id"])

    def test_delete_open_trade_releases_reserved_risk(self) -> None:
        trade = self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            entry_price="100",
            stop_loss="95",
            take_profit="110",
            max_loss_pct="10",
            leverage="10",
        )
        self.assertGreater(
            Decimal(self.db.account_summary()["open_stop_risk"]),
            0,
        )
        self.db.delete_trade(trade["id"])
        self.assertEqual(self.db.list_trades(), [])
        self.assertEqual(
            Decimal(self.db.account_summary()["open_stop_risk"]),
            Decimal("0"),
        )

    def test_limit_order_is_pending_and_reserves_risk(self) -> None:
        order = self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            order_type="limit",
            entry_price="100",
            stop_loss="95",
            take_profit="110",
            max_loss_pct="1",
            leverage="10",
        )
        summary = self.db.account_summary()
        self.assertEqual(order["status"], "pending")
        self.assertEqual(order["order_type"], "limit")
        self.assertEqual(order["limit_price"], "100")
        self.assertIsNone(order["filled_at"])
        self.assertEqual(self.db.list_trades("pending")[0]["id"], order["id"])
        self.assertEqual(summary["pending_order_count"], 1)
        self.assertGreater(Decimal(summary["open_stop_risk"]), 0)

    def test_filling_limit_order_activates_it_at_the_limit(self) -> None:
        order = self.db.open_trade(
            symbol="ETHUSDT",
            side="short",
            order_type="limit",
            entry_price="110",
            stop_loss="115",
            take_profit="100",
            max_loss_pct="1",
            leverage="10",
        )
        filled = self.db.fill_limit_order(
            order["id"],
            filled_at="2026-07-19T12:01:00+00:00",
            fill_source="automatic_1m_limit_fill",
            monitor_checkpoint_ms=123,
        )
        self.assertEqual(filled["status"], "open")
        self.assertEqual(filled["entry_price"], "110")
        self.assertEqual(filled["filled_at"], "2026-07-19T12:01:00+00:00")
        self.assertEqual(filled["opened_at"], filled["filled_at"])
        self.assertEqual(filled["last_monitored_candle_close_time_ms"], 123)

    def test_pending_order_is_not_marked_to_market(self) -> None:
        self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            order_type="limit",
            entry_price="100",
            stop_loss="95",
            max_loss_pct="1",
            leverage="10",
        )
        summary = self.db.mark_to_market({"BTCUSDT": "120"})
        self.assertEqual(summary["open_trade_count"], 0)
        self.assertEqual(summary["unrealized_pnl"], "0")

    def test_post_only_rejects_marketable_order(self) -> None:
        order = self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            order_type="post_only",
            entry_price="101",
            current_market_price="100",
            stop_loss="95",
            max_loss_pct="1",
            leverage="10",
        )
        self.assertEqual(order["status"], "rejected")
        self.assertEqual(
            order["rejection_reason"],
            "post_only_would_take_liquidity",
        )
        self.assertEqual(self.db.account_summary()["open_stop_risk"], "0")

    def test_ioc_cancels_when_not_marketable(self) -> None:
        order = self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            order_type="ioc",
            entry_price="95",
            current_market_price="100",
            stop_loss="90",
            max_loss_pct="1",
            leverage="10",
        )
        self.assertEqual(order["status"], "cancelled")
        self.assertEqual(order["filled_quantity"], "0")
        self.assertEqual(order["remaining_quantity"], "0")

    def test_fok_fills_when_marketable(self) -> None:
        order = self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            order_type="fok",
            entry_price="101",
            current_market_price="100",
            stop_loss="95",
            max_loss_pct="1",
            leverage="10",
        )
        self.assertEqual(order["status"], "open")
        self.assertEqual(order["filled_quantity"], order["quantity"])
        self.assertEqual(order["remaining_quantity"], "0")

    def test_exchange_ready_position_fields_are_stored(self) -> None:
        order = self.db.open_trade(
            symbol="ETHUSDT",
            side="short",
            order_type="limit",
            entry_price="110",
            current_market_price="100",
            stop_loss="115",
            take_profit="100",
            max_loss_pct="1",
            leverage="10",
            margin_mode="isolated",
            position_mode="long_short_mode",
            reduce_only=True,
            tp_trigger_price_type="mark",
            sl_trigger_price_type="index",
        )
        self.assertEqual(order["margin_mode"], "isolated")
        self.assertEqual(order["execution_mode"], "paper")
        self.assertEqual(order["position_mode"], "long_short_mode")
        self.assertEqual(order["position_side"], "short")
        self.assertTrue(order["reduce_only"])
        self.assertEqual(order["tp_trigger_price_type"], "mark")
        self.assertEqual(order["sl_trigger_price_type"], "index")
        self.assertEqual(len(order["client_order_id"]), 32)

    def test_real_execution_mode_fails_closed_until_provider_exists(self) -> None:
        with self.assertRaises(ValueError):
            self.db.open_trade(
                symbol="BTCUSDT",
                side="long",
                execution_mode="blofin_live",
                entry_price="100",
                stop_loss="95",
                max_loss_pct="1",
                leverage="10",
            )

    def test_cancel_pending_order_preserves_audit_row_and_releases_risk(self) -> None:
        order = self.db.open_trade(
            symbol="BTCUSDT",
            side="long",
            order_type="limit",
            entry_price="95",
            current_market_price="100",
            stop_loss="90",
            max_loss_pct="1",
            leverage="10",
        )
        self.assertEqual(order["status"], "pending")
        cancelled = self.db.cancel_pending_order(order["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIsNotNone(cancelled["cancelled_at"])
        self.assertEqual(len(self.db.list_trades()), 1)
        self.assertEqual(self.db.account_summary()["open_stop_risk"], "0")

    def test_delete_closed_trade_reverses_realized_pnl(self) -> None:
        trade = self.db.open_trade(
            symbol="ETHUSDT",
            side="long",
            entry_price="100",
            stop_loss="95",
            take_profit="110",
            max_loss_pct="10",
            leverage="10",
        )
        closed = self.db.close_trade(
            trade["id"],
            exit_price="110",
            close_reason="take_profit",
        )
        pnl = Decimal(closed["net_pnl"])
        capital_after = Decimal(
            self.db.account_summary()["realized_capital"]
        )
        self.db.delete_trade(trade["id"])
        summary = self.db.account_summary()
        self.assertEqual(
            Decimal(summary["realized_capital"]),
            capital_after - pnl,
        )
        self.assertEqual(Decimal(summary["realized_pnl"]), 0)

    def test_delete_deposit_reverses_cash_flow(self) -> None:
        transaction = self.db.adjust_capital(
            kind="deposit",
            amount="500",
        )
        self.db.delete_capital_transaction(transaction["id"])
        summary = self.db.account_summary()
        self.assertEqual(Decimal(summary["realized_capital"]), 10000)
        self.assertEqual(Decimal(summary["total_deposits"]), 0)

    def test_delete_withdrawal_restores_cash_flow(self) -> None:
        transaction = self.db.adjust_capital(
            kind="withdrawal",
            amount="500",
        )
        self.db.delete_capital_transaction(transaction["id"])
        summary = self.db.account_summary()
        self.assertEqual(Decimal(summary["realized_capital"]), 10000)
        self.assertEqual(Decimal(summary["total_withdrawals"]), 0)

    def test_delete_deposit_is_blocked_when_later_withdrawal_depends_on_it(self) -> None:
        deposit = self.db.adjust_capital(
            kind="deposit",
            amount="5000",
        )
        self.db.adjust_capital(
            kind="withdrawal",
            amount="12000",
        )
        with self.assertRaises(ValueError):
            self.db.delete_capital_transaction(deposit["id"])
        self.assertEqual(len(self.db.list_capital_transactions()), 2)


if __name__ == "__main__":
    unittest.main()

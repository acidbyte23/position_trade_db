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


if __name__ == "__main__":
    unittest.main()

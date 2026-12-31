import json
import tempfile
import unittest
from pathlib import Path

from settings_store import DashboardSettings


class DashboardSettingsTests(unittest.TestCase):
    def test_preferences_survive_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "ui_settings.json"
            store = DashboardSettings(path)
            store.update(
                symbol="ETHUSDT",
                interval="1h",
                liquidity_mode="Candle volume",
                liquidity_bins=96,
                liquidity_width_pct=38,
                active_tab="New trade",
                trade_side="short",
                order_type="limit",
                execution_mode="paper",
                account_history_from="2026-07-15",
                portfolio_chart_mode="gain_pct",
                margin_mode="isolated",
                position_mode="long_short_mode",
                reduce_only=True,
                tp_trigger_price_type="mark",
                sl_trigger_price_type="index",
                leverage=5,
                max_loss_pct=0.75,
                watchlist=["ETHUSDT", "BTCUSDT", "SOLUSDT"],
            )

            restored = DashboardSettings(path).load()

            self.assertEqual(restored["symbol"], "ETHUSDT")
            self.assertEqual(restored["interval"], "1h")
            self.assertEqual(
                restored["liquidity_mode"],
                "Candle volume",
            )
            self.assertEqual(restored["liquidity_bins"], 96)
            self.assertEqual(restored["liquidity_width_pct"], 38)
            self.assertEqual(restored["active_tab"], "New trade")
            self.assertEqual(restored["trade_side"], "short")
            self.assertEqual(restored["order_type"], "limit")
            self.assertEqual(restored["execution_mode"], "paper")
            self.assertEqual(
                restored["account_history_from"],
                "2026-07-15",
            )
            self.assertEqual(
                restored["portfolio_chart_mode"],
                "gain_pct",
            )
            self.assertEqual(restored["margin_mode"], "isolated")
            self.assertEqual(restored["position_mode"], "long_short_mode")
            self.assertTrue(restored["reduce_only"])
            self.assertEqual(restored["tp_trigger_price_type"], "mark")
            self.assertEqual(restored["sl_trigger_price_type"], "index")
            self.assertEqual(restored["leverage"], 5)
            self.assertEqual(restored["max_loss_pct"], 0.75)
            self.assertEqual(
                restored["watchlist"],
                ["ETHUSDT", "BTCUSDT", "SOLUSDT"],
            )


    def test_all_chart_controls_survive_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "ui_settings.json"
            store = DashboardSettings(path)
            store.update(
                interval="4h",
                liquidity_mode="Candle volume",
                liquidity_bins=96,
                show_liquidity=False,
                liquidity_scale="Chart aligned",
                liquidity_width_pct=38,
            )

            restored = DashboardSettings(path).load()

            self.assertEqual(restored["interval"], "4h")
            self.assertEqual(
                restored["liquidity_mode"],
                "Candle volume",
            )
            self.assertEqual(restored["liquidity_bins"], 96)
            self.assertFalse(restored["show_liquidity"])
            self.assertEqual(
                restored["liquidity_scale"],
                "Chart aligned",
            )
            self.assertEqual(
                restored["liquidity_width_pct"],
                38,
            )

    def test_invalid_values_fall_back_to_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "ui_settings.json"
            path.write_text(
                json.dumps(
                    {
                        "settings": {
                            "symbol": "!",
                            "interval": "7m",
                            "liquidity_bins": 13,
                            "liquidity_width_pct": 99,
                            "trade_side": "flat",
                            "portfolio_chart_mode": "nonsense",
                            "leverage": 0.5,
                        }
                    }
                ),
                encoding="utf-8",
            )

            restored = DashboardSettings(path).load()
            defaults = DashboardSettings.DEFAULTS

            self.assertEqual(restored["symbol"], defaults["symbol"])
            self.assertEqual(
                restored["interval"],
                defaults["interval"],
            )
            self.assertEqual(
                restored["liquidity_bins"],
                defaults["liquidity_bins"],
            )
            self.assertEqual(
                restored["liquidity_width_pct"],
                defaults["liquidity_width_pct"],
            )
            self.assertEqual(
                restored["trade_side"],
                defaults["trade_side"],
            )
            self.assertEqual(
                restored["portfolio_chart_mode"],
                defaults["portfolio_chart_mode"],
            )
            self.assertEqual(
                restored["leverage"],
                defaults["leverage"],
            )


    def test_watchlist_is_normalized_deduplicated_and_limited(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "ui_settings.json"
            symbols = [
                " eth/usdt ",
                "ETHUSDT",
                "btc-usdt",
                "bad!",
            ] + [f"COIN{index:02d}USDT" for index in range(30)]

            store = DashboardSettings(path)
            restored = store.update(watchlist=symbols)

            self.assertEqual(restored["watchlist"][0], "ETHUSDT")
            self.assertEqual(restored["watchlist"][1], "BTCUSDT")
            self.assertEqual(
                len(restored["watchlist"]),
                DashboardSettings.MAX_WATCHLIST_SIZE,
            )
            self.assertNotIn("BAD!", restored["watchlist"])

    def test_watchlist_can_be_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "ui_settings.json"
            store = DashboardSettings(path)
            restored = store.update(watchlist=[])

            self.assertEqual(restored["watchlist"], [])
            self.assertEqual(
                DashboardSettings(path).load()["watchlist"],
                [],
            )


    def test_weekly_interval_survives_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "ui_settings.json"
            settings = DashboardSettings(path)
            settings.update(interval="1w")

            restored = DashboardSettings(path).load()
            self.assertEqual(restored["interval"], "1w")

    def test_monthly_interval_survives_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "ui_settings.json"
            settings = DashboardSettings(path)
            settings.update(interval="1M")

            restored = DashboardSettings(path).load()
            self.assertEqual(restored["interval"], "1M")

    def test_corrupt_json_uses_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "ui_settings.json"
            path.write_text("{not-json", encoding="utf-8")

            restored = DashboardSettings(path).load()

            self.assertEqual(
                restored,
                DashboardSettings.DEFAULTS,
            )

    def test_reset_is_persistent(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "ui_settings.json"
            store = DashboardSettings(path)
            store.update(symbol="SOLUSDT", leverage=10)
            store.reset()

            restored = DashboardSettings(path).load()
            self.assertEqual(
                restored,
                DashboardSettings.DEFAULTS,
            )


if __name__ == "__main__":
    unittest.main()

import ast
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path


def load_curve_helpers():
    source = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    tree = ast.parse(source)
    wanted = {
        "signed_money",
        "_portfolio_from_date_utc",
        "_portfolio_timestamp_utc",
        "_blofin_decimal",
        "blofin_equity_history_points",
    }
    nodes = [
        node
        for node in tree.body
        if isinstance(
            node,
            (ast.FunctionDef, ast.AsyncFunctionDef),
        )
        and node.name in wanted
    ]
    module = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(module)

    namespace = {
        "datetime": datetime,
        "timedelta": timedelta,
        "timezone": timezone,
        "Decimal": Decimal,
        "BloFinAccountSnapshot": object,
    }
    exec(
        compile(module, "dashboard_helpers", "exec"),
        namespace,
    )
    return namespace


class DummySnapshot:
    def __init__(self):
        self.total_equity = Decimal("100.17")
        self.unrealized_pnl = Decimal("0")
        self.fetched_at = "2026-08-20T19:24:43+00:00"


class BloFinPortfolioCurveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.helpers = load_curve_helpers()

    def test_trade_after_from_date_is_visible_in_history_curve(self):
        curve = self.helpers["blofin_equity_history_points"]
        history = [
            {
                "historyId": "btc-close",
                "instId": "BTC-USDT",
                "updateTime": str(
                    int(
                        datetime(
                            2026,
                            8,
                            20,
                            13,
                            45,
                            2,
                            tzinfo=timezone.utc,
                        ).timestamp()
                        * 1000
                    )
                ),
                "realizedPnl": "0.27",
                "fee": "-0.12",
            },
            {
                "historyId": "old-xrp",
                "instId": "XRP-USDT",
                "updateTime": str(
                    int(
                        datetime(
                            2026,
                            8,
                            13,
                            17,
                            31,
                            20,
                            tzinfo=timezone.utc,
                        ).timestamp()
                        * 1000
                    )
                ),
                "realizedPnl": "-0.25",
                "fee": "-0.01",
            },
        ]
        points = curve(
            history,
            DummySnapshot(),
            from_date="2026-08-17",
        )
        self.assertEqual(len(points), 2)
        self.assertEqual(
            Decimal(str(points[0]["portfolio_value"])),
            Decimal("100.02"),
        )
        self.assertEqual(
            Decimal(str(points[1]["portfolio_value"])),
            Decimal("100.17"),
        )
        self.assertIn(
            "BTC-USDT",
            str(points[1]["label"]),
        )

    def test_empty_history_still_has_exchange_baseline(self):
        curve = self.helpers["blofin_equity_history_points"]
        points = curve(
            [],
            DummySnapshot(),
            from_date="2026-08-17",
        )
        self.assertEqual(len(points), 1)
        self.assertEqual(
            Decimal(str(points[0]["portfolio_value"])),
            Decimal("100.17"),
        )


if __name__ == "__main__":
    unittest.main()

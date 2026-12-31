import ast
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path


def load_helpers():
    source = (
        Path(__file__).with_name("dashboard.py")
        .read_text(encoding="utf-8")
    )
    tree = ast.parse(source)
    wanted = {
        "_blofin_decimal",
        "_portfolio_timestamp_utc",
        "_first_portfolio_baseline",
        "_gain_since_baseline",
        "_portfolio_chart_mode",
    }
    nodes = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name in wanted
    ]
    module = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {
        "datetime": datetime,
        "timezone": timezone,
        "Decimal": Decimal,
    }
    exec(
        compile(module, "portfolio_helpers", "exec"),
        namespace,
    )
    return namespace


class PortfolioChartModeMathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = load_helpers()

    def test_gain_starts_at_zero(self):
        gain = self.h["_gain_since_baseline"]
        self.assertEqual(
            gain(Decimal("100"), Decimal("100")),
            0.0,
        )

    def test_gain_from_100_to_105_is_five_percent(self):
        gain = self.h["_gain_since_baseline"]
        self.assertAlmostEqual(
            gain(Decimal("105"), Decimal("100")),
            5.0,
            places=9,
        )

    def test_baseline_is_first_chronological_point(self):
        baseline = self.h["_first_portfolio_baseline"](
            [
                ("2026-08-20T00:00:00+00:00", "110"),
                ("2026-08-17T00:00:00+00:00", "100"),
                ("2026-08-18T00:00:00+00:00", "102"),
            ]
        )
        self.assertEqual(baseline, Decimal("100"))

    def test_invalid_mode_falls_back_to_portfolio_size(self):
        normalize = self.h["_portfolio_chart_mode"]
        self.assertEqual(
            normalize("invalid"),
            "portfolio_size",
        )


if __name__ == "__main__":
    unittest.main()

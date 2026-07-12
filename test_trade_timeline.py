import unittest

import plotly.graph_objects as go

from trade_timeline import (
    add_trade_window_shape,
    clipped_trade_window,
    iso_to_milliseconds,
    trade_window_style,
)


class TradeTimelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.visible_start = iso_to_milliseconds(
            "2026-07-01T00:00:00+00:00"
        )
        self.visible_end = iso_to_milliseconds(
            "2026-07-10T00:00:00+00:00"
        )
        assert self.visible_start is not None
        assert self.visible_end is not None

    def test_closed_trade_is_clipped_to_visible_range(self) -> None:
        trade = {
            "status": "closed",
            "opened_at": "2026-06-28T12:00:00+00:00",
            "closed_at": "2026-07-03T18:00:00+00:00",
        }

        result = clipped_trade_window(
            trade,
            visible_start_ms=self.visible_start,
            visible_end_ms=self.visible_end,
        )

        self.assertEqual(
            result,
            (
                "2026-07-01T00:00:00+00:00",
                "2026-07-03T18:00:00+00:00",
            ),
        )

    def test_trigger_candle_time_has_priority(self) -> None:
        trade = {
            "status": "closed",
            "opened_at": "2026-07-02T00:00:00+00:00",
            "closed_at": "2026-07-06T00:00:00+00:00",
            "trigger_candle_close_time": (
                "2026-07-04T11:59:59+00:00"
            ),
        }

        result = clipped_trade_window(
            trade,
            visible_start_ms=self.visible_start,
            visible_end_ms=self.visible_end,
        )

        self.assertEqual(
            result[1],
            "2026-07-04T11:59:59+00:00",
        )

    def test_open_trade_runs_to_latest_visible_candle(self) -> None:
        trade = {
            "status": "open",
            "opened_at": "2026-07-08T10:00:00+00:00",
        }

        result = clipped_trade_window(
            trade,
            visible_start_ms=self.visible_start,
            visible_end_ms=self.visible_end,
        )

        self.assertEqual(
            result,
            (
                "2026-07-08T10:00:00+00:00",
                "2026-07-10T00:00:00+00:00",
            ),
        )

    def test_trade_outside_range_is_hidden(self) -> None:
        trade = {
            "status": "closed",
            "opened_at": "2026-06-01T00:00:00+00:00",
            "closed_at": "2026-06-02T00:00:00+00:00",
        }

        self.assertIsNone(
            clipped_trade_window(
                trade,
                visible_start_ms=self.visible_start,
                visible_end_ms=self.visible_end,
            )
        )


    def test_plotly_trade_window_uses_valid_axis_references(self) -> None:
        figure = go.Figure()
        style = trade_window_style(
            {"id": "abc", "side": "long"},
            selected_trade_id="abc",
        )

        add_trade_window_shape(
            figure,
            start="2026-07-02T00:00:00+00:00",
            end="2026-07-03T00:00:00+00:00",
            style=style,
        )

        self.assertEqual(len(figure.layout.shapes), 1)
        shape = figure.layout.shapes[0]
        self.assertEqual(shape.xref, "x")
        self.assertEqual(shape.yref, "paper")
        self.assertEqual(shape.y0, 0)
        self.assertEqual(shape.y1, 1)

    def test_selected_window_is_brighter(self) -> None:
        trade = {"id": "abc", "side": "long"}

        normal = trade_window_style(trade)
        selected = trade_window_style(
            trade,
            selected_trade_id="abc",
        )

        self.assertNotEqual(
            normal["fillcolor"],
            selected["fillcolor"],
        )
        self.assertEqual(selected["border_width"], 1)

    def test_short_uses_red_tint(self) -> None:
        style = trade_window_style({"side": "short"})
        self.assertIn("255, 138, 101", style["fillcolor"])


if __name__ == "__main__":
    unittest.main()

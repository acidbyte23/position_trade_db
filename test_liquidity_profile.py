import unittest
from dataclasses import dataclass
from decimal import Decimal

from liquidity_profile import (
    build_order_book_profile,
    build_price_aligned_order_book_profile,
    build_volume_profile,
    chart_profile_domains,
    order_book_display_range,
)


@dataclass
class CandleStub:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass
class BookStub:
    bids: tuple
    asks: tuple
    fetched_at_iso: str = "2026-07-11T12:00:00+00:00"


class LiquidityProfileTests(unittest.TestCase):
    def test_order_book_profile_aggregates_quote_notional(self):
        snapshot = BookStub(
            bids=(
                (Decimal("99"), Decimal("2")),
                (Decimal("98"), Decimal("1")),
            ),
            asks=(
                (Decimal("101"), Decimal("3")),
                (Decimal("102"), Decimal("1")),
            ),
        )

        result = build_order_book_profile(
            snapshot,
            minimum_price=Decimal("95"),
            maximum_price=Decimal("105"),
            bins=10,
        )

        self.assertEqual(
            result["total_bid"],
            Decimal("296"),
        )
        self.assertEqual(
            result["total_ask"],
            Decimal("405"),
        )
        self.assertEqual(
            result["best_bid"],
            Decimal("99"),
        )
        self.assertEqual(
            result["best_ask"],
            Decimal("101"),
        )
        self.assertEqual(
            result["spread"],
            Decimal("2"),
        )


    def test_order_book_display_range_is_symmetric(self):
        snapshot = BookStub(
            bids=(
                (Decimal("99"), Decimal("1")),
                (Decimal("95"), Decimal("1")),
            ),
            asks=(
                (Decimal("101"), Decimal("1")),
                (Decimal("104"), Decimal("1")),
            ),
        )

        low, high = order_book_display_range(
            snapshot,
            padding_fraction=Decimal("0"),
        )
        midpoint = Decimal("100")

        self.assertEqual(
            midpoint - low,
            high - midpoint,
        )
        self.assertEqual(low, Decimal("95"))
        self.assertEqual(high, Decimal("105"))

    def test_chart_profile_domains_make_wider_panel(self):
        candle_domain, profile_domain = chart_profile_domains(30)

        self.assertAlmostEqual(candle_domain[1], 0.68)
        self.assertAlmostEqual(profile_domain[0], 0.70)
        self.assertEqual(profile_domain[1], 1.0)


    def test_price_aligned_book_uses_mark_as_hard_boundary(self):
        snapshot = BookStub(
            bids=(
                (Decimal("99.9"), Decimal("1")),
                (Decimal("98"), Decimal("2")),
            ),
            asks=(
                (Decimal("100.1"), Decimal("1")),
                (Decimal("102"), Decimal("3")),
            ),
        )

        result = build_price_aligned_order_book_profile(
            snapshot,
            minimum_price=Decimal("95"),
            maximum_price=Decimal("105"),
            actual_price=Decimal("100"),
            bins=10,
        )

        split = result["lower_bins"]
        self.assertTrue(
            all(
                center < Decimal("100")
                for center in result["centers"][:split]
            )
        )
        self.assertTrue(
            all(
                center > Decimal("100")
                for center in result["centers"][split:]
            )
        )
        self.assertTrue(
            all(value == 0 for value in result["asks"][:split])
        )
        self.assertTrue(
            all(value == 0 for value in result["bids"][split:])
        )
        self.assertEqual(result["actual_price"], Decimal("100"))
        self.assertGreater(result["total_bid"], 0)
        self.assertGreater(result["total_ask"], 0)

    def test_price_aligned_book_preserves_chart_limits(self):
        snapshot = BookStub(
            bids=((Decimal("99"), Decimal("1")),),
            asks=((Decimal("101"), Decimal("1")),),
        )

        result = build_price_aligned_order_book_profile(
            snapshot,
            minimum_price=Decimal("90"),
            maximum_price=Decimal("110"),
            actual_price=Decimal("100"),
            bins=20,
        )

        self.assertEqual(result["minimum_price"], Decimal("90"))
        self.assertEqual(result["maximum_price"], Decimal("110"))
        self.assertEqual(len(result["centers"]), 20)
        self.assertEqual(len(result["widths"]), 20)

    def test_volume_profile_preserves_total_volume(self):
        candles = [
            CandleStub(
                open=Decimal("100"),
                high=Decimal("102"),
                low=Decimal("99"),
                close=Decimal("101"),
                volume=Decimal("10"),
            ),
            CandleStub(
                open=Decimal("101"),
                high=Decimal("103"),
                low=Decimal("100"),
                close=Decimal("100"),
                volume=Decimal("6"),
            ),
        ]

        result = build_volume_profile(candles, bins=16)

        self.assertAlmostEqual(
            float(result["total_volume"]),
            16.0,
            places=10,
        )
        self.assertGreaterEqual(
            result["poc_price"],
            Decimal("99"),
        )
        self.assertLessEqual(
            result["poc_price"],
            Decimal("103"),
        )
        self.assertLess(
            result["value_area_low"],
            result["value_area_high"],
        )

    def test_volume_profile_rejects_too_few_bins(self):
        candle = CandleStub(
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=Decimal("1"),
        )
        with self.assertRaisesRegex(
            ValueError,
            "bins must be at least 8",
        ):
            build_volume_profile([candle], bins=4)


if __name__ == "__main__":
    unittest.main()

import unittest
from decimal import Decimal

from price_format import format_price, format_price_pair


class PriceFormatTests(unittest.TestCase):
    def test_large_price_is_capped(self) -> None:
        self.assertEqual(
            format_price(Decimal("64306.6200000000")),
            "64,306.62",
        )

    def test_normal_asset_price_has_no_decimal_tail(self) -> None:
        self.assertEqual(
            format_price(Decimal("1.143000833333333333")),
            "1.143001",
        )

    def test_tiny_price_uses_zero_count_notation(self) -> None:
        self.assertEqual(
            format_price(Decimal("0.000000001")),
            "0.0{8}1",
        )
        self.assertEqual(
            format_price(Decimal("0.000000001234")),
            "0.0{8}1.234",
        )

    def test_signed_tiny_price(self) -> None:
        self.assertEqual(
            format_price(Decimal("-0.000000001"), signed=True),
            "-0.0{8}1",
        )
        self.assertEqual(
            format_price(Decimal("0.000000001"), signed=True),
            "+0.0{8}1",
        )

    def test_price_pair(self) -> None:
        self.assertEqual(
            format_price_pair("1.23456789", "0.000000001"),
            "1.234568 / 0.0{8}1",
        )


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any


def _decimal(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("value must be a valid decimal number.") from exc
    if not number.is_finite():
        raise ValueError("value must be finite.")
    return number


def _trim_fixed(number: Decimal, decimal_places: int) -> str:
    quantum = Decimal("1").scaleb(-decimal_places)
    rounded = number.quantize(quantum, rounding=ROUND_HALF_UP)
    text = format(rounded, f",.{decimal_places}f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def format_price(
    value: Any,
    *,
    signed: bool = False,
    tiny_zero_threshold: int = 4,
    tiny_mantissa_decimals: int = 6,
) -> str:
    """
    Format prices without uncontrolled Decimal tails.

    Examples:
        64306.6200000000 -> 64,306.62
        1.1430008333333  -> 1.143001
        0.0012345000     -> 0.0012345
        0.000000001      -> 0.0{8}1

    ``0.0{8}1`` means eight zeros after the decimal point before the first
    significant digit. This remains readable for micro-priced assets without
    falling back to scientific notation.
    """
    number = _decimal(value)
    sign = ""
    if number < 0:
        sign = "-"
    elif signed and number > 0:
        sign = "+"

    absolute = abs(number)
    if absolute == 0:
        return "+0" if signed else "0"

    if absolute >= Decimal("1000"):
        body = _trim_fixed(absolute, 2)
    elif absolute >= Decimal("1"):
        body = _trim_fixed(absolute, 6)
    elif absolute >= Decimal("0.01"):
        body = _trim_fixed(absolute, 8)
    else:
        adjusted = absolute.adjusted()
        leading_zeros = max(0, -adjusted - 1)

        if leading_zeros >= tiny_zero_threshold:
            mantissa = absolute.scaleb(leading_zeros + 1)
            mantissa_text = _trim_fixed(
                mantissa,
                tiny_mantissa_decimals,
            ).replace(",", "")
            body = f"0.0{{{leading_zeros}}}{mantissa_text}"
        else:
            decimal_places = min(
                16,
                max(8, leading_zeros + 8),
            )
            body = _trim_fixed(absolute, decimal_places)

    return sign + body


def format_price_pair(first: Any, second: Any) -> str:
    return f"{format_price(first)} / {format_price(second)}"

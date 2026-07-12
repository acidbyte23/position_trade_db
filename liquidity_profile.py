from __future__ import annotations

from decimal import Decimal
from typing import Any, Iterable


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _price_grid(
    minimum_price: Decimal,
    maximum_price: Decimal,
    bins: int,
) -> tuple[Decimal, list[Decimal]]:
    if bins < 8:
        raise ValueError("bins must be at least 8.")
    if maximum_price <= minimum_price:
        raise ValueError(
            "maximum_price must be greater than minimum_price."
        )

    bin_size = (maximum_price - minimum_price) / Decimal(bins)
    centers = [
        minimum_price
        + (Decimal(index) + Decimal("0.5")) * bin_size
        for index in range(bins)
    ]
    return bin_size, centers


def _bin_index(
    price: Decimal,
    minimum_price: Decimal,
    bin_size: Decimal,
    bins: int,
) -> int:
    index = int((price - minimum_price) / bin_size)
    return max(0, min(bins - 1, index))



def order_book_display_range(
    snapshot: Any,
    *,
    padding_fraction: Decimal | float | str = Decimal("0.03"),
) -> tuple[Decimal, Decimal]:
    """
    Return a symmetric full-depth display range around the book midpoint.

    A live order book usually covers a much narrower price interval than a
    multi-day candle chart. Giving it an independent range allows the depth
    bars to use the full panel height instead of collapsing near spot price.
    """
    padding = _decimal(padding_fraction)
    if padding < 0:
        raise ValueError("padding_fraction cannot be negative.")

    bid_prices = [
        _decimal(price)
        for price, quantity in snapshot.bids
        if _decimal(quantity) > 0
    ]
    ask_prices = [
        _decimal(price)
        for price, quantity in snapshot.asks
        if _decimal(quantity) > 0
    ]

    if not bid_prices or not ask_prices:
        raise ValueError(
            "The order book needs at least one bid and one ask."
        )

    best_bid = max(bid_prices)
    best_ask = min(ask_prices)
    midpoint = (best_bid + best_ask) / Decimal("2")

    lowest_bid = min(bid_prices)
    highest_ask = max(ask_prices)
    half_range = max(
        midpoint - lowest_bid,
        highest_ask - midpoint,
    )

    if half_range <= 0:
        half_range = max(
            abs(midpoint) * Decimal("0.001"),
            Decimal("0.00000001"),
        )

    half_range *= Decimal("1") + padding
    return midpoint - half_range, midpoint + half_range


def chart_profile_domains(
    width_percentage: int | float | Decimal,
    *,
    gap_fraction: Decimal | float | str = Decimal("0.02"),
) -> tuple[list[float], list[float]]:
    """Return non-overlapping candle and right-profile x-axis domains."""
    width = _decimal(width_percentage)
    gap = _decimal(gap_fraction)

    if not Decimal("18") <= width <= Decimal("42"):
        raise ValueError(
            "Profile width must be between 18 and 42 percent."
        )
    if not Decimal("0") <= gap <= Decimal("0.08"):
        raise ValueError("gap_fraction is outside the supported range.")

    profile_start = Decimal("1") - width / Decimal("100")
    candle_end = profile_start - gap
    if candle_end <= 0:
        raise ValueError("Profile width and gap leave no candle area.")

    return (
        [0.0, float(candle_end)],
        [float(profile_start), 1.0],
    )


def build_price_aligned_order_book_profile(
    snapshot: Any,
    *,
    minimum_price: Decimal,
    maximum_price: Decimal,
    bins: int = 64,
    actual_price: Decimal | float | str | None = None,
) -> dict[str, Any]:
    """
    Aggregate bids and asks on the chart's exact price scale.

    The live price is a hard bin boundary:
      - every green bid bin is below the live price;
      - every red ask bin is above the live price.

    The lower and upper halves use separate bin sizes because the market price
    does not have to be in the vertical center of the candle range.
    """
    minimum = _decimal(minimum_price)
    maximum = _decimal(maximum_price)

    if bins < 8:
        raise ValueError("bins must be at least 8.")
    if maximum <= minimum:
        raise ValueError(
            "maximum_price must be greater than minimum_price."
        )

    best_bid = max(
        (_decimal(price) for price, quantity in snapshot.bids
         if _decimal(quantity) > 0),
        default=None,
    )
    best_ask = min(
        (_decimal(price) for price, quantity in snapshot.asks
         if _decimal(quantity) > 0),
        default=None,
    )
    if best_bid is None or best_ask is None:
        raise ValueError(
            "The order book needs at least one bid and one ask."
        )

    midpoint = (best_bid + best_ask) / Decimal("2")
    mark = _decimal(actual_price) if actual_price is not None else midpoint

    # Keep the divider inside the visible chart range without changing that
    # range. In normal market conditions the live price is already inside it.
    epsilon = max(
        (maximum - minimum) / Decimal("1000000"),
        Decimal("0.00000001"),
    )
    mark = min(max(mark, minimum + epsilon), maximum - epsilon)

    lower_bins = bins // 2
    upper_bins = bins - lower_bins
    lower_size = (mark - minimum) / Decimal(lower_bins)
    upper_size = (maximum - mark) / Decimal(upper_bins)

    lower_centers = [
        minimum + (Decimal(index) + Decimal("0.5")) * lower_size
        for index in range(lower_bins)
    ]
    upper_centers = [
        mark + (Decimal(index) + Decimal("0.5")) * upper_size
        for index in range(upper_bins)
    ]
    centers = lower_centers + upper_centers
    widths = (
        [lower_size for _ in range(lower_bins)]
        + [upper_size for _ in range(upper_bins)]
    )

    bids = [Decimal("0") for _ in range(bins)]
    asks = [Decimal("0") for _ in range(bins)]
    visible_bid_levels = 0
    visible_ask_levels = 0

    for price_raw, quantity_raw in snapshot.bids:
        price = _decimal(price_raw)
        quantity = _decimal(quantity_raw)
        if (
            quantity <= 0
            or price < minimum
            or price >= mark
        ):
            continue

        index = int((price - minimum) / lower_size)
        index = max(0, min(lower_bins - 1, index))
        bids[index] += price * quantity
        visible_bid_levels += 1

    for price_raw, quantity_raw in snapshot.asks:
        price = _decimal(price_raw)
        quantity = _decimal(quantity_raw)
        if (
            quantity <= 0
            or price <= mark
            or price > maximum
        ):
            continue

        local_index = int((price - mark) / upper_size)
        local_index = max(0, min(upper_bins - 1, local_index))
        index = lower_bins + local_index
        asks[index] += price * quantity
        visible_ask_levels += 1

    total_bid = sum(bids, Decimal("0"))
    total_ask = sum(asks, Decimal("0"))
    total = total_bid + total_ask
    imbalance_pct = (
        (total_bid - total_ask) / total * Decimal("100")
        if total > 0
        else Decimal("0")
    )

    bid_wall_index = (
        max(range(lower_bins), key=lambda index: bids[index])
        if any(value > 0 for value in bids[:lower_bins])
        else None
    )
    ask_wall_index = (
        max(
            range(lower_bins, bins),
            key=lambda index: asks[index],
        )
        if any(value > 0 for value in asks[lower_bins:])
        else None
    )

    spread = best_ask - best_bid
    spread_bps = (
        spread / midpoint * Decimal("10000")
        if midpoint > 0
        else Decimal("0")
    )

    visible_prices = [
        _decimal(price)
        for price, quantity in (*snapshot.bids, *snapshot.asks)
        if (
            _decimal(quantity) > 0
            and minimum <= _decimal(price) <= maximum
        )
    ]
    visible_depth_span = (
        max(visible_prices) - min(visible_prices)
        if visible_prices
        else Decimal("0")
    )
    chart_span = maximum - minimum
    visible_depth_coverage_pct = (
        visible_depth_span / chart_span * Decimal("100")
        if chart_span > 0
        else Decimal("0")
    )

    return {
        "kind": "price_aligned_order_book",
        "bins": bins,
        "minimum_price": minimum,
        "maximum_price": maximum,
        "actual_price": mark,
        "midpoint": midpoint,
        "lower_bins": lower_bins,
        "upper_bins": upper_bins,
        "centers": centers,
        "widths": widths,
        "bids": bids,
        "asks": asks,
        "total_bid": total_bid,
        "total_ask": total_ask,
        "total": total,
        "imbalance_pct": imbalance_pct,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "spread": spread,
        "spread_bps": spread_bps,
        "bid_wall_price": (
            centers[bid_wall_index]
            if bid_wall_index is not None
            else None
        ),
        "ask_wall_price": (
            centers[ask_wall_index]
            if ask_wall_index is not None
            else None
        ),
        "bid_wall_notional": (
            bids[bid_wall_index]
            if bid_wall_index is not None
            else Decimal("0")
        ),
        "ask_wall_notional": (
            asks[ask_wall_index]
            if ask_wall_index is not None
            else Decimal("0")
        ),
        "maximum_bin_notional": max(
            [Decimal("0")] + bids + asks
        ),
        "visible_bid_levels": visible_bid_levels,
        "visible_ask_levels": visible_ask_levels,
        "visible_depth_coverage_pct": visible_depth_coverage_pct,
        "fetched_at_iso": getattr(snapshot, "fetched_at_iso", None),
    }


def build_order_book_profile(
    snapshot: Any,
    *,
    minimum_price: Decimal,
    maximum_price: Decimal,
    bins: int = 48,
) -> dict[str, Any]:
    """
    Aggregate live order-book levels into quote-notional price bins.

    Bids and asks are measured in quote currency:
        notional = price * quantity
    """
    minimum = _decimal(minimum_price)
    maximum = _decimal(maximum_price)
    bin_size, centers = _price_grid(minimum, maximum, bins)

    bids = [Decimal("0") for _ in range(bins)]
    asks = [Decimal("0") for _ in range(bins)]

    for price_raw, quantity_raw in snapshot.bids:
        price = _decimal(price_raw)
        quantity = _decimal(quantity_raw)
        if quantity <= 0 or not minimum <= price <= maximum:
            continue
        index = _bin_index(price, minimum, bin_size, bins)
        bids[index] += price * quantity

    for price_raw, quantity_raw in snapshot.asks:
        price = _decimal(price_raw)
        quantity = _decimal(quantity_raw)
        if quantity <= 0 or not minimum <= price <= maximum:
            continue
        index = _bin_index(price, minimum, bin_size, bins)
        asks[index] += price * quantity

    total_bid = sum(bids, Decimal("0"))
    total_ask = sum(asks, Decimal("0"))
    total = total_bid + total_ask
    imbalance_pct = (
        (total_bid - total_ask) / total * Decimal("100")
        if total > 0
        else Decimal("0")
    )

    bid_wall_index = (
        max(range(bins), key=lambda index: bids[index])
        if any(value > 0 for value in bids)
        else None
    )
    ask_wall_index = (
        max(range(bins), key=lambda index: asks[index])
        if any(value > 0 for value in asks)
        else None
    )

    best_bid = (
        max((_decimal(price) for price, _ in snapshot.bids), default=None)
    )
    best_ask = (
        min((_decimal(price) for price, _ in snapshot.asks), default=None)
    )
    spread = (
        best_ask - best_bid
        if best_bid is not None and best_ask is not None
        else None
    )
    midpoint = (
        (best_bid + best_ask) / Decimal("2")
        if best_bid is not None and best_ask is not None
        else None
    )
    spread_bps = (
        spread / midpoint * Decimal("10000")
        if spread is not None and midpoint and midpoint > 0
        else None
    )

    maximum_bin_notional = max(
        [Decimal("0")] + bids + asks
    )

    return {
        "kind": "order_book",
        "bins": bins,
        "bin_size": bin_size,
        "centers": centers,
        "bids": bids,
        "asks": asks,
        "total_bid": total_bid,
        "total_ask": total_ask,
        "total": total,
        "imbalance_pct": imbalance_pct,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "spread": spread,
        "spread_bps": spread_bps,
        "bid_wall_price": (
            centers[bid_wall_index]
            if bid_wall_index is not None
            else None
        ),
        "ask_wall_price": (
            centers[ask_wall_index]
            if ask_wall_index is not None
            else None
        ),
        "bid_wall_notional": (
            bids[bid_wall_index]
            if bid_wall_index is not None
            else Decimal("0")
        ),
        "ask_wall_notional": (
            asks[ask_wall_index]
            if ask_wall_index is not None
            else Decimal("0")
        ),
        "maximum_bin_notional": maximum_bin_notional,
        "fetched_at_iso": getattr(snapshot, "fetched_at_iso", None),
    }


def build_volume_profile(
    candles: Iterable[Any],
    *,
    bins: int = 48,
    value_area_fraction: Decimal | float | str = Decimal("0.70"),
) -> dict[str, Any]:
    """
    Estimate a candle-volume profile across price bins.

    Each candle's base volume is distributed evenly across the bins touched by
    its high-low range. Up candles are classified as buy volume and down
    candles as sell volume. This is an approximation, not true aggressor flow.
    """
    candle_list = list(candles)
    if not candle_list:
        raise ValueError("At least one candle is required.")

    value_fraction = _decimal(value_area_fraction)
    if not Decimal("0") < value_fraction <= Decimal("1"):
        raise ValueError(
            "value_area_fraction must be between 0 and 1."
        )

    minimum = min(_decimal(candle.low) for candle in candle_list)
    maximum = max(_decimal(candle.high) for candle in candle_list)

    if maximum <= minimum:
        maximum = minimum + max(
            abs(minimum) * Decimal("0.001"),
            Decimal("0.00000001"),
        )

    bin_size, centers = _price_grid(minimum, maximum, bins)
    buy = [Decimal("0") for _ in range(bins)]
    sell = [Decimal("0") for _ in range(bins)]

    for candle in candle_list:
        low = max(minimum, _decimal(candle.low))
        high = min(maximum, _decimal(candle.high))
        volume = max(Decimal("0"), _decimal(candle.volume))

        first = _bin_index(low, minimum, bin_size, bins)
        last = _bin_index(high, minimum, bin_size, bins)
        touched = max(1, last - first + 1)
        share = volume / Decimal(touched)

        destination = (
            buy
            if _decimal(candle.close) >= _decimal(candle.open)
            else sell
        )
        for index in range(first, last + 1):
            destination[index] += share

    totals = [
        buy[index] + sell[index]
        for index in range(bins)
    ]
    total_volume = sum(totals, Decimal("0"))
    poc_index = max(range(bins), key=lambda index: totals[index])

    target = total_volume * value_fraction
    value_low_index = poc_index
    value_high_index = poc_index
    accumulated = totals[poc_index]

    while (
        accumulated < target
        and (
            value_low_index > 0
            or value_high_index < bins - 1
        )
    ):
        below = (
            totals[value_low_index - 1]
            if value_low_index > 0
            else Decimal("-1")
        )
        above = (
            totals[value_high_index + 1]
            if value_high_index < bins - 1
            else Decimal("-1")
        )

        if above > below:
            value_high_index += 1
            accumulated += totals[value_high_index]
        else:
            value_low_index -= 1
            accumulated += totals[value_low_index]

    local_highs = []
    local_lows = []
    for index in range(1, bins - 1):
        current = totals[index]
        if (
            current >= totals[index - 1]
            and current >= totals[index + 1]
            and current > 0
        ):
            local_highs.append(index)
        if (
            current <= totals[index - 1]
            and current <= totals[index + 1]
            and current > 0
        ):
            local_lows.append(index)

    high_volume_nodes = sorted(
        local_highs,
        key=lambda index: totals[index],
        reverse=True,
    )[:3]
    low_volume_nodes = sorted(
        local_lows,
        key=lambda index: totals[index],
    )[:3]

    buy_total = sum(buy, Decimal("0"))
    sell_total = sum(sell, Decimal("0"))
    directional_delta = buy_total - sell_total

    return {
        "kind": "candle_volume",
        "bins": bins,
        "bin_size": bin_size,
        "centers": centers,
        "buy": buy,
        "sell": sell,
        "totals": totals,
        "total_volume": total_volume,
        "buy_total": buy_total,
        "sell_total": sell_total,
        "directional_delta": directional_delta,
        "poc_index": poc_index,
        "poc_price": centers[poc_index],
        "value_low_index": value_low_index,
        "value_high_index": value_high_index,
        "value_area_low": (
            minimum + Decimal(value_low_index) * bin_size
        ),
        "value_area_high": (
            minimum
            + Decimal(value_high_index + 1) * bin_size
        ),
        "high_volume_node_prices": [
            centers[index]
            for index in high_volume_nodes
        ],
        "low_volume_node_prices": [
            centers[index]
            for index in low_volume_nodes
        ],
        "maximum_bin_volume": max(
            [Decimal("0")] + totals
        ),
    }

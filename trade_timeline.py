from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def iso_to_milliseconds(value: str | None) -> int | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def milliseconds_to_iso(value: int) -> str:
    return datetime.fromtimestamp(
        value / 1000,
        timezone.utc,
    ).isoformat()


def clipped_trade_window(
    trade: dict[str, Any],
    *,
    visible_start_ms: int,
    visible_end_ms: int,
) -> tuple[str, str] | None:
    """
    Return the visible part of a trade's active time interval.

    Closed trade:
        opened_at -> trigger candle close / closed_at

    Open trade:
        opened_at -> newest visible candle

    The result is clipped to the loaded candle range so Plotly shapes cannot
    expand or reset the chart's time axis.
    """
    if visible_end_ms <= visible_start_ms:
        raise ValueError(
            "visible_end_ms must be greater than visible_start_ms."
        )

    opened_ms = iso_to_milliseconds(trade.get("opened_at"))
    if opened_ms is None:
        return None

    status = str(trade.get("status", "open")).lower()
    if status == "closed":
        closed_value = (
            trade.get("trigger_candle_close_time")
            or trade.get("closed_at")
        )
        ended_ms = iso_to_milliseconds(closed_value)
        if ended_ms is None:
            return None
    else:
        ended_ms = visible_end_ms

    if ended_ms <= opened_ms:
        return None

    clipped_start = max(opened_ms, visible_start_ms)
    clipped_end = min(ended_ms, visible_end_ms)

    if clipped_end <= clipped_start:
        return None

    return (
        milliseconds_to_iso(clipped_start),
        milliseconds_to_iso(clipped_end),
    )


def trade_window_style(
    trade: dict[str, Any],
    *,
    selected_trade_id: str | None = None,
) -> dict[str, Any]:
    """Return a restrained background style for a trade-duration region."""
    side = str(trade.get("side", "long")).lower()
    selected = (
        selected_trade_id is not None
        and trade.get("id") == selected_trade_id
    )

    if side == "short":
        fillcolor = (
            "rgba(255, 138, 101, 0.105)"
            if selected
            else "rgba(255, 138, 101, 0.055)"
        )
        border = "rgba(255, 138, 101, 0.45)"
    else:
        fillcolor = (
            "rgba(0, 230, 118, 0.105)"
            if selected
            else "rgba(0, 230, 118, 0.055)"
        )
        border = "rgba(0, 230, 118, 0.45)"

    return {
        "fillcolor": fillcolor,
        "border_color": border,
        "border_width": 1 if selected else 0,
    }


def add_trade_window_shape(
    figure: Any,
    *,
    start: str,
    end: str,
    style: dict[str, Any],
) -> None:
    """
    Add a full-height trade-duration rectangle to the candle x-axis.

    Plotly's ``add_vrect`` automatically appends ``" domain"`` to its y-axis
    reference. Passing an already-qualified ref such as ``"y domain"`` then
    produces the invalid value ``"y domain domain"``. Using ``add_shape``
    directly avoids that transformation.

    ``xref="x"`` keeps the rectangle horizontally inside the candle time axis.
    ``yref="paper"`` spans the complete plot height without affecting price
    autorange.
    """
    figure.add_shape(
        type="rect",
        x0=start,
        x1=end,
        xref="x",
        y0=0,
        y1=1,
        yref="paper",
        fillcolor=style["fillcolor"],
        opacity=1,
        line=dict(
            color=style["border_color"],
            width=style["border_width"],
            dash="dot",
        ),
        layer="below",
    )

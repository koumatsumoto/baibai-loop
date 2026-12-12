"""固定された価格系列の騰落。取得・基準日選択は呼出し側が所有する。"""

from __future__ import annotations

from collections.abc import Sequence
from math import isfinite


def price_return(start: float | None, end: float | None) -> float | None:
    """Return on the two supplied endpoints; do not seek another day."""
    if (
        start is None
        or end is None
        or not all(isfinite(price) and price > 0 for price in (start, end))
    ):
        return None
    value = end / start - 1
    return value if isfinite(value) else None


def trailing_return(prices: Sequence[float], window_bars: int) -> float | None:
    if len(prices) < window_bars + 1:
        return None
    return price_return(prices[-(window_bars + 1)], prices[-1])

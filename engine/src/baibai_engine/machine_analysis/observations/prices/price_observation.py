"""Small, pure inputs shared by absolute price paths and exact-endpoint comparisons."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from math import isfinite
from typing import Literal

from baibai_engine.machine_analysis.observations.prices.price_models import (
    jquants_has_zero_activity,
)

PriceDayState = Literal["priced", "no_trade", "mixed", "invalid"]
PRICE_PATH_DIFFERENCES = (1, 20, 60, 252)


@dataclass(frozen=True, slots=True)
class PriceComparisonPair:
    observation_ref: str
    start_date: date
    end_date: date
    start_price: float
    end_price: float


@dataclass(frozen=True, slots=True)
class PriceCalendar:
    as_of: date
    expected_price_date: date | None
    windows: Mapping[int, tuple[date, ...] | None]
    trading_dates: tuple[date, ...]


def price_calendar(calendar: Mapping[date, bool], *, as_of: date) -> PriceCalendar:
    """Resolve each window independently; an unknown civil day cannot shorten a window."""
    dates = tuple(sorted(day for day, business in calendar.items() if business and day <= as_of))
    expected = dates[-1] if dates and as_of in calendar else None
    if expected is not None and not _continuous(calendar, expected, as_of):
        expected = None
    windows: dict[int, tuple[date, ...] | None] = {}
    for differences in PRICE_PATH_DIFFERENCES:
        window = dates[-(differences + 1) :]
        windows[differences] = (
            window
            if expected is not None
            and len(window) == differences + 1
            and _continuous(calendar, window[0], as_of)
            else None
        )
    # Short histories retain their latest date for momentum's diagnostic. A
    # gap in the required long window must not erase the independent short ones.
    trading_dates = (
        dates if expected is not None and (len(dates) < 253 or windows[252] is not None) else ()
    )
    return PriceCalendar(as_of, expected, windows, trading_dates)


def classify_price_day(values: Sequence[float | None]) -> PriceDayState:
    """Classify saved O/H/L/C/Vo/Va, not the reason for a day without executions.

    J-Quants returns all six null for no executions, including a full-day suspension.
    An explicit raw Vo or Va of zero is anomalous, not a no-trade observation.
    A partial null row cannot establish no trade either.
    """
    if len(values) != 6:
        raise ValueError("price day classification requires O/H/L/C/Vo/Va")
    if all(value is None for value in values):
        return "no_trade"
    if jquants_has_zero_activity(volume=values[4], turnover_value=values[5]):
        return "invalid"
    if any(value is None for value in values):
        return "mixed"
    present = [value for value in values if value is not None]
    open_price, high, low, close, volume, turnover = present
    if (
        any(not isfinite(value) for value in present)
        or not (0 < low <= open_price <= high and low <= close <= high)
        or volume < 0
        or turnover < 0
    ):
        return "invalid"
    return "priced"


def _continuous(calendar: Mapping[date, bool], start: date, end: date) -> bool:
    return sum(start <= day <= end for day in calendar) == (end - start).days + 1

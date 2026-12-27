"""Pure price and action values; no adjustment calculations or acquisition."""

from __future__ import annotations

from dataclasses import dataclass as stdlib_dataclass
from datetime import date
from math import isfinite

from pydantic import ConfigDict, field_validator
from pydantic.dataclasses import dataclass

from baibai_engine.machine_analysis.observations.scalars import JpTicker, ObservedFloat
from baibai_engine.machine_analysis.observations.scalars import validate_finite as validate_finite

MODEL_CONFIG = ConfigDict(strict=True, arbitrary_types_allowed=False)


@stdlib_dataclass(frozen=True, slots=True)
class PriceBar:
    traded_at: date
    price: float
    turnover_value: float | None


def jquants_has_zero_activity(*, volume: object, turnover_value: object) -> bool:
    """Raw Vo/Va are never zero; the provider reports all six fields null for no trade."""
    return volume == 0 or turnover_value == 0


def jquants_positive_number(value: object) -> int | float | None:
    """A numeric raw price or amount, not a string or inferred zero."""
    if type(value) is int and value > 0:
        return value
    if type(value) is float and isfinite(value) and value > 0:
        return value
    return None


def jquants_session_range(
    close: float, *, low: object, high: object
) -> tuple[int | float, int | float] | None:
    """Use the raw low/high as a pair only if both agree with this close."""
    lower = jquants_positive_number(low)
    upper = jquants_positive_number(high)
    if lower is None or upper is None or not lower <= close <= upper:
        return None
    return lower, upper


def close_conflicts_with_jquants_row(
    close: float, *, high: object, low: object, volume: object, turnover_value: object
) -> bool:
    """A positive raw close needs no contradictory bound or zero execution evidence.

    Missing fields cannot contradict the independently observed close. An
    adjusted quantity is not raw Vo and must not be passed to this check.
    """
    if not isfinite(close) or close <= 0:
        return False
    return (
        jquants_has_zero_activity(volume=volume, turnover_value=turnover_value)
        or (isinstance(high, int | float) and 0 < high < close)
        or (isinstance(low, int | float) and isfinite(low) and low > close)
    )


@dataclass(frozen=True, slots=True, config=MODEL_CONFIG)
class JQuantsDailyBar:
    ticker: JpTicker
    traded_at: date
    close: ObservedFloat
    turnover_value: ObservedFloat | None
    # Traded shares. Separate from `turnover_value` because a balance expressed in
    # shares (margin interest) can only be turned into days of trading by a share
    # count; dividing yen turnover by the close would substitute the close for the
    # day's average price.
    volume: ObservedFloat | None = None
    adjustment_factor: ObservedFloat | None = None
    ex_right_type: str | None = None


@dataclass(frozen=True, slots=True, config=MODEL_CONFIG)
class JQuantsAdjustmentFactorEvent:
    """Corporate-action factor whose existence does not depend on a traded close.

    An ex-rights row can legitimately have no close while trading is suspended.  Price
    bars require a close, but adjustment calculations require the independent event.
    Keeping the two records separate prevents a missing price from deleting the action.
    """

    ticker: JpTicker
    traded_at: date
    # A reported action may have no usable ratio; never substitute a unit factor.
    adjustment_factor: ObservedFloat | None
    ex_right_type: str | None = None

    @field_validator("adjustment_factor")
    @classmethod
    def _positive_adjustment_factor(cls, value: float | None) -> float | None:
        if value is not None and value <= 0:
            raise ValueError("adjustment_factor must be positive")
        return value

"""Same-session market conditions and traded-value activity, not candidate scores."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from itertools import pairwise
from math import fsum, isfinite
from statistics import median, median_high, median_low
from sys import float_info

from baibai_engine.machine_analysis.observations.prices.price_observation import PriceCalendar

_MAX_FINITE_RETURN = int(float_info.max)

ETF_PRICE_BENCHMARKS = {"1321": "nikkei225_etf_proxy", "1306": "topix_etf_proxy"}


@dataclass(frozen=True, slots=True)
class _WindowReturns:
    valid_count: int | None
    daily: list[Fraction] | None


class MarketConditions:
    """Both ETF series belong to this generation's calendar, not to individual issuers."""

    def __init__(
        self, *, benchmark_prices: Mapping[str, Mapping[date, float]], calendar: PriceCalendar
    ) -> None:
        self._window = calendar.windows[60]
        self._benchmarks = {
            ticker: _returns(benchmark_prices.get(ticker, {}), self._window)
            for ticker in ETF_PRICE_BENCHMARKS
        }

    def observe(
        self, *, prices: Mapping[date, float], turnover: Mapping[date, float | None]
    ) -> dict[str, object]:
        window = self._window
        own = _returns(prices, window)
        return {
            "window_basis": "common_trading_calendar",
            "calendar_differences": 60,
            "window_start_date": None if window is None else window[0].isoformat(),
            "window_end_date": None if window is None else window[-1].isoformat(),
            "price_basis": "price_adjusted_close_not_total_return",
            "benchmarks": {
                ticker: {
                    "benchmark_kind": kind,
                    **_conditioned(own, self._benchmarks[ticker], turnover, window),
                }
                for ticker, kind in ETF_PRICE_BENCHMARKS.items()
            },
        }


def _conditioned(
    own: _WindowReturns,
    benchmark: _WindowReturns,
    turnover: Mapping[date, float | None],
    window: tuple[date, ...] | None,
) -> dict[str, object]:
    benchmark_reason = (
        "insufficient_calendar"
        if window is None
        else "incomplete_benchmark_price_window"
        if benchmark.valid_count != len(window)
        else "nonfinite_benchmark_return"
        if benchmark.daily is None
        else None
    )
    reason = (
        "insufficient_calendar"
        if window is None
        else "incomplete_price_window"
        if own.valid_count != len(window) or benchmark.valid_count != len(window)
        else "nonfinite_return"
        if own.daily is None or benchmark.daily is None
        else None
    )
    pairs = None
    if own.daily is not None and benchmark.daily is not None:
        pairs = list(zip(own.daily, benchmark.daily, strict=True))
    return {
        "status": "unavailable" if reason is not None else "available",
        "unavailable_reason": reason,
        "own_valid_close_count": own.valid_count,
        "benchmark_valid_close_count": benchmark.valid_count,
        "up": None if pairs is None else _condition([pair for pair in pairs if pair[1] > 0]),
        "down": None if pairs is None else _condition([pair for pair in pairs if pair[1] < 0]),
        "flat_market_days": None if pairs is None else sum(value == 0 for _, value in pairs),
        "turnover": _market_turnover(
            turnover,
            window=window,
            benchmark_returns=benchmark.daily,
            reason=benchmark_reason,
        ),
        "down_own_direction_turnover": _down_own_turnover(
            turnover, window=window, pairs=pairs, reason=reason
        ),
    }


def _returns(prices: Mapping[date, float], window: tuple[date, ...] | None) -> _WindowReturns:
    if window is None:
        return _WindowReturns(None, None)
    closes = [_valid(prices.get(day), positive=True) for day in window]
    # Skipping a missing session would silently turn two days into one daily return.
    count = sum(value is not None for value in closes)
    if count != len(window):
        return _WindowReturns(count, None)
    # Preserve the observed decimal quotes through averaging: opposite moves must
    # cancel even when their separate daily ratios have no finite decimal form.
    quotes = (Fraction(Decimal(str(value))) for value in closes if value is not None)
    values = [(b - a) / a for a, b in pairwise(quotes)]
    return _WindowReturns(
        count, values if all(value <= _MAX_FINITE_RETURN for value in values) else None
    )


def _market_turnover(
    turnover: Mapping[date, float | None],
    *,
    window: tuple[date, ...] | None,
    benchmark_returns: list[Fraction] | None,
    reason: str | None,
) -> dict[str, object]:
    result: dict[str, object] = {
        "basis": "traded_value_yen_not_share_volume",
        "window_basis": "return_end_dates_in_common_trading_window",
        "market_direction_status": "unavailable" if reason is not None else "available",
        "market_direction_unavailable_reason": reason,
        "up": None,
        "down": None,
        "flat_market_days": None,
    }
    if reason is not None:
        return result
    assert window is not None
    assert benchmark_returns is not None
    # Own closes do not determine market direction or validate an observed yen value.
    pairs = list(zip(window[1:], benchmark_returns, strict=True))
    return {
        **result,
        "up": _turnover_condition([turnover.get(day) for day, value in pairs if value > 0]),
        "down": _turnover_condition([turnover.get(day) for day, value in pairs if value < 0]),
        "flat_market_days": sum(value == 0 for value in benchmark_returns),
    }


def _turnover_condition(values: list[float | None]) -> dict[str, object]:
    valid = [checked for value in values if (checked := _valid(value, positive=False)) is not None]
    reason = (
        "no_condition_days"
        if not values
        else "missing_or_invalid_turnover"
        if len(valid) != len(values)
        else None
    )
    complete = reason is None
    return {
        "days": len(values),
        "valid_turnover_days": len(valid),
        "mean_yen": _mean(valid) if complete else None,
        "median_yen": _mean([median_low(valid), median_high(valid)]) if complete else None,
        "status": "available" if complete else "unavailable",
        "unavailable_reason": reason,
    }


def _down_own_turnover(
    turnover: Mapping[date, float | None],
    *,
    window: tuple[date, ...] | None,
    pairs: list[tuple[Fraction, Fraction]] | None,
    reason: str | None,
) -> dict[str, object]:
    result: dict[str, object] = {
        "basis": "traded_value_yen_not_share_volume",
        "window_basis": "return_end_dates_in_common_trading_window",
        "direction_status": "unavailable" if reason is not None else "available",
        "direction_unavailable_reason": reason,
        "own_up": None,
        "own_nonpositive": None,
    }
    if reason is not None:
        return result
    assert window is not None
    assert pairs is not None
    groups: dict[str, list[float | None]] = {"own_up": [], "own_nonpositive": []}
    for day, (own, benchmark) in zip(window[1:], pairs, strict=True):
        if benchmark < 0:
            groups["own_up" if own > 0 else "own_nonpositive"].append(turnover.get(day))
    return {**result, **{name: _turnover_condition(values) for name, values in groups.items()}}


def _condition(pairs: list[tuple[Fraction, Fraction]]) -> dict[str, object]:
    days = len(pairs)
    own_sum = sum((own for own, _ in pairs), Fraction())
    benchmark_sum = sum((benchmark for _, benchmark in pairs), Fraction())
    return {
        "days": days,
        "own_up_days": sum(own > 0 for own, _ in pairs),
        "outperform_days": sum(own > benchmark for own, benchmark in pairs),
        "own_mean_return": float(own_sum / days) if days else None,
        "benchmark_mean_return": float(benchmark_sum / days) if days else None,
        "mean_excess_return": float((own_sum - benchmark_sum) / days) if days else None,
    }


def turnover_activity(
    *,
    turnover: Mapping[date, float | None],
    calendar: PriceCalendar,
) -> dict[str, object]:
    """Use yen traded value as observed, never close-times-volume or inferred share volume."""
    window = calendar.windows[20]
    current_day = calendar.expected_price_date
    current = _valid(None if current_day is None else turnover.get(current_day), positive=False)
    previous = [
        _valid(turnover.get(day), positive=False) for day in (() if window is None else window[:-1])
    ]
    valid = [value for value in previous if value is not None]
    complete = window is not None and len(valid) == 20
    average = _mean(valid) if complete else None
    reason = (
        "insufficient_calendar"
        if window is None
        else "incomplete_turnover_window"
        if not complete
        else "missing_current_turnover"
        if current is None
        else "zero_prior_mean"
        if average == 0
        else None
    )
    ratio = None if reason is not None or average is None or current is None else current / average
    if ratio is not None and not isfinite(ratio):
        ratio, reason = None, "nonfinite_ratio"
    return {
        "basis": "traded_value_yen_not_share_volume",
        "window_basis": "prior_20_common_trading_sessions_excluding_current",
        "current_date": None if current_day is None else current_day.isoformat(),
        "current_yen": current,
        "prior_start_date": None if window is None else window[0].isoformat(),
        "prior_end_date": None if window is None else window[-2].isoformat(),
        "prior_valid_days": len(valid) if window is not None else None,
        "prior_mean_yen": average,
        "prior_median_yen": median(valid) if complete else None,
        "prior_min_yen": min(valid) if complete else None,
        "current_to_prior_mean_ratio": ratio,
        "status": "available" if reason is None else "unavailable",
        "unavailable_reason": reason,
    }


def _valid(value: float | None, *, positive: bool) -> float | None:
    if value is None or not isfinite(value) or (value <= 0 if positive else value < 0):
        return None
    return value


def _mean(values: list[float]) -> float:
    return fsum(value / len(values) for value in values)

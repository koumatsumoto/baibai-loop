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


class _Direction:
    def __init__(self, sessions: list[tuple[int, date, Fraction]]) -> None:
        self.sessions = tuple(sessions)
        self.total = sum((value for _, _, value in sessions), Fraction())

    def comparison(self, own: list[Fraction]) -> dict[str, object]:
        days = len(self.sessions)
        own_sum = sum((own[i] for i, _, _ in self.sessions), Fraction())
        return {
            "days": days,
            "own_up_days": sum(own[i] > 0 for i, _, _ in self.sessions),
            "outperform_days": sum(own[i] > market for i, _, market in self.sessions),
            "own_mean_return": float(own_sum / days) if days else None,
            "benchmark_mean_return": float(self.total / days) if days else None,
            "mean_excess_return": float((own_sum - self.total) / days) if days else None,
        }

    def activity(self, turnover: Mapping[date, float | None]) -> dict[str, object]:
        return _turnover_condition([turnover.get(day) for _, day, _ in self.sessions])


class _Benchmark:
    """Only the ETF determines the return dates and their direction, even without own prices."""

    def __init__(self, prices: Mapping[date, float], window: tuple[date, ...] | None) -> None:
        returns = _returns(prices, window)
        self.window = window
        self.valid_count = returns.valid_count
        self.reason = (
            "insufficient_calendar"
            if window is None
            else "incomplete_benchmark_price_window"
            if returns.valid_count != len(window)
            else "nonfinite_benchmark_return"
            if returns.daily is None
            else None
        )
        up, down = [], []
        self.flat = 0
        if window is not None and returns.daily is not None:
            for i, (day, value) in enumerate(zip(window[1:], returns.daily, strict=True)):
                if value > 0:
                    up.append((i, day, value))
                elif value < 0:
                    down.append((i, day, value))
                else:
                    self.flat += 1
        self.up = _Direction(up)
        self.down = _Direction(down)

    def observe(
        self, own: _WindowReturns, turnover: Mapping[date, float | None]
    ) -> dict[str, object]:
        reason = (
            "insufficient_calendar"
            if self.window is None
            else "incomplete_price_window"
            if self.valid_count != len(self.window) or own.valid_count != len(self.window)
            else "nonfinite_return"
            if own.daily is None or self.reason is not None
            else None
        )
        daily = own.daily if reason is None else None
        rising: list[float | None] = []
        other: list[float | None] = []
        if daily is not None:
            for i, day, _ in self.down.sessions:
                group = rising if daily[i] > 0 else other
                group.append(turnover.get(day))
        return {
            "status": "unavailable" if reason is not None else "available",
            "unavailable_reason": reason,
            "own_valid_close_count": own.valid_count,
            "benchmark_valid_close_count": self.valid_count,
            "up": self.up.comparison(daily) if daily is not None else None,
            "down": self.down.comparison(daily) if daily is not None else None,
            "flat_market_days": self.flat if daily is not None else None,
            "turnover": {
                "basis": "traded_value_yen_not_share_volume",
                "window_basis": "return_end_dates_in_common_trading_window",
                "market_direction_status": "unavailable" if self.reason else "available",
                "market_direction_unavailable_reason": self.reason,
                "up": self.up.activity(turnover) if self.reason is None else None,
                "down": self.down.activity(turnover) if self.reason is None else None,
                "flat_market_days": self.flat if self.reason is None else None,
            },
            "down_own_direction_turnover": {
                "basis": "traded_value_yen_not_share_volume",
                "window_basis": "return_end_dates_in_common_trading_window",
                "direction_status": "unavailable" if reason is not None else "available",
                "direction_unavailable_reason": reason,
                "own_up": _turnover_condition(rising) if daily is not None else None,
                "own_nonpositive": _turnover_condition(other) if daily is not None else None,
            },
        }


class MarketConditions:
    """Both ETF series belong to this generation's calendar, not to individual issuers."""

    def __init__(
        self, *, benchmark_prices: Mapping[str, Mapping[date, float]], calendar: PriceCalendar
    ) -> None:
        self._window = calendar.windows[60]
        self._benchmarks = {
            ticker: _Benchmark(benchmark_prices.get(ticker, {}), self._window)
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
                    **self._benchmarks[ticker].observe(own, turnover),
                }
                for ticker, kind in ETF_PRICE_BENCHMARKS.items()
            },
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

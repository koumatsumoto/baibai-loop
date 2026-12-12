"""Common-calendar price observations and their coverage, without I/O."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from math import isfinite

from baibai_engine.machine_analysis.models.technical_analysis.path_statistics import (
    close_path_statistics,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.observations.prices.price_observation import (
    PriceCalendar,
    PriceComparisonPair,
    PriceDayState,
)

PRICE_PATH_REVISION = "common-calendar-observed-close-path-v5"
_STATES = ("priced", "no_trade", "absent", "mixed", "invalid")


@dataclass(frozen=True, slots=True)
class PricePath:
    payload: dict[str, object]
    comparison_pairs: tuple[PriceComparisonPair, ...]


def observe_price_path(
    bars: Sequence[PriceBar],
    *,
    calendar: PriceCalendar,
    day_states: Mapping[date, PriceDayState],
    include_yen_turnover: bool = True,
) -> PricePath:
    """Use observed prices inside fixed calendar windows, never an old current price.

    Internal holes do not remove an observed endpoint return or peak. Coverage
    records which dates remain unknown; an observed peak is not a missing day's price.
    """
    statistics_days = {day for n in (20, 60) for day in (calendar.windows.get(n) or ())}
    observed_rows: dict[date, PriceBar] = {}
    retained = {}
    for bar in bars:
        if bar.traded_at <= calendar.as_of and isfinite(bar.price) and bar.price > 0:
            retained[bar.traded_at] = bar.price
        if bar.traded_at in statistics_days:
            observed_rows[bar.traded_at] = bar
    # An observed close can be usable even when other daily fields are incomplete.
    statistics_bars = {
        day: bar
        for day, bar in observed_rows.items()
        if day in retained and day_states.get(day) in ("priced", "mixed", "invalid")
    }
    prices = {day: value for day, value in retained.items() if day_states.get(day) == "priced"}
    expected = calendar.expected_price_date
    current = None if expected is None else prices.get(expected)
    current_state = None if expected is None else _state(expected, day_states, prices)
    has_no_trade = current_state == "no_trade"
    latest = max(retained, default=None)
    observations: dict[str, object] = {}
    pairs: list[PriceComparisonPair] = []
    for differences, window in calendar.windows.items():
        ref = f"R{differences}" if differences in (1, 20) else f"G{differences}"
        coverage, window_no_trade = _coverage(window, day_states=day_states, prices=prices)
        has_no_trade |= window_no_trade
        item: dict[str, object] = {
            "kind": "endpoint_return" if ref.startswith("R") else "observed_peak_to_current",
            "calendar_differences": differences,
            "window_start_date": None if window is None else window[0].isoformat(),
            "window_end_date": None if window is None else window[-1].isoformat(),
            "coverage": coverage,
        }
        start_date = None if window is None else window[0]
        start_price = None if start_date is None else prices.get(start_date)
        reason = (
            "insufficient_calendar"
            if window is None
            else "missing_current_price"
            if current is None
            else None
        )
        if ref.startswith("G"):
            observed = (
                [] if window is None else [(day, prices[day]) for day in window if day in prices]
            )
            peak = max(observed, key=lambda row: (row[1], row[0]), default=None)
            item.update(
                observed_peak_date=None if peak is None else peak[0].isoformat(),
                observed_peak_price=None if peak is None else peak[1],
                window_start_price=start_price,
                window_return=_return(start_price, current) if window is not None else None,
                window_return_unavailable_reason=reason
                or ("missing_window_start_price" if start_price is None else None),
            )
            start_date, start_price = (None, None) if peak is None else peak
            if reason is None and not any(day != expected for day, _ in observed):
                reason = "no_past_price"
        elif reason is None and start_price is None:
            reason = "missing_start_price"
        value = None if reason is not None else _return(start_price, current)
        item.update(
            comparison_start_date=None if start_date is None else start_date.isoformat(),
            comparison_end_date=None if expected is None else expected.isoformat(),
            comparison_start_price=start_price,
            comparison_end_price=current,
            value=value,
            unavailable_reason=reason,
        )
        if differences in (20, 60):
            item["path_statistics"] = close_path_statistics(
                statistics_bars,
                window=window,
                recovery_only=differences == 20,
                include_yen_turnover=include_yen_turnover,
            )
        observations[ref] = item
        if value is not None:
            assert start_date is not None
            assert expected is not None
            assert start_price is not None
            assert current is not None
            pairs.append(PriceComparisonPair(ref, start_date, expected, start_price, current))
    return PricePath(
        payload={
            "calculation_revision": PRICE_PATH_REVISION,
            "as_of": calendar.as_of.isoformat(),
            "price_basis": "price_adjusted_close",
            "adjustment_as_of": calendar.as_of.isoformat(),
            "row_state_basis": "canonical_daily_ohlcv_all_six",
            "no_trade_reason": (
                "no_executions_ordinary_no_trade_or_full_day_suspension_unresolved"
                if has_no_trade
                else None
            ),
            "read_semantics": "retained_prices_at_date_cutoff_not_original_publication_vintage",
            "expected_price_date": None if expected is None else expected.isoformat(),
            "latest_observed_price_date": None if latest is None else latest.isoformat(),
            "current_price": current,
            "current_row_state": current_state,
            "freshness": "unknown_calendar"
            if expected is None
            else "current"
            if current is not None
            else "missing_expected_close",
            "observations": observations,
        },
        comparison_pairs=tuple(pairs),
    )


def _return(start: float | None, end: float | None) -> float | None:
    return None if start is None or end is None else end / start - 1


def _state(
    day: date, day_states: Mapping[date, PriceDayState], prices: Mapping[date, float]
) -> str:
    state = day_states.get(day, "absent")
    return "invalid" if state == "priced" and day not in prices else state


def _coverage(
    window: tuple[date, ...] | None,
    *,
    day_states: Mapping[date, PriceDayState],
    prices: Mapping[date, float],
) -> tuple[dict[str, object], bool]:
    if window is None:
        return {"calendar_status": "unavailable", "row_counts": None, "complete": False}, False
    # prices には約定のある有効な終値しか入らない。日付の列挙は欠測側だけでよい。
    unpriced: dict[str, list[str]] = {}
    for day in window:
        if day not in prices:
            state = _state(day, day_states, prices)
            unpriced.setdefault(state, []).append(day.isoformat())
    counts = {state: len(unpriced.get(state, ())) for state in _STATES}
    counts["priced"] = len(window) - sum(counts.values())
    return {
        "calendar_status": "available",
        "expected_dates": len(window),
        "row_counts": counts,
        "unpriced_dates": {state: unpriced[state] for state in _STATES[1:] if state in unpriced},
        "complete": not any(counts[state] for state in ("absent", "mixed", "invalid")),
    }, bool(counts["no_trade"])

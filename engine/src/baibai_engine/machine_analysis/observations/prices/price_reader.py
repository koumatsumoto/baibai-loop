"""Read exact closing marks, latest observed sessions, and retained action events."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from datetime import date
from itertools import batched, chain
from pathlib import Path
from typing import Any

from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
    JQuantsDailyBar,
    close_conflicts_with_jquants_row,
    jquants_positive_number,
    jquants_session_range,
)
from baibai_engine.storage.sqlite.source_cache.convert import optional_float
from baibai_engine.storage.sqlite.source_cache.coverage import range_covered, uncovered_days
from baibai_engine.storage.sqlite.source_cache.schema import connect_current

_MARK_COLUMNS = (
    "b.ticker, b.traded_at, b.close, b.turnover_value, b.volume, "
    "b.adjustment_factor, b.ex_right_type, b.high, b.low"
)


@dataclass(frozen=True, slots=True)
class RetainedJQuantsSession:
    """A research-only closing mark and independently usable raw session fields."""

    bar: JQuantsDailyBar
    open_price: int | float | None
    session_range: tuple[int | float, int | float] | None


def read_adjustment_factor_bars(
    sqlite_path: Path, start: date, end: date
) -> list[JQuantsAdjustmentFactorEvent] | None:
    """Read price-adjustment events over an accepted range, including rows without a close."""
    if not sqlite_path.exists():
        return None
    conn = connect_current(sqlite_path)
    if conn is None:
        return None
    try:
        conn.execute("BEGIN")
        if not range_covered(conn, "jquants_daily_bars", start, end):
            return None
        rows = conn.execute(
            "SELECT ticker, traded_at, adjustment_factor, ex_right_type "
            "FROM jquants_daily_bars WHERE traded_at BETWEEN ? AND ? "
            "AND (adjustment_factor != 1.0 OR ex_right_type IS NOT NULL) "
            "ORDER BY ticker, traded_at",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
    finally:
        conn.close()
    return _adjustment_events_from_rows(rows)


def _adjustment_events_from_rows(
    rows: Iterable[tuple[Any, ...]],
) -> list[JQuantsAdjustmentFactorEvent]:
    """Decode the same action rows for full-range and single-ticker readers."""
    events: list[JQuantsAdjustmentFactorEvent] = []
    for ticker, traded_at, adjustment_factor, ex_right_type in rows:
        if traded_at is None:
            continue
        try:
            events.append(
                JQuantsAdjustmentFactorEvent(
                    ticker=str(ticker),
                    traded_at=date.fromisoformat(traded_at),
                    adjustment_factor=None
                    if adjustment_factor is None
                    else float(adjustment_factor),
                    ex_right_type=ex_right_type,
                )
            )
        except (TypeError, ValueError) as exc:
            raise JQuantsProviderError(
                f"corrupt adjustment factor row for {ticker} on {traded_at}: {exc}"
            ) from exc
    return events


def read_ticker_bars(
    conn: sqlite3.Connection, marks_by_session: Mapping[date, Set[str]]
) -> list[JQuantsDailyBar] | None:
    """Read exact closing marks; an empty set still requires that session's receipt."""
    if not marks_by_session:
        return []
    if uncovered_days(conn, "jquants_daily_bars", marks_by_session):
        return None
    pairs = sorted(
        (ticker, day.isoformat()) for day, tickers in marks_by_session.items() for ticker in tickers
    )
    bars: list[JQuantsDailyBar] = []
    # Bound the two parameters per key below SQLite's traditional 999-variable limit.
    for batch in batched(pairs, 400, strict=False):
        placeholders = ", ".join("(?, ?)" for _ in batch)
        rows = conn.execute(
            f"WITH marks(ticker, traded_at) AS (VALUES {placeholders}) "  # nosec B608
            f"SELECT {_MARK_COLUMNS} FROM marks "
            "JOIN jquants_daily_bars b USING (ticker, traded_at) ORDER BY b.ticker, b.traded_at",
            tuple(chain.from_iterable(batch)),
        )
        bars.extend(_daily_bars_from_rows(rows))
    return bars


def read_retained_jquants_session(
    conn: sqlite3.Connection, *, ticker: str, session: date
) -> list[RetainedJQuantsSession] | None:
    """Read only one covered session; do not change portfolio or daily price values."""
    if uncovered_days(conn, "jquants_daily_bars", (session,)):
        return None
    row = conn.execute(
        f"SELECT {_MARK_COLUMNS}, b.open FROM jquants_daily_bars b "  # nosec B608
        "WHERE b.ticker=? AND b.traded_at=?",
        (ticker, session.isoformat()),
    ).fetchone()
    if row is None:
        return []
    bars = _daily_bars_from_rows([row[:-1]])
    if not bars:
        return []
    bar = bars[0]
    high, low, raw_open = row[-3:]
    bounds = jquants_session_range(bar.close, low=low, high=high)
    opening = jquants_positive_number(raw_open)
    lower = jquants_positive_number(low)
    upper = jquants_positive_number(high)
    if opening is not None and (
        (lower is not None and opening < lower) or (upper is not None and opening > upper)
    ):
        # An observed opening outside the reported bounds makes the range unusable;
        # the independently admissible close is still a valid closing mark.
        opening = None
        bounds = None
    return [RetainedJQuantsSession(bar, opening, bounds)]


def retained_session_rows_unavailable(conn: sqlite3.Connection, session: date) -> bool:
    """A positive day receipt without any projected rows cannot prove a missing ticker."""
    day = session.isoformat()
    return (
        conn.execute(
            "SELECT 1 FROM source_coverage WHERE source='jquants_daily_bars' "
            "AND status='ok' AND coverage_start=? AND coverage_end=? AND record_count>0 "
            "AND NOT EXISTS (SELECT 1 FROM jquants_daily_bars WHERE traded_at=?) LIMIT 1",
            (day, day, day),
        ).fetchone()
        is not None
    )


def read_latest_daily_bar_date(
    connection: sqlite3.Connection, start: date, end: date
) -> date | None:
    """Resolve a stored trading day on the caller's market snapshot."""
    row = connection.execute(
        "SELECT MAX(traded_at) FROM jquants_daily_bars WHERE traded_at BETWEEN ? AND ?",
        (start.isoformat(), end.isoformat()),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return date.fromisoformat(str(row[0]))


def _daily_bars_from_rows(rows: Iterable[tuple[Any, ...]]) -> list[JQuantsDailyBar]:
    """Decode scoped marks without inventing a price for a missing or invalid row."""
    bars: list[JQuantsDailyBar] = []
    for (
        ticker,
        traded_at,
        close,
        turnover_value,
        volume,
        adjustment_factor,
        ex_right_type,
        high,
        low,
    ) in rows:
        if close is None or traded_at is None:
            continue
        try:
            raw_close = float(close)
            if close_conflicts_with_jquants_row(
                raw_close, high=high, low=low, volume=volume, turnover_value=turnover_value
            ):
                continue
            bars.append(
                JQuantsDailyBar(
                    ticker=str(ticker),
                    traded_at=date.fromisoformat(traded_at),
                    close=raw_close,
                    turnover_value=optional_float(turnover_value),
                    volume=optional_float(volume),
                    adjustment_factor=optional_float(adjustment_factor),
                    ex_right_type=ex_right_type,
                )
            )
        except (TypeError, ValueError) as exc:
            raise JQuantsProviderError(
                f"corrupt SQLite row in jquants_daily_bars for {ticker} on {traded_at}: {exc}"
            ) from exc
    return bars

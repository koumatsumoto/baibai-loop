"""保有資産の評価に使う終値・株数の基準・取引日を読む。

市場共通の確定済み時点までのうち、無約定日を除く銘柄ごとの最新保存行から未調整終値を読む。
価格や株数を期間内で比較できるかは、終値の取得とは別に判定する。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import batched
from math import isfinite
from pathlib import Path
from typing import Literal

from baibai_engine.machine_analysis.observations.prices.calendar_reader import (
    read_market_calendar,
)
from baibai_engine.machine_analysis.observations.prices.price_basis import share_unit_factor
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
    close_conflicts_with_jquants_row,
)
from baibai_engine.machine_analysis.observations.prices.sessions import (
    PriceSessionAvailability,
    available_price_through,
    latest_eligible_close_date,
)
from baibai_engine.portfolio.ledger.events import ShareConversionEvent, matches_share_conversion
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only
from baibai_engine.storage.sqlite.source_cache.schema import (
    SQLITE_SCHEMA_VERSION,
    SQLiteSchemaError,
)


@dataclass(frozen=True, slots=True)
class UnadjustedCloseObservation:
    close_yen: float
    price_as_of: date


def read_unadjusted_close(
    *,
    sqlite_path: Path,
    ticker: str,
    at: datetime,
    connection: sqlite3.Connection | None = None,
) -> UnadjustedCloseObservation | None:
    """Return one ticker's raw close under the same cutoff as the bulk reader."""
    return read_unadjusted_closes(
        sqlite_path=sqlite_path, tickers=(ticker,), at=at, connection=connection
    ).get(ticker)


def read_unadjusted_closes(
    *,
    sqlite_path: Path,
    tickers: tuple[str, ...],
    at: datetime,
    connection: sqlite3.Connection | None = None,
    availability: PriceSessionAvailability | None = None,
) -> dict[str, UnadjustedCloseObservation]:
    """Read each ticker's latest stored row other than a no-trade observation.

    All six raw price/activity fields being NULL means no executions and supplies
    no new price. Any other latest row still has to provide an unadjusted close
    consistent with its bounds and activity; malformed rows are not skipped.
    The holding reader separately checks share units and quote age. A supplied
    connection and availability belong to the same caller-pinned read.
    """
    if not tickers:
        return {}
    latest_close_date = latest_eligible_close_date(at)
    conn = connection
    owns_connection = conn is None
    if conn is None:
        if not sqlite_path.exists():
            return {}
        conn = connect_read_only(sqlite_path)
    try:
        if owns_connection:
            conn.execute("BEGIN")
        version_row = conn.execute("PRAGMA user_version").fetchone()
        if version_row is None or int(version_row[0]) != SQLITE_SCHEMA_VERSION:
            raise SQLiteSchemaError("market quote requires the current market schema")
        price_through = (
            availability.available_through
            if availability is not None
            else available_price_through(conn, through=latest_close_date, at=at)
        ).isoformat()

        quotes: dict[str, UnadjustedCloseObservation] = {}
        # Only the placeholder tuples are interpolated; all values are bound.
        for batch in batched(dict.fromkeys(tickers), 500, strict=False):
            placeholders = ", ".join("(?)" for _ in batch)
            rows = conn.execute(
                f"WITH requested(ticker) AS (VALUES {placeholders}) "  # nosec B608
                "SELECT bar.ticker, bar.traded_at, bar.close, bar.high, bar.low, "
                "bar.volume, bar.turnover_value FROM requested "
                "JOIN jquants_daily_bars bar ON bar.ticker = requested.ticker "
                "AND bar.traded_at = ("
                "SELECT MAX(previous.traded_at) FROM jquants_daily_bars previous "
                "WHERE previous.ticker = requested.ticker AND previous.traded_at <= ? "
                "AND NOT (previous.open IS NULL AND previous.high IS NULL "
                "AND previous.low IS NULL AND previous.close IS NULL "
                "AND previous.volume IS NULL AND previous.turnover_value IS NULL))",
                (*batch, price_through),
            )
            for ticker, traded_at, close, high, low, volume, turnover in rows:
                try:
                    price_as_of = date.fromisoformat(str(traded_at))
                    close_yen = float(close)
                except (TypeError, ValueError):
                    continue
                if (
                    isfinite(close_yen)
                    and close_yen > 0
                    and not close_conflicts_with_jquants_row(
                        close_yen, high=high, low=low, volume=volume, turnover_value=turnover
                    )
                ):
                    quotes[str(ticker)] = UnadjustedCloseObservation(close_yen, price_as_of)
        return quotes
    finally:
        if owns_connection:
            conn.close()


def market_basis_is_confirmed(
    *,
    basis: Literal["price", "shares"],
    sqlite_path: Path,
    ticker: str,
    from_date: date,
    through_date: date,
    connection: sqlite3.Connection | None = None,
    known_actions_through: date | None = None,
    conversions: tuple[ShareConversionEvent, ...] = (),
) -> bool:
    """Confirm unchanged price or share basis across the retained calendar range.

    The event window is from_date < event date <= through_date: the starting
    observation already uses its own session basis. See J-Quants daily-bar
    adjustment rules: https://jpx-jquants.com/ja/spec/eq-bars-daily/adj
    Price comparisons reject every non-unit price adjustment. Share quantities use
    ExRT: rights-issue price adjustments do not rescale existing shares. Missing
    rows/factors and unknown explicit action kinds remain unresolved. Historical
    closes are irrelevant to this check; the current quote is checked separately.

    ``known_actions_through`` also rejects received actions after the fully covered
    quote/trade interval. This does not require an intraday bar or holiday close,
    nor certify unseen actions; freshness remains a separate quote constraint.
    """
    if from_date > through_date:
        return False
    action_cutoff = max(through_date, known_actions_through or through_date)
    if from_date == action_cutoff:
        return True
    conn = connection
    owns_connection = conn is None
    if conn is None:
        if not sqlite_path.exists():
            return False
        conn = connect_read_only(sqlite_path)
    try:
        if owns_connection:
            conn.execute("BEGIN")
        version_row = conn.execute("PRAGMA user_version").fetchone()
        if version_row is None or int(version_row[0]) != SQLITE_SCHEMA_VERSION:
            raise SQLiteSchemaError("market quote requires the current market schema")
        start = from_date + timedelta(days=1)
        bar_rows = conn.execute(
            "SELECT traded_at, adjustment_factor, ex_right_type FROM jquants_daily_bars "
            "WHERE ticker = ? AND traded_at > ? AND traded_at <= ? ORDER BY traded_at",
            (ticker, from_date.isoformat(), action_cutoff.isoformat()),
        ).fetchall()
        if from_date < through_date:
            calendar = read_market_calendar(sqlite_path, start, through_date, connection=conn)
            if calendar is None:
                return False
            # Price-row dates cannot prove session completeness: a missing whole
            # exchange session could otherwise hide its corporate action.
            # The cutoff can be a confirmed non-trading day (e.g. Sunday
            # before a Monday fill); only open sessions require stored rows.
            sessions = tuple(day.day.isoformat() for day in calendar if day.is_business_day)
            covered_dates = tuple(
                str(row[0]) for row in bar_rows if str(row[0]) <= through_date.isoformat()
            )
            if covered_dates != sessions:
                return False
    finally:
        if owns_connection:
            conn.close()
    received = {str(row[0]): row for row in bar_rows} if conversions else {}
    for conversion in conversions:
        if conversion.ticker != ticker or not from_date < conversion.occurred_on <= through_date:
            continue
        row = received.get(conversion.occurred_on.isoformat())
        if row is None or not matches_share_conversion(
            (conversion,), ticker=ticker, day=conversion.occurred_on, factor=row[1], kind=row[2]
        ):
            return False
    for traded_at, adjustment_factor, ex_right_type in bar_rows:
        day = date.fromisoformat(str(traded_at))
        if conversions and matches_share_conversion(
            conversions,
            ticker=ticker,
            day=day,
            factor=adjustment_factor,
            kind=ex_right_type,
        ):
            continue
        try:
            factor = float(adjustment_factor)
        except (TypeError, ValueError):
            return False
        if not isfinite(factor) or factor <= 0:
            return False
        if basis == "shares":
            event = JQuantsAdjustmentFactorEvent(
                ticker=ticker,
                traded_at=day,
                adjustment_factor=factor,
                ex_right_type=ex_right_type,
            )
            if share_unit_factor(event) != 1.0:
                return False
        elif abs(factor - 1.0) > 1e-9:
            return False
    return True


def unmatched_share_actions(
    connection: sqlite3.Connection,
    *,
    ticker: str,
    after: date,
    through: date,
    conversions: tuple[ShareConversionEvent, ...] = (),
) -> tuple[tuple[date, str | None], ...]:
    """Read actual, unmatched unit-action observations without a quote or calendar.

    A recorded missing or contradictory split ratio cannot confirm sold units.
    An explicit unknown action kind is a signal even with a unit or missing ratio.
    Ordinary blank factors without an action and known rights issues alone do
    not establish a share-unit change; this is not a price-coverage check. Return
    the received kind as well as the day so explicit unit changes are distinct
    from ambiguous actions when checking an open holding before any sale.
    """
    confirmed_days = {
        event.occurred_on.isoformat()
        for event in conversions
        if event.ticker == ticker and after < event.occurred_on <= through
    }
    extra = (
        ""
        if not confirmed_days
        else " OR traded_at IN (" + ",".join("?" for _ in confirmed_days) + ")"
    )
    # Only fixed SQL and generated placeholders are joined; all values are bound below.
    rows = connection.execute(
        "SELECT traded_at, adjustment_factor, ex_right_type FROM jquants_daily_bars "  # nosec B608
        "WHERE ticker = ? AND traded_at > ? AND traded_at <= ? "
        "AND (adjustment_factor != 1 OR (ex_right_type IS NOT NULL AND ex_right_type != '3')"
        + extra
        + ") ORDER BY traded_at",
        (ticker, after.isoformat(), through.isoformat(), *sorted(confirmed_days)),
    ).fetchall()
    return tuple(
        (date.fromisoformat(str(traded_at)), kind if isinstance(kind, str) else None)
        for traded_at, factor, kind in rows
        if not matches_share_conversion(
            conversions,
            ticker=ticker,
            day=date.fromisoformat(str(traded_at)),
            factor=factor,
            kind=kind,
        )
        and (
            str(traded_at) in confirmed_days
            # An invalid received factor is unresolved, not proof of a zero balance.
            or not isinstance(factor, int | float)
            or not isfinite(factor)
            or factor <= 0
            or share_unit_factor(
                JQuantsAdjustmentFactorEvent(
                    ticker=ticker,
                    traded_at=date.fromisoformat(str(traded_at)),
                    adjustment_factor=factor,
                    ex_right_type=kind,
                )
            )
            != 1.0
        )
    )

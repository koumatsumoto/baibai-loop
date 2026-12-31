"""価格観測の読取と、保存した価格調整係数に基づく価格のみの比較算術。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from itertools import batched, groupby
from pathlib import Path

import baibai_engine.machine_analysis.observations.prices.price_models as price_models
from baibai_engine.machine_analysis.observations.prices.price_basis import asof_basis_prices
from baibai_engine.machine_analysis.observations.prices.price_reader import (
    _adjustment_events_from_rows,
)
from baibai_engine.storage.sqlite.read import read_store_if_written
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only


def read_price_bars(
    sqlite_path: Path,
    *,
    tickers: Sequence[str] | None = None,
    start: date,
    end: date,
) -> dict[str, list[price_models.PriceBar]]:
    if tickers == ():
        return {}

    def read() -> dict[str, list[price_models.PriceBar]]:
        with closing(connect_read_only(sqlite_path)) as connection:
            return read_adjusted_bars(connection, tickers=tickers, start=start, end=end)

    return read_store_if_written(sqlite_path, read) or {}


_PRICE_BATCH_TICKERS = 64


def price_ticker_batches(tickers: Sequence[str]) -> Iterator[tuple[str, ...]]:
    return batched(sorted(set(tickers)), _PRICE_BATCH_TICKERS, strict=False)


@dataclass(frozen=True, slots=True)
class PriceBarBatch:
    tickers: tuple[str, ...]
    bars: dict[str, list[price_models.PriceBar]]
    adjustment_events: dict[str, list[price_models.JQuantsAdjustmentFactorEvent]]


def iter_price_bar_batches(
    path: Path,
    *,
    start: date,
    end: date,
    tickers: Sequence[str],
    include_adjustment_events: bool = False,
) -> Iterator[PriceBarBatch]:
    """Read an inclusive price window in fixed ticker batches from a held Market seal.

    A ticker predicate lets SQLite use the `(ticker,traded_at)` primary key in
    order, rather than sorting the global date-index scan. Close each reader
    before delivering its batch; the caller owns the immutable seal throughout.
    Explicitly requested missing prices remain in the batch's planned subjects.
    Full issuer history also supplies independent actions from the same raw rows.
    """
    for batch in price_ticker_batches(tickers):
        with closing(connect_read_only(path)) as connection:
            connection.execute("BEGIN")
            bars, events = _read_price_history(
                connection,
                tickers=batch,
                start=start,
                end=end,
                include_adjustment_events=include_adjustment_events,
            )
        yield PriceBarBatch(batch, bars, events)


def read_adjusted_bars(
    connection: sqlite3.Connection,
    *,
    tickers: Sequence[str] | None = None,
    start: date,
    end: date,
) -> dict[str, list[price_models.PriceBar]]:
    """Adjust each security's raw closes on the caller's read snapshot."""
    bars, _ = _read_price_history(connection, tickers=tickers, start=start, end=end)
    return bars


def _read_price_history(
    connection: sqlite3.Connection,
    *,
    tickers: Sequence[str] | None,
    start: date,
    end: date,
    include_adjustment_events: bool = False,
) -> tuple[
    dict[str, list[price_models.PriceBar]],
    dict[str, list[price_models.JQuantsAdjustmentFactorEvent]],
]:
    clause = ""
    # Full history includes every retained action before the cutoff, even a malformed
    # pre-minimum date that the independent action reader would have rejected.
    date_scope = "traded_at >= ? AND traded_at <= ?"
    parameters: tuple[object, ...] = (start.isoformat(), end.isoformat())
    if include_adjustment_events and start == date.min:
        date_scope = (
            "traded_at <= ? AND (traded_at >= ? OR "
            "adjustment_factor != 1.0 OR ex_right_type IS NOT NULL)"
        )
        parameters = (end.isoformat(), start.isoformat())
    if tickers is not None:
        clause = " AND ticker IN (" + ",".join("?" for _ in tickers) + ")"
        parameters += tuple(tickers)
    query = (
        "SELECT ticker, traded_at, close, adjustment_factor, turnover_value, ex_right_type, "  # nosec B608
        "high, low, volume "
        "FROM jquants_daily_bars WHERE " + date_scope + clause + " ORDER BY ticker, traded_at"
    )
    bars: dict[str, list[price_models.PriceBar]] = {}
    events: dict[str, list[price_models.JQuantsAdjustmentFactorEvent]] = {}
    dates: dict[str, date] = {}
    rows = connection.execute(query, parameters)
    for ticker, group in groupby(rows, key=lambda row: row[0]):
        entries: list[tuple[date, float | None, float | None, float | None]] = []
        for _, traded_at, close, factor, turnover, action, high, low, volume in group:
            if include_adjustment_events and (
                action is not None or (factor is not None and factor != 1.0)
            ):
                # Actions belong to the raw row, not the usable/adjusted price path.
                # Retain them before an unknown conversion discards earlier closes.
                events.setdefault(str(ticker), []).extend(
                    _adjustment_events_from_rows([(ticker, traded_at, factor, action)])
                )
            if not isinstance(traded_at, str):
                continue
            day = dates.get(traded_at)
            if day is None:
                day = date.fromisoformat(traded_at)
                dates[traded_at] = day
            if action is not None and factor is None:
                # Only closes before this ex-date need the unknown price conversion.
                entries.clear()
            raw_close = float(close) if isinstance(close, int | float) else None
            if raw_close is not None and price_models.close_conflicts_with_jquants_row(
                raw_close, high=high, low=low, volume=volume, turnover_value=turnover
            ):
                raw_close = None
            entries.append(
                (
                    day,
                    raw_close,
                    float(factor) if isinstance(factor, int | float) else None,
                    float(turnover) if isinstance(turnover, int | float) else None,
                )
            )
        if not entries:
            continue
        valued = [
            (day, close, turnover) for day, close, _, turnover in entries if close is not None
        ]
        adjusted = asof_basis_prices(
            [(day, close) for day, close, _ in valued],
            [(day, factor) for day, _, factor, _ in entries],
            asof_date=end,
        )
        bars[str(ticker)] = [
            price_models.PriceBar(traded_at=day, price=price, turnover_value=turnover)
            for (day, _, turnover), price in zip(valued, adjusted, strict=True)
        ]
    return bars, events

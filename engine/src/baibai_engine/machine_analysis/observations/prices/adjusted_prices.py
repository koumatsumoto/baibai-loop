"""価格観測の読取と、保存した価格調整係数に基づく価格のみの比較算術。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from datetime import date
from itertools import batched, groupby
from pathlib import Path

import baibai_engine.machine_analysis.observations.prices.price_models as price_models
from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.prices.price_basis import asof_basis_prices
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


def iter_price_bar_batches(
    path: Path, *, start: date, end: date, tickers: Sequence[str] | None = None
) -> Iterator[tuple[tuple[str, ...], dict[str, list[price_models.PriceBar]]]]:
    """Read complete histories a fixed ticker batch at a time from a held Market seal.

    A ticker predicate lets SQLite use the `(ticker,traded_at)` primary key in
    order, rather than sorting the global date-index scan. Close each reader
    before delivering its batch; the caller owns the immutable seal throughout.
    Explicitly requested missing prices remain in the batch's planned subjects.
    """
    if tickers is None:
        with closing(connect_read_only(path)) as connection:
            keys = tuple(
                str(row[0])
                for row in connection.execute(
                    "SELECT DISTINCT ticker FROM jquants_daily_bars "
                    "WHERE traded_at BETWEEN ? AND ? ORDER BY ticker",
                    (start.isoformat(), end.isoformat()),
                )
            )
    else:
        keys = tuple(sorted(set(tickers)))
    for batch in batched(keys, _PRICE_BATCH_TICKERS, strict=False):
        with closing(connect_read_only(path)) as connection:
            connection.execute("BEGIN")
            bars = read_adjusted_bars(connection, tickers=batch, start=start, end=end)
        yield batch, bars


def read_adjusted_bars(
    connection: sqlite3.Connection,
    *,
    tickers: Sequence[str] | None = None,
    start: date,
    end: date,
) -> dict[str, list[price_models.PriceBar]]:
    """Adjust each security's raw closes on the caller's read snapshot."""
    clause = ""
    parameters: tuple[object, ...] = (start.isoformat(), end.isoformat())
    if tickers is not None:
        clause = " AND ticker IN (" + ",".join("?" for _ in tickers) + ")"
        parameters += tuple(tickers)
    query = (
        "SELECT ticker, traded_at, close, adjustment_factor, turnover_value, ex_right_type, "  # nosec B608
        "high, low, volume "
        "FROM jquants_daily_bars WHERE traded_at >= ? AND traded_at <= ?"
        + clause
        + " ORDER BY ticker, traded_at"
    )
    bars: dict[str, list[price_models.PriceBar]] = {}
    dates: dict[str, date] = {}
    rows = connection.execute(query, parameters)
    for ticker, group in groupby(rows, key=lambda row: row[0]):
        entries: list[tuple[date, float | None, float | None, float | None]] = []
        for _, traded_at, close, factor, turnover, action, high, low, volume in group:
            _require_action_factor(ticker, traded_at, factor, action)
            if not isinstance(traded_at, str):
                continue
            day = dates.get(traded_at)
            if day is None:
                day = date.fromisoformat(traded_at)
                dates[traded_at] = day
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
    return bars


def _require_action_factor(ticker: object, day: object, factor: object, kind: object) -> None:
    """An observed action with no coefficient is corrupt input, not no adjustment."""
    if kind is not None and factor is None:
        raise JQuantsProviderError(
            f"reported corporate action has no usable adjustment factor for {ticker} on {day}"
        )

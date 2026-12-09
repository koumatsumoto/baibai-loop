"""Cutoff reads from a current store; absent optional lake datasets hydrate empty."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from baibai_engine.machine_analysis.observations.external_assessments.contract import (
    MODEL_VALUATION_COLUMNS,
    MODEL_VALUATION_TABLE,
    QUANTS_SCORE_COLUMNS,
    QUANTS_SCORE_TABLE,
    Column,
)
from baibai_engine.machine_analysis.observations.external_assessments.history import (
    ModelValuationHistory,
    MonexGenerationWindow,
    ObservationHistory,
    QuantsScoreHistory,
)
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    ModelValuationObservation,
    QuantsScoreObservation,
    ReceivedObservation,
    utc_datetime,
)
from baibai_engine.primitives.json import encode_json
from baibai_engine.primitives.stocks import normalize_ticker
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only


def _latest_rows(
    conn: sqlite3.Connection,
    table: str,
    columns: tuple[Column, ...],
    ticker_scope: str,
    cutoff: datetime,
    *,
    monex_window: MonexGenerationWindow | None = None,
) -> list[sqlite3.Row]:
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is None
    ):
        return []
    names = ",".join(column[0] for column in columns)
    # Restrict only Monex valuation rows, *before* ranking. The two newest receipts
    # can both be from after midnight; filtering the chosen pair would lose the last eligible row.
    bound = " AND ticker IN (SELECT value FROM json_each(?))"
    params: tuple[str, ...] = (cutoff.isoformat(timespec="microseconds"), ticker_scope)
    if monex_window is not None:
        bound += " AND (distributor<>'monex' OR (snapshot_date<=? AND fetched_at_utc<=?))"
        params += (
            monex_window.as_of.isoformat(),
            utc_datetime(monex_window.received_through).isoformat(timespec="microseconds"),
        )
    # Identifiers and the optional predicate are internal constants; values are bound.
    return conn.execute(
        f"SELECT {names} FROM (SELECT {names}, "  # nosec B608
        "row_number() OVER (PARTITION BY ticker, distributor ORDER BY fetched_at_utc DESC) "
        "AS receive_rank "
        f"FROM {table} WHERE fetched_at_utc<=?{bound}) "
        "WHERE receive_rank<=2 ORDER BY distributor, fetched_at_utc DESC",
        params,
    ).fetchall()


def _pairs[T: ReceivedObservation](rows: list[T]) -> list[tuple[T, T | None]]:
    groups: dict[str, list[T]] = {}
    for row in rows:
        groups.setdefault(str(row.distributor), []).append(row)
    return [(members[0], members[1] if len(members) > 1 else None) for members in groups.values()]


def read_observations(sqlite_path: Path, ticker: str, cutoff: datetime) -> ObservationHistory:
    """Read newest and previous received rows per distributor, including normal nulls."""
    ticker = normalize_ticker(ticker)
    return read_observation_population(sqlite_path, tickers=(ticker,), cutoff=cutoff)[ticker]


def read_observation_population(
    sqlite_path: Path,
    *,
    tickers: Sequence[str],
    cutoff: datetime,
    monex_window: MonexGenerationWindow | None = None,
) -> dict[str, ObservationHistory]:
    """現在の外部評価に使う提供元だけを、同一スナップショットで読む。"""
    requested = sorted({normalize_ticker(ticker) for ticker in tickers})
    cutoff = utc_datetime(cutoff)
    if not requested or not sqlite_path.exists():
        return {
            ticker: ObservationHistory(
                ticker=ticker, cutoff=cutoff, monex_generation_window=monex_window
            )
            for ticker in requested
        }
    ticker_scope = encode_json(requested)
    conn = connect_read_only(sqlite_path)
    try:
        conn.execute("BEGIN")
        valuation = [
            ModelValuationObservation.model_validate(dict(row))
            for row in _latest_rows(
                conn,
                MODEL_VALUATION_TABLE,
                MODEL_VALUATION_COLUMNS,
                ticker_scope,
                cutoff,
                monex_window=monex_window,
            )
        ]
        quants = [
            QuantsScoreObservation.model_validate(dict(row))
            for row in _latest_rows(
                conn, QUANTS_SCORE_TABLE, QUANTS_SCORE_COLUMNS, ticker_scope, cutoff
            )
        ]
    finally:
        conn.close()
    valuations = _group_by_ticker(valuation)
    quant_groups = _group_by_ticker(quants)
    return {
        code: ObservationHistory(
            ticker=code,
            cutoff=cutoff,
            monex_generation_window=monex_window,
            model_valuations=tuple(
                ModelValuationHistory(latest=latest, previous=previous)
                for latest, previous in _pairs(valuations.get(code, []))
            ),
            quants_scores=tuple(
                QuantsScoreHistory(latest=latest, previous=previous)
                for latest, previous in _pairs(quant_groups.get(code, []))
            ),
        )
        for code in requested
    }


def _group_by_ticker[T: ReceivedObservation](rows: list[T]) -> dict[str, list[T]]:
    groups: dict[str, list[T]] = {}
    for row in rows:
        groups.setdefault(row.ticker, []).append(row)
    return groups

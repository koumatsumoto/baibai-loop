"""固定原受領からPDF表示値を読む。HTTPも最新文書の推測も行わない。"""

from __future__ import annotations

import gzip
import json
import sqlite3
from collections.abc import Sequence
from datetime import date, datetime
from typing import Literal, overload

from baibai_engine.machine_analysis.observations.financials.forecast_pdf import (
    ForecastPdfEvidence,
    extract_forecast_pdf,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statements import (
    PdfStatement,
    disclosure_identity,
    extract_pdf,
)


def read_pdf_statements(
    connection: sqlite3.Connection,
    *,
    as_of: date,
    tickers: Sequence[str] | None = None,
    known_at: datetime | None = None,
) -> dict[str, tuple[PdfStatement, ...]]:
    return _read_population(
        connection, as_of=as_of, tickers=tickers, known_at=known_at, purpose="actual"
    )


def read_forecast_pdfs(
    connection: sqlite3.Connection,
    *,
    as_of: date,
    tickers: Sequence[str] | None = None,
    known_at: datetime | None = None,
) -> dict[str, tuple[ForecastPdfEvidence, ...]]:
    return _read_population(
        connection, as_of=as_of, tickers=tickers, known_at=known_at, purpose="forecast"
    )


@overload
def _read_population(
    connection: sqlite3.Connection,
    *,
    as_of: date,
    tickers: Sequence[str] | None,
    known_at: datetime | None,
    purpose: Literal["actual"],
) -> dict[str, tuple[PdfStatement, ...]]: ...


@overload
def _read_population(
    connection: sqlite3.Connection,
    *,
    as_of: date,
    tickers: Sequence[str] | None,
    known_at: datetime | None,
    purpose: Literal["forecast"],
) -> dict[str, tuple[ForecastPdfEvidence, ...]]: ...


def _read_population(
    connection: sqlite3.Connection,
    *,
    as_of: date,
    tickers: Sequence[str] | None,
    known_at: datetime | None,
    purpose: Literal["actual", "forecast"],
) -> dict[str, tuple[PdfStatement, ...]] | dict[str, tuple[ForecastPdfEvidence, ...]]:
    if known_at is not None and known_at.tzinfo is None:
        raise ValueError("PDF receipt cutoff requires timezone")
    selected = set(tickers) if tickers is not None else None
    # 予想だけの明示受領を実績比較の未解決として扱わない。
    filters = {
        "actual": "AND r.resource_name NOT LIKE 'forecast:%' ",
        "forecast": "AND r.resource_name LIKE 'forecast:%' ",
    }
    rows = connection.execute(
        "SELECT b.bundle_id, b.expected_resources_json, r.resource_name, r.requested_url, "
        "r.received_at_utc, r.content_type, r.body_gzip FROM jpx_source_bundles b "
        "JOIN jpx_source_responses r ON r.bundle_id = b.bundle_id "
        "WHERE b.collection_name = 'financial_statements' AND b.completed_at_utc IS NOT NULL "
        + filters[purpose]
        + "ORDER BY r.received_at_utc, b.bundle_id, r.resource_name"
    )
    actual: dict[str, list[PdfStatement]] = {}
    forecasts: dict[str, list[ForecastPdfEvidence]] = {}
    while batch := rows.fetchmany(8):
        for bundle_id, manifest, resource, url, received, media_type, compressed in batch:
            ticker, disclosure = disclosure_identity(str(url))
            if selected is not None and ticker not in selected:
                continue
            stamp = datetime.fromisoformat(str(received))
            if stamp.tzinfo is None:
                raise ValueError("PDF receipt has no timezone")
            if known_at is not None and stamp > known_at:
                continue
            declared = dict(json.loads(str(manifest)))
            prefix = "forecast:" if purpose == "forecast" else "pdf:"
            if declared.get(resource) != url or resource != prefix + disclosure:
                raise ValueError("PDF original differs from its declared source bundle")
            if str(media_type).split(";", 1)[0].strip().lower() != "application/pdf":
                raise ValueError("financial PDF has an incompatible media type")
            content = gzip.decompress(bytes(compressed))
            if purpose == "forecast":
                forecast = extract_forecast_pdf(
                    content=content,
                    source_url=str(url),
                    received_at=stamp,
                    bundle_id=str(bundle_id),
                    resource_name=str(resource),
                )
                if forecast.published_on is None or forecast.published_on <= as_of:
                    forecasts.setdefault(ticker, []).append(forecast)
            else:
                observation = extract_pdf(
                    content=content,
                    source_url=str(url),
                    received_at=stamp,
                    bundle_id=str(bundle_id),
                    resource_name=str(resource),
                )
                if observation.published_on is None or observation.published_on <= as_of:
                    actual.setdefault(ticker, []).append(observation)
    if purpose == "forecast":
        return {ticker: tuple(items) for ticker, items in forecasts.items()}
    return {ticker: tuple(items) for ticker, items in actual.items()}

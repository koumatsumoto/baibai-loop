"""固定原受領からPDF表示値を読む。HTTPも最新文書の推測も行わない。"""

from __future__ import annotations

import gzip
import json
import sqlite3
from collections.abc import Sequence
from datetime import date, datetime
from typing import Literal, overload

from baibai_engine.data_collection.providers.jpx.models import disclosure_identity
from baibai_engine.machine_analysis.observations.financials.forecast_pdf import (
    ForecastPdfEvidence,
    extract_forecast_pdf,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statements import (
    PdfStatement,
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
    rows = connection.execute(
        "SELECT b.bundle_id, b.expected_resources_json, b.completed_at_utc, r.resource_name, "
        "r.requested_url, r.received_at_utc, r.content_type, r.body_gzip FROM jpx_source_bundles b "
        "JOIN jpx_source_responses r ON r.bundle_id = b.bundle_id "
        "WHERE b.collection_name = 'financial_statements' AND b.completed_at_utc IS NOT NULL "
        "AND (r.resource_name LIKE 'forecast:%') = ? "
        "ORDER BY r.received_at_utc, b.bundle_id, r.resource_name",
        (purpose == "forecast",),
    )
    actual: dict[str, list[PdfStatement]] = {}
    forecasts: dict[str, list[ForecastPdfEvidence]] = {}
    while batch := rows.fetchmany(8):
        for bundle_id, manifest, completed, resource, url, received, media, compressed in batch:
            ticker, disclosure = disclosure_identity(str(url))
            if selected is not None and ticker not in selected:
                continue
            stamp = datetime.fromisoformat(str(received))
            bundle_complete = datetime.fromisoformat(str(completed))
            if stamp.utcoffset() is None or bundle_complete.utcoffset() is None:
                raise ValueError("PDF receipt has no timezone")
            # The fixed source packet is available only once all members are received.
            if known_at is not None and (stamp > known_at or bundle_complete > known_at):
                continue
            declared = dict(json.loads(str(manifest)))
            prefix = "forecast:" if purpose == "forecast" else "pdf:"
            if declared.get(resource) != url or resource != prefix + disclosure:
                raise ValueError("PDF original differs from its declared source bundle")
            if str(media).split(";", 1)[0].strip().lower() != "application/pdf":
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

"""L2 values from saved source documents; this module never acquires inputs."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime

from baibai_engine.data_collection.providers.cao_consumer_confidence_document import (
    read_monthly_confidence,
    read_selected_consumer_confidence_document,
    select_retained_consumer_confidence_edition,
)
from baibai_engine.data_collection.receipts.native_sources.documents import read_documents
from baibai_engine.machine_analysis.observations.economic_indicators.contracts import (
    SeriesDefinition,
)
from baibai_engine.machine_analysis.observations.economic_indicators.matsui_margin import (
    read_matsui_margin_documents,
)
from baibai_engine.machine_analysis.observations.economic_indicators.observations import (
    ObservationRecord,
)
from baibai_engine.machine_analysis.observations.economic_indicators.pmi import read_pmi_documents
from baibai_engine.machine_analysis.observations.economic_indicators.tsr_bankruptcies import (
    parse_tsr_bankruptcies_json,
)
from baibai_engine.machine_analysis.observations.economic_indicators.validation import (
    UnavailableObservationError,
    reading_observation,
)

# The direct workbook retains pre-April 2013 months, before the survey method
# changed. They are not comparable with the later segment and are not spliced.
_COMPARABLE_CONFIDENCE_START = date(2013, 4, 1)


def _read_consumer_confidence(
    connection: sqlite3.Connection, series: SeriesDefinition, *, start: date, end: date
) -> tuple[ObservationRecord, ...]:
    if series.reading_key != "index":
        raise ValueError("unsupported consumer confidence reading key")
    # Current range reads use the latest retained official edition, not an
    # historical knowledge claim. Fixed generation selects its exact receipt
    # before this reader runs, using the evaluation and publication clocks.
    try:
        edition = select_retained_consumer_confidence_edition(
            connection, source_id=series.source_id, cutoff=datetime.max.replace(tzinfo=UTC)
        )
        if edition is None:
            return ()
        latest, _, received = edition
        document = read_selected_consumer_confidence_document(
            connection, source_id=series.source_id, received=received
        )
        monthly = read_monthly_confidence(document.payload, latest)
    except (KeyError, ValueError) as error:
        raise UnavailableObservationError(
            "retained consumer confidence original is unreadable"
        ) from error
    values = []
    for row in monthly:
        month = date.fromisoformat(str(row["observed_month"]))
        value = row["index"]
        if max(start, _COMPARABLE_CONFIDENCE_START) <= month <= end and isinstance(
            value, (int, float)
        ):
            values.append(
                replace(
                    reading_observation(
                        series, observed_at=month, value=float(value), vintage_at=received
                    ),
                    source_url=document.source_url,
                )
            )
    return tuple(values)


def read_document_series(
    connection: sqlite3.Connection,
    series: SeriesDefinition,
    *,
    start: date,
    end: date,
) -> tuple[ObservationRecord, ...]:
    if series.provider == "cao_consumer_confidence":
        return _read_consumer_confidence(connection, series, start=start, end=end)
    documents = read_documents(connection, series.source_id)
    if series.provider == "matsui_margin":
        return read_matsui_margin_documents(series, documents, start=start, end=end)
    if series.provider == "spglobal_pmi":
        return read_pmi_documents(series, documents, start=start, end=end)
    if series.provider != "tsr_bankruptcies":
        raise ValueError(f"unsupported document reading: {series.provider}")
    values: list[ObservationRecord] = []
    for document in documents:
        if document.request_key != "history" or document.content_type != "application/json":
            raise ValueError("TSR reading requires its complete publisher JSON")
        try:
            text = document.payload.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise ValueError("TSR source JSON is not UTF-8") from error
        values.extend(
            replace(value, source_url=document.source_url)
            for value in parse_tsr_bankruptcies_json(
                series, text, start=start, end=end, vintage_at=document.fetched_at
            )
        )
    return tuple(values)

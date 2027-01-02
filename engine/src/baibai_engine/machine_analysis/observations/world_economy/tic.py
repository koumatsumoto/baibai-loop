"""Read one retained TIC vintage, independent of the quarterly BOP observations."""

from __future__ import annotations

from datetime import date

from baibai_engine.data_collection.providers.world_us_tic_document import (
    DEFINITION,
    INDEX_URL,
    SOURCE_ID,
    TERMS_URL,
    MonthlyRelease,
    read_tic_table,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    WorldReceipt,
    WorldTicObservation,
)


def parse_tic_document(document: SourceDocument) -> tuple[WorldTicObservation, ...]:
    metadata = document.metadata
    first, published = metadata.get("period_start"), metadata.get("published_on")
    if not isinstance(first, str) or not isinstance(published, str):
        raise ValueError("Treasury TIC retained receipt lacks release identity")
    release = MonthlyRelease(
        date.fromisoformat(first), date.fromisoformat(published), document.source_url
    )
    table = read_tic_table(document.payload, release=release)
    if (
        document.source_id != SOURCE_ID
        or document.request_key != release.period_end.isoformat()
        or metadata.get("period_end") != document.request_key
        or metadata.get("edition") != release.edition
        or metadata.get("released_at") != table.released_at.isoformat()
        or metadata.get("index_url") != INDEX_URL
        or metadata.get("terms_url") != TERMS_URL
        or metadata.get("point_in_time_guaranteed") is not False
        or document.content_type != "text/html"
        or document.fetched_at.utcoffset() is None
        or table.released_at > document.fetched_at
    ):
        raise ValueError("Treasury TIC retained receipt differs from release identity")
    receipt = WorldReceipt.from_document(
        document, released_at=table.released_at, edition=release.edition
    )
    return tuple(
        WorldTicObservation(
            reporter_area_id="US",
            series_id=row.line.series_id,
            source_label=row.line.label,
            source_line=row.source_line,
            measure=row.line.measure,
            sector=row.line.sector,
            basis=row.line.basis,
            period_start=row.period_start,
            period_end=row.period_end,
            published_on=release.published_on,
            value_usd_billion=row.value_usd_billion,
            definition=DEFINITION,
            receipt=receipt,
        )
        for row in table.rows
    )

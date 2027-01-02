"""Acquire bounded public world macro originals in the existing receipt store."""

from __future__ import annotations

from datetime import UTC, date, datetime

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.providers.world_industrial_production_document import (
    SOURCE_ID as INDUSTRIAL_PRODUCTION,
)
from baibai_engine.data_collection.providers.world_industrial_production_document import (
    accepted_document as accepted_industrial_document,
)
from baibai_engine.data_collection.providers.world_macro_document import (
    FIRST_DAY,
    OECD_GROWTH_IDS,
    REQUEST_KEY,
    SOURCES,
    completed_quarter,
    read_macro_rows,
    request_history_start,
    request_url,
)
from baibai_engine.data_collection.providers.world_retail_volume_document import (
    SOURCE_ID as RETAIL_VOLUME,
)
from baibai_engine.data_collection.providers.world_retail_volume_document import (
    accepted_document as accepted_retail_document,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.data_collection.transport.context import (
    MAX_CSV_RESPONSE_BYTES,
    MAX_ZIP_RESPONSE_BYTES,
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)
from baibai_engine.primitives.time import JST


class WorldMacroSource:
    spec = ProviderSpec(
        name="world_macro", all_history_start=FIRST_DAY, retains_all_returned_periods=True
    )

    def fetch_document(
        self,
        series: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        source = SOURCES.get(series.source_id)
        if (
            source is None
            or source.url != series.source_url
            or source.frequency != series.frequency
        ):
            raise IndicatorsProviderError("unknown or mismatched world macro request")
        try:
            url = request_url(series.source_id, end)
        except ValueError as exc:
            raise IndicatorsProviderError(str(exc)) from exc
        body = fetch_bytes(
            session,
            url,
            params=None,
            context=context,
            max_bytes=MAX_ZIP_RESPONSE_BYTES
            if source.content_type == "application/zip"
            else MAX_CSV_RESPONSE_BYTES,
            allow_redirects=False,
        )
        received = datetime.now(UTC)
        try:
            return accepted_document(
                series.source_id, body, url=url, received_at=received, completed_through=end
            )
        except ValueError as exc:
            raise IndicatorsProviderError(str(exc)) from exc


def accepted_document(
    source_id: str, body: bytes, *, url: str, received_at: datetime, completed_through: date
) -> SourceDocument:
    """Validate the exact received edition before it can replace an earlier one."""
    if source_id == INDUSTRIAL_PRODUCTION:
        return accepted_industrial_document(
            body, url=url, received_at=received_at, as_of=completed_through
        )
    if source_id == RETAIL_VOLUME:
        return accepted_retail_document(
            body, url=url, received_at=received_at, as_of=completed_through
        )
    source = SOURCES[source_id]
    history_start = request_history_start(source_id, completed_through, url)
    if received_at.utcoffset() is None or received_at.astimezone(JST).date() < completed_through:
        raise ValueError("world macro receipt time precedes its requested period")
    scope_end = (
        completed_quarter(completed_through)
        if source.frequency == "quarterly"
        else completed_through
    )
    rows = read_macro_rows(
        source_id,
        body,
        completed_through=scope_end,
        history_start=history_start,
        received_at=received_at,
    )
    # Preserve the effective query boundary; bulk ZIPs only need their latest
    # returned period. An unchanged source body is not copied each day.
    if source_id not in OECD_GROWTH_IDS:
        scope_end = max(row.period_end for row in rows)
    return SourceDocument(
        source_id=source_id,
        request_key=REQUEST_KEY,
        source_url=url,
        content_type=source.content_type,
        fetched_at=received_at,
        payload=body,
        metadata={
            "edition": source.edition,
            "terms_url": source.terms,
            "first_period": min(row.period_start for row in rows).isoformat(),
            "last_period": max(row.period_end for row in rows).isoformat(),
            "completed_through": scope_end.isoformat(),
            "point_in_time_guaranteed": False,
        },
    )

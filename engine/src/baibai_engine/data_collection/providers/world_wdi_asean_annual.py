"""Explicit on-demand WDI annual document limited to reviewed source coordinates."""

from __future__ import annotations

from datetime import UTC, date, datetime

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.providers.world_wdi_asean_annual_document import (
    CONTENT_TYPE,
    LAST_YEAR,
    MAX_BYTES,
    REQUEST_KEY,
    SERIES_ID,
    SOURCE_ID,
    SOURCE_URL,
    document_metadata,
    read_annual_edition,
    validate_receipt_clock,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.data_collection.transport.context import (
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)


class WorldWdiAseanAnnualSource:
    spec = ProviderSpec(name=SOURCE_ID, retains_all_returned_periods=True)

    def fetch_document(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        if (
            source.source_id != SOURCE_ID
            or source.provider != SOURCE_ID
            or source.source_url != SOURCE_URL
            or source.provider_series_id != SERIES_ID
            or source.frequency != "annual"
            or source.acquisition != "on_demand"
        ):
            raise IndicatorsProviderError("unknown WDI annual source")
        try:
            if end < date(LAST_YEAR, 12, 31):
                raise ValueError("WDI annual fixed scope is later than requested end")
            body = fetch_bytes(
                session,
                SOURCE_URL,
                params=None,
                max_bytes=MAX_BYTES,
                context=context,
                allow_redirects=False,
            )
            return accepted_document(body, received_at=datetime.now(UTC))
        except ValueError as exc:
            raise IndicatorsProviderError(str(exc)) from exc


def accepted_document(body: bytes, *, received_at: datetime) -> SourceDocument:
    edition = read_annual_edition(body, url=SOURCE_URL)
    validate_receipt_clock(edition, received_at)
    return SourceDocument(
        source_id=SOURCE_ID,
        request_key=REQUEST_KEY,
        source_url=SOURCE_URL,
        content_type=CONTENT_TYPE,
        fetched_at=received_at,
        payload=body,
        metadata=document_metadata(edition),
    )

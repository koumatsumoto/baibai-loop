"""Acquire one bounded official OECD BOP financial-transactions document."""

from __future__ import annotations

from datetime import UTC, date, datetime

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.providers.oecd_bop_document import (
    CONTENT_TYPE,
    FLOW_ID,
    REQUEST_KEY,
    SOURCE_ID,
    SOURCE_URL,
    document_url,
    query_params,
    query_periods,
    read_bop_document,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.data_collection.transport.context import (
    MAX_CSV_RESPONSE_BYTES,
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)


class OecdBopSource:
    spec = ProviderSpec(name="oecd_bop", retains_all_returned_periods=True)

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
            or source.source_url != SOURCE_URL
            or source.provider != self.spec.name
            or source.frequency != "quarterly"
            or source.acquisition != "on_demand"
        ):
            raise IndicatorsProviderError("wrong OECD BOP source")
        first, last = query_periods(end)
        payload = fetch_bytes(
            session,
            SOURCE_URL,
            params=query_params(first, last),
            max_bytes=MAX_CSV_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        document = SourceDocument(
            source_id=source.source_id,
            request_key=REQUEST_KEY,
            source_url=document_url(first, last),
            content_type=CONTENT_TYPE,
            fetched_at=datetime.now(UTC),
            payload=payload,
            metadata={"edition": FLOW_ID, "period_start": first, "period_end": last},
        )
        try:
            read_bop_document(document)
        except ValueError as error:
            raise IndicatorsProviderError("invalid OECD BOP transaction document") from error
        return document

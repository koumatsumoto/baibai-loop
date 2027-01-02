"""One bounded BIS selected-price bulk original; no credit-series dependency."""

from __future__ import annotations

from datetime import UTC, date, datetime

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.providers.world_bis_cn_property_document import (
    CONTENT_TYPE,
    MAX_BYTES,
    SERIES_ID,
    SOURCE_ID,
    SOURCE_URL,
    document_metadata,
    read_price_rows,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.data_collection.transport.context import (
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)


class WorldBisCnPropertySource:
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
            or source.frequency != "quarterly"
            or source.acquisition != "on_demand"
        ):
            raise IndicatorsProviderError("unknown BIS China property source")
        body = fetch_bytes(
            session,
            SOURCE_URL,
            params=None,
            max_bytes=MAX_BYTES,
            context=context,
            allow_redirects=False,
        )
        try:
            return accepted_document(body, received_at=datetime.now(UTC), completed_through=end)
        except ValueError as exc:
            raise IndicatorsProviderError(str(exc)) from exc


def accepted_document(
    body: bytes, *, received_at: datetime, completed_through: date
) -> SourceDocument:
    if received_at.utcoffset() is None:
        raise ValueError("BIS China property receipt clock must be timezone aware")
    rows = read_price_rows(body, completed_through=received_at.astimezone(UTC).date())
    if max(row.period_end for row in rows) > completed_through:
        raise ValueError(
            "BIS China property current original is later than requested end; do not truncate"
        )
    return SourceDocument(
        source_id=SOURCE_ID,
        request_key="current",
        source_url=SOURCE_URL,
        content_type=CONTENT_TYPE,
        fetched_at=received_at,
        payload=body,
        metadata=document_metadata(rows),
    )

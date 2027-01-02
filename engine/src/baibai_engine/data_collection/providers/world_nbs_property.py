"""One explicit on-demand NBS statistical Table 1 release, not a news crawler."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.providers.world_nbs_property_document import (
    CONTENT_TYPE,
    MAX_BYTES,
    SERIES_ID,
    SOURCE_ID,
    document_metadata,
    publication_day,
    read_property_table,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.data_collection.transport.context import (
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)


class WorldNbsPropertySource:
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
            or source.provider_series_id != SERIES_ID
            or source.frequency != "monthly"
            or source.acquisition != "on_demand"
        ):
            raise IndicatorsProviderError("unknown NBS property statistical source")
        try:
            if publication_day(source.source_url) > min(
                end, datetime.now(ZoneInfo("Asia/Shanghai")).date()
            ):
                raise ValueError("NBS property release is later than the requested cutoff")
            body = fetch_bytes(
                session,
                source.source_url,
                params=None,
                max_bytes=MAX_BYTES,
                context=context,
                allow_redirects=False,
            )
            return accepted_document(body, url=source.source_url, received_at=datetime.now(UTC))
        except ValueError as exc:
            raise IndicatorsProviderError(str(exc)) from exc


def accepted_document(body: bytes, *, url: str, received_at: datetime) -> SourceDocument:
    table = read_property_table(body, url=url)
    if received_at.utcoffset() is None or received_at < table.released_at:
        raise ValueError("NBS property publication is later than actual receipt")
    return SourceDocument(
        source_id=SOURCE_ID,
        request_key=table.period_end.isoformat(),
        source_url=url,
        content_type=CONTENT_TYPE,
        fetched_at=received_at,
        payload=body,
        metadata=document_metadata(table),
    )

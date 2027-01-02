"""Receive named government policy originals; never crawl a news feed."""

from __future__ import annotations

from datetime import UTC, date, datetime

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.providers.world_policy_documents import (
    POLICY_DOCUMENTS,
    read_policy_document,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.data_collection.transport.context import (
    MAX_CSV_RESPONSE_BYTES,
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)


class WorldPolicyOfficialSource:
    spec = ProviderSpec(name="world_policy_official", retains_all_returned_periods=True)

    def fetch_document(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        definition = POLICY_DOCUMENTS.get(source.source_id)
        if (
            definition is None
            or source.provider != self.spec.name
            or source.source_url != definition.url
            or source.provider_series_id != definition.published_on.isoformat()
            or source.frequency != "event"
            or source.acquisition != "on_demand"
        ):
            raise IndicatorsProviderError("unknown or changed curated policy source")
        if definition.published_on > min(end, datetime.now(UTC).date()):
            raise IndicatorsProviderError("policy publication is beyond requested date")
        body = fetch_bytes(
            session,
            definition.url,
            params=None,
            max_bytes=MAX_CSV_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        received = datetime.now(UTC)
        try:
            publication = read_policy_document(definition, body)
            if publication.released_at is not None and publication.released_at > received:
                raise ValueError("future policy publication")
        except ValueError as exc:
            raise IndicatorsProviderError(str(exc)) from exc
        return SourceDocument(
            source_id=source.source_id,
            request_key=definition.published_on.isoformat(),
            source_url=definition.url,
            content_type="text/html",
            fetched_at=received,
            payload=body,
            metadata={"edition": definition.edition},
        )

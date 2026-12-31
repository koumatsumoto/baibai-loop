"""Original-document acquisition, without extracting indicator values."""

from collections.abc import Iterator, Mapping
from datetime import date

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_registry import (
    DOCUMENT_END_PROVIDERS,
    DOCUMENT_NO_RANGE_PROVIDERS,
    DOCUMENT_STREAM_END_PROVIDERS,
)
from baibai_engine.data_collection.providers.spglobal.pmi import SpGlobalPmiSource
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    SourceDocumentMetadata,
)
from baibai_engine.data_collection.transport.context import FetchContext, IndicatorsProviderError


def fetch_source_documents(
    source: SourceDefinition,
    *,
    start: date,
    end: date,
    context: FetchContext,
    reusable: Mapping[str, SourceDocumentMetadata],
) -> Iterator[SourceDocument]:
    if source.provider == SpGlobalPmiSource.spec.name:
        yield from SpGlobalPmiSource().fetch_documents(
            source,
            start=start,
            end=end,
            session=context.session,
            context=context,
            reusable=reusable,
        )
        return
    for end_provider in DOCUMENT_END_PROVIDERS:
        if end_provider.spec.name == source.provider:
            yield end_provider().fetch_document(
                source, end=end, session=context.session, context=context
            )
            return
    for no_range_provider in DOCUMENT_NO_RANGE_PROVIDERS:
        if no_range_provider.spec.name == source.provider:
            # Current-page or archive-index documents, not day-by-day history traversal.
            yield no_range_provider().fetch_document(
                source, session=context.session, context=context
            )
            return
    for stream_end_provider in DOCUMENT_STREAM_END_PROVIDERS:
        if stream_end_provider.spec.name == source.provider:
            yield from stream_end_provider().fetch_documents(
                source, end=end, session=context.session, context=context
            )
            return
    raise IndicatorsProviderError(f"unsupported document source provider: {source.provider}")

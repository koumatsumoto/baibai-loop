"""Fetch bulk native-record sources without L2 calculations."""

from datetime import date

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_registry import NATIVE_RECORD_PROVIDERS
from baibai_engine.data_collection.receipts.native_sources.records import NativeRecords
from baibai_engine.data_collection.transport.context import FetchContext, IndicatorsProviderError


def fetch_native_records(
    series: SourceDefinition, *, start: date, end: date, context: FetchContext
) -> NativeRecords:
    for provider in NATIVE_RECORD_PROVIDERS:
        if provider.spec.name == series.provider:
            return provider().fetch_records(
                series, start=start, end=end, session=context.session, context=context
            )
    raise IndicatorsProviderError(f"unsupported bulk native provider: {series.provider}")

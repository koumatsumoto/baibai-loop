"""Acquire one complete official monthly trade release, not arbitrary HS queries."""

from __future__ import annotations

from datetime import UTC, date, datetime

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.providers.world_jp_customs_trade_document import (
    INDEX_URL,
    SERIES_ID,
    SOURCE_ID,
    TERMS_URL,
    MonthlyRelease,
    read_trade_rows,
    select_monthly_release,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.data_collection.transport.context import (
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)
from baibai_engine.primitives.time import JST


class WorldJpCustomsTradeSource:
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
            or source.provider != self.spec.name
            or source.source_url != INDEX_URL
            or source.provider_series_id != SERIES_ID
            or source.frequency != "monthly"
            or source.acquisition != "on_demand"
        ):
            raise IndicatorsProviderError("unknown or changed Japan Customs monthly source")
        try:
            index = fetch_bytes(
                session,
                INDEX_URL,
                params=None,
                max_bytes=1_000_000,
                context=context,
                allow_redirects=False,
            )
            release = select_monthly_release(index, end=min(end, datetime.now(JST).date()))
            body = fetch_bytes(
                session,
                release.url,
                params=None,
                max_bytes=2_000_000,
                context=context,
                allow_redirects=False,
            )
            return accepted_document(body, release=release, received_at=datetime.now(UTC))
        except ValueError as exc:
            raise IndicatorsProviderError(str(exc)) from exc


def accepted_document(
    body: bytes, *, release: MonthlyRelease, received_at: datetime
) -> SourceDocument:
    """Admit only the received original identified by its official monthly index."""
    if received_at.utcoffset() is None or release.published_on > received_at.astimezone(JST).date():
        raise ValueError("Japan Customs publication is later than its receipt")
    read_trade_rows(body, release=release)
    return SourceDocument(
        source_id=SOURCE_ID,
        request_key=release.period_end.isoformat(),
        source_url=release.url,
        content_type="application/xml",
        fetched_at=received_at,
        payload=body,
        metadata={
            "edition": release.edition,
            "edition_code": release.edition_code,
            "period_start": release.period_start.isoformat(),
            "period_end": release.period_end.isoformat(),
            "published_on": release.published_on.isoformat(),
            "index_url": INDEX_URL,
            "terms_url": TERMS_URL,
            "point_in_time_guaranteed": False,
        },
    )

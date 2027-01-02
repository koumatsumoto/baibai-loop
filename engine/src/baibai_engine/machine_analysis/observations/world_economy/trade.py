"""Project exact retained monthly Japan Customs originals without network access."""

from __future__ import annotations

import calendar
from datetime import date

from baibai_engine.data_collection.providers.world_jp_customs_index_document import (
    read_trade_index_rows,
)
from baibai_engine.data_collection.providers.world_jp_customs_trade_document import (
    INDEX_URL,
    SOURCE_ID,
    TERMS_URL,
    MonthlyRelease,
    read_monthly_release_root,
    read_trade_rows_from_root,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    WorldReceipt,
    WorldTradeIndex,
    WorldTradeObservation,
)
from baibai_engine.primitives.time import JST


def parse_trade_document(
    document: SourceDocument,
) -> tuple[tuple[WorldTradeObservation, ...], tuple[WorldTradeIndex, ...]]:
    metadata = document.metadata
    first, published, code = (
        metadata.get("period_start"),
        metadata.get("published_on"),
        metadata.get("edition_code"),
    )
    if not isinstance(first, str) or not isinstance(published, str) or not isinstance(code, str):
        raise ValueError("Japan Customs receipt lacks monthly release identity")
    release = MonthlyRelease(
        date.fromisoformat(first), date.fromisoformat(published), code, document.source_url
    )
    if (
        document.source_id != SOURCE_ID
        or document.request_key != release.period_end.isoformat()
        or metadata.get("period_end") != document.request_key
        or metadata.get("edition") != release.edition
        or metadata.get("index_url") != INDEX_URL
        or metadata.get("terms_url") != TERMS_URL
        or document.content_type != "application/xml"
        or document.fetched_at.utcoffset() is None
        or release.published_on > document.fetched_at.astimezone(JST).date()
    ):
        raise ValueError("Japan Customs retained receipt differs from monthly source identity")
    root = read_monthly_release_root(document.payload, release=release)
    rows = read_trade_rows_from_root(root, release=release)
    index_rows = read_trade_index_rows(root, release=release)
    receipt = WorldReceipt.from_document(document, edition=release.edition)
    trade = tuple(
        WorldTradeObservation(
            reporter_area_id="JP",
            partner_code=row.partner_code,
            partner_label=row.partner_label,
            partner_kind="country" if row.partner_code in ("US", "CN", "KR") else "aggregate",
            direction=row.direction,
            commodity_id=row.commodity_id,
            commodity_label=row.commodity_label,
            period_start=release.period_start,
            period_end=release.period_end,
            published_on=release.published_on,
            edition_status=row.edition_status,
            value_basis="FOB" if row.direction == "export" else "CIF",
            value_million_jpy=row.value_million_jpy,
            quantity=row.quantity,
            quantity_unit=row.quantity_unit,
            value_yoy_percent=row.value_yoy_percent,
            quantity_yoy_percent=row.quantity_yoy_percent,
            definition=row.definition,
            receipt=receipt,
        )
        for row in rows
    )
    indices = tuple(
        WorldTradeIndex(
            reporter_area_id="JP",
            partner_code=row.partner_code,
            partner_label=row.partner_label,
            partner_kind="country" if row.partner_code in ("US", "CN") else "aggregate",
            direction=row.direction,
            period_start=row.period_start,
            period_end=row.period_start.replace(
                day=calendar.monthrange(row.period_start.year, row.period_start.month)[1]
            ),
            published_on=release.published_on,
            base_year=2020,
            observation_status=row.observation_status,
            value_index=row.value_index,
            quantity_index=row.quantity_index,
            price_index=row.price_index,
            value_yoy_percent=row.value_yoy_percent,
            quantity_yoy_percent=row.quantity_yoy_percent,
            price_yoy_percent=row.price_yoy_percent,
            definition=row.definition,
            receipt=receipt,
        )
        for row in index_rows
    )
    return trade, indices

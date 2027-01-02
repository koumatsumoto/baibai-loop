"""Project exact retained monthly Japan Customs originals without network access."""

from __future__ import annotations

import calendar
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from baibai_engine.data_collection.providers.world_jp_customs_index_document import (
    read_trade_index_rows,
)
from baibai_engine.data_collection.providers.world_jp_customs_trade_document import (
    INDEX_URL,
    SOURCE_ID,
    TERMS_URL,
    CountryTradeArea,
    MonthlyRelease,
    TradeEdition,
    TradeRow,
    read_country_trade_rows_from_root,
    read_monthly_release_root,
    read_trade_rows_from_root,
)
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    read_documents,
)
from baibai_engine.data_collection.receipts.native_sources.store import (
    open_read_only_connection,
    validate_current_schema,
)
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    WorldReceipt,
    WorldTradeIndex,
    WorldTradeObservation,
    _Record,
)
from baibai_engine.primitives.time import JST


class CountryTradeTotal(_Record):
    """One research-only country total, bound to the exact monthly source."""

    reporter_area_id: Literal["JP"] = "JP"
    partner_code: CountryTradeArea
    partner_label: str
    period_start: date
    period_end: date
    published_on: date
    export_edition_status: TradeEdition
    import_edition_status: TradeEdition
    export_value_basis: Literal["FOB"] = "FOB"
    import_value_basis: Literal["CIF"] = "CIF"
    export_value_million_jpy: int | None
    export_value_yoy_percent: float | None
    import_value_million_jpy: int | None
    import_value_yoy_percent: float | None
    definition: str
    receipt: WorldReceipt


def _document_release(document: SourceDocument) -> MonthlyRelease:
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
    return release


def _trade_observations(
    rows: tuple[TradeRow, ...],
    *,
    release: MonthlyRelease,
    receipt: WorldReceipt,
    historical: bool = False,
) -> tuple[WorldTradeObservation, ...]:
    # The historical research path must expose the documented ASEAN coverage
    # break without changing the existing latest World observation wire.
    def definition(row: TradeRow) -> str:
        if not historical or row.partner_code != "ASEAN":
            return row.definition
        members = 10 if release.period_start < date(2025, 11, 1) else 11
        return (
            f"{row.definition} ASEAN reported-month membership: {members} countries; "
            "membership changed in November 2025 (Timor-Leste); do not assume "
            "a constant-membership history or prior-year comparison across this break."
        )

    return tuple(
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
            definition=definition(row),
            receipt=receipt,
        )
        for row in rows
    )


def parse_trade_document(
    document: SourceDocument,
) -> tuple[tuple[WorldTradeObservation, ...], tuple[WorldTradeIndex, ...]]:
    release = _document_release(document)
    root = read_monthly_release_root(document.payload, release=release)
    rows = read_trade_rows_from_root(root, release=release)
    index_rows = read_trade_index_rows(root, release=release)
    receipt = WorldReceipt.from_document(document, edition=release.edition)
    trade = _trade_observations(rows, release=release, receipt=receipt)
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


def parse_trade_commodity_document(document: SourceDocument) -> tuple[WorldTradeObservation, ...]:
    """Read only native commodity facts; older index bases are not reinterpreted."""
    release = _document_release(document)
    root = read_monthly_release_root(document.payload, release=release)
    rows = read_trade_rows_from_root(root, release=release)
    receipt = WorldReceipt.from_document(document, edition=release.edition)
    return _trade_observations(rows, release=release, receipt=receipt, historical=True)


def _read_trade_history_document(
    path: Path, *, month: date, edition_code: str, known_at: datetime
) -> SourceDocument:
    """Resolve the exact retained month and edition at an explicit receipt cutoff."""
    if month.day != 1 or known_at.utcoffset() is None:
        raise ValueError("Japan Customs history requires a month start and receipt cutoff")
    request_key = month.replace(day=calendar.monthrange(month.year, month.month)[1]).isoformat()
    with closing(open_read_only_connection(path)) as connection:
        connection.execute("BEGIN")
        validate_current_schema(connection)
        document = next(
            read_documents(connection, SOURCE_ID, request_key=request_key, cutoff=known_at), None
        )
    if document is None:
        raise ValueError(
            "Japan Customs history month has no retained original at the receipt cutoff"
        )
    if document.metadata.get("edition_code") != edition_code:
        raise ValueError(
            "Japan Customs retained history edition differs from the requested edition"
        )
    return document


def read_trade_month(
    path: Path, *, month: date, edition_code: str, known_at: datetime
) -> tuple[WorldTradeObservation, ...]:
    """Read the exact retained commodity month without index reconstruction."""
    return parse_trade_commodity_document(
        _read_trade_history_document(
            path, month=month, edition_code=edition_code, known_at=known_at
        )
    )


def read_country_trade_month(
    path: Path, *, month: date, edition_code: str, known_at: datetime
) -> tuple[CountryTradeTotal, ...]:
    """Read the independent country totals table; leave the World wire unchanged."""
    document = _read_trade_history_document(
        path, month=month, edition_code=edition_code, known_at=known_at
    )
    release = _document_release(document)
    root = read_monthly_release_root(document.payload, release=release)
    rows = read_country_trade_rows_from_root(root, release=release)
    receipt = WorldReceipt.from_document(document, edition=release.edition)
    return tuple(
        CountryTradeTotal(
            partner_code=row.partner_code,
            partner_label=row.partner_label,
            period_start=release.period_start,
            period_end=release.period_end,
            published_on=release.published_on,
            export_edition_status=row.export_edition_status,
            import_edition_status=row.import_edition_status,
            export_value_million_jpy=row.export_value_million_jpy,
            export_value_yoy_percent=row.export_value_yoy_percent,
            import_value_million_jpy=row.import_value_million_jpy,
            import_value_yoy_percent=row.import_value_yoy_percent,
            definition=row.definition,
            receipt=receipt,
        )
        for row in rows
    )

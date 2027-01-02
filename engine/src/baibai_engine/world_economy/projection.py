"""Read one fixed canonical economic copy, without acquisition or machine generation."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    read_documents,
    read_retained_document_receipts,
)
from baibai_engine.data_collection.receipts.native_sources.store import open_read_only_connection
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    WorldCapitalFlow,
    WorldObservation,
    WorldPolicyEvent,
    WorldReceipt,
)
from baibai_engine.machine_analysis.observations.world_economy.profile import (
    WORLD_AREAS,
    WORLD_SOURCE_PROFILE,
    WorldSourceFamily,
)
from baibai_engine.strategy_lab.market_observation import MarketObservation
from baibai_engine.world_economy.view import (
    WorldContent,
    WorldView,
    capital_quarter,
    default_quarter,
)


def _latest_document(
    connection: sqlite3.Connection, source_id: str, *, as_of: date, known_at: datetime
) -> SourceDocument | None:
    selected = None
    for row in read_retained_document_receipts(connection, source_id, cutoff=known_at):
        if row.request_key == "current":
            # A complete bulk dataset may have one stable request identity.
            # Its actual receipt clock, not a made-up publication day, fixes it.
            if selected not in (None, "current"):
                raise ValueError("mixed world source request identity")
            selected = "current"
            continue
        request_day = date.fromisoformat(row.request_key)
        if request_day.isoformat() != row.request_key or selected == "current":
            raise ValueError("world source requires its fixed request identity")
        if request_day <= as_of and (selected is None or row.request_key > selected):
            selected = row.request_key
    if selected is None:
        return None
    return next(read_documents(connection, source_id, request_key=selected, cutoff=known_at))


def verify_world_receipt(
    document: SourceDocument, digest: str, receipt: WorldReceipt | None
) -> None:
    if receipt is None:
        return
    if (
        receipt.source_id != document.source_id
        or receipt.request_key != document.request_key
        or receipt.source_url != document.source_url
        or receipt.body_sha256 != digest
        or receipt.received_at != document.fetched_at
    ):
        raise ValueError("world fact does not match its exact retained original")


def _recent_macro(rows: Sequence[WorldObservation]) -> tuple[WorldObservation, ...]:
    # Keep eight actual quarters or twelve actual months per metric. For daily
    # policy settings, carry only the latest actual day of each available month.
    grouped: dict[tuple[str, str], list[WorldObservation]] = defaultdict(list)
    for row in rows:
        grouped[row.area_id, row.metric].append(row)
    result = []
    for key in sorted(grouped):
        group = sorted(grouped[key], key=lambda row: row.period_start)
        if len({row.period_start for row in group}) != len(group):
            raise ValueError("world source coordinates overlap")
        frequencies = {row.frequency for row in group}
        if len(frequencies) != 1:
            raise ValueError("world metric frequencies differ in one geography")
        if group[0].frequency == "daily":
            months = {row.period_start.replace(day=1): row for row in group}
            group = list(months.values())
        limit = 8 if group[0].frequency == "quarterly" else 12
        result.extend(group[-limit:])
    return tuple(result)


def _recent_capital(rows: Sequence[WorldCapitalFlow]) -> tuple[WorldCapitalFlow, ...]:
    grouped: dict[tuple[str, str], list[WorldCapitalFlow]] = defaultdict(list)
    for row in rows:
        grouped[row.area_id, row.category].append(row)
    result = []
    for key in sorted(grouped):
        group = sorted(grouped[key], key=lambda row: row.period_start)
        if len({row.period_start for row in group}) != len(group):
            raise ValueError("world capital source coordinates overlap")
        result.extend(group[-4:])
    return tuple(result)


def read_world_documents(
    path: Path, *, as_of: date, known_at: datetime
) -> Iterator[tuple[WorldSourceFamily, SourceDocument]]:
    """Select only the explicit world profile in one fixed readonly transaction."""
    if known_at.utcoffset() is None:
        raise ValueError("world projection requires an explicit receipt cutoff")
    with closing(open_read_only_connection(path)) as connection:
        connection.execute("BEGIN")
        for family, source_id in WORLD_SOURCE_PROFILE:
            document = _latest_document(connection, source_id, as_of=as_of, known_at=known_at)
            if document is not None:
                yield family, document


def build_world_view(
    *,
    as_of: date,
    known_at: datetime,
    published_at: datetime,
    macro: Sequence[WorldObservation],
    capital: Sequence[WorldCapitalFlow],
    policies: Sequence[WorldPolicyEvent],
    market_observation: MarketObservation | None,
) -> WorldView:
    """Reduce already verified facts, without fetching or adopting a new source."""
    observed_macro = _recent_macro(macro)
    observed_capital = _recent_capital(capital)
    content = WorldContent(
        common_quarter=default_quarter(observed_macro, as_of=as_of),
        capital_common_quarter=capital_quarter(observed_capital),
        areas=WORLD_AREAS,
        macro=observed_macro,
        capital=observed_capital,
        policies=tuple(
            sorted(policies, key=lambda event: (event.published_on, event.event_id), reverse=True)
        ),
        market_observation=market_observation,
    )
    return WorldView(
        **content.model_dump(),
        generation=content.content_sha256(),
        as_of=as_of,
        known_at=known_at,
        published_at=published_at,
    )

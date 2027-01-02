"""Read one fixed canonical economic copy, without acquisition or machine generation."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import closing
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from baibai_engine.data_collection.providers import (
    world_industrial_production_document,
    world_retail_volume_document,
)
from baibai_engine.data_collection.providers.world_macro_document import OECD_GROWTH_IDS
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    SourceDocumentMetadata,
    read_documents,
    read_retained_document_receipts,
)
from baibai_engine.data_collection.receipts.native_sources.store import (
    open_read_only_connection,
    validate_current_schema,
)
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    WorldCapitalFlow,
    WorldObservation,
    WorldPolicyEvent,
    WorldReceipt,
    WorldTicObservation,
    WorldTradeIndex,
    WorldTradeObservation,
)
from baibai_engine.machine_analysis.observations.world_economy.fx import (
    WorldFxFrame,
    read_fx_frames,
)
from baibai_engine.machine_analysis.observations.world_economy.macro import retained_macro_request
from baibai_engine.machine_analysis.observations.world_economy.profile import (
    WORLD_AREAS,
    WORLD_SOURCE_PROFILE,
    WorldSourceFamily,
)
from baibai_engine.primitives.dates import add_months_clamped
from baibai_engine.strategy_lab.market_observation import MarketObservation, read_market_observation
from baibai_engine.world_economy.view import (
    WorldContent,
    WorldView,
    capital_quarter,
    default_quarter,
)


def _bounded_request_scope(document: SourceDocumentMetadata) -> tuple[date, date] | None:
    """Use QNA/STES declared request end and last returned coordinate, not last nonnull."""
    quarterly = document.source_id in OECD_GROWTH_IDS
    if quarterly:
        requested, _ = retained_macro_request(document)
    elif document.source_id == world_industrial_production_document.SOURCE_ID:
        _, requested = world_industrial_production_document.document_window(document)
    elif document.source_id == world_retail_volume_document.SOURCE_ID:
        _, requested = world_retail_volume_document.document_window(document)
    else:
        return None
    raw = document.metadata.get("last_period")
    if not isinstance(raw, str):
        raise ValueError("bounded world receipt lacks its last returned period")
    returned = date.fromisoformat(raw)
    if (
        raw != returned.isoformat()
        or returned > requested
        or (returned + timedelta(days=1)).day != 1
        or (quarterly and returned.month % 3 != 0)
    ):
        raise ValueError("bounded world receipt has an invalid returned period")
    return requested, returned


def _latest_document(
    connection: sqlite3.Connection, source_id: str, *, as_of: date, known_at: datetime
) -> SourceDocument | None:
    selected = None
    selected_cutoff = known_at
    bounded_receipts: list[tuple[datetime, date, date]] = []
    for row in read_retained_document_receipts(connection, source_id, cutoff=known_at):
        if row.request_key == "current":
            # A complete bulk dataset may have one stable request identity.
            # Its actual receipt clock, not a made-up publication day, fixes it.
            if selected not in (None, "current"):
                raise ValueError("mixed world source request identity")
            selected = "current"
            scope = _bounded_request_scope(row)
            if scope is not None:
                bounded_receipts.append((row.fetched_at, *scope))
            continue
        request_day = date.fromisoformat(row.request_key)
        if request_day.isoformat() != row.request_key or selected == "current":
            raise ValueError("world source requires its fixed request identity")
        if request_day <= as_of and (selected is None or row.request_key > selected):
            selected = row.request_key
    if selected is None:
        return None
    # Adopt receipts chronologically. A historically bounded request cannot
    # remove a previously returned period outside its request, but a newer
    # edition that queried that period may legitimately revise or omit it.
    # An unreported future request boundary alone must not block deeper history.
    returned_through = None
    for fetched_at, requested, returned in sorted(bounded_receipts):
        if returned_through is None or requested >= returned_through:
            selected_cutoff = fetched_at
            returned_through = returned
    return next(read_documents(connection, source_id, request_key=selected, cutoff=selected_cutoff))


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


_QUARTERLY_HISTORY_METRICS = frozenset(
    (
        "real_gdp_qoq",
        "real_gdp_yoy",
        "real_gdp_acceleration_pp",
        "real_exports_qoq",
        "real_exports_yoy",
        "real_imports_qoq",
        "real_imports_yoy",
    )
)
_HOUSEHOLD_CONSUMPTION_HISTORY_METRICS = frozenset(
    ("real_household_consumption_qoq", "real_household_consumption_yoy")
)
_MONTHLY_VOLUME_HISTORY_METRICS = frozenset(
    ("industrial_production_yoy", "manufacturing_production_yoy", "retail_trade_volume_yoy")
)
_QUARTERLY_HISTORY_MONTHS = 57  # Latest quarter plus preceding nineteen calendar quarters.
_HOUSEHOLD_CONSUMPTION_HISTORY_MONTHS = 36  # Latest quarter plus twelve preceding quarters.
_MONTHLY_VOLUME_HISTORY_MONTHS = 59  # Latest month plus preceding fifty-nine calendar months.


def _recent_macro(rows: Sequence[WorldObservation]) -> tuple[WorldObservation, ...]:
    # The display history has a source-specific calendar bound, not a count
    # that could extend a gap into a different period. Other observations and
    # daily policy settings retain the existing short decision scope.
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
            selected = list(months.values())[-12:]
            latest = group[-1]
            if latest.metric == "policy_rate" and latest.status == "missing":
                previous = next(
                    (
                        row
                        for row in reversed(group)
                        if row.status == "observed" and row.receipt == latest.receipt
                    ),
                    None,
                )
                if previous is not None and previous not in selected:
                    selected.append(previous)
                    selected.sort(key=lambda row: row.period_start)
            result.extend(selected)
        elif group[0].metric in _QUARTERLY_HISTORY_METRICS:
            start = add_months_clamped(group[-1].period_start, -_QUARTERLY_HISTORY_MONTHS)
            result.extend(row for row in group if row.period_start >= start)
        elif group[0].metric in _HOUSEHOLD_CONSUMPTION_HISTORY_METRICS:
            start = add_months_clamped(
                group[-1].period_start, -_HOUSEHOLD_CONSUMPTION_HISTORY_MONTHS
            )
            result.extend(row for row in group if row.period_start >= start)
        elif group[0].metric in _MONTHLY_VOLUME_HISTORY_METRICS:
            start = add_months_clamped(group[-1].period_start, -_MONTHLY_VOLUME_HISTORY_MONTHS)
            result.extend(row for row in group if row.period_start >= start)
        else:
            limit = 8 if group[0].frequency == "quarterly" else 12
            result.extend(group[-limit:])
    return tuple(result)


def _recent_capital(rows: Sequence[WorldCapitalFlow]) -> tuple[WorldCapitalFlow, ...]:
    grouped: dict[tuple[str, str], list[WorldCapitalFlow]] = defaultdict(list)
    for row in rows:
        grouped[row.area_id, row.category].append(row)
    result: list[WorldCapitalFlow] = []
    for key in sorted(grouped):
        group = sorted(grouped[key], key=lambda row: row.period_start)
        if len({row.period_start for row in group}) != len(group):
            raise ValueError("world capital source coordinates overlap")
        start = add_months_clamped(group[-1].period_start, -_QUARTERLY_HISTORY_MONTHS)
        result.extend(row for row in group if row.period_start >= start)
    return tuple(result)


def read_world_documents(
    path: Path, *, as_of: date, known_at: datetime
) -> Iterator[tuple[WorldSourceFamily, SourceDocument]]:
    """Select only the explicit world profile in one fixed readonly transaction."""
    if known_at.utcoffset() is None:
        raise ValueError("world projection requires an explicit receipt cutoff")
    with closing(open_read_only_connection(path)) as connection:
        connection.execute("BEGIN")
        validate_current_schema(connection)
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
    trade: Sequence[WorldTradeObservation] = (),
    trade_indices: Sequence[WorldTradeIndex] = (),
    tic: Sequence[WorldTicObservation] = (),
    fx: Sequence[WorldFxFrame] = (),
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
        trade=tuple(
            sorted(
                trade,
                key=lambda row: (
                    row.reporter_area_id,
                    row.partner_code,
                    row.direction,
                    row.commodity_id,
                    row.period_start,
                ),
            )
        ),
        trade_indices=tuple(
            sorted(
                trade_indices,
                key=lambda row: (
                    row.reporter_area_id,
                    row.partner_code,
                    row.direction,
                    row.period_start,
                ),
            )
        ),
        tic=tuple(sorted(tic, key=lambda row: (row.period_start, row.source_line))),
        fx=tuple(sorted(fx, key=lambda frame: frame.observed_at)),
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


def prepare_world_view(
    path: Path, *, as_of: date, known_at: datetime, published_at: datetime
) -> WorldView:
    """Resolve each retained original once and keep the exact receipt on each fact."""
    from baibai_engine.machine_analysis.observations.world_economy.capital import (
        parse_capital_document,
    )
    from baibai_engine.machine_analysis.observations.world_economy.macro import parse_macro_document
    from baibai_engine.machine_analysis.observations.world_economy.policy import (
        parse_policy_document,
    )
    from baibai_engine.machine_analysis.observations.world_economy.tic import parse_tic_document
    from baibai_engine.machine_analysis.observations.world_economy.trade import parse_trade_document

    macro: list[WorldObservation] = []
    capital: list[WorldCapitalFlow] = []
    policies: list[WorldPolicyEvent] = []
    trade: list[WorldTradeObservation] = []
    trade_indices: list[WorldTradeIndex] = []
    tic: list[WorldTicObservation] = []
    for family, document in read_world_documents(path, as_of=as_of, known_at=known_at):
        digest = sha256(document.payload).hexdigest()
        if family == "macro":
            for observation in parse_macro_document(document):
                verify_world_receipt(document, digest, observation.receipt)
                if observation.period_end <= as_of:
                    macro.append(observation)
        elif family == "capital":
            for flow in parse_capital_document(document):
                verify_world_receipt(document, digest, flow.receipt)
                if flow.period_end <= as_of:
                    capital.append(flow)
        elif family == "trade":
            commodities, indices = parse_trade_document(document)
            for row in commodities:
                verify_world_receipt(document, digest, row.receipt)
                if row.period_end <= as_of and row.published_on <= as_of:
                    trade.append(row)
            for index in indices:
                verify_world_receipt(document, digest, index.receipt)
                if index.period_end <= as_of and index.published_on <= as_of:
                    trade_indices.append(index)
        elif family == "tic":
            for tic_row in parse_tic_document(document):
                verify_world_receipt(document, digest, tic_row.receipt)
                if tic_row.period_end <= as_of and tic_row.published_on <= as_of:
                    tic.append(tic_row)
        else:
            for event in parse_policy_document(document):
                verify_world_receipt(document, digest, event.receipt)
                if event.published_on <= as_of:
                    policies.append(event)
    with closing(open_read_only_connection(path)) as connection:
        connection.execute("BEGIN")
        validate_current_schema(connection)
        fx = read_fx_frames(connection, as_of=as_of, known_at=known_at)
    return build_world_view(
        as_of=as_of,
        known_at=known_at,
        published_at=published_at,
        macro=macro,
        capital=capital,
        policies=policies,
        market_observation=read_market_observation(path, as_of=as_of),
        trade=trade,
        trade_indices=trade_indices,
        tic=tic,
        fx=fx,
    )

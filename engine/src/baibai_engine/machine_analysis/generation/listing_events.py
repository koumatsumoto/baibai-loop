"""Read saved JPX listing-event observations from the fixed Market execution input."""

from __future__ import annotations

from datetime import date, datetime
from sqlite3 import Connection

from baibai_engine.machine_analysis.models.market_context.listing_exit_designation import (
    ListingExitDesignation,
    parse_listing_exit_designation,
)
from baibai_engine.machine_analysis.models.market_context.nonpublic_event import (
    NonpublicEvent,
    parse_nonpublic_event,
)


def _known(raw: object, cutoff: datetime) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        observed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return observed if observed.utcoffset() is not None and observed <= cutoff else None


def _latest_list(
    connection: Connection, *, source: str, as_of: date, cutoff: datetime
) -> tuple[str, datetime] | None:
    # Select the complete list before selecting its rows. Explicit absence
    # clears earlier designations; a failed acquisition is not an empty list.
    for day, received in connection.execute(
        "SELECT asof_date,fetched_at_utc FROM jpx_regulation_sources "
        "WHERE source_name=? AND asof_date<=? ORDER BY asof_date DESC",
        (source, as_of.isoformat()),
    ):
        if (observed := _known(received, cutoff)) is not None:
            return day, observed
    return None


def read_listing_exit_designations(
    connection: Connection, *, as_of: date, cutoff: datetime
) -> dict[str, ListingExitDesignation]:
    latest = _latest_list(connection, source="整理銘柄", as_of=as_of, cutoff=cutoff)
    if latest is None:
        return {}
    day, observed = latest
    designations: dict[str, ListingExitDesignation] = {}
    for ticker, fetched in connection.execute(
        "SELECT ticker,fetched_at_utc FROM jpx_regulation_flags "
        "WHERE source_name='整理銘柄' AND flag='整理銘柄' AND asof_date=? ORDER BY ticker",
        (day,),
    ):
        # The plain flag has the same receipt clock as its complete parent
        # list. Supervisory reasons have separate clocks and are not this flag.
        if _known(fetched, cutoff) != observed:
            continue
        if designation := parse_listing_exit_designation(
            {"flag": "整理銘柄", "observed_on": day, "observed_at": observed.isoformat()},
            as_of=as_of,
            cutoff=cutoff,
        ):
            designations[ticker] = designation
    return designations


def read_nonpublic_events(
    connection: Connection, *, as_of: date, cutoff: datetime
) -> dict[str, NonpublicEvent]:
    latest = _latest_list(connection, source="監理銘柄（確認中）", as_of=as_of, cutoff=cutoff)
    if latest is None:
        return {}
    day, _ = latest
    events: dict[str, NonpublicEvent] = {}
    for (
        ticker,
        flag,
        reason,
        fetched,
        designated,
        list_bundle,
        list_name,
        reason_bundle,
        reason_name,
    ) in connection.execute(
        "SELECT ticker,flag,reason_kind,fetched_at_utc,designated_on,"
        "list_bundle_id,list_resource_name,reason_bundle_id,reason_resource_name "
        "FROM jpx_regulation_flags WHERE source_name='整理銘柄' AND asof_date=? "
        "AND flag='監理銘柄（確認中）' AND reason_kind='nonpublic_related' "
        "ORDER BY ticker",
        (day,),
    ):
        observed = _known(fetched, cutoff)
        if observed is None:
            continue
        if event := parse_nonpublic_event(
            {
                "flag": flag,
                "reason_kind": reason,
                "observed_on": day,
                "observed_at": observed.isoformat(),
                "designated_on": designated,
                "list_bundle_id": list_bundle,
                "list_resource_name": list_name,
                "reason_bundle_id": reason_bundle,
                "reason_resource_name": reason_name,
            },
            as_of=as_of,
            cutoff=cutoff,
        ):
            events[ticker] = event
    return events

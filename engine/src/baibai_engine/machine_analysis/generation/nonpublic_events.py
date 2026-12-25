"""Read current supervisory observations once from the fixed Market execution input."""

from __future__ import annotations

from datetime import date, datetime
from sqlite3 import Connection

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


def read_nonpublic_events(
    connection: Connection, *, as_of: date, cutoff: datetime
) -> dict[str, NonpublicEvent]:
    # The complete list's source row exists even when it reports no flags. Select
    # its date before selecting reasons; do not retain a vanished designation from
    # an earlier list or infer that its offer was completed. Failed list acquisition
    # did not replace this observation, whose actual date remains visible.
    latest = next(
        (
            day
            for day, received in connection.execute(
                "SELECT asof_date,fetched_at_utc FROM jpx_regulation_sources "
                "WHERE source_name='監理銘柄（確認中）' AND asof_date<=? ORDER BY asof_date DESC",
                (as_of.isoformat(),),
            )
            if _known(received, cutoff) is not None
        ),
        None,
    )
    if latest is None:
        return {}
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
        (latest,),
    ):
        observed = _known(fetched, cutoff)
        if observed is None:
            continue
        if event := parse_nonpublic_event(
            {
                "flag": flag,
                "reason_kind": reason,
                "observed_on": latest,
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

"""Read saved JPX listing-event observations from the fixed Market execution input."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime
from hashlib import sha256
from sqlite3 import Connection

from baibai_engine.data_collection.providers.jpx.discovery import (
    FILING_DEADLINES_COLLECTION,
    FILING_DEADLINES_RESOURCE,
    FILING_DEADLINES_URL,
    REGULATION_URLS,
)
from baibai_engine.data_collection.providers.jpx.receipts import (
    JPXBundleError,
    read_complete_bundle,
)
from baibai_engine.machine_analysis.models.market_context.listing_exit_designation import (
    ListingExitDesignation,
    SpecialCautionDesignation,
    parse_listing_exit_designation,
    parse_special_caution_designation,
)
from baibai_engine.machine_analysis.models.market_context.nonpublic_event import (
    NonpublicEvent,
    parse_nonpublic_event,
)
from baibai_engine.machine_analysis.observations.disclosures.delistings import (
    DelistingSourceError,
    parse_delisting_page,
)
from baibai_engine.machine_analysis.observations.disclosures.jpx_decode import (
    parse_filing_deadline_extensions,
)
from baibai_engine.machine_analysis.observations.disclosures.jpx_models import JPXProviderError
from baibai_engine.machine_analysis.observations.stocks.universe import ELIGIBLE_MARKETS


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


def _plain_current_designations(
    connection: Connection, *, source: str, as_of: date, cutoff: datetime
) -> Iterator[tuple[str, dict[str, str]]]:
    latest = _latest_list(connection, source=source, as_of=as_of, cutoff=cutoff)
    if latest is None:
        return
    day, observed = latest
    for ticker, fetched in connection.execute(
        "SELECT ticker,fetched_at_utc FROM jpx_regulation_flags "
        "WHERE source_name=? AND flag=? AND asof_date=? ORDER BY ticker",
        (source, source, day),
    ):
        # Plain flags have the complete parent list's receipt clock. The
        # separate supervisory reasons have different clocks and meanings.
        if _known(fetched, cutoff) == observed:
            yield (
                ticker,
                {
                    "flag": source,
                    "observed_on": day,
                    "observed_at": observed.isoformat(),
                },
            )


def read_effective_delistings(
    connection: Connection, *, as_of: date, cutoff: datetime
) -> dict[str, date]:
    """Read dated TSE ordinary-market delistings from the retained regulation index."""
    expected = {name: url.removesuffix("index.html") for name, url in REGULATION_URLS.items()}
    for bundle_id, completed in connection.execute(
        "SELECT bundle_id,completed_at_utc FROM jpx_source_bundles "
        "WHERE collection_name='regulations' AND asof_date<=? AND completed_at_utc IS NOT NULL "
        "ORDER BY asof_date DESC,completed_at_utc DESC,bundle_id DESC",
        (as_of.isoformat(),),
    ):
        if _known(completed, cutoff) is None:
            continue
        try:
            bundle = read_complete_bundle(connection, bundle_id)
            manifest = {
                name: url.removesuffix("index.html")
                for name, url in bundle.expected_resources or ()
            }
            if manifest != expected:
                continue
            response = next(
                item.response for item in bundle.responses if item.resource_name == "上場廃止警告"
            )
            rows = parse_delisting_page(response.body, response.requested_url)
        except (JPXBundleError, DelistingSourceError):
            continue
        return {
            row.ticker: row.delisted_on
            for row in sorted(rows, key=lambda row: row.delisted_on)
            if row.delisted_on <= as_of
            and row.market is not None
            and row.market.upper() in ELIGIBLE_MARKETS
        }
    return {}


def read_listing_exit_designations(
    connection: Connection, *, as_of: date, cutoff: datetime
) -> dict[str, ListingExitDesignation]:
    result = {}
    for ticker, value in _plain_current_designations(
        connection, source="整理銘柄", as_of=as_of, cutoff=cutoff
    ):
        if designation := parse_listing_exit_designation(value, as_of=as_of, cutoff=cutoff):
            result[ticker] = designation
    return result


def read_special_caution_designations(
    connection: Connection, *, as_of: date, cutoff: datetime
) -> dict[str, SpecialCautionDesignation]:
    result = {}
    for ticker, value in _plain_current_designations(
        connection, source="特別注意銘柄", as_of=as_of, cutoff=cutoff
    ):
        if designation := parse_special_caution_designation(value, as_of=as_of, cutoff=cutoff):
            result[ticker] = designation
    return result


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


def read_filing_deadline_extensions(
    connection: Connection, *, as_of: date, cutoff: datetime
) -> dict[str, list[dict[str, str]]]:
    # Like the regulation lists, clear only on a newer complete, valid list.
    # No row means no observed extension, not proof of timely filing.
    for bundle_id, completed in connection.execute(
        "SELECT bundle_id,completed_at_utc FROM jpx_source_bundles "
        "WHERE collection_name=? AND asof_date<=? AND completed_at_utc IS NOT NULL "
        "ORDER BY asof_date DESC,completed_at_utc DESC,bundle_id DESC",
        (FILING_DEADLINES_COLLECTION, as_of.isoformat()),
    ):
        if _known(completed, cutoff) is None:
            continue
        try:
            bundle = read_complete_bundle(connection, bundle_id)
            if bundle.expected_resources != ((FILING_DEADLINES_RESOURCE, FILING_DEADLINES_URL),):
                continue
            (receipt,) = bundle.responses
            response = receipt.response
            rows = parse_filing_deadline_extensions(
                response.body, response.requested_url, response.content_type
            )
        except (JPXBundleError, JPXProviderError):
            continue
        if any(row.approved_on > as_of for row in rows):
            continue
        body_sha = sha256(response.body).hexdigest()
        result: dict[str, list[dict[str, str]]] = {}
        for row in rows:
            result.setdefault(row.ticker, []).append(
                {
                    "report": row.report,
                    "original_deadline": row.original_deadline.isoformat(),
                    "extended_deadline": row.extended_deadline.isoformat(),
                    "approved_on": row.approved_on.isoformat(),
                    "observed_on": bundle.asof_date.isoformat(),
                    "observed_at": response.received_at.isoformat(),
                    "source_url": response.requested_url,
                    "source_bundle_id": bundle.bundle_id,
                    "source_sha256": body_sha,
                }
            )
        return result
    return {}

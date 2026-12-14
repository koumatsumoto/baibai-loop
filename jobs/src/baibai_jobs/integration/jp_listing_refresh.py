"""Refresh the private JP listing section from a verified native J-Quants session."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Literal

from baibai_engine.data_collection.providers.jquants.calendar_native import (
    FixedCalendarL1,
    verify_calendar_selection,
)
from baibai_engine.data_collection.providers.jquants.contracts import JQuantsRequest
from baibai_engine.data_collection.providers.jquants.full_day_native import (
    require_visible_full_day_scopes,
)
from baibai_engine.data_collection.providers.jquants.master_native import ExactMasterReceipt
from baibai_engine.machine_analysis.generation.calendar_inputs import calendar_day_session
from baibai_engine.machine_analysis.observations.stocks.jquants_listing import normalize_jp_listings
from baibai_engine.primitives.time import JST
from baibai_jobs.integration.listing_master_current import (
    ListingMasterStore,
    ListingUpdateStatus,
    refresh_current_listing_master,
)

type JPListingRefreshStatus = ListingUpdateStatus | Literal["closed"]


def refresh_current_jp_listings(
    store: ListingMasterStore,
    *,
    session: date,
    evaluated_at: datetime,
    calendar: FixedCalendarL1,
    master: ExactMasterReceipt | None,
) -> JPListingRefreshStatus:
    """Apply only the caller's selected current cycle and only after native verification.

    A confirmed closure skips the master; it never means "use the closest old
    master". Acquisition already read the exact original; do not replay that pack.
    """
    session_is_open = verified_jp_listing_session(store, session, evaluated_at, calendar)
    if session_is_open is None:
        raise ValueError("native JP calendar cannot prove the current cash-equity session")
    if not session_is_open:
        return "closed"

    request, received_at = _exact_master_request(master, session=session, evaluated_at=evaluated_at)
    capture = normalize_jp_listings(request.pages, session=session)
    return refresh_current_listing_master(
        store,
        market="JP",
        session=capture.session,
        source="jquants-equities-master",
        received_at=received_at,
        observations=capture.observations,
        complete=True,
    )


def verified_jp_listing_session(
    store: ListingMasterStore, session: date, evaluated_at: datetime, calendar: FixedCalendarL1
) -> bool | None:
    if evaluated_at.utcoffset() is None:
        raise ValueError("current JP listing refresh requires an evaluation timezone")
    if session > evaluated_at.astimezone(JST).date():
        raise ValueError("current JP listing session has not started in Japan")
    day = session.isoformat()
    calendar_head = calendar.value()
    scopes = verify_calendar_selection(
        store,
        scopes={day: calendar_head["days"].get(day, {})},
        receipts=calendar_head["receipts"],
        evaluated_at=evaluated_at,
    )
    return calendar_day_session(scopes[day])


def is_latest_open_jp_listing_session(
    store: ListingMasterStore, session: date, evaluated_at: datetime, calendar: FixedCalendarL1
) -> bool:
    """Keep a delayed scheduled roster eligible only through verified closed dates."""
    today = evaluated_at.astimezone(JST).date()
    if session >= today:
        return False
    dates = [
        (session + timedelta(days=offset)).isoformat()
        for offset in range((today - session).days + 1)
    ]
    calendar_head = calendar.value()
    indexed = calendar_head["days"]
    if any(day not in indexed for day in dates):
        return False
    scopes = verify_calendar_selection(
        store,
        scopes={day: indexed[day] for day in dates},
        receipts=calendar_head["receipts"],
        evaluated_at=evaluated_at,
    )
    return calendar_day_session(scopes[dates[0]]) is True and all(
        calendar_day_session(scopes[day]) is False for day in dates[1:]
    )


def _exact_master_request(
    exact: ExactMasterReceipt | None,
    *,
    session: date,
    evaluated_at: datetime,
) -> tuple[JQuantsRequest, datetime]:
    if exact is None:
        raise ValueError("current JP listing master requires a resolved exact-date receipt")
    day = session.isoformat()
    scope = exact.fixed.value()["scopes"].get(day, {})
    adopted = scope.get("adopted")
    if not adopted or scope.get("failure") or scope.get("held"):
        raise ValueError("current JP listing master requires a resolved exact-date receipt")
    require_visible_full_day_scopes((scope,), evaluated_at)
    receipt = exact.original
    if (
        receipt.request_id != adopted
        or receipt.first_query != {"date": day}
        or receipt.request is None
        or receipt.error is not None
    ):
        raise ValueError("native JP master original differs from the selected exact date")
    # An early publication for this explicit session is valid once the session
    # starts. Use the real latest page receipt, not the confirmation/retry clock.
    received_at = receipt.last_received_at
    if received_at is None or received_at > evaluated_at:
        raise ValueError("native JP master original is later than the evaluation clock")
    return receipt.request, received_at

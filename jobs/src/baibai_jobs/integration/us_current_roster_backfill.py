"""Store a closed SIP day by the actual current Alpaca roster, not the historical universe."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from typing import Annotated
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from httpx2 import BaseTransport
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from baibai_engine.data_collection.providers.alpaca import is_alpaca_symbol
from baibai_engine.data_collection.providers.alpaca_http import (
    AlpacaCredentials,
    receive_paper_calendar,
    receive_paper_us_assets,
)
from baibai_engine.data_collection.providers.alpaca_sip_native import (
    AlpacaSIPDay,
    Digest,
    merge_alpaca_sip_day,
)
from baibai_engine.data_collection.providers.nasdaq_symbols import US_PRIMARY_VENUES
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    ListingMasterRow,
    ListingSlice,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
)
from baibai_engine.storage.json import canonical_json
from baibai_engine.storage.objects.json import put_private, read_private
from baibai_engine.storage.objects.r2 import LakePublishError, ObjectStore, R2Error
from baibai_jobs.integration.us_daily_handoff import paced_sip_bar_reader
from baibai_jobs.integration.us_daily_native import (
    alpaca_sip_coverage_counts,
    prepare_alpaca_sip_day,
)
from baibai_jobs.integration.us_daily_plan import plan_alpaca_current_roster_backfill
from baibai_jobs.integration.us_daily_prices import (
    collect_planned_us_daily_prices,
    native_sip_scope,
    require_native_sip_scope,
)

_CURRENT_ROSTER_PREFIX = "l1/alpaca/sip-daily/current-roster/v1/"
_MAX_BYTES = 8 * 1024 * 1024
_NY = ZoneInfo("America/New_York")


@dataclass(frozen=True, slots=True)
class USCurrentRosterSIPDay:
    """One historical price session observed with a later, explicitly nonhistorical roster."""

    roster: CurrentListingMarket
    prices: AlpacaSIPDay
    sha256: str


def _key(session: date) -> str:
    return _CURRENT_ROSTER_PREFIX + session.isoformat() + ".json"


class _RosterEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    received_at: AwareDatetime
    received_count: Annotated[int, Field(ge=1)]
    assets_sha256: Digest
    targets: tuple[tuple[str, str, UUID], ...]

    def as_listing(self) -> CurrentListingMarket:
        if not 0 < len(self.targets) <= self.received_count:
            raise ValueError("invalid current-roster SIP backfill target count")
        day = self.received_at.astimezone(_NY).date()
        rows = []
        for venue, symbol, asset_id in self.targets:
            if venue not in US_PRIMARY_VENUES or not is_alpaca_symbol(symbol):
                raise ValueError("invalid current-roster SIP backfill target")
            rows.append(
                ListingMasterRow(
                    key=(venue, symbol),
                    security_name=None,
                    issue_type=None,
                    listing_state="listed",
                    instrument_id=f"us:alpaca:{asset_id}",
                    identity_since=day,
                    identity_observed_at=self.received_at,
                )
            )
        return CurrentListingMarket(
            slice=ListingSlice("US", day, tuple(sorted(rows, key=lambda row: row.key))),
            source=ALPACA_ASSETS_SOURCE,
            received_at=self.received_at,
            received_count=self.received_count,
            alpaca_assets_sha256=self.assets_sha256,
        )


class _BackfillWire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    current_roster: _RosterEvidence
    prices: AlpacaSIPDay


def _decode(payload: bytes, session: date) -> USCurrentRosterSIPDay:
    wire = _BackfillWire.model_validate_json(payload)
    roster = wire.current_roster.as_listing()
    day = wire.prices
    if day.session != session:
        raise ValueError("current-roster SIP backfill differs from its requested session")
    plan = plan_alpaca_current_roster_backfill(
        roster, price_session=session, closed_at=day.closed_at
    )
    if plan is None or any(
        row.received_at < roster.received_at for row in (*day.bars, *day.zero_volume)
    ):
        raise ValueError("current-roster SIP backfill lacks its post-close roster evidence")
    require_native_sip_scope(day, plan, closed_at=day.closed_at)
    return USCurrentRosterSIPDay(roster, day, sha256(payload).hexdigest())


def read_current_roster_sip_backfill(
    store: ObjectStore, *, session: date
) -> USCurrentRosterSIPDay | None:
    """Read scoped L1 independently of the point-in-time US daily object."""
    saved = read_private(store, _key(session), max_bytes=_MAX_BYTES)
    return _decode(saved.payload, session) if saved is not None else None


def _result(
    record: USCurrentRosterSIPDay, *, status: str, report: dict[str, object]
) -> tuple[int, dict[str, object]]:
    day = record.prices
    if day.unverified:
        status = "partial"
    elif not day.bars:
        status = "no_observations"
    return int(status not in {"saved", "already_saved"}), {
        **report,
        "status": status,
        "closed_at": day.closed_at.isoformat(),
        "roster_received_at": record.roster.received_at.isoformat(),
        "roster_assets": record.roster.received_count,
        **alpaca_sip_coverage_counts(day),
    }


def run_current_roster_sip_backfill(
    store: ObjectStore,
    *,
    session: date,
    run_created_at: datetime,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
) -> tuple[int, dict[str, object]]:
    """Write the explicit past session to scoped L1, leaving the current master untouched."""
    started = clock()
    report: dict[str, object] = {
        "scope": "current_alpaca_roster",
        "historical_listing_identity_verified": False,
        "session": session.isoformat(),
    }
    if (
        started.utcoffset() is None
        or run_created_at.utcoffset() is None
        or run_created_at > started
    ):
        raise ValueError("current-roster SIP backfill requires a valid real run clock")
    key = _key(session)
    prior = read_private(store, key, max_bytes=_MAX_BYTES)
    existing = _decode(prior.payload, session) if prior is not None else None
    if existing is not None and not existing.prices.unverified:
        return _result(existing, status="already_saved", report=report)

    calendar, wire = receive_paper_calendar(
        session, session, credentials=credentials, transport=transport, clock=clock
    )
    if calendar.problem is not None:
        report.update(status="calendar_unavailable", reason=calendar.problem)
        if wire is not None:
            report["http_status"] = wire.response.status_code
        return 1, report
    trading = calendar.session(session)
    if trading is None or trading.close_at > run_created_at:
        return 1, {**report, "status": "session_not_closed"}

    if existing is None:
        receipt = receive_paper_us_assets(credentials=credentials, transport=transport, clock=clock)
        current = prepare_alpaca_research_inventory(receipt).current
    else:
        current = existing.roster  # Keep the actual source and scope of the original attempt.
    cutoff = clock()
    if (
        current.received_at > cutoff
        or calendar.received_at is None
        or calendar.received_at > cutoff
    ):
        raise ValueError("current-roster SIP backfill receipts are newer than the read clock")
    plan = plan_alpaca_current_roster_backfill(
        current, price_session=session, closed_at=trading.close_at
    )
    if plan is None:
        return 1, {**report, "status": "scope_unavailable"}
    read_page, retry = paced_sip_bar_reader(
        credentials=credentials, transport=transport, clock=clock
    )
    collection = collect_planned_us_daily_prices(
        plan,
        closed_at=trading.close_at,
        cutoff=cutoff,
        attempt_id=uuid4(),
        clock=clock,
        transport=read_page,
        previous_day=existing.prices if existing is not None else None,
        wait_and_retry=retry,
    )
    http_errors = sorted(
        {
            capture.pages[-1].response.status_code
            for receipt in collection.receipts
            if (capture := receipt.capture) is not None and capture.failure == "http_status"
        }
    )
    if http_errors:
        report["http_errors"] = http_errors
    prices = prepare_alpaca_sip_day(collection)
    if existing is not None:
        prices = merge_alpaca_sip_day(existing.prices, prices)
        if prices == existing.prices:
            return _result(existing, status="already_saved", report=report)
    if len(prices.unverified) == prices.expected:
        return 1, {
            **report,
            "status": "prices_unavailable",
            **alpaca_sip_coverage_counts(prices),
        }

    assets_sha256 = current.alpaca_assets_sha256
    if assets_sha256 is None:
        raise ValueError("current-roster SIP backfill requires an Alpaca Assets receipt")
    by_symbol, _ = native_sip_scope(plan)
    evidence = _RosterEvidence(
        received_at=current.received_at,
        received_count=current.received_count,
        assets_sha256=assets_sha256,
        targets=tuple(
            (mic, symbol, by_symbol[symbol])
            for mic, symbol in sorted(target.listing_key for target in plan.targets)
        ),
    )
    payload = canonical_json(
        _BackfillWire(current_roster=evidence, prices=prices).model_dump(mode="json")
    )
    validated = _decode(payload, session)
    uncertain = None
    try:
        put_private(
            store,
            key,
            payload,
            previous_etag=None if prior is None else prior.etag,
            max_bytes=_MAX_BYTES,
            single_attempt=True,
        )
    except R2Error as error:
        if not error.transport_uncertain:
            raise
        uncertain = error
    # An uncertain write can already be current. Read that exact result once,
    # without sending another PUT or treating another writer's bytes as our own.
    saved = read_private(store, key, max_bytes=_MAX_BYTES)
    if saved is not None and saved.payload == payload:
        return _result(validated, status="saved", report=report)
    if uncertain is not None:
        raise uncertain
    raise LakePublishError("current-roster SIP backfill write could not be confirmed")

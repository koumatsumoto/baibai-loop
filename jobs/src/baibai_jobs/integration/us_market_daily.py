"""Run the US L1 inputs alongside, not inside, the JP Machine publication."""

from __future__ import annotations

import argparse
import json
import logging
import os
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, suppress
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic_ns
from uuid import uuid4
from zoneinfo import ZoneInfo

from httpx2 import BaseTransport, HTTPTransport, Request, Response

from baibai_engine.data_collection.providers.alpaca_calendar import (
    USRegularSession,
)
from baibai_engine.data_collection.providers.alpaca_http import (
    AlpacaCredentials,
    receive_paper_us_assets,
)
from baibai_engine.data_collection.providers.alpaca_sip_native import (
    AlpacaSIPDay,
    SavedAlpacaSIPDay,
    read_alpaca_sip_day,
    save_alpaca_sip_day,
)
from baibai_engine.data_collection.providers.sec_edgar_native import SecOriginalStore
from baibai_engine.data_collection.transport.http import (
    AcquisitionDeadlineExceeded,
    wait_for_read_retry,
)
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    AlpacaResearchInventory,
    matches_alpaca_listing_receipt,
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
    decode_current_listing_market,
    encode_current_listing_master,
)
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    LakePublishError,
    R2Error,
    R2OperationStopped,
)
from baibai_jobs.integration.listing_master_current import (
    ListingMasterStore,
    apply_listing_market_update,
    read_current_listing_market,
    read_current_listing_master_bytes,
)
from baibai_jobs.integration.market_l1_cycle import L1PriceStage, run_market_l1_cycle
from baibai_jobs.integration.us_daily_handoff import (
    alpaca_paper_credentials_from_env,
    paced_sip_bar_reader,
    receive_us_daily_calendar,
)
from baibai_jobs.integration.us_daily_native import (
    alpaca_sip_coverage_counts,
    prepare_alpaca_sip_day,
    retain_verified_sip_trades,
)
from baibai_jobs.integration.us_daily_plan import plan_alpaca_current_roster_prices
from baibai_jobs.integration.us_daily_prices import (
    collect_planned_us_daily_prices,
    latest_closed_us_session,
    native_sip_scope,
    unverified_sip_symbols,
)
from baibai_jobs.integration.us_history_current import retain_current_us_split_prices
from baibai_jobs.integration.us_research_request import read_research_request
from baibai_jobs.integration.us_sec_daily import (
    CaptureUSSecIdentity,
    USSecDailyTarget,
    USSecIdentityTarget,
)
from baibai_jobs.integration.us_sec_financial_read import (
    incomplete_sec_replay_base,
    read_fixed_us_sec_financial,
)
from baibai_jobs.integration.us_sec_prepared import (
    PreparedUSFinancialPin,
    prepare_us_financial,
    save_prepared_us_financial,
)
from baibai_jobs.integration.us_sec_source import (
    USSecDailySource,
    USSecSourceConfig,
    sec_store_within,
)
from baibai_jobs.integration.us_sip_request_window import (
    SIPDailyRequestPending,
    sip_daily_request_end,
)
from baibai_jobs.integration.us_split_current import (
    read_current_us_split_wire,
    read_saved_split_financial_pin,
    save_current_us_split,
    split_acquisition_status,
)
from baibai_jobs.integration.us_split_starter import acquire_us_split_starter
from baibai_jobs.schedule import USMarketRunOriginExpired, us_market_run_origin

_LOG = logging.getLogger(__name__)
_NY = ZoneInfo("America/New_York")
_SEC_ACQUISITION_BUDGET = timedelta(minutes=15)
_SEC_REPLAY_EXTENSION = timedelta(minutes=10)
_SEC_RESUME_FILINGS_BUDGET = timedelta(minutes=2)
_SEC_IDENTITY_BUDGET = timedelta(minutes=8)
_SEC_IDENTITY_RESERVE = timedelta(minutes=5)
_SEC_FILINGS_LIMIT = 64
_SEC_CONTACT_EMAIL = "system@baibai-loop.dev"
type _PriorPriceReceipt = tuple[dict[str, object], SavedAlpacaSIPDay | None]


def _now() -> datetime:
    return datetime.now(UTC)


def _receipts(status: str, day: AlpacaSIPDay) -> dict[str, object]:
    if status in {"saved", "already_saved"} and not day.bars and not day.unverified:
        # A complete response may have no traded bars, even with zero-volume rows.
        status = "no_observations"
    return {
        "status": status,
        "session": day.session.isoformat(),
        "closed_at": day.closed_at.isoformat(),
        "scope_sha256": day.scope_sha256,
        **alpaca_sip_coverage_counts(day),
    }


def _save_previous_prices(
    store: ListingMasterStore,
    *,
    listing: CurrentListingMarket | None,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
    session: USRegularSession | None,
    price_only: bool,
) -> _PriorPriceReceipt:
    if session is None:
        return {"status": "no_closed_session"}, None
    day = session.trading_date
    saved = read_alpaca_sip_day(store, session=day)
    if saved is not None:
        if saved.day.closed_at != session.close_at:
            raise ValueError("stored SIP session differs from the verified close")
        if not saved.day.unverified:
            return _receipts("already_saved", saved.day), saved
    basis: dict[str, object] = {
        "session": day.isoformat(),
        "closed_at": session.close_at.astimezone(UTC).isoformat(),
    }
    cutoff = clock()
    plan = plan_alpaca_current_roster_prices(
        listing, price_session=day, closed_at=session.close_at, cutoff=cutoff
    )
    if plan is None:
        if saved is not None:
            return {
                **_receipts("partial", saved.day),
                "retry_status": "current_targets_unavailable",
            }, saved
        return {**basis, "status": "current_targets_unavailable"}, None
    assert listing is not None
    basis["listing_session"] = listing.slice.session.isoformat()
    basis["listing_received_at"] = listing.received_at.isoformat()
    if listing.slice.session < cutoff.astimezone(_NY).date():
        basis["listing_warning"] = "older_master"
    # A matching scope can resume missing groups. An independent capture may replace
    # a partial only in the ordinary path, not with a later roster for an earlier close.
    fresh = False
    retry_symbols = None
    if saved is not None:
        scope = native_sip_scope(plan)
        fresh = scope[1] != saved.day.scope_sha256
        if fresh and (price_only or listing.slice.session > day):
            return {
                **_receipts("partial", saved.day),
                "retry_status": "request_scope_changed",
            }, saved
        if not fresh:
            try:
                retry_symbols = unverified_sip_symbols(
                    saved.day, plan, scope, closed_at=session.close_at
                )
            except ValueError:
                return {
                    **_receipts("partial", saved.day),
                    "retry_status": "request_scope_changed",
                }, saved

    try:
        request_end_at = sip_daily_request_end(day, close_at=session.close_at, checked_at=cutoff)
    except SIPDailyRequestPending:
        return {**basis, "status": "pending_historical_sip"}, saved
    if request_end_at is not None:
        basis["sip_request_end_at"] = request_end_at.isoformat()
    read, should_retry = paced_sip_bar_reader(
        credentials=credentials, transport=transport, clock=clock
    )
    received = collect_planned_us_daily_prices(
        plan,
        request_end_at=request_end_at,
        closed_at=session.close_at,
        cutoff=cutoff,
        attempt_id=uuid4(),
        clock=clock,
        transport=read,
        retry_symbols=retry_symbols,
        wait_and_retry=should_retry,
    )
    http_failures = [
        capture.pages[-1].response
        for receipt in received.receipts
        if (capture := receipt.capture) is not None and capture.failure == "http_status"
    ]
    attempted = prepare_alpaca_sip_day(received)
    if fresh and saved is not None:
        current = retain_verified_sip_trades(attempted, saved.day, plan)
        stored = save_alpaca_sip_day(store, current, replace_partial=saved.sha256)
    else:
        stored = save_alpaca_sip_day(store, attempted)
    if stored is None:
        result: dict[str, object] = {**basis, "status": "prices_unavailable"}
        # An attempted fixed roster is known even when no response is admissible.
        if any(item.capture is not None for item in received.receipts):
            result.update(
                scope_sha256=attempted.scope_sha256, **alpaca_sip_coverage_counts(attempted)
            )
    elif fresh and saved is not None and stored.sha256 == saved.sha256:
        result = {
            **_receipts("partial", saved.day),
            "retry_status": "current_capture_did_not_replace_previous_prices",
        }
    else:
        # Reused trades can complete the saved scope without completing this refresh.
        partial = bool(stored.day.unverified or (fresh and attempted.unverified))
        result = {**_receipts("partial" if partial else "saved", stored.day), **basis}
    if fresh:
        result["current_target_observations"] = len(attempted.bars) + len(attempted.zero_volume)
    if received.requests_stopped:
        result["requests_stopped"] = True
    if http_failures:
        result["http_errors"] = sorted({failure.status_code for failure in http_failures})
        if reason := next(
            (failure.provider_reason for failure in http_failures if failure.provider_reason), None
        ):
            result["provider_reason"] = reason
    return result, stored


def _receive_current_assets(
    current: CurrentListingMarket | None,
    session: USRegularSession | None,
    *,
    now_ny_day: date,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
) -> tuple[AlpacaResearchInventory | None, dict[str, object]]:
    """Observe today's roster, without replacing a different session's master."""
    if session is None:
        return None, {"status": "market_closed", "session": now_ny_day.isoformat()}
    day = session.trading_date.isoformat()
    if current is not None and matches_alpaca_listing_receipt(
        current, session=session.trading_date
    ):
        if current.received_at > clock():
            raise ValueError("current US roster receipt is later than the run clock")
        return None, {
            "status": "already_current",
            "session": day,
            "received_at": current.received_at.isoformat(),
            "received_assets": current.received_count,
        }
    if clock().astimezone(_NY).date() != session.trading_date:
        return None, {"status": "refresh_date_changed", "session": day}
    receipt = receive_paper_us_assets(credentials=credentials, transport=transport, clock=clock)
    if receipt.received_at.astimezone(_NY).date() != session.trading_date:
        return None, {"status": "refresh_date_changed", "session": day}
    inventory = prepare_alpaca_research_inventory(receipt, previous=current)
    return inventory, {"status": "observed", "session": day}


def _refresh_current_master(
    store: ListingMasterStore, inventory: AlpacaResearchInventory
) -> dict[str, object]:
    projected = inventory.current
    day = projected.slice.session
    empty_projection = False

    def replace_us(prior: CurrentListingMarket | None) -> CurrentListingMarket | None:
        nonlocal empty_projection
        # A concurrent JP write changes the file version, not the observed US inventory.
        if prior is not None:
            if matches_alpaca_listing_receipt(prior, session=day):
                return prior
            if prior.slice.session > day:
                return None
        inventory.check_receipt_order(prior)
        empty_projection = not projected.slice.rows
        return None if empty_projection else projected

    status = apply_listing_market_update(store, "US", replace_us)
    return {
        "status": "no_eligible_assets" if empty_projection else status,
        "session": day.isoformat(),
        "received_at": projected.received_at.isoformat(),
        "received_assets": projected.received_count,
    }


def _refresh_split_starter(
    store: ListingMasterStore,
    *,
    listing_bytes: bytes | None,
    raw: SavedAlpacaSIPDay | None,
    master_stopped: bool,
    sip_stopped: bool,
    run_created_at: datetime,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
) -> str:
    # An ordinary failure refreshing today's roster does not invalidate yesterday's source.
    if master_stopped:
        return "unavailable:R2OperationStopped"
    if raw is None or not raw.day.bars:
        return "raw_unavailable"
    day = raw.day
    # Stop starting optional I/O at the cutoff, leaving room before the workflow's
    # 90-minute timeout. This does not cancel an in-flight request.
    cutoff = min(clock() + timedelta(minutes=15), run_created_at + timedelta(minutes=80))

    def checked_clock() -> datetime:
        now = clock()
        if now >= cutoff:
            raise AcquisitionDeadlineExceeded("US split warmup budget exhausted")
        return now

    def wait(seconds: float) -> None:
        if checked_clock() + timedelta(seconds=seconds) >= cutoff:
            raise AcquisitionDeadlineExceeded("US split warmup retry exceeds its budget")
        wait_for_read_retry(seconds)

    class CheckedTransport(BaseTransport):
        def handle_request(self, request: Request) -> Response:
            # The native receipt clock also runs after the response. Check starts separately.
            checked_clock()
            return transport.handle_request(request)

    checked_clock()
    disposition = split_acquisition_status(
        store, session=day.session, raw_sha256=raw.sha256, listing_bytes=listing_bytes
    )
    if disposition.r2_http_status in {401, 403, 429}:
        return "unavailable:r2_rejected"
    if disposition.status != "acquire":
        return disposition.status
    if sip_stopped:
        return "not_attempted:sip_paused"
    if listing_bytes is None:
        return "current_targets_unavailable"
    source = acquire_us_split_starter(
        listing_bytes=listing_bytes,
        raw_day=raw,
        credentials=credentials,
        transport=CheckedTransport(),
        clock=checked_clock,
        wait=wait,
    )
    if source is None:
        return "source_unavailable"
    checked_clock()
    saved = save_current_us_split(
        store, source, raw_day=raw, preflight=disposition, before_write=lambda: clock() < cutoff
    )
    if saved == "updated":
        retain_current_us_split_prices(
            store, source, may_start=lambda: clock() + timedelta(seconds=45) < cutoff
        )
    return "budget_exhausted" if saved == "cutoff" else saved


def _capture_sec_identity(
    store: ListingMasterStore,
    capture: CaptureUSSecIdentity,
    *,
    session: USRegularSession | None,
    deadline: datetime,
    clock: Callable[[], datetime],
) -> str:
    if session is None:
        return "market_closed"
    day_ends = datetime.combine(session.trading_date + timedelta(days=1), time.min, tzinfo=_NY)
    deadline = min(deadline, day_ends)
    if clock() >= deadline:
        return "capture_window_closed"
    latest = read_current_listing_market(store, "US")
    # The saved roster selects issuers; its receipt date is not the SEC observation date.
    if (
        latest is None
        or not matches_alpaca_listing_receipt(latest, session=latest.slice.session)
        or latest.received_at > clock()
    ):
        return "current_listing_unavailable"
    if clock() >= deadline:
        return "capture_window_closed"
    captured = capture(USSecIdentityTarget(latest), deadline=deadline)
    # The producer must use the same deadline to admit actual receipts. Retain
    # this status check so a late return cannot be advertised as same-date success.
    return captured if clock() < deadline else "capture_window_closed"


def _sec_filing_target(
    listing: CurrentListingMarket | None,
    raw: SavedAlpacaSIPDay | None,
) -> USSecDailyTarget | str:
    if raw is None or not raw.day.bars:
        return "raw_unavailable"
    if listing is None or not listing.slice.rows:
        return "current_targets_unavailable"
    return USSecDailyTarget(listing, raw.day.closed_at)


def _advance_sec_filings(
    source: USSecDailySource,
    *,
    target: USSecIdentityTarget,
    deadline: datetime,
    clock: Callable[[], datetime],
    research_listing: tuple[str, str] | None = None,
    exact_listing: bool = False,
) -> dict[str, object]:
    if clock() >= deadline:
        return {"status": "budget_exhausted"}
    if research_listing is None:
        result = source.advance_periodic_filings(
            target, deadline=deadline, max_filings=_SEC_FILINGS_LIMIT, exact_listing=exact_listing
        )
    else:
        result = source.advance_periodic_filings(
            target, deadline=deadline, max_filings=1, research_listing=research_listing
        )
    if clock() >= deadline:
        status = "budget_exhausted"
    elif (
        (exact_listing and result.exact_identity_unavailable)
        or result.checkpoint is None
        or target.current_identity(
            result.checkpoint.checkpoint,
            cutoff=clock(),
            exact_listing=exact_listing or research_listing is not None,
        )
        is None
    ):
        status = "current_sec_identity_unavailable"
    else:
        status = "checked"
    counts: Counter[str] = Counter(result.outcomes.values())
    missing_facts = counts.pop("companyfacts_unavailable", 0)
    report: dict[str, object] = {
        "status": status,
        "attempted": len(result.outcomes),
        "ready": counts.pop("ready", 0),
        **counts,
    }
    if missing_facts:
        # A verified envelope without the filing is distinct from an unverified fetch.
        no_matching_row = len(result.companyfacts_no_matching_row)
        report["companyfacts"] = {
            "no_matching_row": no_matching_row,
            "not_verified": missing_facts - no_matching_row,
        }
    if research_listing is not None:
        report["research_latest"] = result.research_latest or "request_window_closed"
    if result.discovery_status is not None:
        report["discovery_status"] = result.discovery_status
    return report


def _sec_skip_after_rejection(error: Exception) -> str | None:
    # Ordinary storage failures leave independent phases available. An explicit denial
    # from their shared R2 store must not cause a second attempt in the next phase.
    if isinstance(error, R2Error) and error.http_status in {401, 403, 429}:
        return "not_attempted:r2_rejected"
    return None


def _read_sec_split_pin(
    store: ListingMasterStore,
    raw: SavedAlpacaSIPDay,
    *,
    deadline: datetime,
    clock: Callable[[], datetime],
) -> PreparedUSFinancialPin | str:
    if clock() >= deadline:
        return "budget_exhausted"
    found = read_current_us_split_wire(store)
    cutoff = clock()
    if cutoff >= deadline:
        return "budget_exhausted"
    if found is None:
        return "split_unavailable"
    split, digest, body = found
    day = raw.day
    if (split.session, split.raw_closed_at) != (
        day.session,
        day.closed_at,
    ) or not day.closed_at <= split.cutoff <= cutoff:
        return "split_mismatch"
    return PreparedUSFinancialPin.from_split(split, sha256=digest, body=body)


@contextmanager
def _time_sec_phase(elapsed_ms: dict[str, int], phase: str) -> Iterator[None]:
    started = monotonic_ns()
    try:
        yield
    finally:
        elapsed_ms[phase] = (monotonic_ns() - started) // 1_000_000


def _prepare_sec_financial(
    store: ListingMasterStore,
    source: USSecDailySource,
    *,
    raw: SavedAlpacaSIPDay,
    deadline: datetime,
    clock: Callable[[], datetime],
    elapsed_ms: dict[str, int],
) -> str:
    with _time_sec_phase(elapsed_ms, "split_pin"):
        pin = _read_sec_split_pin(store, raw, deadline=deadline, clock=clock)
    if isinstance(pin, str):
        return pin
    return _prepare_pinned_financial(
        store,
        source.store_within,
        pin,
        deadline=deadline,
        clock=clock,
        elapsed_ms=elapsed_ms,
    )


def _prepare_pinned_financial(
    store: ListingMasterStore,
    store_within: Callable[[datetime], SecOriginalStore],
    pin: PreparedUSFinancialPin,
    *,
    deadline: datetime,
    clock: Callable[[], datetime],
    elapsed_ms: dict[str, int],
    complete_only: bool = False,
) -> str:
    def within_budget() -> bool:
        return clock() < deadline

    cutoff = clock()
    if cutoff >= deadline:
        return "budget_exhausted"
    partial_transport = False

    def note_partial_transport() -> None:
        nonlocal partial_transport
        partial_transport = True

    # Fresh runs and resumes replay the same pinned originals. Only verified R2
    # reads may overlap; EDGAR acquisition and the evidence cutoff stay fixed.
    with _time_sec_phase(elapsed_ms, "original_replay"):
        data = read_fixed_us_sec_financial(
            store_within(deadline),
            pin.target,
            cutoff=cutoff,
            within_budget=within_budget,
            parallel_window=deadline - cutoff,
            on_partial_transport=note_partial_transport,
        )
    prepared_at = clock()
    if prepared_at >= deadline:
        return "budget_exhausted"
    if data is None:
        return "source_unavailable"
    if complete_only and incomplete_sec_replay_base(data.reference) is not None:
        return "partial"
    with _time_sec_phase(elapsed_ms, "prepare_save"):
        packet = prepare_us_financial(pin, data, prepared_at=prepared_at)
        status = save_prepared_us_financial(
            store, packet, before_write=within_budget, partial_transport=partial_transport
        )
    return "budget_exhausted" if status == "cutoff" else status


def run_us_saved_financial(
    store: SecOriginalStore,
    *,
    run_created_at: datetime,
    clock: Callable[[], datetime],
) -> tuple[int, dict[str, object]]:
    """Prepare only the current verified saved US inputs, under the existing writer."""
    started = clock()
    us_market_run_origin(run_created_at, started, allow_next_ny_day=True)
    deadline = min(
        started + _SEC_ACQUISITION_BUDGET + _SEC_REPLAY_EXTENSION,
        run_created_at + timedelta(minutes=80),
    )
    report: dict[str, object] = {"scope": "prepare-saved"}
    status = "budget_exhausted"
    if started < deadline:
        window = sec_store_within(store, deadline=deadline, clock=clock)
        assert isinstance(window, CheckedObjectMetadataReader)
        elapsed_ms: dict[str, int] = {}
        try:
            with _time_sec_phase(elapsed_ms, "split_pin"):
                pin = read_saved_split_financial_pin(window, cutoff=started)
            if clock() < deadline:
                if isinstance(pin, str):
                    status = pin
                else:
                    report["session"] = pin.target.price_session.isoformat()
                    status = _prepare_pinned_financial(
                        window,
                        lambda _: window,
                        pin,
                        deadline=deadline,
                        clock=clock,
                        elapsed_ms=elapsed_ms,
                        complete_only=True,
                    )
        except AcquisitionDeadlineExceeded:
            status = "budget_exhausted"
        report["elapsed_ms"] = elapsed_ms
    report["sec_prepared"] = status
    return int(status not in {"updated", "unchanged"}), report


def _saved_sec_identity_target(
    store: Boto3R2Store,
    *,
    deadline: datetime,
    clock: Callable[[], datetime],
) -> USSecIdentityTarget | None:
    window = sec_store_within(store, deadline=deadline, clock=clock)
    assert isinstance(window, CheckedObjectMetadataReader)
    listing = read_current_listing_market(window, "US")
    if (
        listing is None
        or not matches_alpaca_listing_receipt(listing, session=listing.slice.session)
        or listing.received_at > clock()
    ):
        return None
    return USSecIdentityTarget(listing)


def run_us_saved_sec_intake(
    store: Boto3R2Store,
    *,
    run_created_at: datetime,
    transport: BaseTransport,
    clock: Callable[[], datetime],
) -> tuple[int, dict[str, object]]:
    """Advance SEC originals only, from the already received roster and identity."""
    started = clock()
    us_market_run_origin(run_created_at, started)
    deadline = min(started + _SEC_RESUME_FILINGS_BUDGET, run_created_at + timedelta(minutes=80))
    report: dict[str, object] = {"scope": "acquire-sec-saved"}
    if started >= deadline:
        return 1, {**report, "sec_filings": {"status": "budget_exhausted"}}
    try:
        target = _saved_sec_identity_target(store, deadline=deadline, clock=clock)
    except AcquisitionDeadlineExceeded:
        return 1, {**report, "sec_filings": {"status": "budget_exhausted"}}
    if target is None:
        return 1, {**report, "sec_filings": {"status": "current_targets_unavailable"}}
    report["listing_session"] = target.listing.slice.session.isoformat()
    filing_started = clock()
    report["filing_budget_ms"] = max(0, (deadline - filing_started) // timedelta(milliseconds=1))
    elapsed_ms: dict[str, int] = {}
    source = USSecDailySource(
        store, USSecSourceConfig(contact_email=_SEC_CONTACT_EMAIL), transport, clock=clock
    )
    try:
        with _time_sec_phase(elapsed_ms, "filing_acquisition"):
            filings = _advance_sec_filings(
                source, target=target, deadline=deadline, clock=clock, exact_listing=True
            )
    except (Exception, R2OperationStopped) as error:
        filings = {"status": "unavailable:" + type(error).__name__}
    report["sec_filings"] = filings
    report["elapsed_ms"] = elapsed_ms
    return int(filings["status"] != "checked"), report


def run_us_named_sec_research(
    store: Boto3R2Store,
    *,
    run_created_at: datetime,
    request_digest: str,
    transport: BaseTransport,
    clock: Callable[[], datetime],
) -> tuple[int, dict[str, object]]:
    """Acquire only the named issuer, using already verified listing identity."""
    started = clock()
    us_market_run_origin(run_created_at, started)
    deadline = min(started + _SEC_ACQUISITION_BUDGET, run_created_at + timedelta(minutes=80))
    if started >= deadline:
        return 1, {
            "sec_filings": {
                "status": "budget_exhausted",
                "research_latest": "request_window_closed",
            }
        }
    request = read_research_request(store, request_digest, today=started.astimezone(_NY).date())
    target = _saved_sec_identity_target(store, deadline=deadline, clock=clock)
    if target is None:
        return 1, {
            "sec_filings": {
                "status": "current_targets_unavailable",
                "research_latest": "listing_unavailable",
            }
        }
    source = USSecDailySource(
        store, USSecSourceConfig(contact_email=_SEC_CONTACT_EMAIL), transport, clock=clock
    )
    filings = _advance_sec_filings(
        source,
        target=target,
        deadline=deadline,
        clock=clock,
        research_listing=(request.venue, request.ticker),
    )
    complete = filings["status"] == "checked" and filings.get("research_latest") in {
        "ready",
        "already_saved",
        "amendment_originals",
    }
    return int(not complete), {"sec_filings": filings}


def run_us_market_daily(
    store: ListingMasterStore,
    *,
    run_created_at: datetime,
    scheduled: bool,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
    capture_sec_identity: CaptureUSSecIdentity | None = None,
    sec_source: USSecDailySource | None = None,
) -> tuple[int, dict[str, object]]:
    origin = us_market_run_origin(run_created_at, clock(), allow_next_ny_day=True)
    today = origin.astimezone(_NY).date()
    calendar, wire = receive_us_daily_calendar(
        credentials=credentials, transport=transport, clock=clock
    )
    checked_at = clock()
    checked_day = checked_at.astimezone(_NY).date() if checked_at.utcoffset() is not None else None
    price_only = checked_day == today + timedelta(days=1)
    if (
        calendar.problem is not None
        or calendar.received_at is None
        or checked_day is None
        or calendar.received_at > checked_at
        or (checked_day != today and not price_only)
        or calendar.is_open(today) is None
    ):
        denied = {"http_status": wire.response.status_code} if wire is not None else {}
        return 1, {"status": "calendar_unavailable", "reason": calendar.problem, **denied}
    try:
        pin = read_current_listing_master_bytes(store)
        previous = decode_current_listing_market(pin, "US") if pin is not None else None
    except (LakePublishError, OSError, ValueError) as error:
        _LOG.warning("US current target list could not be read: %s", type(error).__name__)
        previous = None
    # Verify the calendar now but do not let queue/start delays pick a different close.
    session_cutoff = checked_at
    closed_session = latest_closed_us_session(calendar, cutoff=session_cutoff, close_as_of=origin)
    today_session = calendar.session(today) if not price_only else None
    inventory = None
    assets_status: dict[str, object]
    if price_only:
        # The original close remains valid, but later identity must not be assigned to it.
        assets_status = {"status": "refresh_date_changed", "session": today.isoformat()}
    else:
        try:
            inventory, assets_status = _receive_current_assets(
                previous,
                today_session,
                now_ny_day=today,
                credentials=credentials,
                transport=transport,
                clock=clock,
            )
        except Exception as error:
            assets_status = {"status": "failed", "reason": type(error).__name__}
    current_targets = (
        inventory.current if inventory is not None and inventory.current.slice.rows else previous
    )

    def acquire_prices() -> L1PriceStage[_PriorPriceReceipt]:
        try:
            prices, raw = _save_previous_prices(
                store,
                listing=current_targets,
                credentials=credentials,
                transport=transport,
                clock=clock,
                session=closed_session,
                price_only=price_only,
            )
        except R2OperationStopped:
            return L1PriceStage(
                ({"status": "failed", "reason": "R2OperationStopped"}, None), "retry", "store"
            )
        except Exception as error:
            return L1PriceStage(
                ({"status": "failed", "reason": type(error).__name__}, None), "retry"
            )
        outcome = (prices, raw)
        if prices["status"] in {"saved", "already_saved"}:
            return L1PriceStage(outcome, "ready")
        if prices["status"] == "no_closed_session":
            return L1PriceStage(outcome, "not_due")
        if prices["status"] == "no_observations":
            return L1PriceStage(outcome, "no_observations")
        return L1PriceStage(outcome, "retry")

    def refresh_current() -> dict[str, object]:
        if inventory is None:
            return assets_status
        try:
            return _refresh_current_master(store, inventory)
        except (Exception, R2OperationStopped) as error:
            return {"status": "failed", "reason": type(error).__name__}

    price, master = run_market_l1_cycle(
        acquire_prices=acquire_prices,
        refresh_current=refresh_current,
    )
    prices, raw = price.handoff
    if master is None:
        master = (
            assets_status
            if inventory is None
            else {"status": "failed", "reason": "R2OperationStopped"}
        )
    master_stopped = price.stop == "store" or master.get("reason") == "R2OperationStopped"
    complete = not master_stopped and (
        (raw is not None and bool(raw.day.bars))
        or (
            price.resolution == "not_due"
            and master["status"] in {"market_closed", "already_current", "updated", "unchanged"}
        )
    )
    listing_bytes = (
        encode_current_listing_master({"US": current_targets})
        if current_targets is not None and prices.get("retry_status") != "request_scope_changed"
        else None
    )
    try:
        split = _refresh_split_starter(
            store,
            listing_bytes=listing_bytes,
            raw=raw,
            master_stopped=master_stopped,
            sip_stopped=prices.get("requests_stopped") is True,
            run_created_at=run_created_at,
            credentials=credentials,
            transport=transport,
            clock=clock,
        )
    except AcquisitionDeadlineExceeded:
        split = "budget_exhausted"
    except R2OperationStopped:
        split = "unavailable:R2OperationStopped"
        complete = False
    except Exception as error:
        split = (
            "unavailable:r2_rejected"
            if _sec_skip_after_rejection(error) is not None
            else "unavailable:" + type(error).__name__
        )
    report: dict[str, object] = {
        "sip_prices": prices,
        "listing_master": master,
        "split_technical": split,
    }
    if sec_source is not None:
        capture_sec_identity = sec_source.capture_identity
    if capture_sec_identity is not None:
        already_stopped = (
            master_stopped
            or prices.get("reason") == "R2OperationStopped"
            or split == "unavailable:R2OperationStopped"
        )
        stop_status = "unavailable:R2OperationStopped" if already_stopped else None
        if split == "unavailable:r2_rejected":
            stop_status = "not_attempted:r2_rejected"
        # Finish D/P's work before storing today's identity, which rotates the checkpoint.
        # Reserve a share of the remaining budget for that independent capture.
        started = clock()
        job_deadline = run_created_at + timedelta(minutes=80)
        deadline = min(started + _SEC_ACQUISITION_BUDGET, job_deadline)
        reserve = (
            min(_SEC_IDENTITY_RESERVE, max(timedelta(), (deadline - started) / 2))
            if today_session is not None
            else timedelta()
        )
        financial_deadline = deadline - reserve
        elapsed_ms: dict[str, int] = {}
        filing_target = _sec_filing_target(current_targets, raw)
        if sec_source is not None:
            can_prepare = raw is not None and split in {"updated", "unchanged", "covered"}
            verified_manual_resume = (
                not scheduled
                and not price_only
                and price.resolution == "ready"
                and prices["status"] == "already_saved"
                and split == "covered"
            )
            if stop_status is not None:
                report["sec_filings"] = {"status": stop_status}
            elif isinstance(filing_target, str):
                report["sec_filings"] = {"status": filing_target}
            else:
                try:
                    acquire_by = financial_deadline
                    filing_started = clock()
                    if can_prepare:
                        # Keep the established share unless a regular manual resume already has
                        # the exact saved raw scope and split. Still make time for acquisition.
                        acquire_by -= max(timedelta(), financial_deadline - filing_started) / 2
                        if verified_manual_resume:
                            acquire_by = min(
                                acquire_by, filing_started + _SEC_RESUME_FILINGS_BUDGET
                            )
                    report["filing_budget_ms"] = max(
                        0, (acquire_by - filing_started) // timedelta(milliseconds=1)
                    )
                    with _time_sec_phase(elapsed_ms, "filing_acquisition"):
                        report["sec_filings"] = _advance_sec_filings(
                            sec_source, target=filing_target, deadline=acquire_by, clock=clock
                        )
                except R2OperationStopped:
                    report["sec_filings"] = {"status": "unavailable:R2OperationStopped"}
                    complete = False
                    stop_status = "unavailable:R2OperationStopped"
                except Exception as error:
                    report["sec_filings"] = {"status": "unavailable:" + type(error).__name__}
                    stop_status = _sec_skip_after_rejection(error)

            if stop_status is not None:
                report["sec_prepared"] = stop_status
            elif isinstance(filing_target, str):
                report["sec_prepared"] = filing_target
            elif not can_prepare or raw is None:
                report["sec_prepared"] = "split_unavailable"
            else:
                # Replaying saved originals can outlast the acquisition share. Extend only
                # this stage, without increasing the EDGAR request window or job cutoff.
                replay_deadline = min(deadline + _SEC_REPLAY_EXTENSION, job_deadline)
                financial_deadline = replay_deadline - reserve
                try:
                    report["sec_prepared"] = _prepare_sec_financial(
                        store,
                        sec_source,
                        raw=raw,
                        deadline=financial_deadline,
                        clock=clock,
                        elapsed_ms=elapsed_ms,
                    )
                except AcquisitionDeadlineExceeded:
                    report["sec_prepared"] = "budget_exhausted"
                except R2OperationStopped:
                    report["sec_prepared"] = "unavailable:R2OperationStopped"
                    complete = False
                    stop_status = "unavailable:R2OperationStopped"
                except Exception as error:
                    report["sec_prepared"] = "unavailable:" + type(error).__name__
                    stop_status = _sec_skip_after_rejection(error)
        try:
            if stop_status is not None:
                report["sec_identity"] = stop_status
            elif price_only:
                report["sec_identity"] = "capture_window_closed"
            else:
                identity_started = clock()
                identity_deadline = deadline
                if "original_replay" in elapsed_ms:
                    # Shift only the existing reserve if replay used part of it.
                    identity_deadline = min(job_deadline, max(deadline, identity_started + reserve))
                report["sec_identity"] = _capture_sec_identity(
                    store,
                    capture_sec_identity,
                    session=today_session,
                    deadline=min(identity_deadline, identity_started + _SEC_IDENTITY_BUDGET),
                    clock=clock,
                )
        except R2OperationStopped:
            report["sec_identity"] = "unavailable:R2OperationStopped"
            complete = False
        except Exception as error:
            report["sec_identity"] = "unavailable:" + type(error).__name__
        if elapsed_ms:
            report["elapsed_ms"] = elapsed_ms
        outcome = report.get("sec_prepared")
        if outcome in ("budget_exhausted", "unavailable:R2OperationStopped"):
            # Entry can stop at the deadline before I/O; timings do not establish cause.
            with suppress(Exception):  # A broken diagnostic sink must not mask the result.
                _LOG.warning(
                    "US SEC preparation outcome=%s last_timed_phase=%s budget_ms=%s"
                    " split_pin_ms=%s filing_acquisition_ms=%s original_replay_ms=%s"
                    " prepare_save_ms=%s",
                    outcome,
                    next(reversed(elapsed_ms), "not_run"),
                    max(0, (financial_deadline - started) // timedelta(milliseconds=1)),
                    elapsed_ms.get("split_pin", "not_run"),
                    elapsed_ms.get("filing_acquisition", "not_run"),
                    elapsed_ms.get("original_replay", "not_run"),
                    elapsed_ms.get("prepare_save", "not_run"),
                )
    return int(not complete), report


def main(
    argv: list[str] | None = None, *, capture_sec_identity: CaptureUSSecIdentity | None = None
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-created-at", required=True, type=datetime.fromisoformat)
    parser.add_argument("--event", required=True, choices=("schedule", "workflow_dispatch"))
    parser.add_argument(
        "--scope", choices=("acquire", "prepare-saved", "acquire-sec-saved"), default="acquire"
    )
    args = parser.parse_args(argv)
    digest = os.environ.get("SEC_RESEARCH_REQUEST")
    if args.scope != "acquire" and (args.event != "workflow_dispatch" or digest):
        parser.error(f"{args.scope} requires manual dispatch without a research request")
    if digest and args.event != "workflow_dispatch":
        parser.error("named SEC research requires manual dispatch")
    try:
        bucket = os.environ.get("R2_STORES_BUCKET") or "baibai-stores"
        if args.scope == "prepare-saved":
            with closing(Boto3R2Store(bucket=bucket, verify_put_with_head=False)) as saved_store:
                code, report = run_us_saved_financial(
                    saved_store, run_created_at=args.run_created_at, clock=_now
                )
            print(json.dumps(report, sort_keys=True))
            return code
        if digest or args.scope == "acquire-sec-saved":
            with (
                closing(Boto3R2Store(bucket=bucket, verify_put_with_head=False)) as store,
                HTTPTransport(trust_env=False, retries=0) as transport,
            ):
                if digest:
                    code, report = run_us_named_sec_research(
                        store,
                        run_created_at=args.run_created_at,
                        request_digest=digest,
                        transport=transport,
                        clock=_now,
                    )
                else:
                    code, report = run_us_saved_sec_intake(
                        store, run_created_at=args.run_created_at, transport=transport, clock=_now
                    )
            print(json.dumps(report, sort_keys=True))
            return code
        credentials = alpaca_paper_credentials_from_env()
        with (
            closing(Boto3R2Store(bucket=bucket, verify_put_with_head=False)) as store,
            HTTPTransport(trust_env=False, retries=0) as transport,
        ):
            code, report = run_us_market_daily(
                store,
                run_created_at=args.run_created_at,
                scheduled=args.event == "schedule",
                credentials=credentials,
                transport=transport,
                clock=_now,
                capture_sec_identity=capture_sec_identity,
                sec_source=(
                    USSecDailySource(
                        store,
                        USSecSourceConfig(contact_email=_SEC_CONTACT_EMAIL),
                        transport,
                        clock=_now,
                    )
                    if capture_sec_identity is None
                    else None
                ),
            )
    except USMarketRunOriginExpired:
        code, report = 1, {"status": "failed", "reason": "run_origin_expired"}
    except (Exception, R2OperationStopped) as error:
        code, report = 1, {"status": "failed", "reason": type(error).__name__}
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())

"""Run the US L1 inputs alongside, not inside, the JP Machine publication."""

from __future__ import annotations

import argparse
import json
import logging
import os
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, suppress
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic_ns
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from httpx2 import BaseTransport, HTTPTransport, Request, Response

from baibai_engine.data_collection.providers.alpaca_assets import AlpacaAssetsReceipt
from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarReading,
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
from baibai_engine.data_collection.transport.http import (
    AcquisitionDeadlineExceeded,
    wait_for_read_retry,
)
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    matches_alpaca_listing_receipt,
    matches_alpaca_previous_listing,
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
    decode_current_listing_master,
    encode_current_listing_master,
)
from baibai_engine.storage.objects.r2 import Boto3R2Store, R2OperationStopped
from baibai_jobs.integration.listing_master_current import (
    ListingMasterStore,
    apply_listing_market_update,
    read_current_listing_master,
    read_current_listing_master_bytes,
)
from baibai_jobs.integration.market_l1_cycle import L1PriceStage, run_market_l1_cycle
from baibai_jobs.integration.us_current_roster_backfill import run_current_roster_sip_backfill
from baibai_jobs.integration.us_daily_handoff import (
    alpaca_paper_credentials_from_env,
    receive_us_daily_calendar,
    receive_us_daily_prices,
)
from baibai_jobs.integration.us_daily_native import (
    alpaca_sip_coverage_counts,
    prepare_alpaca_sip_day,
)
from baibai_jobs.integration.us_daily_plan import plan_current_alpaca_research_prices
from baibai_jobs.integration.us_daily_prices import (
    latest_closed_us_session,
    require_native_sip_scope,
)
from baibai_jobs.integration.us_previous_listing import (
    read_previous_us_listing,
    save_previous_us_listing,
)
from baibai_jobs.integration.us_sec_daily import (
    CaptureUSSecIdentity,
    USSecDailyTarget,
    USSecIdentityTarget,
)
from baibai_jobs.integration.us_sec_financial_read import read_fixed_us_sec_financial
from baibai_jobs.integration.us_sec_prepared import (
    PreparedUSFinancialPin,
    prepare_us_financial,
    save_prepared_us_financial,
)
from baibai_jobs.integration.us_sec_source import USSecDailySource, USSecSourceConfig
from baibai_jobs.integration.us_sip_request_window import (
    SIPDailyRequestPending,
    sip_daily_request_end,
)
from baibai_jobs.integration.us_split_current import (
    SplitAcquisitionCheck,
    read_current_us_split_wire,
    read_us_split_retry_listing,
    save_current_us_split,
    save_us_split_retry_listing,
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
type _ListingPin = tuple[bytes, CurrentListingMarket]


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
    calendar: AlpacaCalendarReading,
    *,
    origin: datetime,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
    session_cutoff: datetime,
    session: USRegularSession | None,
    previous_session: date | None,
    select_listing: Callable[[SavedAlpacaSIPDay | None], _ListingPin | None],
) -> _PriorPriceReceipt:
    if session is None:
        return {"status": "no_closed_session"}, None
    day = session.trading_date
    saved = read_alpaca_sip_day(store, session=day)
    if saved is not None and saved.day.closed_at != session.close_at:
        raise ValueError("stored SIP session differs from the verified close")
    selected = select_listing(saved) if previous_session is not None else None
    basis: dict[str, object] = {
        "session": day.isoformat(),
        "closed_at": session.close_at.astimezone(UTC).isoformat(),
    }
    if previous_session is not None:
        basis["expected_listing_session"] = previous_session.isoformat()
    if selected is None:
        status = (
            "previous_trading_session_unavailable"
            if previous_session is None
            else "previous_listing_unavailable"
        )
        if saved is not None and not saved.day.unverified:
            # Reuse saved data as-is; a missing roster cannot attest its original scope.
            return {**_receipts("already_saved", saved.day), **basis, "scope_status": status}, saved
        return {**basis, "status": status}, None
    _, current = selected
    assert previous_session is not None
    basis = {
        "session": day.isoformat(),
        "closed_at": basis["closed_at"],
        "listing_session": current.slice.session.isoformat(),
        "listing_received_at": current.received_at.isoformat(),
    }
    if current.slice.session != previous_session:
        basis["expected_listing_session"] = previous_session.isoformat()
        basis["listing_warning"] = (
            "older_master" if current.slice.session < previous_session else "same_day_master"
        )
        _LOG.warning(
            "US listing master %s used for price session %s (preferred %s)",
            current.slice.session,
            day,
            previous_session,
        )
    if saved is not None and not saved.day.unverified:
        plan = plan_current_alpaca_research_prices(
            current,
            today_open=False,
            price_session=day,
            price_close_at=session.close_at,
            cutoff=clock(),
            adjustment="raw",
            previous_session=previous_session,
        )
        if plan is None:
            return {**basis, "status": "prices_unavailable"}, None
        try:
            require_native_sip_scope(saved.day, plan, closed_at=session.close_at)
        except ValueError:
            # Do not rewrite a previously saved date or pass an unmatched RAW to split/SEC.
            return {
                **_receipts("saved_scope_mismatch", saved.day),
                "expected_listing_session": previous_session.isoformat(),
            }, None
        return {**_receipts("already_saved", saved.day), **basis}, saved
    try:
        request_end_at = sip_daily_request_end(day, close_at=session.close_at, checked_at=clock())
    except SIPDailyRequestPending:
        return {**basis, "status": "pending_historical_sip"}, None
    if request_end_at is not None:
        basis["sip_request_end_at"] = request_end_at.isoformat()
    received = receive_us_daily_prices(
        current,
        calendar=calendar,
        credentials=credentials,
        transport=transport,
        clock=clock,
        attempt_id=uuid4(),
        expected_session=day,
        session_cutoff=session_cutoff,
        close_as_of=origin,
        request_end_at=request_end_at,
        previous_session=previous_session,
        previous_day=saved.day if saved is not None else None,
    )
    if received is None:
        return {**basis, "status": "prices_unavailable"}, None
    http_failures = [
        capture.pages[-1].response
        for receipt in received.receipts
        if (capture := receipt.capture) is not None and capture.failure == "http_status"
    ]
    attempted = prepare_alpaca_sip_day(received)
    stored = save_alpaca_sip_day(store, attempted)
    if stored is None:
        result: dict[str, object] = {**basis, "status": "prices_unavailable"}
        # An attempted fixed roster is known even when no response is admissible.
        if any(item.capture is not None for item in received.receipts):
            result.update(
                scope_sha256=attempted.scope_sha256, **alpaca_sip_coverage_counts(attempted)
            )
    else:
        result = {**_receipts("partial" if stored.day.unverified else "saved", stored.day), **basis}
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
) -> tuple[AlpacaAssetsReceipt | None, dict[str, object]]:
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
    return receipt, {"status": "observed", "session": day}


def _refresh_current_master(
    store: ListingMasterStore,
    receipt: AlpacaAssetsReceipt,
    session: USRegularSession,
) -> dict[str, object]:
    day = session.trading_date.isoformat()
    empty_projection = False

    def replace_us(prior: CurrentListingMarket | None) -> CurrentListingMarket | None:
        nonlocal empty_projection
        # Replan only against the same current-file CAS, preserving a concurrent JP update.
        if prior is not None:
            if matches_alpaca_listing_receipt(prior, session=session.trading_date):
                return prior
            if prior.slice.session > session.trading_date:
                return None
        projected = prepare_alpaca_research_inventory(receipt, previous=prior).current
        empty_projection = not projected.slice.rows
        return None if empty_projection else projected

    def preserve_outgoing(prior: CurrentListingMarket) -> None:
        if prior.slice.session < session.trading_date and matches_alpaca_listing_receipt(
            prior, session=prior.slice.session
        ):
            # A JP-only retry sees the same sidecar and adds no duplicate write.
            save_previous_us_listing(store, prior)

    status = apply_listing_market_update(store, "US", replace_us, before_replace=preserve_outgoing)
    return {
        "status": "no_eligible_assets" if empty_projection else status,
        "session": day,
        "received_at": receipt.received_at.isoformat(),
        "received_assets": len(receipt.assets),
    }


def _refresh_split_starter(
    store: ListingMasterStore,
    *,
    listing_pin: _ListingPin | None,
    previous_session: date | None,
    raw: SavedAlpacaSIPDay | None,
    master_stopped: bool,
    run_created_at: datetime,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
    preflight: SplitAcquisitionCheck | None,
) -> str:
    # An ordinary failure refreshing today's roster does not invalidate yesterday's source.
    if master_stopped:
        return "unavailable:R2OperationStopped"
    if raw is None or raw.day.unverified or not raw.day.bars:
        return "raw_unavailable"
    day = raw.day
    if listing_pin is None or previous_session is None:
        return "previous_listing_unavailable"
    pin, listing = listing_pin
    if not matches_alpaca_previous_listing(
        listing, session=day.session, previous_session=previous_session, close_at=day.closed_at
    ):
        return "previous_listing_unavailable"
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
    disposition = preflight or split_acquisition_status(
        store, session=day.session, raw_sha256=raw.sha256, listing_bytes=pin
    )
    if disposition.status != "acquire":
        return disposition.status
    source = acquire_us_split_starter(
        listing_bytes=pin,
        raw_day=raw,
        previous_session=previous_session,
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
    latest = read_current_listing_master(store).get("US")
    if (
        latest is None
        or not matches_alpaca_listing_receipt(latest, session=session.trading_date)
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
    listing_pin: _ListingPin | None,
    raw: SavedAlpacaSIPDay | None,
    *,
    previous_session: date | None,
) -> USSecDailyTarget | str:
    if raw is None or raw.day.unverified or not raw.day.bars:
        return "raw_unavailable"
    day = raw.day
    if listing_pin is None or previous_session is None:
        return "previous_listing_unavailable"
    _, listing = listing_pin
    if not matches_alpaca_previous_listing(
        listing, session=day.session, previous_session=previous_session, close_at=day.closed_at
    ):
        return "previous_listing_unavailable"
    return USSecDailyTarget(listing, day.closed_at, previous_session=previous_session)


def _advance_sec_filings(
    source: USSecDailySource,
    *,
    target: USSecDailyTarget,
    deadline: datetime,
    clock: Callable[[], datetime],
) -> dict[str, object]:
    if clock() >= deadline:
        return {"status": "budget_exhausted"}
    result = source.advance_periodic_filings(
        target, deadline=deadline, max_filings=_SEC_FILINGS_LIMIT
    )
    if clock() >= deadline:
        status = "budget_exhausted"
    elif (
        result.checkpoint is None
        or result.checkpoint.checkpoint.preclose_identity(
            listing_session=target.listing.slice.session,
            listing_sha256=target.listing_sha256,
            price_close_at=target.price_close_at,
            previous_session=target.previous_session,
        )
        is None
    ):
        status = "preclose_sec_identity_unavailable"
    else:
        status = "checked"
    report: dict[str, object] = {
        "status": status,
        "attempted": len(result.outcomes),
        "ready": sum(outcome == "ready" for outcome in result.outcomes.values()),
    }
    missing_facts = sum(
        outcome == "companyfacts_unavailable" for outcome in result.outcomes.values()
    )
    if missing_facts:
        # Report only counts; issuer IDs, receipt payloads and URLs stay private.
        no_matching_row = len(result.companyfacts_no_matching_row)
        report["companyfacts"] = {
            "no_matching_row": no_matching_row,
            "not_verified": missing_facts - no_matching_row,
        }
    unreadable = sum(
        outcome == "retained_original_not_verified" for outcome in result.outcomes.values()
    )
    if unreadable:
        report["retained_original_not_verified"] = unreadable
    if result.discovery_status is not None:
        report["discovery_status"] = result.discovery_status
    return report


def _read_sec_split_pin(
    store: ListingMasterStore,
    raw: SavedAlpacaSIPDay,
    *,
    deadline: datetime,
    clock: Callable[[], datetime],
    previous_session: date,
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
    if (
        split.raw_sha256 != raw.sha256
        or split.raw_scope_sha256 != day.scope_sha256
        or split.raw_expected != day.expected
        or (split.session, split.raw_closed_at) != (day.session, day.closed_at)
        or not day.closed_at <= split.cutoff <= cutoff
    ):
        return "split_mismatch"
    pin = PreparedUSFinancialPin.from_split(split, sha256=digest, body=body)
    if pin.target.previous_session != previous_session:
        return "split_mismatch"
    return pin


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
    target: USSecDailyTarget,
    raw: SavedAlpacaSIPDay,
    deadline: datetime,
    clock: Callable[[], datetime],
    elapsed_ms: dict[str, int],
    recovered: PreparedUSFinancialPin | None = None,
    parallel_replay: bool = False,
) -> str:
    def within_budget() -> bool:
        return clock() < deadline

    previous_session = target.previous_session
    if previous_session is None:
        return "previous_listing_unavailable"
    pin: PreparedUSFinancialPin | str
    if recovered is None:
        with _time_sec_phase(elapsed_ms, "split_pin"):
            pin = _read_sec_split_pin(
                store, raw, deadline=deadline, clock=clock, previous_session=previous_session
            )
    else:
        pin = recovered
    if isinstance(pin, str):
        return pin
    if pin.target.listing_sha256 != target.listing_sha256:
        return "split_mismatch"

    cutoff = clock()
    if cutoff >= deadline:
        return "budget_exhausted"
    # This job owns the optional SEC R2 traffic. Do not refetch prices, reach a
    # provider, or move the fixed evidence clock while reading the originals.
    with _time_sec_phase(elapsed_ms, "original_replay"):
        data = read_fixed_us_sec_financial(
            source.store_within(deadline),
            pin.target,
            cutoff=cutoff,
            previous_reference=None,
            within_budget=within_budget,
            parallel_window=deadline - cutoff if parallel_replay else None,
        )
    prepared_at = clock()
    if prepared_at >= deadline:
        return "budget_exhausted"
    if data is None:
        return "source_unavailable"
    with _time_sec_phase(elapsed_ms, "prepare_save"):
        packet = prepare_us_financial(pin, data, prepared_at=prepared_at)
        status = save_prepared_us_financial(store, packet, before_write=within_budget)
    return "budget_exhausted" if status == "cutoff" else status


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
    origin = us_market_run_origin(
        run_created_at, clock(), scheduled=scheduled, allow_next_ny_day=True
    )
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
    pin = read_current_listing_master_bytes(store)
    previous = decode_current_listing_master(pin).get("US") if pin is not None else None
    # Verify the calendar now but do not let queue/start delays pick a different close.
    session_cutoff = checked_at
    closed_session = latest_closed_us_session(calendar, cutoff=session_cutoff, close_as_of=origin)
    previous_session = (
        calendar.previous_session_date(closed_session) if closed_session is not None else None
    )
    today_session = calendar.session(today) if not price_only else None
    assets_receipt = None
    assets_status: dict[str, object]
    if price_only:
        # The original close remains valid, but later identity must not be assigned to it.
        assets_status = {"status": "refresh_date_changed", "session": today.isoformat()}
    else:
        try:
            assets_receipt, assets_status = _receive_current_assets(
                previous,
                today_session,
                now_ny_day=today,
                credentials=credentials,
                transport=transport,
                clock=clock,
            )
        except Exception as error:
            assets_status = {"status": "failed", "reason": type(error).__name__}
    price_listing: _ListingPin | None = None
    rolling_price_listing = False
    retry_pin_status = None
    retry_deadline = run_created_at + timedelta(minutes=80)

    def select_price_listing(saved: SavedAlpacaSIPDay | None) -> _ListingPin | None:
        nonlocal retry_pin_status, price_listing, rolling_price_listing
        if closed_session is None or previous_session is None:
            return None
        eligible: list[tuple[_ListingPin, bool]] = []

        def consider(candidate: _ListingPin, *, rolling: bool) -> None:
            listing = candidate[1]
            if matches_alpaca_previous_listing(
                listing,
                session=closed_session.trading_date,
                previous_session=previous_session,
                close_at=closed_session.close_at,
            ):
                eligible.append((candidate, rolling))

        if previous is not None:
            consider((encode_current_listing_master({"US": previous}), previous), rolling=False)
        if eligible and eligible[0][0][1].slice.session == previous_session and saved is None:
            price_listing, rolling_price_listing = eligible[0]
            return price_listing
        retained = read_previous_us_listing(store)
        if retained is not None:
            consider(retained, rolling=True)
        eligible.sort(
            key=lambda item: (
                item[0][1].slice.session == previous_session,
                item[0][1].received_at,
            ),
            reverse=True,
        )

        def matches_saved(candidate: _ListingPin, raw: SavedAlpacaSIPDay) -> bool:
            plan = plan_current_alpaca_research_prices(
                candidate[1],
                today_open=False,
                price_session=closed_session.trading_date,
                price_close_at=closed_session.close_at,
                cutoff=session_cutoff,
                adjustment="raw",
                closed_session_pin=True,
                previous_session=previous_session,
            )
            if plan is None:
                return False
            try:
                require_native_sip_scope(raw.day, plan, closed_at=closed_session.close_at)
            except ValueError:
                return False
            return True

        if eligible and eligible[0][0][1].slice.session == previous_session:
            preferred, rolling = eligible[0]
            if saved is None or matches_saved(preferred, saved):
                price_listing, rolling_price_listing = preferred, rolling
                return price_listing
        if clock() < retry_deadline:
            try:
                retry = read_us_split_retry_listing(
                    store,
                    session=closed_session,
                    raw=saved,
                    cutoff=clock(),
                    previous_session=previous_session,
                )
                if (
                    retry is not None
                    and clock() < retry_deadline
                    and (
                        saved is not None
                        or retry[1].slice.session == previous_session
                        or not eligible
                        or retry[1].received_at >= eligible[0][0][1].received_at
                    )
                ):
                    price_listing = retry
                    retry_pin_status = "reused"
                    return price_listing
            except R2OperationStopped:
                retry_pin_status = "unavailable:R2OperationStopped"
                raise
            except Exception as error:
                retry_pin_status = "unavailable:" + type(error).__name__
                if isinstance(error, ValueError):
                    if eligible and eligible[0][0][1].slice.session == previous_session:
                        price_listing, rolling_price_listing = eligible[0]
                    return price_listing
        if saved is not None:
            for candidate, rolling in eligible:
                if matches_saved(candidate, saved):
                    price_listing, rolling_price_listing = candidate, rolling
                    return price_listing
        if price_listing is None and eligible:
            # Keep the established scope-mismatch diagnostic when no pin fits.
            price_listing, rolling_price_listing = eligible[0]
        return price_listing

    def acquire_prices() -> L1PriceStage[_PriorPriceReceipt]:
        try:
            prices, raw = _save_previous_prices(
                store,
                calendar,
                origin=origin,
                credentials=credentials,
                transport=transport,
                clock=clock,
                session_cutoff=session_cutoff,
                session=closed_session,
                previous_session=previous_session,
                select_listing=select_price_listing,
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
        if retry_pin_status == "unavailable:R2OperationStopped":
            return L1PriceStage(outcome, "retry", "store")
        if prices["status"] in {"saved", "already_saved"}:
            return L1PriceStage(outcome, "ready")
        if prices["status"] == "no_closed_session":
            return L1PriceStage(outcome, "not_due")
        if prices["status"] == "no_observations":
            return L1PriceStage(outcome, "no_observations")
        return L1PriceStage(outcome, "retry")

    split_preflight = None
    pending_listing_not_retained = False

    def preserve_retry_pin(attempt: L1PriceStage[_PriorPriceReceipt]) -> Literal["store"] | None:
        nonlocal pending_listing_not_retained, split_preflight, retry_pin_status
        if price_listing is None:
            return None
        pin, listing = price_listing
        rolling_slot_will_advance = (
            rolling_price_listing
            and previous is not None
            and previous.slice.session > listing.slice.session
            and matches_alpaca_listing_receipt(previous, session=previous.slice.session)
        )
        attempt_report, raw = attempt.handoff
        retain_required = rolling_slot_will_advance and (
            attempt_report["status"]
            in {"partial", "prices_unavailable", "pending_historical_sip", "failed"}
            or (attempt.resolution == "ready" and raw is not None)
        )
        if clock() >= retry_deadline:
            if attempt.resolution == "retry" or rolling_slot_will_advance:
                retry_pin_status = "budget_exhausted"
            pending_listing_not_retained = retain_required
            return None
        assert closed_session is not None
        assert previous_session is not None
        try:
            if attempt.resolution == "ready" and raw is not None:
                split_preflight = split_acquisition_status(
                    store, session=raw.day.session, raw_sha256=raw.sha256, listing_bytes=pin
                )
                if split_preflight.status in {"covered", "newer"}:
                    # A completed or superseded split has no pending acquisition to orphan.
                    retain_required = False
                    if not rolling_slot_will_advance:
                        return None
            disposition = (
                save_us_split_retry_listing(
                    store,
                    listing=listing,
                    session=closed_session,
                    raw=raw,
                    cutoff=clock(),
                    before_write=lambda: clock() < retry_deadline,
                    previous_session=previous_session,
                )
                if clock() < retry_deadline
                else "budget_exhausted"
            )
            if (attempt.resolution == "retry" or rolling_slot_will_advance) and disposition in {
                "budget_exhausted",
                "newer",
            }:
                retry_pin_status = disposition
                pending_listing_not_retained = retain_required
        except R2OperationStopped:
            retry_pin_status = "unavailable:R2OperationStopped"
            return "store"
        except Exception as error:
            retry_pin_status = "unavailable:" + type(error).__name__
            pending_listing_not_retained = retain_required
        return None

    def refresh_current() -> dict[str, object]:
        if assets_receipt is None:
            return assets_status
        assert today_session is not None
        if pending_listing_not_retained:
            assert closed_session is not None
            assert price_listing is not None
            return {
                "status": "retry_listing_not_retained",
                "session": today_session.trading_date.isoformat(),
                "pending_price_session": closed_session.trading_date.isoformat(),
                "listing_session": price_listing[1].slice.session.isoformat(),
            }
        try:
            return _refresh_current_master(store, assets_receipt, today_session)
        except (Exception, R2OperationStopped) as error:
            return {"status": "failed", "reason": type(error).__name__}

    price, master = run_market_l1_cycle(
        acquire_prices=acquire_prices,
        refresh_current=refresh_current,
        retain_before_refresh=preserve_retry_pin if assets_receipt is not None else None,
    )
    prices, raw = price.handoff
    if master is None:
        master = (
            assets_status
            if assets_receipt is None
            else {"status": "failed", "reason": "R2OperationStopped"}
        )
    master_stopped = price.stop == "store" or master.get("reason") == "R2OperationStopped"
    complete = price.succeeded and (
        (price_only and price.resolution == "ready")
        or master["status"] in {"market_closed", "already_current", "updated", "unchanged"}
    )
    try:
        split = _refresh_split_starter(
            store,
            listing_pin=price_listing,
            previous_session=previous_session,
            raw=raw,
            master_stopped=master_stopped,
            run_created_at=run_created_at,
            credentials=credentials,
            transport=transport,
            clock=clock,
            preflight=split_preflight,
        )
    except AcquisitionDeadlineExceeded:
        split = "budget_exhausted"
    except (Exception, R2OperationStopped) as error:
        split = "unavailable:" + type(error).__name__
    report: dict[str, object] = {
        "sip_prices": prices,
        "listing_master": master,
        "split_technical": split,
    }
    if retry_pin_status is not None:
        report["split_retry_pin"] = retry_pin_status
    if sec_source is not None:
        capture_sec_identity = sec_source.capture_identity
    if capture_sec_identity is not None:
        stopped = (
            master_stopped
            or prices.get("reason") == "R2OperationStopped"
            or split == "unavailable:R2OperationStopped"
            or retry_pin_status == "unavailable:R2OperationStopped"
        )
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
        filing_target = _sec_filing_target(price_listing, raw, previous_session=previous_session)
        if sec_source is not None:
            recovered = None
            if (
                not stopped
                and filing_target == "previous_listing_unavailable"
                and raw is not None
                and previous_session is not None
            ):
                # A same-session retry may follow a successful master rotation. Only the
                # earlier admitted split can supply its original prior-day roster.
                try:
                    with _time_sec_phase(elapsed_ms, "split_pin"):
                        pinned = _read_sec_split_pin(
                            store,
                            raw,
                            deadline=financial_deadline,
                            clock=clock,
                            previous_session=previous_session,
                        )
                    if isinstance(pinned, PreparedUSFinancialPin):
                        recovered, filing_target = pinned, pinned.target
                except R2OperationStopped:
                    stopped = True
                    complete = False
                except Exception as error:
                    report["sec_retry_recovery"] = "unavailable:" + type(error).__name__
            can_prepare = raw is not None and (
                recovered is not None or split in {"updated", "unchanged", "covered"}
            )
            verified_manual_resume = (
                not scheduled
                and not price_only
                and price.resolution == "ready"
                and prices["status"] == "already_saved"
                and "scope_status" not in prices
                and split == "covered"
            )
            if stopped:
                report["sec_filings"] = {"status": "unavailable:R2OperationStopped"}
            elif isinstance(filing_target, str):
                report["sec_filings"] = {"status": filing_target}
            else:
                try:
                    acquire_by = financial_deadline
                    if can_prepare:
                        # Keep the established share unless a regular manual resume already has
                        # the exact saved raw scope and split. Still make time for acquisition.
                        filing_started = clock()
                        acquire_by -= max(timedelta(), financial_deadline - filing_started) / 2
                        if verified_manual_resume:
                            acquire_by = min(
                                acquire_by, filing_started + _SEC_RESUME_FILINGS_BUDGET
                            )
                    with _time_sec_phase(elapsed_ms, "filing_acquisition"):
                        report["sec_filings"] = _advance_sec_filings(
                            sec_source, target=filing_target, deadline=acquire_by, clock=clock
                        )
                except R2OperationStopped:
                    report["sec_filings"] = {"status": "unavailable:R2OperationStopped"}
                    complete = False
                    stopped = True
                except Exception as error:
                    report["sec_filings"] = {"status": "unavailable:" + type(error).__name__}

            if stopped:
                report["sec_prepared"] = "unavailable:R2OperationStopped"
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
                        target=filing_target,
                        raw=raw,
                        deadline=financial_deadline,
                        clock=clock,
                        elapsed_ms=elapsed_ms,
                        recovered=recovered,
                        parallel_replay=verified_manual_resume,
                    )
                except AcquisitionDeadlineExceeded:
                    report["sec_prepared"] = "budget_exhausted"
                except R2OperationStopped:
                    report["sec_prepared"] = "unavailable:R2OperationStopped"
                    complete = False
                    stopped = True
                except Exception as error:
                    report["sec_prepared"] = "unavailable:" + type(error).__name__
        try:
            if stopped:
                report["sec_identity"] = "unavailable:R2OperationStopped"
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


def _session_arg(value: str) -> date:
    try:
        session = date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD for the US backfill session") from None
    if value != session.isoformat():
        raise argparse.ArgumentTypeError("use YYYY-MM-DD for the US backfill session")
    return session


def main(
    argv: list[str] | None = None, *, capture_sec_identity: CaptureUSSecIdentity | None = None
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-created-at", required=True, type=datetime.fromisoformat)
    parser.add_argument("--event", required=True, choices=("schedule", "workflow_dispatch"))
    parser.add_argument("--current-roster-backfill", type=_session_arg, metavar="YYYY-MM-DD")
    args = parser.parse_args(argv)
    if args.current_roster_backfill is not None and args.event != "workflow_dispatch":
        parser.error("--current-roster-backfill requires workflow_dispatch")
    try:
        credentials = alpaca_paper_credentials_from_env()
        bucket = os.environ.get("R2_STORES_BUCKET") or "baibai-stores"
        with (
            closing(Boto3R2Store(bucket=bucket, verify_put_with_head=False)) as store,
            HTTPTransport(trust_env=False, retries=0) as transport,
        ):
            if args.current_roster_backfill is not None:
                code, report = run_current_roster_sip_backfill(
                    store,
                    session=args.current_roster_backfill,
                    run_created_at=args.run_created_at,
                    credentials=credentials,
                    transport=transport,
                    clock=_now,
                )
            else:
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

"""Run the US L1 inputs alongside, not inside, the JP Machine publication."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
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
    matches_alpaca_preclose_listing,
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
    decode_current_listing_master,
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
from baibai_jobs.integration.us_sec_daily import CaptureUSSecIdentity, USSecDailyTarget
from baibai_jobs.integration.us_sec_financial_read import read_fixed_us_sec_financial
from baibai_jobs.integration.us_sec_prepared import (
    PreparedUSFinancialPin,
    prepare_us_financial,
    save_prepared_us_financial,
)
from baibai_jobs.integration.us_sec_source import USSecDailySource, USSecSourceConfig
from baibai_jobs.integration.us_split_current import (
    SplitAcquisitionCheck,
    read_current_us_split_wire,
    read_us_split_retry_listing,
    save_current_us_split,
    save_us_split_retry_listing,
    split_acquisition_status,
)
from baibai_jobs.integration.us_split_starter import acquire_us_split_starter
from baibai_jobs.schedule import us_market_run_origin

_NY = ZoneInfo("America/New_York")
_SEC_BUDGET = timedelta(minutes=15)
_SEC_IDENTITY_BUDGET = timedelta(minutes=8)
_SEC_FILINGS_RESERVE = timedelta(minutes=5)
_SEC_FILINGS_LIMIT = 64
_SEC_CONTACT_EMAIL = "system@baibai-loop.dev"
type _PriorPriceReceipt = tuple[dict[str, object], SavedAlpacaSIPDay | None]


def _now() -> datetime:
    return datetime.now(UTC)


def _matches_preclose_master(
    current: CurrentListingMarket, session: date, close_at: datetime
) -> bool:
    return matches_alpaca_preclose_listing(current, session=session, close_at=close_at)


def _usable_master(current: CurrentListingMarket | None, session: USRegularSession) -> bool:
    return current is not None and _matches_preclose_master(
        current, session.trading_date, session.close_at
    )


def _receipts(status: str, day: AlpacaSIPDay) -> dict[str, object]:
    if not day.bars and not day.unverified:
        # A complete response may have no traded bars, even with zero-volume rows.
        status = "no_observations"
    return {
        "status": status,
        "session": day.session.isoformat(),
        **alpaca_sip_coverage_counts(day),
    }


def _save_previous_prices(
    store: ListingMasterStore,
    current: CurrentListingMarket | None,
    calendar: AlpacaCalendarReading,
    *,
    origin: datetime,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
    session_cutoff: datetime,
    session: USRegularSession | None,
    recover_listing: Callable[[SavedAlpacaSIPDay | None], CurrentListingMarket | None],
) -> _PriorPriceReceipt:
    if session is None:
        return {"status": "no_closed_session"}, None
    day = session.trading_date
    # Scheduling delay must not retarget a previous-session run to the next close.
    if session.close_at > origin:
        return {"status": "run_late", "session": day.isoformat()}, None
    saved = read_alpaca_sip_day(store, session=day)
    if saved is not None:
        if saved.day.closed_at != session.close_at:
            raise ValueError("stored SIP session differs from the verified close")
        if not saved.day.unverified:
            # After rotation, an existing day stays saved; today's master cannot relabel it.
            if _usable_master(current, session):
                cutoff = clock()
                plan = plan_current_alpaca_research_prices(
                    current,
                    today_open=calendar.is_open(cutoff.astimezone(_NY).date()) is True,
                    price_session=day,
                    price_close_at=session.close_at,
                    cutoff=cutoff,
                    adjustment="raw",
                    closed_session_pin=True,
                )
                if plan is None:
                    raise ValueError(
                        "saved SIP session has no eligible targets in its pinned listing"
                    )
                require_native_sip_scope(saved.day, plan, closed_at=session.close_at)
            return _receipts("already_saved", saved.day), saved
    if not _usable_master(current, session):
        current = recover_listing(saved)
    if not _usable_master(current, session):
        return {"status": "preclose_master_unavailable", "session": day.isoformat()}, None
    received = receive_us_daily_prices(
        current,
        calendar=calendar,
        credentials=credentials,
        transport=transport,
        clock=clock,
        attempt_id=uuid4(),
        expected_session=day,
        session_cutoff=session_cutoff,
        previous_day=saved.day if saved is not None else None,
    )
    if received is None:
        return {"status": "prices_unavailable", "session": day.isoformat()}, None
    http_errors = sorted(
        {
            capture.pages[-1].response.status_code
            for receipt in received.receipts
            if (capture := receipt.capture) is not None and capture.failure == "http_status"
        }
    )
    attempted = prepare_alpaca_sip_day(received)
    stored = save_alpaca_sip_day(store, attempted)
    if stored is None:
        result: dict[str, object] = {"status": "prices_unavailable", "session": day.isoformat()}
        # An attempted fixed roster is known even when no response is admissible.
        if any(item.capture is not None for item in received.receipts):
            result.update(alpaca_sip_coverage_counts(attempted))
    else:
        result = _receipts("partial" if stored.day.unverified else "saved", stored.day)
    if http_errors:
        result["http_errors"] = http_errors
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
    """Observe today's scope promptly, without replacing the prior session's master."""
    if session is None:
        return None, {"status": "market_closed", "session": now_ny_day.isoformat()}
    day = session.trading_date.isoformat()
    if _usable_master(current, session):
        return None, {"status": "already_current", "session": day}
    if clock() >= session.close_at:
        return None, {"status": "refresh_window_closed", "session": day}
    receipt = receive_paper_us_assets(credentials=credentials, transport=transport, clock=clock)
    if receipt.received_at >= session.close_at:
        return None, {"status": "refresh_window_closed", "session": day}
    if receipt.received_at.astimezone(_NY).date() != session.trading_date:
        raise ValueError("Alpaca Assets receipt does not match the current NY session")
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
        if _usable_master(prior, session):
            return prior
        if prior is not None and prior.slice.session > session.trading_date:
            return None
        projected = prepare_alpaca_research_inventory(receipt, previous=prior).current
        empty_projection = not projected.slice.rows
        return None if empty_projection else projected

    status = apply_listing_market_update(store, "US", replace_us)
    return {
        "status": "no_eligible_assets" if empty_projection else status,
        "session": day,
        "received_assets": len(receipt.assets),
    }


def _refresh_split_starter(
    store: ListingMasterStore,
    *,
    pin: bytes | None,
    previous: CurrentListingMarket | None,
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
    if (
        pin is None
        or previous is None
        or not _matches_preclose_master(previous, day.session, day.closed_at)
    ):
        return "preclose_master_unavailable"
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
    deadline = min(deadline, session.close_at)
    if clock() >= deadline:
        return "capture_window_closed"
    latest = read_current_listing_master(store).get("US")
    if latest is None or not _usable_master(latest, session) or latest.received_at > clock():
        return "preclose_master_unavailable"
    if clock() >= deadline:
        return "capture_window_closed"
    captured = capture(USSecDailyTarget(latest, session.close_at), deadline=deadline)
    # The producer must use the same deadline to admit actual receipts. Retain
    # this status check so a late return cannot be advertised as preclose success.
    return captured if clock() < deadline else "capture_window_closed"


def _sec_filing_target(
    previous: CurrentListingMarket | None, raw: SavedAlpacaSIPDay | None
) -> USSecDailyTarget | str:
    if raw is None or raw.day.unverified or not raw.day.bars:
        return "raw_unavailable"
    day = raw.day
    if previous is None or not _matches_preclose_master(previous, day.session, day.closed_at):
        return "preclose_master_unavailable"
    return USSecDailyTarget(previous, day.closed_at)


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
        )
        is None
    ):
        status = "preclose_sec_identity_unavailable"
    else:
        status = "checked"
    return {
        "status": status,
        "attempted": len(result.outcomes),
        "ready": sum(outcome == "ready" for outcome in result.outcomes.values()),
    }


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
    if (
        split.raw_sha256 != raw.sha256
        or split.raw_scope_sha256 != day.scope_sha256
        or split.raw_expected != day.expected
        or (split.session, split.raw_closed_at) != (day.session, day.closed_at)
        or not day.closed_at <= split.cutoff <= cutoff
    ):
        return "split_mismatch"
    pin = PreparedUSFinancialPin.from_split(split, sha256=digest, body=body)
    if not _matches_preclose_master(pin.target.listing, day.session, day.closed_at):
        return "split_mismatch"
    return pin


def _prepare_sec_financial(
    store: ListingMasterStore,
    source: USSecDailySource,
    *,
    target: USSecDailyTarget,
    raw: SavedAlpacaSIPDay,
    deadline: datetime,
    clock: Callable[[], datetime],
    recovered: PreparedUSFinancialPin | None = None,
) -> str:
    def within_budget() -> bool:
        return clock() < deadline

    pin = recovered or _read_sec_split_pin(store, raw, deadline=deadline, clock=clock)
    if isinstance(pin, str):
        return pin
    if pin.target.listing_sha256 != target.listing_sha256:
        return "split_mismatch"

    cutoff = clock()
    if cutoff >= deadline:
        return "budget_exhausted"
    # This job owns the optional SEC R2 traffic. Do not refetch prices, reach a
    # provider, or move the fixed evidence clock while reading the originals.
    data = read_fixed_us_sec_financial(
        source.store_within(deadline),
        pin.target,
        cutoff=cutoff,
        previous_reference=None,
        within_budget=within_budget,
    )
    prepared_at = clock()
    if prepared_at >= deadline:
        return "budget_exhausted"
    if data is None:
        return "source_unavailable"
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
    origin = us_market_run_origin(run_created_at, clock(), scheduled=scheduled)
    today = origin.astimezone(_NY).date()
    calendar, wire = receive_us_daily_calendar(
        credentials=credentials, transport=transport, clock=clock
    )
    checked_at = clock()
    if (
        calendar.problem is not None
        or calendar.received_at is None
        or checked_at.utcoffset() is None
        or calendar.received_at > checked_at
        or checked_at.astimezone(_NY).date() != today
        or calendar.is_open(today) is None
    ):
        denied = {"http_status": wire.response.status_code} if wire is not None else {}
        return 1, {"status": "calendar_unavailable", "reason": calendar.problem, **denied}
    pin = read_current_listing_master_bytes(store)
    previous = decode_current_listing_master(pin).get("US") if pin is not None else None
    # A master read or Assets request may cross the close. Keep the price session
    # fixed at the verified calendar check; receipt and persistence use real clocks.
    session_cutoff = checked_at
    closed_session = latest_closed_us_session(calendar, cutoff=session_cutoff)
    today_session = calendar.session(today)
    assets_receipt = None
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
    split_pin, split_listing = pin, previous
    retry_pin_status = None
    retry_deadline = run_created_at + timedelta(minutes=80)

    def recover_retry_listing(saved: SavedAlpacaSIPDay | None) -> CurrentListingMarket | None:
        nonlocal retry_pin_status, split_pin, split_listing
        if closed_session is None or clock() >= retry_deadline:
            return None
        try:
            retry = read_us_split_retry_listing(
                store, session=closed_session, raw=saved, cutoff=clock()
            )
            if retry is not None and clock() < retry_deadline:
                split_pin, split_listing = retry
                retry_pin_status = "reused"
                return split_listing
        except (Exception, R2OperationStopped) as error:
            retry_pin_status = "unavailable:" + type(error).__name__
        return None

    def acquire_prices() -> L1PriceStage[_PriorPriceReceipt]:
        try:
            prices, raw = _save_previous_prices(
                store,
                previous,
                calendar,
                origin=origin,
                credentials=credentials,
                transport=transport,
                clock=clock,
                session_cutoff=session_cutoff,
                session=closed_session,
                recover_listing=recover_retry_listing,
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
    has_preclose_pin = (
        closed_session is not None
        and closed_session.close_at <= origin
        and _usable_master(previous, closed_session)
    )

    def preserve_retry_pin(attempt: L1PriceStage[_PriorPriceReceipt]) -> Literal["store"] | None:
        nonlocal split_preflight, retry_pin_status
        if not has_preclose_pin:
            return None
        if clock() >= retry_deadline:
            if attempt.resolution == "retry":
                retry_pin_status = "budget_exhausted"
            return None
        assert closed_session is not None
        assert pin is not None
        assert previous is not None
        _, raw = attempt.handoff
        try:
            if attempt.resolution == "ready" and raw is not None:
                split_preflight = split_acquisition_status(
                    store, session=raw.day.session, raw_sha256=raw.sha256, listing_bytes=pin
                )
                if split_preflight.status in {"covered", "newer"}:
                    return None
            disposition = (
                save_us_split_retry_listing(
                    store,
                    listing=previous,
                    session=closed_session,
                    raw=raw,
                    cutoff=clock(),
                    before_write=lambda: clock() < retry_deadline,
                )
                if clock() < retry_deadline
                else "budget_exhausted"
            )
            if attempt.resolution == "retry" and disposition in {"budget_exhausted", "newer"}:
                retry_pin_status = disposition
        except R2OperationStopped:
            retry_pin_status = "unavailable:R2OperationStopped"
            return "store"
        except Exception as error:
            retry_pin_status = "unavailable:" + type(error).__name__
        return None

    def refresh_current() -> dict[str, object]:
        if assets_receipt is None:
            return assets_status
        assert today_session is not None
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
    complete = price.succeeded and master["status"] in (
        "market_closed",
        "already_current",
        "updated",
        "unchanged",
    )
    if (
        price.resolution == "ready"
        and raw is not None
        and not has_preclose_pin
        and not master_stopped
        and retry_pin_status is None
    ):
        recover_retry_listing(raw)

    try:
        split = _refresh_split_starter(
            store,
            pin=split_pin,
            previous=split_listing,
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
        # SIP and split run first. Reserve time for filing originals within the remainder
        # of the 90-minute job instead of giving all of it to preclose identity.
        started = clock()
        deadline = min(started + _SEC_BUDGET, run_created_at + timedelta(minutes=80))
        filing_target = _sec_filing_target(split_listing, raw)
        has_filing_work = sec_source is not None and isinstance(filing_target, USSecDailyTarget)
        identity_deadline = min(
            started + _SEC_IDENTITY_BUDGET,
            deadline - _SEC_FILINGS_RESERVE if has_filing_work else deadline,
        )
        try:
            report["sec_identity"] = (
                "unavailable:R2OperationStopped"
                if stopped
                else _capture_sec_identity(
                    store,
                    capture_sec_identity,
                    session=calendar.session(today),
                    deadline=identity_deadline,
                    clock=clock,
                )
            )
        except R2OperationStopped:
            report["sec_identity"] = "unavailable:R2OperationStopped"
            complete = False
            stopped = True
        except Exception as error:
            report["sec_identity"] = "unavailable:" + type(error).__name__
        if sec_source is not None:
            recovered = None
            if not stopped and filing_target == "preclose_master_unavailable" and raw is not None:
                # A same-session retry may follow a successful master rotation. Only the
                # earlier admitted split can supply the original roster; never today's.
                try:
                    pinned = _read_sec_split_pin(store, raw, deadline=deadline, clock=clock)
                    if isinstance(pinned, PreparedUSFinancialPin):
                        recovered, filing_target = pinned, pinned.target
                except R2OperationStopped:
                    stopped = True
                    complete = False
                except Exception as error:
                    report["sec_retry_recovery"] = "unavailable:" + type(error).__name__
            if stopped:
                report["sec_filings"] = {"status": "unavailable:R2OperationStopped"}
            elif isinstance(filing_target, str):
                report["sec_filings"] = {"status": filing_target}
            else:
                try:
                    report["sec_filings"] = _advance_sec_filings(
                        sec_source, target=filing_target, deadline=deadline, clock=clock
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
            elif raw is None or (
                recovered is None and split not in {"updated", "unchanged", "covered"}
            ):
                report["sec_prepared"] = "split_unavailable"
            else:
                try:
                    report["sec_prepared"] = _prepare_sec_financial(
                        store,
                        sec_source,
                        target=filing_target,
                        raw=raw,
                        deadline=deadline,
                        clock=clock,
                        recovered=recovered,
                    )
                except AcquisitionDeadlineExceeded:
                    report["sec_prepared"] = "budget_exhausted"
                except R2OperationStopped:
                    report["sec_prepared"] = "unavailable:R2OperationStopped"
                    complete = False
                except Exception as error:
                    report["sec_prepared"] = "unavailable:" + type(error).__name__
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
    except (Exception, R2OperationStopped) as error:
        code, report = 1, {"status": "failed", "reason": type(error).__name__}
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())

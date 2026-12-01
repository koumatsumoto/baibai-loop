"""Acquire one US daily-price session from pinned listing and calendar inputs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from hashlib import sha256
from uuid import UUID
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.alpaca import (
    BarsCapture,
    BarsResponse,
    capture_daily_bars,
)
from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarReading,
    USRegularSession,
)
from baibai_engine.data_collection.providers.alpaca_sip_native import AlpacaSIPDay
from baibai_engine.data_collection.transport.http import AcquisitionDeadlineExceeded
from baibai_engine.machine_analysis.observations.prices.alpaca_normalization import (
    AlpacaDailyObservation,
)
from baibai_engine.machine_analysis.observations.prices.us_sip_coverage import (
    AlpacaSIPDailyCoverage,
    inspect_alpaca_sip_daily_batch,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
)
from baibai_engine.storage.json import canonical_json
from baibai_jobs.integration.us_daily_plan import (
    USDailyPricePlan,
    USPriceTarget,
    plan_current_us_daily_prices,
)

_NY = ZoneInfo("America/New_York")
_INSTRUMENT_PREFIX = "us:alpaca:"


@dataclass(frozen=True, slots=True)
class USPriceBatchReceipt:
    capture: BarsCapture | None
    coverage: AlpacaSIPDailyCoverage


@dataclass(frozen=True, slots=True)
class USDailyPriceCollection:
    plan: USDailyPricePlan
    receipts: tuple[USPriceBatchReceipt, ...]
    session_close_at: datetime

    @property
    def fully_observed(self) -> bool:
        return all(
            r.coverage.failure is None and not r.coverage.missing and not r.coverage.zero_volume
            for r in self.receipts
        )

    @property
    def observations(self) -> tuple[tuple[USPriceTarget, AlpacaDailyObservation], ...]:
        """Use the pinned listing identity, not the provider's symbol as an instrument ID."""
        return self._by_target(False)

    @property
    def zero_volume(self) -> tuple[tuple[USPriceTarget, AlpacaDailyObservation], ...]:
        return self._by_target(True)

    def _by_target(self, zero: bool) -> tuple[tuple[USPriceTarget, AlpacaDailyObservation], ...]:
        targets = {target.listing_key[1]: target for target in self.plan.targets}
        return tuple(
            (targets[row.returned_symbol], row)
            for receipt in self.receipts
            for row in (receipt.coverage.zero_volume if zero else receipt.coverage.observations)
        )


def native_sip_scope(plan: USDailyPricePlan) -> tuple[dict[str, UUID], str]:
    """Full immutable scope shared by new-day writes and partial-day retries."""
    by_symbol: dict[str, UUID] = {}
    scope: list[tuple[str, str, str]] = []
    for target in plan.targets:
        mic, symbol = target.listing_key
        identity = target.instrument_id
        if not identity.startswith(_INSTRUMENT_PREFIX):
            raise ValueError("native SIP history requires Alpaca asset UUIDs")
        asset = UUID(identity.removeprefix(_INSTRUMENT_PREFIX))
        by_symbol[symbol] = asset
        scope.append((str(asset), mic, symbol))
    return by_symbol, sha256(canonical_json(sorted(scope))).hexdigest()


def require_native_sip_scope(
    day: AlpacaSIPDay, plan: USDailyPricePlan, *, closed_at: datetime
) -> dict[str, UUID]:
    """Check the actual saved membership, not just its stated digest and count."""
    by_symbol, digest = native_sip_scope(plan)
    day.require_scope(plan.price_session, closed_at, len(plan.targets), digest)
    by_id = {by_symbol[target.listing_key[1]]: target.listing_key for target in plan.targets}
    observed = day.bars + day.zero_volume
    actual = {bar.asset_id for bar in observed} | set(day.missing) | set(day.unverified)
    if actual != by_id.keys() or any(
        by_id[bar.asset_id] != (bar.mic, bar.symbol) for bar in observed
    ):
        raise ValueError("saved SIP membership differs from the pinned listing")
    return by_symbol


def latest_closed_us_session(
    calendar: AlpacaCalendarReading,
    *,
    cutoff: datetime,
    close_as_of: datetime | None = None,
) -> USRegularSession | None:
    """Verify the selection clock's NY date, with receipt visibility checked at cutoff."""
    closed_by = close_as_of if close_as_of is not None else cutoff
    if cutoff.utcoffset() is None or closed_by.utcoffset() is None or closed_by > cutoff:
        raise ValueError("US close selection requires aware clocks and a verified receipt cutoff")
    if (
        calendar.problem is not None
        or calendar.received_at is None
        or calendar.received_at > cutoff
        or calendar.is_open(closed_by.astimezone(_NY).date()) is None
    ):
        return None
    return max(
        (day for day in calendar.sessions if day.close_at <= closed_by),
        key=lambda day: day.trading_date,
        default=None,
    )


def collect_current_us_daily_prices(
    current: CurrentListingMarket | None,
    calendar: AlpacaCalendarReading,
    *,
    attempt_id: UUID,
    clock: Callable[[], datetime],
    transport: Callable[[str], BarsResponse],
    expected_price_session: date | None = None,
    session_cutoff: datetime | None = None,
    close_as_of: datetime | None = None,
    request_end_at: datetime | None = None,
    closed_session_pin: bool = False,
    previous_session: date | None = None,
    previous_day: AlpacaSIPDay | None = None,
    wait_and_retry: Callable[[BarsCapture], bool] | None = None,
) -> USDailyPriceCollection | None:
    """Collect SIP raw USD observations after the latest confirmed NY regular close.

    Supply a complete authorized calendar covering the selection clock's NY date
    and an already closed session, plus one pinned listing scope. Without an
    explicit close clock, use the receipt cutoff. The caller owns any L1 handoff.
    None means the scope was not ready; no fallback is attempted.
    """
    cutoff = clock()
    if session_cutoff is not None and (
        cutoff.utcoffset() is None or session_cutoff.utcoffset() is None or session_cutoff > cutoff
    ):
        raise ValueError("US price session cutoff cannot follow receipt acquisition")
    session = latest_closed_us_session(
        calendar, cutoff=session_cutoff or cutoff, close_as_of=close_as_of
    )
    if session is None or (
        expected_price_session is not None and session.trading_date != expected_price_session
    ):
        return None
    if previous_session is not None and calendar.previous_session_date(session) != previous_session:
        return None
    plan = plan_current_us_daily_prices(
        current,
        today_open=calendar.is_open(cutoff.astimezone(_NY).date()) is True,
        price_session=session.trading_date,
        price_close_at=session.close_at,
        cutoff=cutoff,
        adjustment="raw",
        closed_session_pin=closed_session_pin,
        previous_session=previous_session,
    )
    if plan is None:
        return None
    if request_end_at is not None:
        plan = replace(
            plan,
            batches=tuple(
                replace(batch, query=replace(batch.query, end_at=request_end_at))
                for batch in plan.batches
            ),
        )

    return collect_planned_us_daily_prices(
        plan,
        closed_at=session.close_at,
        cutoff=cutoff,
        attempt_id=attempt_id,
        clock=clock,
        transport=transport,
        previous_day=previous_day,
        wait_and_retry=wait_and_retry,
    )


def collect_planned_us_daily_prices(
    plan: USDailyPricePlan,
    *,
    closed_at: datetime,
    cutoff: datetime,
    attempt_id: UUID,
    clock: Callable[[], datetime],
    transport: Callable[[str], BarsResponse],
    previous_day: AlpacaSIPDay | None = None,
    wait_and_retry: Callable[[BarsCapture], bool] | None = None,
) -> USDailyPriceCollection:
    """Capture a fixed scope after its verified close, without deciding its roster basis."""
    retry_symbols: set[str] | None = None
    if previous_day is not None:
        by_symbol = require_native_sip_scope(previous_day, plan, closed_at=closed_at)
        pending = set(previous_day.unverified)
        retry_symbols = {symbol for symbol, asset in by_symbol.items() if asset in pending}

    receipts: list[USPriceBatchReceipt] = []
    stop = False
    for offset, batch in enumerate(plan.batches, 1):
        capture = None
        required = retry_symbols is None or not retry_symbols.isdisjoint(batch.query.symbols)
        if not stop and required:
            request_id = f"us-daily-{attempt_id}-{offset}"
            try:
                capture = capture_daily_bars(
                    batch.query, request_id=request_id, transport=transport
                )
                if wait_and_retry is not None and wait_and_retry(capture):
                    # Restart a failed chain; never combine pages from two network attempts.
                    capture = capture_daily_bars(
                        batch.query, request_id=f"{request_id}-retry", transport=transport
                    )
            except AcquisitionDeadlineExceeded:
                stop = True
        coverage = inspect_alpaca_sip_daily_batch(batch, capture)
        if capture is not None and capture.pages:
            finished_at = clock()
            if finished_at.utcoffset() is None:
                raise ValueError("US price acquisition requires a timezone-aware clock")
            if any(
                not cutoff <= page.response.received_at <= finished_at for page in capture.pages
            ):
                coverage = AlpacaSIPDailyCoverage(batch, (), "invalid_capture")
            stop |= capture.failure == "http_status" and capture.pages[-1].response.status_code in {
                401,
                403,
                429,
            }
        receipts.append(USPriceBatchReceipt(capture, coverage))
    return USDailyPriceCollection(plan, tuple(receipts), closed_at)

"""Acquire and replay SEC originals through the existing private daily store."""

from collections.abc import Callable, Iterator, Sequence
from datetime import date, datetime, timedelta
from time import monotonic, sleep
from uuid import uuid4
from zoneinfo import ZoneInfo

from httpx2 import BaseTransport, Request, Response
from pydantic import BaseModel, ConfigDict, field_validator

from baibai_engine.data_collection.providers.sec_daily_directory import (
    SecDailyDirectory,
    SecIndexQuarter,
    capture_sec_daily_directory,
    read_sec_daily_directory,
)
from baibai_engine.data_collection.providers.sec_daily_index import (
    SecDailyIndexReceipt,
    capture_sec_daily_index,
    read_sec_daily_index,
)
from baibai_engine.data_collection.providers.sec_edgar import (
    SEC_TICKER_EXCHANGE_URL,
    SecEdgarQuery,
    SecEdgarReceipt,
    SecTickerExchangeReceipt,
    capture_sec_edgar,
    capture_sec_ticker_exchange,
    read_sec_ticker_exchange,
    restore_sec_edgar_receipt,
    sec_user_agent,
)
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SavedSecIntakeCurrent,
    SecIntakeCurrent,
    SecOriginalStore,
    SecPrecloseIdentity,
    SecRawReceipt,
    read_sec_intake_current,
    read_sec_original,
    write_sec_intake_current,
    write_sec_original,
)
from baibai_engine.data_collection.transport.http import AcquisitionDeadlineExceeded
from baibai_engine.machine_analysis.observations.financials.us_sec_inputs import (
    sec_submissions_request_scope,
)
from baibai_engine.storage.objects.r2 import VerifiedObjectMetadataReader
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget, USSecIdentityStatus
from baibai_jobs.integration.us_sec_index_days import sec_index_quarters, select_sec_index_days
from baibai_jobs.integration.us_sec_intake_plan import (
    SecPeriodicAccession,
    USSecIntakePlan,
    plan_us_sec_intake,
)

# One conservative start budget for all endpoints in a configured daily owner.
# SEC fair access is across all machines and hosts, not per endpoint.
_INTERVAL = 0.25
_RESPONSE_MARGIN = timedelta(seconds=20)
_NY = ZoneInfo("America/New_York")


class USSecSourceConfig(BaseModel):
    """No API key, operation dates, URLs or credentials in the SEC source config."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    contact_email: str

    @field_validator("contact_email")
    @classmethod
    def declared_contact(cls, value: str) -> str:
        sec_user_agent(value)
        return value


class _WindowTransport(BaseTransport):
    """Avoid starting requests or retrying a rejection near a workflow/close deadline."""

    def __init__(
        self,
        transport: BaseTransport,
        *,
        deadline: datetime,
        clock: Callable[[], datetime],
        wait: Callable[[float], None],
        monotonic_clock: Callable[[], float],
    ) -> None:
        self._transport = transport
        self._deadline = deadline
        self._clock = clock
        self._wait = wait
        self._monotonic = monotonic_clock
        self._next = self._monotonic()
        self._paused = False

    def handle_request(self, request: Request) -> Response:
        delay = max(0.0, self._next - self._monotonic())
        if (
            self._paused
            or self._clock() + timedelta(seconds=delay) + _RESPONSE_MARGIN >= self._deadline
        ):
            raise AcquisitionDeadlineExceeded("SEC request cutoff reached")
        if delay:
            self._wait(delay)
        if self._clock() + _RESPONSE_MARGIN >= self._deadline:
            raise AcquisitionDeadlineExceeded("SEC request window closed while pacing")
        self._next = self._monotonic() + _INTERVAL
        response = self._transport.handle_request(request)
        if response.status_code in (403, 429):
            self._paused = True
        return response


def read_saved_sec_directory(
    store: VerifiedObjectMetadataReader, receipt: SecRawReceipt
) -> SecTickerExchangeReceipt:
    if receipt.url != SEC_TICKER_EXCHANGE_URL or receipt.attempt_id is None:
        raise ValueError("SEC directory ref differs from the native request")
    body = read_sec_original(store, body_sha256=receipt.body_sha256, size=receipt.size)
    return SecTickerExchangeReceipt(receipt.attempt_id, receipt.received_at, 200, body, None)


def read_saved_sec_json(
    store: VerifiedObjectMetadataReader, receipt: SecRawReceipt, query: SecEdgarQuery
) -> SecEdgarReceipt:
    if receipt.url != query.url or receipt.attempt_id is None or receipt.receipt_id is None:
        raise ValueError("SEC JSON ref differs from the native request")
    body = read_sec_original(store, body_sha256=receipt.body_sha256, size=receipt.size)
    return restore_sec_edgar_receipt(
        query,
        received_at=receipt.received_at,
        attempt_id=receipt.attempt_id,
        receipt_id=receipt.receipt_id,
        body=body,
    )


def _save_sec_json(store: SecOriginalStore, receipt: SecEdgarReceipt) -> SecRawReceipt:
    if receipt.state != "received" or receipt.status_code != 200:
        raise ValueError("cannot save an incomplete SEC JSON observation")
    ref = SecRawReceipt(
        url=receipt.request.url,
        received_at=receipt.received_at,
        status_code=200,
        body_sha256=receipt.body_sha256,
        size=len(receipt.body),
        attempt_id=receipt.attempt_id,
        receipt_id=receipt.receipt_id,
    )
    write_sec_original(store, ref, receipt.body)
    return ref


def _save_sec_directory(
    store: SecOriginalStore,
    receipt: SecTickerExchangeReceipt,
) -> SecRawReceipt:
    ref = SecRawReceipt(
        url=SEC_TICKER_EXCHANGE_URL,
        received_at=receipt.received_at,
        status_code=200,
        body_sha256=receipt.body_sha256,
        size=len(receipt.body),
        attempt_id=receipt.attempt_id,
    )
    write_sec_original(store, ref, receipt.body)
    return ref


def _save_sec_daily_index(store: SecOriginalStore, receipt: SecDailyIndexReceipt) -> SecRawReceipt:
    ref = SecRawReceipt(
        url=receipt.url,
        received_at=receipt.received_at,
        status_code=200,
        body_sha256=receipt.body_sha256,
        size=len(receipt.body),
        attempt_id=receipt.attempt_id,
        receipt_id=receipt.receipt_id,
        headers=receipt.headers,
    )
    write_sec_original(store, ref, receipt.body)
    return ref


class USSecDailySource:
    """Concrete configured preclose producer; the model reader never uses this transport."""

    def __init__(
        self,
        store: SecOriginalStore,
        config: USSecSourceConfig,
        transport: BaseTransport,
        *,
        clock: Callable[[], datetime],
        wait: Callable[[float], None] = sleep,
        monotonic_clock: Callable[[], float] = monotonic,
    ) -> None:
        self._store = store
        self._config = config
        self._transport = transport
        self._clock = clock
        self._wait = wait
        self._monotonic = monotonic_clock

    def capture_identity(
        self,
        target: USSecDailyTarget,
        *,
        deadline: datetime,
    ) -> USSecIdentityStatus:
        deadline = min(deadline, target.price_close_at)
        if self._clock() >= deadline:
            return "unavailable"
        previous = read_sec_intake_current(self._store)
        checkpoint = previous.checkpoint if previous else SecIntakeCurrent()
        session = target.listing.slice.session
        digest = target.listing_sha256
        prior = checkpoint.preclose_identity(
            listing_session=session, listing_sha256=digest, price_close_at=target.price_close_at
        )
        if checkpoint.identity is not None and checkpoint.identity.listing_session > session:
            return "unavailable"
        transport = _WindowTransport(
            self._transport,
            deadline=deadline,
            clock=self._clock,
            wait=self._wait,
            monotonic_clock=self._monotonic,
        )
        if prior is not None:
            directory = read_saved_sec_directory(self._store, prior.directory)
        else:
            try:
                fresh = capture_sec_ticker_exchange(
                    transport=transport,
                    contact_email=self._config.contact_email,
                    attempt_id=uuid4(),
                    clock=self._clock,
                )
            except AcquisitionDeadlineExceeded:
                return "unavailable"
            if isinstance(fresh, str) or fresh.received_at >= deadline:
                return "unavailable"
            directory = fresh
        rows = read_sec_ticker_exchange(directory, cutoff=self._clock())
        if isinstance(rows, str):
            return "unavailable"
        scope = sec_submissions_request_scope(target.listing, rows)
        if not scope:
            return "unavailable"
        ref = prior.directory if prior is not None else _save_sec_directory(self._store, directory)
        # A new master never inherits the old directory. Unchanged issuer originals
        # may be reused only if they are newer than the exact listing UUID.
        saved = dict(prior.submissions) if prior is not None else {}
        cache = {
            cik: receipt
            for proof in (checkpoint.previous_identity, checkpoint.identity)
            if proof is not None
            for cik, receipt in proof.submissions.items()
        }
        for cik, seen_at in sorted(scope.items()):
            sources = [r for r in (saved.get(cik), cache.get(cik)) if r is not None]
            eligible = [r for r in sources if seen_at <= r.received_at <= self._clock()]
            if eligible:
                saved[cik] = max(eligible, key=lambda r: r.received_at)
                continue
            try:
                receipt = capture_sec_edgar(
                    SecEdgarQuery("submissions", cik),
                    transport=transport,
                    contact_email=self._config.contact_email,
                    attempt_id=uuid4(),
                    clock=self._clock,
                )
            except AcquisitionDeadlineExceeded:
                break
            if (
                isinstance(receipt, SecEdgarReceipt)
                and receipt.state == "received"
                and (seen_at <= receipt.received_at < deadline)
            ):
                saved[cik] = _save_sec_json(self._store, receipt)
        proof = SecPrecloseIdentity(
            listing_session=session,
            listing_sha256=digest,
            directory=ref,
            submissions={cik: orig for cik, orig in saved.items() if cik in scope},
        )
        advanced = checkpoint.with_preclose_identity(proof, price_close_at=target.price_close_at)
        if self._clock() >= deadline:
            return "unavailable"
        if advanced != checkpoint:
            write_sec_intake_current(self._store, advanced, previous=previous)
        if set(scope) - saved.keys():
            return "partial"
        return "updated" if advanced != checkpoint else "unchanged"

    def _discover_index_days(
        self,
        transport: _WindowTransport,
        *,
        started: datetime,
        deadline: datetime,
        scanned_through: date | None,
    ) -> Iterator[date]:
        ny_day = started.astimezone(_NY).date()
        directories: dict[SecIndexQuarter, SecDailyDirectory] = {}
        emitted = 0
        for quarter in sec_index_quarters(cutoff=started, scanned_through=scanned_through):
            if self._clock().astimezone(_NY).date() != ny_day:
                return  # This run's calendar window must not silently move at midnight.
            try:
                receipt = capture_sec_daily_directory(
                    quarter,
                    transport=transport,
                    contact_email=self._config.contact_email,
                    attempt_id=uuid4(),
                    clock=self._clock,
                )
            except AcquisitionDeadlineExceeded:
                return
            observed_at = self._clock()
            if (
                isinstance(receipt, str)
                or observed_at >= deadline
                or observed_at.astimezone(_NY).date() != ny_day
            ):
                return
            observed = read_sec_daily_directory(receipt, cutoff=observed_at)
            if isinstance(observed, str):
                return  # A missing quarter is not empty and cannot be skipped.
            directories[quarter] = observed
            days = select_sec_index_days(
                directories,
                cutoff=observed_at,
                scanned_through=scanned_through,
            ).expected_index_days
            # Yield immediately so the caller verifies these files before visiting
            # a later quarter or starting more EDGAR requests.
            yield from days[emitted:]
            emitted = len(days)
            if scanned_through is None and days:
                return

    def queue_periodic_filings(
        self,
        target: USSecDailyTarget,
        *,
        deadline: datetime,
        max_filings: int,
        expected_index_days: Sequence[date] | None = None,
    ) -> tuple[SavedSecIntakeCurrent | None, USSecIntakePlan]:
        """Discover native dates and queue filings; a fixed date sequence permits offline replay."""
        # The day plan belongs to the EDGAR service, not the exchange's trading calendar.
        # Do not treat an unpublished, missing or failed expected index as an empty day.
        checked = self._clock()
        if checked.utcoffset() is None or deadline.utcoffset() is None:
            raise ValueError("SEC intake clocks must be timezone-aware")
        if expected_index_days is not None and any(
            day >= checked.astimezone(_NY).date() for day in expected_index_days
        ):
            raise ValueError("do not start an open EDGAR index day")
        if type(max_filings) is not int or max_filings < 0:
            raise ValueError("SEC intake requires a nonnegative filing limit")
        previous = read_sec_intake_current(self._store)
        checkpoint = previous.checkpoint if previous else SecIntakeCurrent()
        proof = checkpoint.preclose_identity(
            listing_session=target.listing.slice.session,
            listing_sha256=target.listing_sha256,
            price_close_at=target.price_close_at,
        )
        scope = None
        if proof is not None:
            original = read_saved_sec_directory(self._store, proof.directory)
            rows = read_sec_ticker_exchange(original, cutoff=checked)
            if not isinstance(rows, str):
                scope = sec_submissions_request_scope(target.listing, rows).keys()
        completed = frozenset(
            (cik, accession)
            for cik, issuer in checkpoint.issuers.items()
            if issuer.submissions is not None and issuer.companyfacts is not None
            for accession, original in issuer.filings.items()
            if original.index is not None and original.cover is not None
        )
        last_ref = checkpoint.last_daily_index
        days: dict[date, tuple[SecPeriodicAccession, ...] | None] = {}
        if scope is not None:
            transport = _WindowTransport(
                self._transport,
                deadline=deadline,
                clock=self._clock,
                wait=self._wait,
                monotonic_clock=self._monotonic,
            )
            index_days = (
                self._discover_index_days(
                    transport,
                    started=checked,
                    deadline=deadline,
                    scanned_through=checkpoint.scanned_through,
                )
                if expected_index_days is None
                else iter(sorted(set(expected_index_days)))
            )
            for day in index_days:
                if checkpoint.scanned_through is not None and day <= checkpoint.scanned_through:
                    continue
                try:
                    receipt = capture_sec_daily_index(
                        day,
                        transport=transport,
                        contact_email=self._config.contact_email,
                        attempt_id=uuid4(),
                        clock=self._clock,
                    )
                except AcquisitionDeadlineExceeded:
                    break
                if isinstance(receipt, str) or receipt.received_at >= deadline:
                    break
                approved = read_sec_daily_index(receipt, cutoff=self._clock())
                if isinstance(approved, str):
                    break
                last_ref = _save_sec_daily_index(self._store, receipt)
                days[day] = approved.keys
        plan = plan_us_sec_intake(
            scanned_through=checkpoint.scanned_through,
            filings_by_index_day=days,
            usable_ciks=scope,
            completed=completed,
            previous_pending=checkpoint.pending,
            max_filings=max_filings,
        )
        advanced = checkpoint.model_copy(
            update={
                "scanned_through": plan.scanned_through,
                "pending": (*plan.requested, *plan.deferred),
                "last_daily_index": last_ref,
            }
        )
        if self._clock() >= deadline:
            return previous, USSecIntakePlan(checkpoint.scanned_through, (), checkpoint.pending)
        if advanced == checkpoint:
            return previous, plan
        return write_sec_intake_current(self._store, advanced, previous=previous), plan

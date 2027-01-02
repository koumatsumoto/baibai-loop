"""Acquire and replay SEC originals through the existing private daily store."""

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import partial
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from typing import Literal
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
    SecPeriodicSubmissionMetadata,
    SecTickerExchangeReceipt,
    SecTickerExchangeRow,
    capture_sec_edgar,
    capture_sec_ticker_exchange,
    read_sec_periodic_submission_metadata,
    read_sec_periodic_submissions,
    read_sec_ticker_exchange,
    read_sec_year_end_release_lead,
    restore_sec_edgar_receipt,
    sec_user_agent,
)
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SEC_ORIGINAL_OBJECT_PREFIX,
    SavedSecIntakeCurrent,
    SecCurrentIdentity,
    SecFilingReceipts,
    SecIntakeCurrent,
    SecIssuerReceipts,
    SecOriginalStore,
    SecRawReceipt,
    SecYearEndReleaseReceipts,
    read_local_sec_intake,
    read_local_sec_original,
    read_sec_intake_current,
    read_sec_original,
    write_sec_intake_current,
    write_sec_original,
)
from baibai_engine.data_collection.providers.sec_filing_archive import (
    SecFilingDocumentQuery,
    SecFilingDocumentReceipt,
    available_sec_companyfacts_accessions,
    capture_sec_filing_document,
)
from baibai_engine.data_collection.providers.sec_year_end_release import (
    SecYearEndRelease,
    is_sec_year_end_exhibit_candidate,
    read_sec_year_end_release,
    sec_year_end_exhibit_query,
)
from baibai_engine.data_collection.transport.http import AcquisitionDeadlineExceeded
from baibai_engine.machine_analysis.observations.financials.sec_filing_cover import (
    SecFilingCoverCapture,
    is_sec_filing_cover_original,
)
from baibai_engine.machine_analysis.observations.financials.sec_periodic_input import (
    SecFilingIndexCapture,
    read_sec_public_filing_index,
)
from baibai_engine.machine_analysis.observations.financials.us_sec_inputs import (
    SecListingDirectory,
    match_sec_directory,
    sec_submissions_request_scope,
)
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    LakeCASConflict,
    LakePublishError,
    R2Error,
    RemoteObject,
    VerifiedObjectMetadataReader,
)
from baibai_jobs.integration.us_sec_daily import (
    USSecIdentityStatus,
    USSecIdentityTarget,
    latest_periodic_accession,
)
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
_FILING_CHECKPOINT_RESERVE = timedelta(seconds=20)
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


@dataclass(slots=True)
class _SecAccess:
    next_start: float
    paused: bool = False


class _WindowTransport(BaseTransport):
    """Share provider pacing and rejection across one US job's different deadlines."""

    def __init__(
        self,
        transport: BaseTransport,
        *,
        deadline: datetime,
        clock: Callable[[], datetime],
        wait: Callable[[float], None],
        monotonic_clock: Callable[[], float],
        access: _SecAccess,
    ) -> None:
        self._transport = transport
        self._deadline = deadline
        self._clock = clock
        self._wait = wait
        self._monotonic = monotonic_clock
        self._access = access

    def handle_request(self, request: Request) -> Response:
        delay = max(0.0, self._access.next_start - self._monotonic())
        if (
            self._access.paused
            or self._clock() + timedelta(seconds=delay) + _RESPONSE_MARGIN >= self._deadline
        ):
            raise AcquisitionDeadlineExceeded("SEC request cutoff reached")
        if delay:
            self._wait(delay)
        if self._clock() + _RESPONSE_MARGIN >= self._deadline:
            raise AcquisitionDeadlineExceeded("SEC request window closed while pacing")
        self._access.next_start = self._monotonic() + _INTERVAL
        response = self._transport.handle_request(request)
        if response.status_code in (403, 429):
            self._access.paused = True
        return response


class _WindowStore:
    """No new SEC store operation starts after its optional stage expires."""

    def __init__(
        self, store: SecOriginalStore, *, deadline: datetime, clock: Callable[[], datetime]
    ) -> None:
        self._store = store
        self._deadline = deadline
        self._clock = clock
        self._confirmed_originals: dict[str, RemoteObject] = {}
        self._confirmed_lock = Lock()

    @contextmanager
    def fixed_get_worker_scope(self, before_request: Callable[[], None]) -> Iterator[bool]:
        if type(self._store) is Boto3R2Store:
            with self._store.fixed_get_worker_scope(before_request) as allowed:
                yield allowed
        else:
            yield False

    def _remember_original(self, key: str, found: RemoteObject | None) -> None:
        # Reuse only positive, same-stage proof for an immutable SEC original.
        # A missing original or mutable checkpoint still needs a real request.
        if (
            found is not None
            and found.etag
            and found.size > 0
            and key.startswith(SEC_ORIGINAL_OBJECT_PREFIX)
            and found.metadata.get("sha256") == key.removeprefix(SEC_ORIGINAL_OBJECT_PREFIX)
        ):
            with self._confirmed_lock:
                self._confirmed_originals[key] = found

    def _check(self) -> None:
        # An admitted operation may finish later. Do not retry it or start
        # subsequent verification/validation/CAS after the deadline.
        if self._clock() >= self._deadline:
            raise AcquisitionDeadlineExceeded("SEC original store window closed")

    def head(self, key: str) -> RemoteObject | None:
        self._check()
        with self._confirmed_lock:
            if (confirmed := self._confirmed_originals.get(key)) is not None:
                return confirmed
        found = (
            self._store.head(key, single_attempt=True)
            if isinstance(self._store, Boto3R2Store)
            else self._store.head(key)
        )
        self._remember_original(key, found)
        return found

    def get_bytes(self, key: str) -> bytes:
        self._check()
        return self._store.get_bytes(key)

    def download_file(self, key: str, path: Path, *, expect_bytes: int | None = None) -> None:
        self._check()
        self._store.download_file(key, path, expect_bytes=expect_bytes)

    def get_verified_object(
        self, key: str, *, sha256: str, max_bytes: int
    ) -> tuple[bytes, RemoteObject] | None:
        self._check()
        found = (
            self._store.get_verified_object(
                key, sha256=sha256, max_bytes=max_bytes, single_attempt=True
            )
            if isinstance(self._store, Boto3R2Store)
            else self._store.get_verified_object(key, sha256=sha256, max_bytes=max_bytes)
        )
        if found is not None:
            self._remember_original(key, found[1])
        return found

    def put_file(
        self,
        key: str,
        path: Path,
        *,
        sha256: str,
        content_md5: str,
        content_type: str,
        if_match: str | None = None,
        if_none_match: bool = False,
    ) -> RemoteObject:
        self._check()
        if isinstance(self._store, Boto3R2Store):
            saved = self._store.put_file(
                key,
                path,
                sha256=sha256,
                content_md5=content_md5,
                content_type=content_type,
                if_match=if_match,
                if_none_match=if_none_match,
                single_attempt=True,
            )
        else:
            saved = self._store.put_file(
                key,
                path,
                sha256=sha256,
                content_md5=content_md5,
                content_type=content_type,
                if_match=if_match,
                if_none_match=if_none_match,
            )
        self._remember_original(key, saved)
        return saved


class _WindowCheckedStore(_WindowStore):
    def get_checked_object(self, key: str, *, max_bytes: int) -> tuple[bytes, RemoteObject] | None:
        self._check()
        if isinstance(self._store, Boto3R2Store):
            return self._store.get_checked_object(key, max_bytes=max_bytes, single_attempt=True)
        assert isinstance(self._store, CheckedObjectMetadataReader)
        return self._store.get_checked_object(key, max_bytes=max_bytes)


def sec_store_within(
    store: SecOriginalStore, *, deadline: datetime, clock: Callable[[], datetime]
) -> SecOriginalStore:
    """Use the native bounded one-attempt store without constructing a provider."""
    cls = _WindowCheckedStore if isinstance(store, CheckedObjectMetadataReader) else _WindowStore
    return cls(store, deadline=deadline, clock=clock)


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
    return _restore_saved_sec_json(receipt, query, partial(_read_saved_sec_body, store))


def _read_saved_sec_body(store: VerifiedObjectMetadataReader, ref: SecRawReceipt) -> bytes:
    return read_sec_original(store, body_sha256=ref.body_sha256, size=ref.size)


def _restore_saved_sec_json(
    receipt: SecRawReceipt, query: SecEdgarQuery, read_body: Callable[[SecRawReceipt], bytes]
) -> SecEdgarReceipt:
    if receipt.url != query.url or receipt.attempt_id is None or receipt.receipt_id is None:
        raise ValueError("SEC JSON ref differs from the native request")
    return restore_sec_edgar_receipt(
        query,
        received_at=receipt.received_at,
        attempt_id=receipt.attempt_id,
        receipt_id=receipt.receipt_id,
        body=read_body(receipt),
    )


def _read_saved_sec_archive(
    store: VerifiedObjectMetadataReader,
    ref: SecRawReceipt,
    query: SecFilingDocumentQuery,
    *,
    read_body: Callable[[SecRawReceipt], bytes] | None = None,
) -> SecFilingDocumentReceipt:
    return _restore_saved_sec_archive(
        ref, query, read_body if read_body is not None else partial(_read_saved_sec_body, store)
    )


def _restore_saved_sec_archive(
    ref: SecRawReceipt,
    query: SecFilingDocumentQuery,
    read_body: Callable[[SecRawReceipt], bytes],
) -> SecFilingDocumentReceipt:
    if ref.url != query.url or ref.attempt_id is None:
        raise ValueError("saved SEC archive does not identify the requested original")
    raw = SecFilingDocumentReceipt(
        query,
        ref.attempt_id,
        ref.received_at,
        ref.status_code,
        read_body(ref),
        None,
        ref.headers,
    )
    if raw.receipt_id != ref.receipt_id:
        raise ValueError("saved SEC archive receipt differs from its original identity")
    return raw


class _RetainedSecOriginalNotVerified(Exception):
    """One issuer's retained original cannot be verified, not a storage outage."""


def _read_retained_for_acquisition[T, **P](
    read: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    # Classify only reads of a known immutable original, never a checkpoint or write.
    try:
        return read(*args, **kwargs)
    except (R2Error, LakeCASConflict):
        raise
    except (KeyError, ValueError, LakePublishError) as error:
        raise _RetainedSecOriginalNotVerified from error


def _index_matches(
    raw: SecFilingDocumentReceipt, filing: SecPeriodicSubmissionMetadata, *, cutoff: datetime
) -> bool:
    url = raw.query.url
    public = read_sec_public_filing_index(
        SecFilingIndexCapture(
            url,
            url,
            raw.received_at,
            raw.status_code,
            True,
            False,
            raw.body_sha256,
            raw.body,
            raw.headers,
        ),
        filing=filing,
        cutoff=cutoff,
    )
    return public is not None and public.report_end == filing.report_end


def _primary_matches(
    raw: SecFilingDocumentReceipt, filing: SecPeriodicSubmissionMetadata, *, cutoff: datetime
) -> bool:
    url = raw.query.url
    return is_sec_filing_cover_original(
        SecFilingCoverCapture(
            url, url, raw.received_at, raw.status_code, True, False, raw.body_sha256, raw.body
        ),
        filing=filing,
        primary_document=filing.primary_document,
        cutoff=cutoff,
    )


class RetainedSecFilingUnavailable(ValueError):
    """A safe reason from the retained SEC research read, not an archive error body."""

    def __init__(
        self,
        reason: Literal[
            "checkpoint_binding_missing",
            "checkpoint_unverified",
            "filing_after_cutoff",
            "filing_mismatch",
            "original_unverified",
            "submissions_unavailable_at_cutoff",
        ],
    ) -> None:
        super().__init__(reason)
        self.reason = reason


def _verify_retained_filing_read[T, **P](
    reason: Literal["checkpoint_unverified", "original_unverified"],
    read: Callable[P, T],
    /,
    *args: P.args,
    **kwargs: P.kwargs,
) -> T:
    try:
        return read(*args, **kwargs)
    except (R2Error, LakeCASConflict):
        raise
    except (ValueError, LakePublishError) as error:
        raise RetainedSecFilingUnavailable(reason) from error


def read_retained_sec_filing(
    store: SecOriginalStore, *, cik: str, accession: str, period_end: date, cutoff: datetime
) -> tuple[SecFilingDocumentReceipt, datetime]:
    """Return the retained primary body and SEC acceptance clock for this exact filing."""

    def read_checkpoint() -> SecIntakeCurrent | None:
        saved = read_sec_intake_current(store)
        return None if saved is None else saved.checkpoint

    return _read_retained_sec_filing(
        read_checkpoint,
        partial(_read_saved_sec_body, store),
        cik=cik,
        accession=accession,
        period_end=period_end,
        cutoff=cutoff,
    )


def read_local_retained_sec_filing(
    mirror: Path,
    *,
    checkpoint_sha256: str,
    cik: str,
    accession: str,
    period_end: date,
    cutoff: datetime,
) -> tuple[SecFilingDocumentReceipt, datetime]:
    """Return the same filing evidence from a fixed private local checkpoint only."""
    return _read_retained_sec_filing(
        partial(read_local_sec_intake, mirror, checkpoint_sha256=checkpoint_sha256),
        partial(read_local_sec_original, mirror),
        cik=cik,
        accession=accession,
        period_end=period_end,
        cutoff=cutoff,
    )


def _read_retained_sec_filing(
    read_checkpoint: Callable[[], SecIntakeCurrent | None],
    read_body: Callable[[SecRawReceipt], bytes],
    *,
    cik: str,
    accession: str,
    period_end: date,
    cutoff: datetime,
) -> tuple[SecFilingDocumentReceipt, datetime]:
    query = SecFilingDocumentQuery(cik, accession)
    if cutoff.utcoffset() is None:
        raise ValueError("SEC filing cutoff requires an offset")
    checkpoint = _verify_retained_filing_read("checkpoint_unverified", read_checkpoint)
    issuer = None if checkpoint is None else checkpoint.issuers.get(query.issuer_cik)
    if checkpoint is None or issuer is None:
        raise RetainedSecFilingUnavailable("checkpoint_binding_missing")
    # An absent or too-late filing cannot become usable by reopening Submissions.
    refs = issuer.filings.get(accession)
    if refs is None or refs.index is None or refs.cover is None:
        raise RetainedSecFilingUnavailable("checkpoint_binding_missing")
    if max(refs.index.received_at, refs.cover.received_at) > cutoff:
        raise RetainedSecFilingUnavailable("filing_after_cutoff")
    submissions = issuer.submissions
    if submissions is None or submissions.received_at > cutoff:
        # Only the current general-source receipt is eligible as an alternate.
        identity = checkpoint.identity
        submissions = identity.submissions.get(query.issuer_cik) if identity is not None else None
    if submissions is None or submissions.received_at > cutoff:
        raise RetainedSecFilingUnavailable("submissions_unavailable_at_cutoff")
    sub = _verify_retained_filing_read(
        "original_unverified",
        _restore_saved_sec_json,
        submissions,
        SecEdgarQuery("submissions", query.issuer_cik),
        read_body,
    )
    filing = read_sec_periodic_submission_metadata(sub, accession, cutoff=cutoff)
    if filing is None or filing.report_end != period_end:
        raise RetainedSecFilingUnavailable("filing_mismatch")
    index = _verify_retained_filing_read(
        "original_unverified", _restore_saved_sec_archive, refs.index, query, read_body
    )
    if not _index_matches(index, filing, cutoff=cutoff):
        raise RetainedSecFilingUnavailable("filing_mismatch")
    primary = _verify_retained_filing_read(
        "original_unverified",
        _restore_saved_sec_archive,
        refs.cover,
        SecFilingDocumentQuery(query.issuer_cik, accession, filing.primary_document),
        read_body,
    )
    if not _primary_matches(primary, filing, cutoff=cutoff):
        raise RetainedSecFilingUnavailable("filing_mismatch")
    return primary, filing.accepted_at


def read_retained_sec_year_end_release(
    store: VerifiedObjectMetadataReader,
    refs: SecYearEndReleaseReceipts,
    *,
    submissions: SecEdgarReceipt,
    annual: SecPeriodicSubmissionMetadata,
    prior_end: date,
    cutoff: datetime,
    expected_annual_revenue_usd: tuple[int, int] | None,
    expected_annual_operating_income_usd: tuple[int, int] | None,
    read_body: Callable[[SecRawReceipt], bytes] | None = None,
) -> SecYearEndRelease | None:
    """Reopen one already retained Q4 exhibit using the same pinned fiscal evidence."""
    plan = read_sec_year_end_release_lead(
        submissions, annual, cutoff=cutoff, has_complete_quarter=False
    )
    if plan is None or plan[1] != prior_end:
        return None
    if max(refs.index.received_at, refs.exhibit.received_at) > cutoff:
        return None
    lead = plan[0]
    index = _read_saved_sec_archive(
        store,
        refs.index,
        SecFilingDocumentQuery(lead.issuer_cik, lead.accession),
        read_body=read_body,
    )
    query = sec_year_end_exhibit_query(index, lead, cutoff=cutoff)
    if query is None:
        return None
    exhibit = _read_saved_sec_archive(store, refs.exhibit, query, read_body=read_body)
    return read_sec_year_end_release(
        index,
        exhibit,
        lead=lead,
        annual=annual,
        prior_end=prior_end,
        cutoff=cutoff,
        expected_annual_revenue_usd=expected_annual_revenue_usd,
        expected_annual_operating_income_usd=expected_annual_operating_income_usd,
    )


def _save_sec_original(
    store: SecOriginalStore,
    receipt: SecEdgarReceipt
    | SecTickerExchangeReceipt
    | SecDailyIndexReceipt
    | SecFilingDocumentReceipt,
    *,
    prior: SecRawReceipt | None = None,
) -> SecRawReceipt:
    """Record one accepted SEC response without changing its native request identity."""
    receipt_id: str | None = None
    headers: tuple[tuple[str, str], ...] = ()
    if isinstance(receipt, SecEdgarReceipt):
        if receipt.state != "received" or receipt.status_code != 200:
            raise ValueError("cannot save an incomplete SEC JSON observation")
        url, receipt_id = receipt.request.url, receipt.receipt_id
    elif isinstance(receipt, SecTickerExchangeReceipt):
        url = SEC_TICKER_EXCHANGE_URL
    else:
        url = receipt.url if isinstance(receipt, SecDailyIndexReceipt) else receipt.query.url
        receipt_id, headers = receipt.receipt_id, receipt.headers

    ref = SecRawReceipt(
        url=url,
        received_at=receipt.received_at,
        status_code=200,
        body_sha256=receipt.body_sha256,
        size=len(receipt.body),
        attempt_id=receipt.attempt_id,
        receipt_id=receipt_id,
        headers=headers,
    )
    if ref != prior:
        write_sec_original(store, ref, receipt.body)
    return ref


type USSecOriginalStatus = Literal[
    "ready",
    "amendment_originals",
    "submissions_unavailable",
    "accession_unverified",
    "index_unavailable",
    "cover_unavailable",
    "companyfacts_unavailable",
    "preceding_10k_unavailable",
    "retained_original_not_verified",
]

type USSecIndexDiscoveryStatus = Literal[
    "directory_transport_error",
    "directory_http_not_found",
    "directory_http_server_error",
    "directory_http_other",
    "directory_transfer_error",
    "invalid_directory",
    "directory_not_yet_received",
    "index_not_verified",
    "provider_paused",
    "request_window_closed",
]


def _directory_discovery_failure(
    status: int, transfer_failure: str | None, result: str
) -> USSecIndexDiscoveryStatus:
    if result == "invalid_directory":
        return "invalid_directory"
    if result == "not_yet_received":
        return "directory_not_yet_received"
    if transfer_failure != "http_status":
        return "directory_transfer_error"
    if status == 404:
        return "directory_http_not_found"
    if 500 <= status < 600:
        return "directory_http_server_error"
    return "directory_http_other"


@dataclass(frozen=True, slots=True)
class USSecFilingsAdvance:
    checkpoint: SavedSecIntakeCurrent | None
    plan: USSecIntakePlan
    outcomes: dict[SecPeriodicAccession, USSecOriginalStatus]
    # Current attempt only: a validated issuer envelope lacked a matching accession/form/end.
    companyfacts_no_matching_row: frozenset[SecPeriodicAccession] = frozenset()
    discovery_status: USSecIndexDiscoveryStatus | None = None
    research_latest: str | None = None
    exact_identity_unavailable: bool = False


def _annual_bridge(
    periodic: Iterable[SecPeriodicSubmissionMetadata],
    native: Mapping[str, SecPeriodicSubmissionMetadata],
) -> tuple[str, SecPeriodicSubmissionMetadata] | None:
    # Only the latest requested quarter can add one prerequisite for this issuer.
    # Receipt rows share one confirmed CIK, provenance and availability cutoff.
    quarters = [row for row in periodic if row.form in ("10-Q", "10-Q/A")]
    if not quarters:
        return None
    latest = max((row.report_end, row.accepted_at) for row in quarters)
    exactly_latest = [row for row in quarters if (row.report_end, row.accepted_at) == latest]
    if len(exactly_latest) != 1:
        return None
    (quarter,) = exactly_latest
    prior = [
        row
        for row in native.values()
        if row.form in ("10-K", "10-K/A") and row.report_end < quarter.report_end
    ]
    if not prior:
        return None
    report_end = max(row.report_end for row in prior)
    originals = [row for row in prior if row.report_end == report_end and row.form == "10-K"]
    if len(originals) != 1:
        return None
    (annual,) = originals
    # An amendment is never a replacement original. The reader independently
    # excludes amended annual facts from TTM while retaining the fiscal dates.
    if annual.accepted_at >= quarter.accepted_at:
        return None  # Do not fall back to an older year because the nearest is not usable.
    return quarter.accession, annual


def _missing_annual_amendments(
    annual: SecPeriodicSubmissionMetadata,
    native: Mapping[str, SecPeriodicSubmissionMetadata],
    origins: Mapping[str, SecFilingReceipts],
) -> tuple[SecPeriodicAccession, ...]:
    return tuple(
        (annual.issuer_cik, row.accession)
        for row in sorted(native.values(), key=lambda row: row.accession)
        if row.form == "10-K/A"
        and row.report_end == annual.report_end
        and (
            (saved := origins.get(row.accession)) is None
            or saved.acquisition != "amendment_originals"
        )
    )


type _InspectedFilings = dict[str, SecPeriodicSubmissionMetadata]


class USSecDailySource:
    """One configured US job's SEC producer; the model reader never uses its transport."""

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
        self._access = _SecAccess(monotonic_clock())

    def store_within(self, deadline: datetime) -> SecOriginalStore:
        """Use the same bounded, one-attempt original store for this optional US stage."""
        return sec_store_within(self._store, deadline=deadline, clock=self._clock)

    def capture_identity(
        self,
        target: USSecIdentityTarget,
        *,
        deadline: datetime,
    ) -> USSecIdentityStatus:
        # The latest received roster selects issuers; today's clock bounds SEC acquisition.
        now = self._clock()
        if (
            now.utcoffset() is None
            or target.listing.received_at > now
            or target.listing.received_at.astimezone(_NY).date() != target.listing.slice.session
        ):
            return "unavailable"
        day = now.astimezone(_NY).date()
        deadline = min(deadline, datetime.combine(day + timedelta(days=1), time.min, _NY))
        store = self.store_within(deadline)
        try:
            return self._capture_identity(store, target, deadline=deadline)
        except AcquisitionDeadlineExceeded:
            return "unavailable"

    def _capture_identity(
        self,
        store: SecOriginalStore,
        target: USSecIdentityTarget,
        *,
        deadline: datetime,
    ) -> USSecIdentityStatus:
        previous = read_sec_intake_current(store)
        checkpoint = previous.checkpoint if previous else SecIntakeCurrent()
        session = target.listing.slice.session
        digest = target.listing_sha256
        latest = checkpoint.identity
        if latest is not None and latest.listing_session > session:
            return "unavailable"
        started = self._clock()
        prior = (
            latest
            if latest is not None
            and (latest.listing_session, latest.listing_sha256) == (session, digest)
            and all(ref.received_at <= started for ref in latest.refs())
            else None
        )
        transport = _WindowTransport(
            self._transport,
            deadline=deadline,
            clock=self._clock,
            wait=self._wait,
            monotonic_clock=self._monotonic,
            access=self._access,
        )
        if prior is not None:
            directory = read_saved_sec_directory(store, prior.directory)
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
        ref = prior.directory if prior is not None else _save_sec_original(store, directory)
        # A short request window must not discard eligible originals that sort
        # after the first missing CIK. Keep their actual receipt clocks.
        cutoff = self._clock()
        saved = {
            cik: ref
            for cik, ref in (latest.submissions.items() if latest is not None else ())
            if cik in scope and ref.received_at <= cutoff
        }
        carried = len(saved)
        for cik in sorted(scope - saved.keys()):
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
                and receipt.received_at < deadline
            ):
                try:
                    saved[cik] = _save_sec_original(store, receipt)
                except R2Error as error:
                    if not error.transport_uncertain or len(saved) == carried:
                        raise
                    # The missing receipt stays pending. Seal only originals already confirmed.
                    break
        proof = SecCurrentIdentity(
            listing_session=session,
            listing_sha256=digest,
            directory=ref,
            submissions=saved,
        )
        sealed_at = self._clock()
        if sealed_at >= deadline:
            return "unavailable"
        advanced = checkpoint.with_observed_identity(proof, as_of=sealed_at)
        if advanced != checkpoint:
            write_sec_intake_current(store, advanced, previous=previous)
        if scope - saved.keys():
            return "partial"
        return "updated" if advanced != checkpoint else "unchanged"

    def _fresh_json(
        self,
        query: SecEdgarQuery,
        *,
        transport: _WindowTransport,
        deadline: datetime,
    ) -> SecEdgarReceipt | None:
        raw = capture_sec_edgar(
            query,
            transport=transport,
            contact_email=self._config.contact_email,
            attempt_id=uuid4(),
            clock=self._clock,
        )
        if isinstance(raw, str) or raw.state != "received" or raw.received_at >= deadline:
            return None
        return raw

    def _archive_original(
        self,
        store: SecOriginalStore,
        query: SecFilingDocumentQuery,
        prior: SecRawReceipt | None,
        *,
        transport: _WindowTransport,
        deadline: datetime,
    ) -> SecFilingDocumentReceipt | None:
        if prior is not None and prior.url == query.url and prior.attempt_id is not None:
            return _read_retained_for_acquisition(_read_saved_sec_archive, store, prior, query)
        fresh = capture_sec_filing_document(
            query,
            transport=transport,
            contact_email=self._config.contact_email,
            attempt_id=uuid4(),
            clock=self._clock,
        )
        if (
            isinstance(fresh, str)
            or fresh.status_code != 200
            or fresh.transfer_failure is not None
            or fresh.received_at >= deadline
        ):
            return None
        return fresh

    def _filing_originals(
        self,
        store: SecOriginalStore,
        filing: SecPeriodicSubmissionMetadata,
        prior: SecFilingReceipts,
        *,
        transport: _WindowTransport,
        deadline: datetime,
        include_cover: bool = True,
    ) -> SecFilingReceipts:
        query = SecFilingDocumentQuery(filing.issuer_cik, filing.accession)
        index = self._archive_original(
            store, query, prior.index, transport=transport, deadline=deadline
        )
        if index is None:
            return SecFilingReceipts()
        try:
            matches_index = _index_matches(index, filing, cutoff=self._clock())
        except ValueError:
            return SecFilingReceipts()
        if not matches_index or self._clock() >= deadline:
            return SecFilingReceipts()
        index_ref = _save_sec_original(store, index, prior=prior.index)
        if not include_cover:
            return prior.model_copy(update={"index": index_ref})
        try:
            cover = self._archive_original(
                store,
                SecFilingDocumentQuery(
                    filing.issuer_cik, filing.accession, filing.primary_document
                ),
                prior.cover,
                transport=transport,
                deadline=deadline,
            )
        except AcquisitionDeadlineExceeded:
            # The filing was already attempted; retain the verified index.
            return SecFilingReceipts(index=index_ref)
        if (
            cover is None
            or not _primary_matches(cover, filing, cutoff=self._clock())
            or self._clock() >= deadline
        ):
            return SecFilingReceipts(index=index_ref)
        return SecFilingReceipts(
            index=index_ref, cover=_save_sec_original(store, cover, prior=prior.cover)
        )

    def _year_end_release_originals(
        self,
        store: SecOriginalStore,
        annual: SecPeriodicSubmissionMetadata,
        submissions: SecEdgarReceipt,
        *,
        transport: _WindowTransport,
        deadline: datetime,
    ) -> SecYearEndReleaseReceipts | None:
        # A selected native annual currently emits no direct Q4 comparison.
        # Do not acquire an auxiliary exhibit for a newer accepted quarterly or competing annual.
        plan = read_sec_year_end_release_lead(
            submissions, annual, cutoff=self._clock(), has_complete_quarter=False
        )
        if plan is None or self._clock() >= deadline:
            return None
        lead, prior_end = plan
        index = self._archive_original(
            store,
            SecFilingDocumentQuery(lead.issuer_cik, lead.accession),
            None,
            transport=transport,
            deadline=deadline,
        )
        if index is None:
            return None
        query = sec_year_end_exhibit_query(index, lead, cutoff=self._clock())
        if query is None or self._clock() >= deadline:
            return None
        exhibit = self._archive_original(store, query, None, transport=transport, deadline=deadline)
        if (
            exhibit is None
            or exhibit.received_at < index.received_at
            or not is_sec_year_end_exhibit_candidate(
                exhibit, current_end=annual.report_end, prior_end=prior_end, cutoff=self._clock()
            )
            or self._clock() >= deadline
        ):
            return None
        # The pair is published only after both original bodies pass admission.
        return SecYearEndReleaseReceipts(
            index=_save_sec_original(store, index), exhibit=_save_sec_original(store, exhibit)
        )

    def _acquire_issuer(
        self,
        store: SecOriginalStore,
        cik: str,
        accessions: tuple[str, ...],
        previous: SecIssuerReceipts,
        *,
        identity_submissions: SecRawReceipt | None,
        inspected: _InspectedFilings | None,
        observed_submissions: SecEdgarReceipt | None = None,
        companyfacts_no_matching_row: set[SecPeriodicAccession],
        dependency_pending: list[SecPeriodicAccession],
        transport: _WindowTransport,
        deadline: datetime,
    ) -> tuple[
        SecIssuerReceipts,
        dict[SecPeriodicAccession, USSecOriginalStatus],
        tuple[SecPeriodicSubmissionMetadata, SecEdgarReceipt | None] | None,
    ]:
        query = SecEdgarQuery("submissions", cik)
        submissions_ref = max(
            (ref for ref in (previous.submissions, identity_submissions) if ref is not None),
            key=lambda ref: ref.received_at,
            default=None,
        )
        release_submissions = observed_submissions
        if observed_submissions is not None:
            # Named research supplies the exact verified receipt used for selection.
            submissions_ref = _save_sec_original(store, observed_submissions)
        if inspected is None:
            try:
                submissions = (
                    _read_retained_for_acquisition(
                        read_saved_sec_json, store, submissions_ref, query
                    )
                    if submissions_ref is not None and submissions_ref.received_at <= self._clock()
                    else None
                )
            except _RetainedSecOriginalNotVerified:
                # Submissions is shared by every accession of this issuer.
                return (
                    previous,
                    {
                        (cik, accession): "retained_original_not_verified"
                        for accession in accessions
                    },
                    None,
                )

            release_submissions = submissions
            native = (
                read_sec_periodic_submissions(submissions, cutoff=self._clock())
                if submissions is not None
                else {}
            )
        else:
            native = inspected
        missing_status: USSecOriginalStatus = "submissions_unavailable"
        if any(accession not in native for accession in accessions):
            try:
                fresh = self._fresh_json(query, transport=transport, deadline=deadline)
            except AcquisitionDeadlineExceeded:
                # The blocked refresh did not check any of the missing accessions.
                accessions = tuple(accession for accession in accessions if accession in native)
            else:
                if fresh is not None and self._clock() < deadline:
                    submissions_ref = _save_sec_original(store, fresh)
                    native = read_sec_periodic_submissions(fresh, cutoff=self._clock())
                    release_submissions = fresh
                    missing_status = "accession_unverified"

        origins = dict(previous.filings)
        outcomes: dict[SecPeriodicAccession, USSecOriginalStatus] = {}
        need_facts: dict[str, SecPeriodicSubmissionMetadata] = {}
        for accession in accessions:
            filing = native.get(accession)
            key = (cik, accession)
            if filing is None:
                outcomes[key] = missing_status
                continue
            try:
                staged = self._filing_originals(
                    store,
                    filing,
                    origins.get(accession, SecFilingReceipts()),
                    transport=transport,
                    deadline=deadline,
                )
            except _RetainedSecOriginalNotVerified:
                outcomes[key] = "retained_original_not_verified"
                continue
            except AcquisitionDeadlineExceeded:
                # A blocked index was not attempted. Later retained originals can still be checked.
                continue
            origins[accession] = staged
            if staged.index is None:
                outcomes[key] = "index_unavailable"
            elif staged.cover is None:
                outcomes[key] = "cover_unavailable"
            elif filing.form == "10-K/A":
                origins[accession] = staged.model_copy(
                    update={"acquisition": "amendment_originals"}
                )
                outcomes[key] = "amendment_originals"
            else:
                need_facts[accession] = filing

        bridge = _annual_bridge(
            (native[accession] for accession in accessions if accession in native), native
        )
        fact_targets = dict(need_facts)
        if bridge is not None and bridge[0] in need_facts:
            _, annual = bridge
            dependency_pending.extend(_missing_annual_amendments(annual, native, origins))
            if annual.accession not in need_facts:
                staged = origins.get(annual.accession, SecFilingReceipts())
                annual_status = outcomes.get((cik, annual.accession))
                if annual_status in {None, "retained_original_not_verified"}:
                    # The independent bridge needs a verified index, even if the cover failed.
                    try:
                        staged = self._filing_originals(
                            store,
                            annual,
                            staged,
                            transport=transport,
                            deadline=deadline,
                            include_cover=False,
                        )
                    except (_RetainedSecOriginalNotVerified, AcquisitionDeadlineExceeded):
                        # Keep its old reference, without admitting a bridge that was not verified.
                        staged = SecFilingReceipts()
                    else:
                        if annual_status is None or staged.index is not None:
                            origins[annual.accession] = staged
                if staged.index is not None:
                    fact_targets[annual.accession] = annual

        facts_ref = previous.companyfacts
        if fact_targets:
            query = SecEdgarQuery("companyfacts", cik)
            try:
                facts = (
                    _read_retained_for_acquisition(read_saved_sec_json, store, facts_ref, query)
                    if facts_ref is not None and facts_ref.received_at <= self._clock()
                    else None
                )
            except _RetainedSecOriginalNotVerified:
                # CompanyFacts is not required for completed amendment originals.
                outcomes.update(
                    {(cik, accession): "retained_original_not_verified" for accession in need_facts}
                )
                return (
                    SecIssuerReceipts(
                        submissions=submissions_ref, companyfacts=facts_ref, filings=origins
                    ),
                    outcomes,
                    None,
                )
            available = (
                available_sec_companyfacts_accessions(facts, fact_targets, cutoff=self._clock())
                if facts is not None
                else frozenset()
            )
            if len(available) != len(fact_targets):
                try:
                    fresh = self._fresh_json(query, transport=transport, deadline=deadline)
                except AcquisitionDeadlineExceeded:
                    fresh = None  # The admitted filings still have a current outcome.
                if fresh is not None and self._clock() < deadline:
                    facts_ref = _save_sec_original(store, fresh)
                    available = available_sec_companyfacts_accessions(
                        fresh,
                        fact_targets,
                        cutoff=self._clock(),
                    )
                    companyfacts_no_matching_row.update(
                        (cik, accession) for accession in need_facts if accession not in available
                    )
            for accession in need_facts:
                if accession not in available:
                    status: USSecOriginalStatus = "companyfacts_unavailable"
                elif (
                    bridge is not None
                    and accession == bridge[0]
                    and bridge[1].accession not in available
                ):
                    # Keep the triggering 10-Q pending so a temporarily missing
                    # annual archive or CompanyFacts row can be retried next run.
                    status = "preceding_10k_unavailable"
                else:
                    origins[accession] = origins[accession].model_copy(
                        update={"acquisition": "ready"}
                    )
                    status = "ready"
                outcomes[cik, accession] = status
        annuals = [
            filing
            for accession, filing in need_facts.items()
            if filing.form == "10-K" and outcomes.get((cik, accession)) == "ready"
        ]
        release_work = None
        if len(annuals) == 1:
            annual = annuals[0]
            retained = previous.filings.get(annual.accession)
            if retained is not None and retained.year_end_release is not None:
                originals = origins[annual.accession]
                origins[annual.accession] = originals.model_copy(
                    update={"year_end_release": retained.year_end_release}
                )
            else:
                release_work = annual, release_submissions
        return (
            SecIssuerReceipts(submissions=submissions_ref, companyfacts=facts_ref, filings=origins),
            outcomes,
            release_work,
        )

    def _discovery_failure(self, reason: USSecIndexDiscoveryStatus) -> USSecIndexDiscoveryStatus:
        return "provider_paused" if self._access.paused else reason

    def _discover_index_days(
        self,
        transport: _WindowTransport,
        *,
        started: datetime,
        deadline: datetime,
        scanned_through: date | None,
    ) -> Iterator[date | USSecIndexDiscoveryStatus]:
        ny_day = started.astimezone(_NY).date()
        directories: dict[SecIndexQuarter, SecDailyDirectory] = {}
        emitted = 0
        for quarter in sec_index_quarters(cutoff=started, scanned_through=scanned_through):
            if self._clock().astimezone(_NY).date() != ny_day:
                yield "request_window_closed"  # Do not move the calendar window at midnight.
                return
            try:
                receipt = capture_sec_daily_directory(
                    quarter,
                    transport=transport,
                    contact_email=self._config.contact_email,
                    attempt_id=uuid4(),
                    clock=self._clock,
                )
            except AcquisitionDeadlineExceeded:
                yield self._discovery_failure("request_window_closed")
                return
            observed_at = self._clock()
            if observed_at >= deadline or observed_at.astimezone(_NY).date() != ny_day:
                yield "request_window_closed"
                return
            if isinstance(receipt, str):
                yield self._discovery_failure("directory_transport_error")
                return
            observed = read_sec_daily_directory(receipt, cutoff=observed_at)
            if isinstance(observed, str):
                failure = _directory_discovery_failure(
                    receipt.status_code, receipt.transfer_failure, observed
                )
                yield self._discovery_failure(failure)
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

    def advance_periodic_filings(
        self,
        target: USSecIdentityTarget,
        *,
        deadline: datetime,
        max_filings: int,
        research_listing: tuple[str, str] | None = None,
        exact_listing: bool = False,
    ) -> USSecFilingsAdvance:
        """Advance the stored SEC cursor and attempt one bounded group of pending originals."""
        # The day plan belongs to the EDGAR service, not the exchange's trading calendar.
        # Do not treat an unpublished, missing or failed expected index as an empty day.
        checked = self._clock()
        if checked.utcoffset() is None or deadline.utcoffset() is None:
            raise ValueError("SEC intake clocks must be timezone-aware")
        if type(max_filings) is not int or max_filings < 0:
            raise ValueError("SEC intake requires a nonnegative filing limit")
        store = self.store_within(deadline)
        previous = None
        try:
            previous = read_sec_intake_current(store)
            return self._advance_filing_checkpoint(
                store,
                target,
                previous=previous,
                started=checked,
                deadline=deadline,
                max_filings=max_filings,
                research_listing=research_listing,
                exact_listing=exact_listing,
            )
        except AcquisitionDeadlineExceeded:
            checkpoint = previous.checkpoint if previous else SecIntakeCurrent()
            return USSecFilingsAdvance(
                previous, USSecIntakePlan(checkpoint.scanned_through, (), checkpoint.pending), {}
            )

    def _filing_work(
        self,
        store: SecOriginalStore,
        issuers: dict[str, SecIssuerReceipts],
        *,
        cold: Sequence[tuple[str, SecRawReceipt]],
        plan: USSecIntakePlan,
        max_filings: int,
        cutoff: datetime,
        deadline: datetime,
    ) -> Iterator[tuple[str, tuple[str, ...], _InspectedFilings | None]]:
        def inspect_cold() -> Iterator[tuple[str, tuple[str, ...], _InspectedFilings] | None]:
            for cik, ref in cold[: max_filings - len(plan.requested)]:
                if self._access.paused or self._clock() + _RESPONSE_MARGIN >= deadline:
                    break
                # Each inspection consumes one slot, including an unverified read
                # or an issuer without a supported filing.
                try:
                    original = _read_retained_for_acquisition(
                        read_saved_sec_json, store, ref, SecEdgarQuery("submissions", cik)
                    )
                except (OSError, _RetainedSecOriginalNotVerified):
                    yield None
                    continue
                native = read_sec_periodic_submissions(original, cutoff=cutoff)
                accession = latest_periodic_accession(native.values())
                issuers[cik] = SecIssuerReceipts(submissions=ref)
                yield (cik, (accession,), native) if accession is not None else None

        optional = inspect_cold()
        # Keep all selected accessions of an issuer together, so its Submissions
        # and CompanyFacts are still acquired once. Check a daily group first,
        # then a cold issuer, while retaining the common deadline and stop.
        for cik, accessions in plan.by_issuer.items():
            yield cik, accessions, None
            if (item := next(optional, None)) is not None:
                yield item
        for item in optional:
            if item is not None:
                yield item

    def _named_latest_filing(
        self,
        listing: tuple[str, str],
        directory: SecListingDirectory | None,
        *,
        transport: _WindowTransport,
        deadline: datetime,
        has_slot: bool,
    ) -> tuple[SecPeriodicAccession, SecEdgarReceipt, _InspectedFilings] | str:
        """Select from fresh official Submissions. This selector never writes state."""
        if directory is None:
            return "listing_unavailable"
        cik = next(
            (
                row.issuer_cik
                for (key, _), row in directory.by_listing.items()
                if key == listing and isinstance(row, SecTickerExchangeRow)
            ),
            None,
        )
        if cik is None:
            return "listing_unavailable"
        if not has_slot:
            return "budget_exhausted"
        receipt = self._fresh_json(
            SecEdgarQuery("submissions", cik), transport=transport, deadline=deadline
        )
        if receipt is None:
            return "submissions_unavailable"
        native = read_sec_periodic_submissions(receipt, cutoff=self._clock())
        accession = latest_periodic_accession(native.values())
        return (
            ((cik, accession), receipt, native) if accession is not None else "no_eligible_filing"
        )

    def _supplement_named_annual(
        self,
        store: SecOriginalStore,
        previous: SavedSecIntakeCurrent,
        annual: SecPeriodicSubmissionMetadata,
        submissions: SecEdgarReceipt,
        *,
        transport: _WindowTransport,
        deadline: datetime,
        started: datetime,
    ) -> SavedSecIntakeCurrent:
        """Check one already-saved 10-K on the existing explicit research path."""
        checkpoint = previous.checkpoint
        issuer = checkpoint.issuers[annual.issuer_cik]
        filing = issuer.filings[annual.accession]
        if (
            annual.form != "10-K"
            or filing.acquisition != "ready"
            or filing.year_end_release is not None
            or filing.index is None
            or filing.cover is None
            or issuer.companyfacts is None
            or max(
                filing.index.received_at, filing.cover.received_at, issuer.companyfacts.received_at
            )
            > started
        ):
            return previous
        try:
            release = self._year_end_release_originals(
                store, annual, submissions, transport=transport, deadline=deadline
            )
        except AcquisitionDeadlineExceeded:
            return previous
        if release is None or self._clock() >= deadline:
            return previous
        updated = issuer.model_copy(
            update={
                "submissions": _save_sec_original(store, submissions, prior=issuer.submissions),
                "filings": issuer.filings
                | {annual.accession: filing.model_copy(update={"year_end_release": release})},
            }
        )
        return write_sec_intake_current(
            store,
            checkpoint.model_copy(
                update={"issuers": checkpoint.issuers | {annual.issuer_cik: updated}}
            ),
            previous=previous,
        )

    def _advance_filing_checkpoint(
        self,
        store: SecOriginalStore,
        target: USSecIdentityTarget,
        *,
        previous: SavedSecIntakeCurrent | None,
        started: datetime,
        deadline: datetime,
        max_filings: int,
        research_listing: tuple[str, str] | None,
        exact_listing: bool,
    ) -> USSecFilingsAdvance:
        # Stop starting EDGAR requests early enough to commit the exact receipts
        # already saved. The store and final CAS still use the original deadline.
        acquisition_end = deadline - _FILING_CHECKPOINT_RESERVE
        checkpoint = previous.checkpoint if previous else SecIntakeCurrent()
        proof = target.current_identity(
            checkpoint, cutoff=started, exact_listing=exact_listing or research_listing is not None
        )
        directory = None
        if proof is not None:
            original = read_saved_sec_directory(store, proof.directory)
            directory = match_sec_directory(target.listing, original, cutoff=started)
        scope = (directory.issuer_ciks or None) if directory is not None else None
        if exact_listing and scope is None:
            # A saved-identity-only request cannot refresh its identity or prune
            # the pending queue when the fixed source cannot establish a scope.
            return USSecFilingsAdvance(
                previous,
                USSecIntakePlan(checkpoint.scanned_through, (), checkpoint.pending),
                {},
                exact_identity_unavailable=True,
            )
        completed = frozenset(
            (cik, accession)
            for cik, issuer in checkpoint.issuers.items()
            for accession, original in issuer.filings.items()
            if original.acquisition is not None
        )
        last_ref = checkpoint.last_daily_index
        days: dict[date, tuple[SecPeriodicAccession, ...] | None] = {}
        transport = _WindowTransport(
            self._transport,
            deadline=acquisition_end,
            clock=self._clock,
            wait=self._wait,
            monotonic_clock=self._monotonic,
            access=self._access,
        )
        discovery_status: USSecIndexDiscoveryStatus | None = None
        research_key = None
        observed = None
        named_rows = None
        research_amendments: tuple[SecPeriodicAccession, ...] = ()
        if research_listing is not None:
            selection = self._named_latest_filing(
                research_listing,
                directory,
                transport=transport,
                deadline=acquisition_end,
                has_slot=max_filings > 0,
            )
            if isinstance(selection, str):
                return USSecFilingsAdvance(
                    previous,
                    USSecIntakePlan(checkpoint.scanned_through, (), checkpoint.pending),
                    {},
                    research_latest=selection,
                )
            research_key, observed, named_rows = selection
            if research_key in completed:
                # Completed originals come only from a saved checkpoint.
                assert previous is not None
                issuer = checkpoint.issuers[research_key[0]]
                bridge = _annual_bridge((named_rows[research_key[1]],), named_rows)
                missing = (
                    _missing_annual_amendments(bridge[1], named_rows, issuer.filings)
                    if bridge is not None
                    else ()
                )
                if missing:
                    # Settle one missing prerequisite of this exact latest
                    # quarter, using the same fresh Submissions and named slot.
                    research_key = next(
                        (key for key in missing if key in checkpoint.pending), missing[0]
                    )
                    research_amendments = missing
                else:
                    supplemented = self._supplement_named_annual(
                        store,
                        previous,
                        named_rows[research_key[1]],
                        observed,
                        transport=transport,
                        deadline=deadline,
                        started=started,
                    )
                    return USSecFilingsAdvance(
                        supplemented,
                        USSecIntakePlan(checkpoint.scanned_through, (), checkpoint.pending),
                        {},
                        research_latest="already_saved" if supplemented == previous else "ready",
                    )
            # Named intake changes the one request, not the checkpoint, writer or normal replay.
            max_filings = 1
        elif scope is not None:
            for day in self._discover_index_days(
                transport,
                started=started,
                deadline=deadline,
                scanned_through=checkpoint.scanned_through,
            ):
                if isinstance(day, str):
                    discovery_status = day
                    break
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
                    discovery_status = self._discovery_failure("request_window_closed")
                    break
                if isinstance(receipt, str):
                    discovery_status = self._discovery_failure("index_not_verified")
                    break
                if receipt.received_at >= deadline:
                    discovery_status = "request_window_closed"
                    break
                approved = read_sec_daily_index(receipt, cutoff=self._clock())
                if isinstance(approved, str):
                    discovery_status = self._discovery_failure("index_not_verified")
                    break
                last_ref = _save_sec_original(store, receipt)
                days[day] = approved.keys
        if research_key is None:
            plan = plan_us_sec_intake(
                scanned_through=checkpoint.scanned_through,
                filings_by_index_day=days,
                usable_ciks=scope,
                completed=completed,
                previous_pending=checkpoint.pending,
                max_filings=max_filings,
            )
        else:
            # A named repair owns no other pending item, even if its current roster changed.
            plan = USSecIntakePlan(
                checkpoint.scanned_through,
                (research_key,),
                tuple(key for key in checkpoint.pending if key != research_key),
            )
        issuers = dict(checkpoint.issuers)
        outcomes: dict[SecPeriodicAccession, USSecOriginalStatus] = {}
        companyfacts_no_matching_row: set[SecPeriodicAccession] = set()
        additional: list[SecPeriodicAccession] = []
        dependency_pending = list(research_amendments)
        if scope is not None and proof is not None:
            # Both kinds of work use the same existing limit. An empty first
            # inspection applies only to the old original; a changed, newer
            # retained identity receipt can re-enter without discarding any filings
            # or CompanyFacts. Named research keeps its one exact request.
            cold: tuple[tuple[str, SecRawReceipt], ...] = ()
            if research_key is None:
                queued = {cik for cik, _ in (*plan.requested, *plan.deferred)}
                cold = tuple(
                    (cik, ref)
                    for cik, ref in sorted(proof.submissions.items())
                    if cik in scope
                    and cik not in queued
                    and (
                        (prior := issuers.get(cik)) is None
                        or (
                            prior.submissions is not None
                            and prior.companyfacts is None
                            and not prior.filings
                            and ref.received_at > prior.submissions.received_at
                            and ref.body_sha256 != prior.submissions.body_sha256
                        )
                    )
                )
                plan = plan.share_with_cold(max_filings=max_filings, cold_count=len(cold))
            work = self._filing_work(
                store,
                issuers,
                cold=cold,
                plan=plan,
                max_filings=max_filings,
                cutoff=started,
                deadline=acquisition_end,
            )
            try:
                for cik, accessions, inspected in work:
                    if inspected is not None:
                        additional.append((cik, accessions[0]))
                    if self._clock() >= acquisition_end:
                        break
                    before = issuers.get(cik, SecIssuerReceipts())
                    result, progress, release_work = self._acquire_issuer(
                        store,
                        cik,
                        accessions,
                        before,
                        identity_submissions=proof.submissions.get(cik),
                        inspected=named_rows if observed is not None else inspected,
                        observed_submissions=observed,
                        companyfacts_no_matching_row=companyfacts_no_matching_row,
                        dependency_pending=dependency_pending,
                        transport=transport,
                        deadline=deadline,
                    )
                    if result != before:
                        issuers[cik] = result
                    # Record the completed periodic outcome before doing optional archive IO.
                    # The existing uncertain-transport seal can now retain it if that IO fails.
                    outcomes.update(progress)
                    if (
                        release_work is not None
                        and not self._access.paused
                        and self._clock() + _RESPONSE_MARGIN < deadline
                    ):
                        annual, submissions = release_work
                        try:
                            if submissions is None and result.submissions is not None:
                                submissions = _read_retained_for_acquisition(
                                    read_saved_sec_json,
                                    store,
                                    result.submissions,
                                    SecEdgarQuery("submissions", cik),
                                )
                            release = (
                                self._year_end_release_originals(
                                    store,
                                    annual,
                                    submissions,
                                    transport=transport,
                                    deadline=deadline,
                                )
                                if submissions is not None
                                else None
                            )
                        except (_RetainedSecOriginalNotVerified, AcquisitionDeadlineExceeded):
                            release = None
                        if release is not None:
                            ready = result.filings[annual.accession].model_copy(
                                update={"year_end_release": release}
                            )
                            issuers[cik] = result.model_copy(
                                update={"filings": result.filings | {annual.accession: ready}}
                            )
            except R2Error as error:
                if error.transport_uncertain and self._clock() < deadline:
                    # Seal only issuers with confirmed filings. Leave discovery and its queue
                    # where they were; the next pass filters these completed originals.
                    settled = {
                        cik: issuers[cik]
                        for (cik, _), status in outcomes.items()
                        if status in {"ready", "amendment_originals"}
                    }
                    if settled:
                        partial = checkpoint.model_copy(
                            update={
                                "issuers": checkpoint.issuers | settled,
                                "pending": tuple(
                                    dict.fromkeys(
                                        (
                                            *checkpoint.pending,
                                            *(
                                                key
                                                for key in dependency_pending
                                                if key[0] in settled
                                            ),
                                        )
                                    )
                                ),
                            }
                        )
                        try:
                            write_sec_intake_current(store, partial, previous=previous)
                        except R2Error as seal_error:
                            if seal_error.http_status in {401, 403, 429}:
                                raise
                        except (AcquisitionDeadlineExceeded, LakePublishError, OSError):
                            pass  # Preserve the retrieval error; never retry the seal.
                raise
        done = frozenset(
            key for key, outcome in outcomes.items() if outcome in {"ready", "amendment_originals"}
        )
        pending = tuple(
            dict.fromkeys(
                (
                    *plan.pending_after(
                        attempted=outcomes.keys(), completed=done, additional=additional
                    ),
                    *(key for key in dependency_pending if key not in done),
                )
            )
        )
        plan = USSecIntakePlan(plan.scanned_through, (*plan.requested, *additional), plan.deferred)
        advanced = checkpoint.model_copy(
            update={
                "scanned_through": plan.scanned_through,
                "pending": pending,
                "last_daily_index": last_ref,
                "issuers": issuers,
            }
        )
        if self._clock() >= deadline:
            raise AcquisitionDeadlineExceeded("SEC filing window closed before checkpoint CAS")
        saved = (
            previous
            if advanced == checkpoint
            else write_sec_intake_current(store, advanced, previous=previous)
        )
        research_latest: str | None = (
            outcomes.get(research_key, "pending") if research_key is not None else None
        )
        if research_amendments and research_latest == "amendment_originals":
            research_latest = (
                "amendment_pending"
                if any(key in pending for key in research_amendments)
                else "amendment_originals"
            )
        return USSecFilingsAdvance(
            saved,
            plan,
            outcomes,
            frozenset(companyfacts_no_matching_row),
            discovery_status,
            research_latest,
        )

"""Read SEC financial operands from the immutable originals, not the live API."""

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial
from hashlib import sha256
from heapq import heappop_max, heappush_max
from threading import Lock
from time import monotonic_ns
from typing import Literal

from baibai_engine.data_collection.providers.nasdaq_symbols import US_PRIMARY_VENUES
from baibai_engine.data_collection.providers.sec_edgar import (
    SecAnnualAmendment,
    SecEdgarQuery,
    SecEdgarReceipt,
    SecFinancialFilings,
    SecPeriodicSubmissionMetadata,
    read_sec_financial_filings,
)
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SecIssuerReceipts,
    SecOriginalStore,
    SecRawReceipt,
    read_sec_intake_current,
    read_sec_original,
)
from baibai_engine.data_collection.providers.sec_sic import (
    SecIssuerIndustry,
    observe_sec_issuer_industry,
)
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecFilingWitness,
    SecIssuerUsdObservation,
    SecPublicFilingObservation,
)
from baibai_engine.machine_analysis.observations.financials.sec_filing_cover import (
    SecCoverSecurity,
    SecFilingCoverCapture,
    SecFilingCoverReader,
    proves_nonfinancial_annual_amendment,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
    SecIssuerFinancialObservations,
    observe_sec_issuer_financials,
    with_preceding_annual_cash,
    with_reported_year_end_quarter,
)
from baibai_engine.machine_analysis.observations.financials.sec_operands import (
    SecParentEquity,
    SecTTMOperatingIncome,
    observe_sec_quarter_inputs,
    observe_sec_year_end_equity,
)
from baibai_engine.machine_analysis.observations.financials.sec_period_selection import (
    SecFiscalSelection,
    SecPeriodicFiling,
    select_sec_fiscal_periods,
)
from baibai_engine.machine_analysis.observations.financials.sec_periodic_input import (
    SecFilingIndexCapture,
    read_sec_public_filing_index,
)
from baibai_engine.machine_analysis.observations.financials.us_sec_inputs import (
    SecListingIssuer,
    bind_us_sec_inputs,
    match_sec_directory,
)
from baibai_engine.machine_analysis.screening.policies.us_financial_discovery import (
    USQuarterEndEquity,
    USTTMOperatingIncome,
)
from baibai_engine.machine_analysis.screening.us_financial_projection import (
    USFinancialOperands,
    USFinancialPublicationInput,
)
from baibai_engine.storage.json import canonical_json
from baibai_engine.storage.objects.r2 import LakePublishError, R2Error, R2OperationStopped
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget, latest_periodic_accession
from baibai_jobs.integration.us_sec_source import (
    _WindowCheckedStore,
    read_retained_sec_year_end_release,
    read_saved_sec_directory,
    read_saved_sec_json,
)

_FIXED_REPLAY = "sec:fixed:v2:"
_INCOMPLETE_REPLAY = ":incomplete:"
_REPLAY_RECIPE = ":recipe:"
# The original native bundle ID used this wire profile. Its digest stays stable
# when the evaluator changes; the recipe is named separately in the replay ID.
_NATIVE_BUNDLE_PROFILE = "native-fiscal-v5"
_NATIVE_REPLAY_SUFFIX = _REPLAY_RECIPE + "native-fiscal-v63"
_MAX_REUSED_SUBMISSIONS_BYTES = 16 * 1024 * 1024
_MAX_WAVE_ORIGINAL_BYTES = 64 * 1024 * 1024
_PARALLEL_READ_WIDTH = 4


@dataclass(frozen=True, slots=True)
class _IdentityPeriodUpdates:
    """Only negative current-period evidence from a different identity receipt."""

    latest_ordinary_end: date | None
    quarter_amendments: frozenset[tuple[datetime, date]]
    amended_annual_ends: frozenset[date]
    annual_amendments: frozenset[SecAnnualAmendment]
    receipt: SecRawReceipt


def incomplete_sec_replay_base(reference: str) -> str | None:
    """Map a partial reopen to its complete bundle; normal source absence is not partial."""
    complete, separator, _ = reference.partition(_INCOMPLETE_REPLAY)
    return complete if separator else None


class _ReplayBudgetExhausted(Exception):
    """The optional replay should stop before starting more work."""


class _ReplayPeerStopped(BaseException):
    """No new original may be requested after an in-flight peer observes rejection."""


class _ReplayAdmission:
    def __init__(
        self, within_budget: Callable[[], bool] | None, parallel_window: timedelta | None
    ) -> None:
        self._within_budget = within_budget
        self._end_ns = (
            monotonic_ns() + parallel_window // timedelta(microseconds=1) * 1000
            if parallel_window is not None
            else None
        )
        self.parallel = False
        self.partial_transport = False
        self._stopped = False
        self._gate = Lock()

    def check_budget(self) -> None:
        if (self._within_budget is not None and not self._within_budget()) or (
            self.parallel and self._end_ns is not None and monotonic_ns() >= self._end_ns
        ):
            raise _ReplayBudgetExhausted

    def before_request(self) -> None:
        # An admitted request may finish; no later admission can pass an observed stop.
        with self._gate:
            if self._stopped:
                raise _ReplayPeerStopped
            self.check_budget()

    def stop(self) -> None:
        with self._gate:
            self._stopped = True


def _wave_groups[T](
    inputs: Iterable[T], *, width: int, weight: Callable[[T], int]
) -> Iterator[list[T]]:
    group: list[T] = []
    total = 0
    for item in inputs:
        size = weight(item)
        if group and (len(group) >= width or total + size > _MAX_WAVE_ORIGINAL_BYTES):
            yield group
            group, total = [], 0
        group.append(item)
        total += size
    if group:
        yield group


def _ordered_read_waves[T, U](
    inputs: Iterable[T], operation: Callable[[T], U], *, width: int, weight: Callable[[T], int]
) -> Iterator[U]:
    if width == 1:
        yield from map(operation, inputs)
        return
    with ThreadPoolExecutor(max_workers=width) as executor:
        for group in _wave_groups(inputs, width=width, weight=weight):
            wave = [executor.submit(operation, item) for item in group]
            # The tasks admit verified reads independently. Join all already in-flight I/O
            # and give an observed explicit stop precedence over a concurrent clock expiry.
            errors = [future.exception() for future in wave]
            for error in errors:
                if isinstance(error, R2OperationStopped):
                    raise error
            for future in wave:  # Input order, not worker completion order.
                yield future.result()


def _body(store: SecOriginalStore, ref: SecRawReceipt) -> bytes:
    return read_sec_original(store, body_sha256=ref.body_sha256, size=ref.size)


def _read_primary_cover(
    body: Callable[[SecRawReceipt], bytes], ref: SecRawReceipt | None
) -> SecFilingCoverCapture | None:
    if ref is None:
        return None
    try:
        original = body(ref)
    except (OSError, ValueError, LakePublishError):
        return None  # Optional primary evidence, not a substitute for issuer/index proof.
    return SecFilingCoverCapture(
        ref.url, ref.url, ref.received_at, 200, True, False, ref.body_sha256, original
    )


def _eligible(ref: SecRawReceipt | None, cutoff: datetime) -> bool:
    return ref is not None and ref.received_at <= cutoff


def _issuer_industry(
    roster: SecIssuerIndustry | None, period: SecEdgarReceipt, *, cik: str, cutoff: datetime
) -> SecIssuerIndustry | None:
    # The roster proves the listing; a later filing refresh may report a new issuer SIC.
    if (
        roster is None
        or period.received_at < roster.received_at
        or period.body_sha256 == roster.body_sha256
    ):
        return roster
    updated = observe_sec_issuer_industry(period, expected_cik=cik, cutoff=cutoff)
    if updated is None:
        return None
    if updated.sic is None:
        return roster
    if updated.received_at == roster.received_at and roster.sic not in (None, updated.sic):
        return None
    return updated


def _issuer_refs(
    issuers: dict[str, SecIssuerReceipts],
    cutoff: datetime,
) -> dict[str, SecIssuerReceipts]:
    usable = {}
    for cik, refs in issuers.items():
        if not _eligible(refs.submissions, cutoff) or not _eligible(refs.companyfacts, cutoff):
            continue
        filings = {}
        for accession, row in refs.filings.items():
            if not _eligible(row.index, cutoff):
                continue
            release = row.year_end_release
            if release is not None and not (
                _eligible(release.index, cutoff) and _eligible(release.exhibit, cutoff)
            ):
                release = None
            filings[accession] = row.model_copy(
                update={
                    "cover": row.cover if _eligible(row.cover, cutoff) else None,
                    "year_end_release": release,
                }
            )
        if filings:
            usable[cik] = refs.model_copy(update={"filings": filings})
    return usable


def _read_public_index(
    body: Callable[[SecRawReceipt], bytes],
    index: SecRawReceipt,
    filing: SecFilingWitness | SecPeriodicSubmissionMetadata,
    *,
    cutoff: datetime,
    certification_only_primary: str | None = None,
) -> SecPublicFilingObservation | None:
    # Submissions proves acceptance, not when an original was publicly readable.
    return read_sec_public_filing_index(
        SecFilingIndexCapture(
            index.url,
            index.url,
            index.received_at,
            200,
            True,
            False,
            index.body_sha256,
            body(index),
            index.headers,
        ),
        filing=filing,
        cutoff=cutoff,
        certification_only_primary=certification_only_primary,
    )


def _annual_original_keys(
    filings: Iterable[SecPeriodicSubmissionMetadata],
) -> frozenset[tuple[str, date, datetime, str]]:
    return frozenset(
        (row.accession, row.report_end, row.accepted_at, row.primary_document)
        for row in filings
        if row.form == "10-K"
    )


def _annual_amendment_proof(
    body: Callable[[SecRawReceipt], bytes],
    refs: SecIssuerReceipts,
    original: SecPeriodicSubmissionMetadata,
    financial: SecFinancialFilings,
    identity: SecFinancialFilings | None,
    identity_received_at: datetime | None,
    cutoff: datetime,
) -> datetime | None:
    editions = (financial,) if identity is None else (financial, identity)
    amendments = frozenset(row for edition in editions for row in edition.annual_amendments)
    relevant = {row for row in amendments if row.report_end == original.report_end}
    filed_on = financial.filing_dates.get(original.accession)
    originals = _annual_original_keys(
        row for edition in editions for row in edition.periodic.values()
    )
    if (
        not relevant
        or filed_on is None
        or {row for row in originals if row[1] == original.report_end}
        != _annual_original_keys((original,))
    ):
        return None

    def agrees(row: SecPeriodicSubmissionMetadata) -> bool:
        key = (row.issuer_cik, row.form, row.report_end, row.accepted_at, row.primary_document)
        for edition in editions:
            if row.accession not in edition.accession_metadata:
                continue
            other = edition.accession_metadata[row.accession]
            if (
                other is None
                or (
                    other.issuer_cik,
                    other.form,
                    other.report_end,
                    other.accepted_at,
                    other.primary_document,
                )
                != key
            ):
                return False
        return True

    if not agrees(original) or any(
        original.accession in edition.accession_metadata
        and edition.filing_dates.get(original.accession) != filed_on
        for edition in editions
    ):
        return None
    by_accession: dict[str, list[SecPeriodicSubmissionMetadata]] = defaultdict(list)
    for row in relevant:
        if row.metadata is None or not agrees(row.metadata):
            return None
        by_accession[row.accession].append(row.metadata)
    clocks = [] if identity_received_at is None else [identity_received_at]
    for accession, observations in by_accession.items():
        amendment = observations[0]
        saved = refs.filings.get(accession)
        if saved is None or saved.index is None or saved.cover is None:
            return None
        try:
            index = _read_public_index(
                body,
                saved.index,
                amendment,
                cutoff=cutoff,
                certification_only_primary=amendment.primary_document,
            )
            cover = _read_primary_cover(body, saved.cover)
            if (
                index is None
                or index.report_end != original.report_end
                or cover is None
                or not proves_nonfinancial_annual_amendment(
                    cover,
                    amendment=amendment,
                    original=original,
                    original_filing_date=filed_on,
                    cutoff=cutoff,
                )
            ):
                return None
        except (OSError, ValueError, LakePublishError):
            return None
        clocks.extend(
            (index.observed_at, cover.received_at, *(row.received_at for row in observations))
        )
    return max(clocks)


def _read_native_periods(
    read_json: Callable[[SecRawReceipt, SecEdgarQuery], SecEdgarReceipt],
    body: Callable[[SecRawReceipt], bytes],
    refs: SecIssuerReceipts,
    submissions: SecEdgarReceipt,
    *,
    cutoff: datetime,
    identity_updates: _IdentityPeriodUpdates | None = None,
) -> (
    tuple[
        SecFiscalSelection,
        SecPeriodicSubmissionMetadata,
        SecPeriodicSubmissionMetadata | None,
        frozenset[date],
        datetime | None,
    ]
    | Literal["periodic_source_missing", "invalid_periodic_evidence"]
    | None
):
    if refs.companyfacts is None:
        return None
    filings = read_sec_financial_filings(submissions, cutoff=cutoff)
    quarter_amendments = filings.quarter_amendments
    amended_annual_ends = filings.amended_annual_ends
    if identity_updates is not None:
        quarter_amendments |= identity_updates.quarter_amendments
        amended_annual_ends |= identity_updates.amended_annual_ends
    # Submissions selects what to open. The public index still independently verifies
    # each selected end; a failed current filing or baseline must never fall back.
    native = {
        accession: source
        for accession, source in filings.periodic.items()
        if accession in refs.filings and refs.filings[accession].index is not None
    }
    latest = latest_periodic_accession(native.values())
    if latest is None:
        return None
    selected = [latest]
    current = native[latest]
    pending: Literal["periodic_source_missing"] | None = None
    if current.form != "10-K":
        # The indexed selection already has the greatest eligible report end.
        # A later ordinary period known by the same Submissions can only be
        # missing its usable index. Do not reissue a superseded quarter as current.
        if any(
            row.form in {"10-Q", "10-K"} and row.report_end > current.report_end
            for row in filings.periodic.values()
        ) or (
            identity_updates is not None
            and identity_updates.latest_ordinary_end is not None
            and identity_updates.latest_ordinary_end > current.report_end
        ):
            return "periodic_source_missing"
        # Submissions can advance one capture before the new index/CompanyFacts.
        # An old accession cannot establish the current facts for the same quarter.
        if any(
            end == current.report_end and accepted > current.accepted_at
            for accepted, end in quarter_amendments
        ):
            return "periodic_source_missing"
        if current.form == "10-Q/A":
            pending = "periodic_source_missing"
        prior = latest_periodic_accession(
            row
            for row in native.values()
            if row.form == "10-K"
            and row.report_end < current.report_end
            and row.accepted_at < current.accepted_at
        )
        if prior is None:
            return pending
        selected.append(prior)
    try:
        result = _read_selected_periods(
            read_json,
            body,
            refs,
            submissions,
            [native[accession] for accession in selected],
            cutoff,
        )
    except ValueError:
        if pending:
            return "invalid_periodic_evidence"  # Never substitute the superseded accession.
        raise
    except (OSError, LakePublishError):
        if pending:
            return pending  # A failed original reopen keeps its existing incomplete-replay marker.
        raise

    prior_source = native[selected[1]] if len(selected) == 2 else None
    if result is None:
        return pending
    annual = current if current.form == "10-K" else prior_source
    proof = None
    if annual is not None and annual.report_end in amended_annual_ends:
        amendments = filings.annual_amendments
        if identity_updates is not None:
            amendments |= identity_updates.annual_amendments
        if all(
            row.metadata is not None
            and (saved := refs.filings.get(row.accession)) is not None
            and saved.index is not None
            and saved.cover is not None
            for row in amendments
            if row.report_end == annual.report_end
        ):
            identity = None
            identity_received_at = None
            if identity_updates is not None:
                # Only an otherwise provable amendment requires a second read of
                # the retained identity edition to check accession conflicts.
                try:
                    retained = read_json(
                        identity_updates.receipt, SecEdgarQuery("submissions", annual.issuer_cik)
                    )
                except (OSError, ValueError, LakePublishError):
                    return result, current, prior_source, amended_annual_ends, None
                identity = read_sec_financial_filings(retained, cutoff=cutoff)
                identity_received_at = retained.received_at
            proof = _annual_amendment_proof(
                body,
                refs,
                annual,
                filings,
                identity,
                identity_received_at,
                cutoff,
            )
    return result, current, prior_source, amended_annual_ends, proof


def _read_selected_periods(
    read_json: Callable[[SecRawReceipt, SecEdgarQuery], SecEdgarReceipt],
    body: Callable[[SecRawReceipt], bytes],
    refs: SecIssuerReceipts,
    submissions: SecEdgarReceipt,
    selected: list[SecPeriodicSubmissionMetadata],
    cutoff: datetime,
) -> SecFiscalSelection | None:
    assert refs.companyfacts is not None
    cik = submissions.request.cik
    evidence: list[SecPeriodicFiling] = []
    for source in selected:
        accession = source.accession
        original = refs.filings[accession].index
        assert source.form != "10-K/A"
        assert original is not None
        filing = SecFilingWitness(
            issuer_cik=cik,
            accession=accession,
            form=source.form,
            receipt_id=submissions.receipt_id,
            accepted_at=source.accepted_at,
            published_at=None,
            publication_ref=None,
            received_at=submissions.received_at,
        )
        index = _read_public_index(body, original, filing, cutoff=cutoff)
        if index is None or index.report_end != source.report_end:
            raise ValueError("SEC Submissions and public index disagree on the report period")
        evidence.append((filing, index))
    facts = read_json(refs.companyfacts, SecEdgarQuery("companyfacts", cik))
    capture = facts.companyfacts_capture()
    return select_sec_fiscal_periods(capture, evidence, expected_cik=cik, cutoff=cutoff)


def _reported_annual_usd_pair(
    issuer: SecIssuerFinancialObservations,
    period: SecFiscalYearInput,
    metric: Literal["revenue", "operating_income"],
) -> tuple[int, int] | None:
    if not isinstance(issuer.periodic, tuple) or period.prior_year is None:
        return None
    for row in issuer.periodic:
        if (
            row.basis != "annual"
            or row.metric != metric
            or (row.current_period, row.prior_period) != (period.current_year, period.prior_year)
        ):
            continue
        current, prior = row.current, row.prior
        if (
            isinstance(current, SecIssuerUsdObservation)
            and isinstance(prior, SecIssuerUsdObservation)
            and current.concept == prior.concept
            and current.amount.is_finite()
            and prior.amount.is_finite()
            and current.amount == current.amount.to_integral_value()
            and prior.amount == prior.amount.to_integral_value()
        ):
            return int(current.amount), int(prior.amount)
    return None


def read_fixed_us_sec_financial(
    store: SecOriginalStore,
    target: USSecDailyTarget,
    *,
    cutoff: datetime,
    within_budget: Callable[[], bool] | None = None,
    parallel_window: timedelta | None = None,
    on_partial_transport: Callable[[], None] | None = None,
) -> USFinancialPublicationInput | None:
    """Reopen exact receipts; an optional runtime budget never alters the evidence cutoff.

    Reopening is required even for an identical reference; the prepared-pair
    writer owns unchanged-packet detection.
    A budget stop returns no candidate, not a smaller, differently qualified
    publication. It does not cancel a checkpoint/original read already in flight.
    A bounded worker group is opt-in and only used with the native one-attempt R2 window.
    The callback distinguishes a partial replay with only identified transport failures.
    """
    if cutoff.utcoffset() is None:
        raise ValueError("SEC evidence cutoff requires an offset")
    if target.price_close_at.utcoffset() is None or target.price_close_at > cutoff:
        return None

    if parallel_window is not None and parallel_window <= timedelta():
        raise ValueError("parallel SEC replay needs a positive window")
    admission = _ReplayAdmission(within_budget, parallel_window)
    scope = (
        store.fixed_get_worker_scope(admission.before_request)
        if parallel_window is not None and type(store) is _WindowCheckedStore
        else nullcontext(False)
    )
    try:
        with scope as parallel:
            admission.parallel = parallel
            result = _read_fixed(
                store,
                target,
                cutoff=cutoff,
                admission=admission,
            )
            admission.check_budget()
            if admission.partial_transport and on_partial_transport is not None:
                on_partial_transport()
            return result
    except _ReplayBudgetExhausted:
        return None


def _read_fixed(
    store: SecOriginalStore,
    target: USSecDailyTarget,
    *,
    cutoff: datetime,
    admission: _ReplayAdmission,
) -> USFinancialPublicationInput | None:
    unavailable: set[tuple[str, str]] = set()
    unavailable_lock = Lock()
    transport_only = True
    width = _PARALLEL_READ_WIDTH if admission.parallel else 1
    check_budget = admission.check_budget

    def checked[T](read: Callable[[], T]) -> T:
        check_budget()
        try:
            result = read()
        except R2OperationStopped:
            admission.stop()
            raise
        check_budget()
        return result

    def reopen[T](stage: str, ref: SecRawReceipt, read: Callable[[], T]) -> T:
        nonlocal transport_only
        try:
            return checked(read)
        except (OSError, ValueError, LakePublishError) as error:
            with unavailable_lock:
                unavailable.add((stage, ref.url))
                transport_only &= isinstance(error, R2Error) and error.transport_uncertain
            raise

    def read_json(ref: SecRawReceipt, query: SecEdgarQuery) -> SecEdgarReceipt:
        return reopen("period", ref, partial(read_saved_sec_json, store, ref, query))

    def body(ref: SecRawReceipt) -> bytes:
        return reopen("filing", ref, partial(_body, store, ref))

    saved = checked(partial(read_sec_intake_current, store))
    if saved is None:
        return None
    checkpoint = saved.checkpoint
    proof = target.current_identity(checkpoint, cutoff=cutoff)
    if proof is None:
        return None
    by_cik = _issuer_refs(checkpoint.issuers, cutoff)
    if not by_cik:
        return None
    reference = (
        _FIXED_REPLAY
        + sha256(
            canonical_json(
                {
                    "identity": proof.model_dump(mode="json"),
                    "target_listing_sha256": target.listing_sha256,
                    "selector": _NATIVE_BUNDLE_PROFILE,
                    "filings": {cik: refs.model_dump(mode="json") for cik, refs in by_cik.items()},
                }
            )
        ).hexdigest()
    )
    reference += _NATIVE_REPLAY_SUFFIX

    directory = checked(partial(read_saved_sec_directory, store, proof.directory))
    # The current provider directory, not the master that happened to be used
    # when the originals were collected, decides which CIKs are worth opening.
    matched = match_sec_directory(target.listing, directory, cutoff=cutoff)
    listing_keys = frozenset(key for key, _ in matched.by_listing)
    eligible_ciks = matched.issuer_ciks
    by_cik = {cik: refs for cik, refs in by_cik.items() if cik in eligible_ciks}
    if not by_cik:
        return None

    # A period acquisition can obtain the exact issuer Submissions before roster warmup.
    # Corroborate that original against today's directory; prefer the roster receipt if present.
    identity_receipts = {
        cik: proof.submissions.get(cik, refs.submissions)
        for cik, refs in by_cik.items()
        if refs.submissions is not None
    }

    def submit_read(cik: str) -> tuple[str, SecEdgarReceipt | None]:
        ref = identity_receipts[cik]
        try:
            return cik, reopen(
                "identity",
                ref,
                partial(read_saved_sec_json, store, ref, SecEdgarQuery("submissions", cik)),
            )
        except (OSError, ValueError, LakePublishError):
            return cik, None  # A missing issuer identity does not invalidate the other originals.

    industries: dict[str, SecIssuerIndustry | None] = {}
    identity_updates: dict[str, _IdentityPeriodUpdates] = {}
    reusable: dict[str, SecEdgarReceipt] = {}
    remaining = _MAX_REUSED_SUBMISSIONS_BYTES
    retained: list[tuple[int, int, str]] = []

    def keep_observed_issuer(cik: str, receipt: SecEdgarReceipt, position: int) -> None:
        nonlocal remaining
        industries[cik] = observe_sec_issuer_industry(receipt, expected_cik=cik, cutoff=cutoff)
        ref = identity_receipts[cik]
        financial = by_cik[cik].submissions
        # Receipt IDs sign the clock's ISO representation; equal instants can sign differently.
        same_receipt = (
            financial is not None and ref.model_dump_json() == financial.model_dump_json()
        )
        if not same_receipt:
            filings = read_sec_financial_filings(receipt, cutoff=cutoff)
            identity_updates[cik] = _IdentityPeriodUpdates(
                max(
                    (
                        row.report_end
                        for row in filings.periodic.values()
                        if row.form in {"10-Q", "10-K"}
                    ),
                    default=None,
                ),
                filings.quarter_amendments,
                filings.amended_annual_ends,
                filings.annual_amendments,
                ref,
            )
        if ref.size <= _MAX_REUSED_SUBMISSIONS_BYTES and same_receipt:
            reusable[cik] = receipt
            remaining -= ref.size
            heappush_max(retained, (ref.size, position, cik))
            if remaining < 0:
                # Keep the smallest exact receipts; listing order breaks ties as before.
                size, _, evicted = heappop_max(retained)
                remaining += size
                del reusable[evicted]

    def submission_size(cik: str) -> int:
        return identity_receipts[cik].size

    # Bind issuer-sized originals as they arrive; retain the smallest exact financial matches,
    # not every issuer's raw JSON. The read wave and reuse cache bound the live bodies.
    family_hints: dict[str, SecListingIssuer] = {}
    sec = bind_us_sec_inputs(
        matched,
        price_session=target.price_session,
        price_close_at=target.price_close_at,
        submissions=_ordered_read_waves(
            sorted(by_cik),
            submit_read,
            width=width,
            weight=submission_size,
        ),
        filings={},
        deferred_period_ciks=proof.submissions.keys() - by_cik.keys(),
        on_observed_issuer=keep_observed_issuer,
        on_family_hint=family_hints.__setitem__,
    )
    stocks: dict[str, list[tuple[str, SecListingIssuer]]] = defaultdict(list)
    for instrument_id, binding in (*sec.by_instrument.items(), *family_hints.items()):
        stocks[binding.issuer_cik].append((instrument_id, binding))

    type _Input = tuple[
        str, SecIssuerReceipts, SecIssuerFinancialObservations | None, SecEdgarReceipt | None
    ]
    type _Output = tuple[
        SecIssuerFinancialObservations | None,
        dict[str, USFinancialOperands],
        dict[str, SecListingIssuer],
    ]

    def replay_one(job: _Input) -> _Output:
        cik, refs, initial, recent = job
        check_budget()
        assert refs.submissions is not None
        if recent is None:
            try:
                recent = read_json(refs.submissions, SecEdgarQuery("submissions", cik))
            except (OSError, ValueError, LakePublishError):
                return None, {}, {}
        try:
            native = _read_native_periods(
                read_json,
                body,
                refs,
                recent,
                cutoff=cutoff,
                identity_updates=identity_updates.get(cik),
            )
        except (OSError, ValueError, LakePublishError):
            return None, {}, {}
        if native is None:
            return None, {}, {}
        if isinstance(native, str):
            return (replace(initial, periodic=native) if initial is not None else None), {}, {}
        selected, filing_metadata, prior_metadata, amended_years, annual_amendment_proof = native
        primary = filing_metadata.primary_document
        period, year = selected.periodic, selected.preceding_year
        if (
            isinstance(period, SecFiscalYearInput)
            and period.report_end in amended_years
            and annual_amendment_proof is None
        ):
            # Publish a deliberate unavailable year so a saved, now-questioned value cannot survive.
            return (
                (
                    replace(initial, periodic="annual_amendment_unresolved")
                    if initial is not None
                    else None
                ),
                {},
                {},
            )
        if year is not None and year.report_end in amended_years and annual_amendment_proof is None:
            year = None  # Quarterly statements and quarter-end equity remain independently valid.
        original_cover = _read_primary_cover(body, refs.filings[period.filing.accession].cover)
        cover_observations: dict[str, SecCoverSecurity] = {}
        if original_cover is not None:
            cover_reader = SecFilingCoverReader(
                original_cover, period.filing, primary, cutoff, listing_keys=listing_keys
            )
            for instrument_id, association in stocks[cik]:
                if association.listing_key[0] in US_PRIMARY_VENUES:
                    cover_match = cover_reader.observe(association)
                    if isinstance(cover_match, SecCoverSecurity):
                        cover_observations[instrument_id] = cover_match
            if subtotals := cover_reader.operating_income_subtotals:
                period = replace(period, operating_income_subtotals=subtotals)
            if parent_scope := cover_reader.parent_equity_scope(period.report_end):
                period = replace(period, parent_equity_scope=parent_scope)
        promoted = {
            instrument_id: association
            for instrument_id, association in stocks[cik]
            if instrument_id in family_hints
            and (cover_witness := cover_observations.get(instrument_id)) is not None
            and cover_witness.common_stock is True
            and cover_witness.symbol == association.listing_key[1]
            and cover_witness.primary_mic == association.family_venue
        }
        admitted = [
            (instrument_id, association)
            for instrument_id, association in stocks[cik]
            if instrument_id not in family_hints or instrument_id in promoted
        ]
        if not admitted:
            return None, {}, {}
        (replayed,) = observe_sec_issuer_financials(
            tuple(binding.reported_ticker for _, binding in admitted),
            {cik: period},
            cutoff=cutoff,
        )
        if promoted and replayed.periodic_accession != period.filing.accession:
            # The family hint needs an accepted filing, not merely a usable cover.
            admitted = [(uid, binding) for uid, binding in admitted if uid not in promoted]
            promoted = {}
            if not admitted:
                return None, {}, {}
        observed_issuer = replace(
            replayed, symbols=tuple(sorted(binding.listing_key[1] for _, binding in admitted))
        )
        if isinstance(period, SecFiscalQuarterInput):
            observed_issuer = with_preceding_annual_cash(
                observed_issuer, period, year, cutoff=cutoff
            )
        balance_only = isinstance(period, SecFiscalYearInput) and period.prior_year is None
        if original_cover is None:
            return (None if balance_only else observed_issuer), {}, {}
        industry = _issuer_industry(industries.get(cik), recent, cik=cik, cutoff=cutoff)
        margin_applicable = (
            None
            if industry is None or industry.category == "unknown"
            else industry.category == "non_financial"
        )
        eq, ttm = None, None
        annual_amount = None
        prior_scope_received_at = None
        if isinstance(period, SecFiscalQuarterInput):
            # Historical annual bridges normally retain only the index. If the
            # same prior 10-K was already kept as a primary, reuse its negative
            # scope evidence without acquiring any missing documents.
            year_for_ttm = year
            if (
                year is not None
                and prior_metadata is not None
                and prior_metadata.accession == year.filing.accession
                and (prior_ref := refs.filings[year.filing.accession].cover) is not None
            ):
                prior_cover = _read_primary_cover(body, prior_ref)
                if prior_cover is None:
                    # A retained primary that failed to reopen may carry contrary
                    # scope evidence. Keep the independent annual cash and current
                    # quarter, but do not use this annual operand until it is readable.
                    year_for_ttm = None
                else:
                    prior_reader = SecFilingCoverReader(
                        prior_cover, year.filing, prior_metadata.primary_document, cutoff
                    )
                    if year.current_year in prior_reader.operating_income_subtotals:
                        year_for_ttm = replace(
                            year, operating_income_subtotals=frozenset({year.current_year})
                        )
                        prior_scope_received_at = prior_cover.received_at
            derived, margin_applicable = observe_sec_quarter_inputs(
                period,
                year_for_ttm,
                expected_cik=cik,
                cutoff=cutoff,
                operating_margin_applicable=margin_applicable,
            )
            eq, ttm = derived.equity, derived.ttm_operating_income
        elif isinstance(replayed.periodic, tuple):
            # Year-end equity is a reported balance, not a reconstructed fourth quarter.
            eq = observe_sec_year_end_equity(period, expected_cik=cik, cutoff=cutoff)
            release_refs = refs.filings[period.filing.accession].year_end_release
            if (
                release_refs is not None
                and period.prior_year is not None
                and period.prior_year.end not in amended_years
                and not any(
                    row.basis == "quarter" and row.current_period.end == period.report_end
                    for row in replayed.periodic
                )
            ):
                annual_operating = _reported_annual_usd_pair(replayed, period, "operating_income")
                try:
                    release = read_retained_sec_year_end_release(
                        store,
                        release_refs,
                        submissions=recent,
                        annual=filing_metadata,
                        prior_end=period.prior_year.end,
                        cutoff=cutoff,
                        expected_annual_revenue_usd=_reported_annual_usd_pair(
                            replayed, period, "revenue"
                        ),
                        expected_annual_operating_income_usd=annual_operating,
                        read_body=body,
                    )
                except (OSError, ValueError, LakePublishError):
                    release = None  # Optional reopen failure does not discard the original 10-K.
                if release is not None:
                    observed_issuer = with_reported_year_end_quarter(
                        observed_issuer, period, release, cutoff=cutoff
                    )
                    if (
                        observed_issuer.year_end_release is not None
                        and annual_operating is not None
                    ):
                        annual_amount = USTTMOperatingIncome(
                            cik, period.current_year, Decimal(annual_operating[0])
                        )
        equity = (
            USQuarterEndEquity(eq.issuer_cik, eq.accession, eq.period_end, eq.amount_usd)
            if isinstance(eq, SecParentEquity)
            else None
        )
        annual_amount = (
            USTTMOperatingIncome(ttm.issuer_cik, ttm.period, ttm.amount_usd)
            if isinstance(ttm, SecTTMOperatingIncome)
            else annual_amount
        )
        actual_clocks = [
            original_cover.received_at,
            period.capture.received_at,
            recent.received_at,
        ]
        if industry is not None and industry.sic is not None:
            actual_clocks.append(industry.received_at)
        if prior_scope_received_at is not None:
            actual_clocks.append(prior_scope_received_at)
        if annual_amendment_proof is not None:
            actual_clocks.append(annual_amendment_proof)
        if observed_issuer.year_end_release is not None:
            actual_clocks.append(observed_issuer.year_end_release.received_at)
        for witness in (period, year):
            if witness is not None and witness.publicly_observed_by is not None:
                actual_clocks.append(witness.publicly_observed_by.observed_at)

        operands: dict[str, USFinancialOperands] = {}
        for instrument_id, _ in admitted:
            observed = cover_observations.get(instrument_id)
            if observed is None:
                continue
            operands[instrument_id] = USFinancialOperands(
                issuer_cik=cik,
                reference=reference,
                available_at=max(actual_clocks),
                common_stock=observed.common_stock,
                operating_margin_applicable=margin_applicable,
                equity=equity if not balance_only or observed.common_stock is True else None,
                annual=annual_amount,
                listing_cover_witness=observed if instrument_id in promoted else None,
            )
        if balance_only and not any(stock.equity is not None for stock in operands.values()):
            # A proved non-common class remains excluded even when there are no
            # comparable statements or usable ordinary equity. Do not promote
            # otherwise unusable ordinary or family-hint operands on that basis.
            operands = {
                uid: stock for uid, stock in operands.items() if stock.common_stock is False
            }
            if not operands:
                return None, {}, {}
            observed_issuer = replace(
                observed_issuer,
                symbols=tuple(
                    sorted(
                        binding.listing_key[1] for uid, binding in admitted if uid not in promoted
                    )
                ),
            )
            promoted = {}
        return observed_issuer, operands, promoted

    work = (
        (cik, refs, sec.by_issuer.get(cik), reusable.pop(cik, None))
        for cik, refs in sorted(by_cik.items())
        if cik in stocks and refs.submissions is not None
    )
    validated = False
    operands: dict[str, USFinancialOperands] = {}

    def bytes_for(job: _Input) -> int:
        _, refs, _, _ = job
        originals = (
            ref for filing in refs.filings.values() for ref in (filing.index, filing.cover)
        )
        q4 = (
            ref
            for filing in refs.filings.values()
            if (release := filing.year_end_release) is not None
            for ref in (release.index, release.exhibit)
        )
        refs_to_read = (refs.submissions, refs.companyfacts, *originals, *q4)
        return sum(ref.size for ref in refs_to_read if ref)

    for observation, issuer_operands, promoted in _ordered_read_waves(
        work, replay_one, width=width, weight=bytes_for
    ):
        if observation is not None:
            validated = True
            sec.by_issuer[observation.issuer_cik] = observation
        for instrument_id, association in promoted.items():
            sec.by_instrument[instrument_id] = association
            del sec.unbound[instrument_id]
        operands.update(issuer_operands)
    # Preserve the existing listing order even when a family hint is admitted later.
    sec = replace(
        sec,
        by_instrument={
            uid: sec.by_instrument[uid] for _, uid in matched.by_listing if uid in sec.by_instrument
        },
    )
    if not validated:
        return None
    if unavailable:
        # Keep independent verified outputs without claiming that every named original
        # was reopened. A recovered read of the same bundle must not be deduplicated.
        reference += _INCOMPLETE_REPLAY + sha256(canonical_json(sorted(unavailable))).hexdigest()
        admission.partial_transport = transport_only
        operands = {key: replace(value, reference=reference) for key, value in operands.items()}
    return USFinancialPublicationInput(reference, sec, operands)

"""Read SEC financial operands from the immutable originals, not the live API."""

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta
from functools import partial
from hashlib import sha256
from heapq import heappop_max, heappush_max
from threading import Lock
from time import monotonic_ns
from typing import Protocol

from baibai_engine.data_collection.providers.nasdaq_symbols import US_PRIMARY_VENUES
from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
    SecFinancialFilings,
    read_sec_financial_filings,
)
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SecCurrentIdentity,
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
    SecCompanyFactsCapture,
    SecFilingWitness,
    SecPublicFilingObservation,
)
from baibai_engine.machine_analysis.observations.financials.sec_filing_cover import (
    SecCoverSecurity,
    SecFilingCoverCapture,
    SecFilingCoverReader,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
    SecIssuerFinancialObservations,
    observe_sec_issuer_financials,
)
from baibai_engine.machine_analysis.observations.financials.sec_operands import (
    SecParentEquity,
    SecTTMOperatingIncome,
    observe_sec_quarter_inputs,
    observe_sec_year_end_equity,
)
from baibai_engine.machine_analysis.observations.financials.sec_period_selection import (
    SecFiscalSelection as USSecIssuerPeriods,
)
from baibai_engine.machine_analysis.observations.financials.sec_period_selection import (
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
from baibai_engine.storage.objects.r2 import LakePublishError, R2OperationStopped
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget
from baibai_jobs.integration.us_sec_source import (
    _bootstrap_accession,
    _WindowCheckedStore,
    read_saved_sec_directory,
    read_saved_sec_json,
)

_FIXED_REPLAY = "sec:fixed:v2:"
_INCOMPLETE_REPLAY = ":incomplete:"
_REPLAY_RECIPE = ":recipe:"
# The original native bundle ID used this wire profile. Its digest stays stable
# when the evaluator changes; the recipe is named separately in the replay ID.
_NATIVE_BUNDLE_PROFILE = "native-fiscal-v5"
_NATIVE_REPLAY_SUFFIX = _REPLAY_RECIPE + "native-fiscal-v20"
_MAX_REUSED_SUBMISSIONS_BYTES = 16 * 1024 * 1024
_MAX_WAVE_ORIGINAL_BYTES = 64 * 1024 * 1024
_PARALLEL_READ_WIDTH = 4


def incomplete_sec_replay_base(reference: str) -> str | None:
    """Map a partial reopen to its complete bundle; normal source absence is not partial."""
    complete, separator, _ = reference.partition(_INCOMPLETE_REPLAY)
    return complete if separator else None


class ReadUSSecIssuerPeriods(Protocol):
    def __call__(
        self,
        issuer_cik: str,
        refs: SecIssuerReceipts,
        *,
        cutoff: datetime,
    ) -> USSecIssuerPeriods | None: ...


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


def _eligible(ref: SecRawReceipt | None, cutoff: datetime) -> bool:
    return ref is not None and ref.received_at <= cutoff


def _issuer_refs(
    proof: SecCurrentIdentity,
    issuers: dict[str, SecIssuerReceipts],
    cutoff: datetime,
) -> dict[str, SecIssuerReceipts]:
    usable = {}
    for cik in proof.submissions.keys() & issuers.keys():
        refs = issuers[cik]
        if not _eligible(refs.submissions, cutoff) or not _eligible(refs.companyfacts, cutoff):
            continue
        filings = {
            accession: row.model_copy(
                update={
                    "cover": row.cover if _eligible(row.cover, cutoff) else None,
                }
            )
            for accession, row in refs.filings.items()
            if _eligible(row.index, cutoff)
        }
        if filings:
            usable[cik] = refs.model_copy(update={"filings": filings})
    return usable


def _read_public_index(
    body: Callable[[SecRawReceipt], bytes],
    index: SecRawReceipt,
    filing: SecFilingWitness,
    *,
    cutoff: datetime,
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
    )


def _read_native_periods(
    read_json: Callable[[SecRawReceipt, SecEdgarQuery], SecEdgarReceipt],
    body: Callable[[SecRawReceipt], bytes],
    refs: SecIssuerReceipts,
    submissions: SecEdgarReceipt,
    *,
    cutoff: datetime,
) -> tuple[USSecIssuerPeriods, str, frozenset[date]] | None:
    if refs.companyfacts is None:
        return None
    cik = submissions.request.cik
    filings = read_sec_financial_filings(submissions, cutoff=cutoff)
    # Submissions selects what to open. The public index still independently verifies
    # each selected end; a failed current filing or baseline must never fall back.
    native = {
        accession: source
        for accession, source in filings.periodic.items()
        if accession in refs.filings and refs.filings[accession].index is not None
    }
    latest = _bootstrap_accession(native.values())
    if latest is None:
        return None
    selected = [latest]
    current = native[latest]
    if current.form != "10-K":
        prior = _bootstrap_accession(
            row
            for row in native.values()
            if row.form == "10-K"
            and row.report_end < current.report_end
            and row.accepted_at < current.accepted_at
        )
        if prior is None:
            return None
        selected.append(prior)
    evidence: list[SecPeriodicFiling] = []
    for accession in selected:
        source, original = native[accession], refs.filings[accession].index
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
    capture = SecCompanyFactsCapture(
        facts.receipt_id, facts.received_at, facts.body_sha256, facts.body
    )
    result = select_sec_fiscal_periods(capture, evidence, expected_cik=cik, cutoff=cutoff)
    return (
        (result, current.primary_document, filings.amended_annual_ends)
        if result is not None
        else None
    )


def _confirm_period(
    body: Callable[[SecRawReceipt], bytes],
    period: SecFiscalQuarterInput | SecFiscalYearInput,
    *,
    issuer_cik: str,
    refs: SecIssuerReceipts,
    cutoff: datetime,
    filings: SecFinancialFilings,
) -> str:
    filing = period.filing
    facts = refs.companyfacts
    recent = refs.submissions
    filing_origins = refs.filings.get(filing.accession)
    index = filing_origins.index if filing_origins else None
    if (
        filing.issuer_cik != issuer_cik
        or facts is None
        or recent is None
        or index is None
        or (period.capture.receipt_id, period.capture.received_at, period.capture.body_sha256)
        != (facts.receipt_id, facts.received_at, facts.body_sha256)
        or (filing.receipt_id, filing.received_at) != (recent.receipt_id, recent.received_at)
    ):
        raise ValueError("SEC period owner returned a different original")
    declared = filings.periodic.get(filing.accession)
    if (
        declared is None
        or (declared.form, declared.accepted_at, declared.report_end)
        != (filing.form, filing.accepted_at, period.report_end)
        or filing.published_at is not None
    ):
        raise ValueError("SEC period owner returned different native Submissions metadata")
    public = _read_public_index(body, index, filing, cutoff=cutoff)
    if (
        public is None
        or public.report_end != period.report_end
        or period.publicly_observed_by != public
    ):
        raise ValueError("SEC period owner returned a different public filing observation")
    return declared.primary_document


def read_fixed_us_sec_financial(
    store: SecOriginalStore,
    target: USSecDailyTarget,
    *,
    cutoff: datetime,
    previous_reference: str | None,
    read_periods: ReadUSSecIssuerPeriods | None = None,
    within_budget: Callable[[], bool] | None = None,
    parallel_window: timedelta | None = None,
) -> USFinancialPublicationInput | None:
    """Reopen exact receipts; an optional runtime budget never alters the evidence cutoff.

    A budget stop returns no candidate, not a smaller, differently qualified
    publication. It does not cancel a checkpoint/original read already in flight.
    A bounded worker group is opt-in and only used with the native one-attempt R2 window.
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
        if parallel_window is not None
        and read_periods is None
        and type(store) is _WindowCheckedStore
        else nullcontext(False)
    )
    try:
        with scope as parallel:
            admission.parallel = parallel
            result = _read_fixed(
                store,
                target,
                cutoff=cutoff,
                previous_reference=previous_reference,
                read_periods=read_periods,
                admission=admission,
            )
            admission.check_budget()
            return result
    except _ReplayBudgetExhausted:
        return None


def _read_fixed(
    store: SecOriginalStore,
    target: USSecDailyTarget,
    *,
    cutoff: datetime,
    previous_reference: str | None,
    read_periods: ReadUSSecIssuerPeriods | None,
    admission: _ReplayAdmission,
) -> USFinancialPublicationInput | None:
    unavailable: set[tuple[str, str]] = set()
    unavailable_lock = Lock()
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
        try:
            return checked(read)
        except (OSError, ValueError, LakePublishError):
            with unavailable_lock:
                unavailable.add((stage, ref.url))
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
    by_cik = _issuer_refs(proof, checkpoint.issuers, cutoff)
    if not by_cik:
        return None
    reference = (
        _FIXED_REPLAY
        + sha256(
            canonical_json(
                {
                    "identity": proof.model_dump(mode="json"),
                    "target_listing_sha256": target.listing_sha256,
                    "selector": _NATIVE_BUNDLE_PROFILE if read_periods is None else "explicit-v4",
                    "filings": {cik: refs.model_dump(mode="json") for cik, refs in by_cik.items()},
                }
            )
        ).hexdigest()
    )
    if read_periods is None:
        reference += _NATIVE_REPLAY_SUFFIX
    if reference == previous_reference:
        return None

    directory = checked(partial(read_saved_sec_directory, store, proof.directory))
    # The current provider directory, not the master that happened to be used
    # when the originals were collected, decides which CIKs are worth opening.
    matched = match_sec_directory(target.listing, directory, cutoff=cutoff)
    eligible_ciks = matched.issuer_ciks
    by_cik = {cik: refs for cik, refs in by_cik.items() if cik in eligible_ciks}
    if not by_cik:
        return None

    def submit_read(cik: str) -> tuple[str, SecEdgarReceipt | None]:
        ref = proof.submissions[cik]
        try:
            return cik, reopen(
                "identity",
                ref,
                partial(read_saved_sec_json, store, ref, SecEdgarQuery("submissions", cik)),
            )
        except (OSError, ValueError, LakePublishError):
            return cik, None  # A missing issuer identity does not invalidate the other originals.

    industries: dict[str, SecIssuerIndustry | None] = {}
    reusable: dict[str, SecEdgarReceipt] = {}
    remaining = _MAX_REUSED_SUBMISSIONS_BYTES
    retained: list[tuple[int, int, str]] = []

    def keep_bound_issuer(cik: str, receipt: SecEdgarReceipt, position: int) -> None:
        nonlocal remaining
        industries[cik] = observe_sec_issuer_industry(receipt, expected_cik=cik, cutoff=cutoff)
        ref = proof.submissions[cik]
        financial = by_cik[cik].submissions
        # Receipt IDs sign the clock's ISO representation; equal instants can sign differently.
        if (
            ref.size <= _MAX_REUSED_SUBMISSIONS_BYTES
            and financial is not None
            and ref.model_dump_json() == financial.model_dump_json()
        ):
            reusable[cik] = receipt
            remaining -= ref.size
            heappush_max(retained, (ref.size, position, cik))
            if remaining < 0:
                # Keep the smallest exact receipts; listing order breaks ties as before.
                size, _, evicted = heappop_max(retained)
                remaining += size
                del reusable[evicted]

    def submission_size(cik: str) -> int:
        return proof.submissions[cik].size

    # Bind issuer-sized originals as they arrive; retain the smallest exact financial matches,
    # not every issuer's raw JSON. The read wave and reuse cache bound the live bodies.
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
        on_bound_issuer=keep_bound_issuer,
    )
    stocks: dict[str, list[tuple[str, SecListingIssuer]]] = defaultdict(list)
    for instrument_id, binding in sec.by_instrument.items():
        stocks[binding.issuer_cik].append((instrument_id, binding))

    type _Input = tuple[
        str, SecIssuerReceipts, SecIssuerFinancialObservations, SecEdgarReceipt | None
    ]
    type _Output = tuple[SecIssuerFinancialObservations | None, dict[str, USFinancialOperands]]

    def replay_one(job: _Input) -> _Output:
        cik, refs, initial, recent = job
        check_budget()
        assert refs.submissions is not None
        if recent is None:
            try:
                recent = read_json(refs.submissions, SecEdgarQuery("submissions", cik))
            except (OSError, ValueError, LakePublishError):
                return None, {}
        if read_periods is None:
            try:
                native = _read_native_periods(read_json, body, refs, recent, cutoff=cutoff)
            except (OSError, ValueError, LakePublishError):
                return None, {}
            if native is None:
                return None, {}
            selected, primary, amended_years = native
        else:
            explicit = read_periods(cik, refs, cutoff=cutoff)
            if explicit is None:
                return None, {}
            selected = explicit
            filings = read_sec_financial_filings(recent, cutoff=cutoff)
            amended_years = filings.amended_annual_ends
            primary = _confirm_period(
                body,
                selected.periodic,
                issuer_cik=cik,
                refs=refs,
                cutoff=cutoff,
                filings=filings,
            )
            if selected.preceding_year is not None:
                _confirm_period(
                    body,
                    selected.preceding_year,
                    issuer_cik=cik,
                    refs=refs,
                    cutoff=cutoff,
                    filings=filings,
                )
        period, year = selected.periodic, selected.preceding_year
        if isinstance(period, SecFiscalYearInput) and period.report_end in amended_years:
            # Publish a deliberate unavailable year so a saved, now-questioned value cannot survive.
            return replace(initial, periodic="annual_amendment_unresolved"), {}
        if year is not None and year.report_end in amended_years:
            year = None  # Quarterly statements and quarter-end equity remain independently valid.
        (replayed,) = observe_sec_issuer_financials(
            tuple(binding.reported_ticker for _, binding in stocks[cik]),
            {cik: period},
            cutoff=cutoff,
        )
        observed_issuer = replace(replayed, symbols=initial.symbols)
        balance_only = isinstance(period, SecFiscalYearInput) and period.prior_year is None
        issuer_without_cover = None if balance_only else observed_issuer
        cover = refs.filings[period.filing.accession].cover
        if cover is None:
            return issuer_without_cover, {}
        try:
            cover_bytes = body(cover)
        except (OSError, ValueError, LakePublishError):
            return issuer_without_cover, {}
        original_cover = SecFilingCoverCapture(
            cover.url,
            cover.url,
            cover.received_at,
            200,
            True,
            False,
            cover.body_sha256,
            cover_bytes,
        )
        industry = industries.get(cik)
        margin_applicable = (
            None
            if industry is None or industry.category == "unknown"
            else industry.category == "non_financial"
        )
        eq, ttm = None, None
        if isinstance(period, SecFiscalQuarterInput):
            derived, margin_applicable = observe_sec_quarter_inputs(
                period,
                year,
                expected_cik=cik,
                cutoff=cutoff,
                operating_margin_applicable=margin_applicable,
            )
            eq, ttm = derived.equity, derived.ttm_operating_income
        elif isinstance(replayed.periodic, tuple):
            # Year-end equity is a reported balance, not a reconstructed fourth quarter.
            eq = observe_sec_year_end_equity(period, expected_cik=cik, cutoff=cutoff)
        equity = (
            USQuarterEndEquity(eq.issuer_cik, eq.accession, eq.period_end, eq.amount_usd)
            if isinstance(eq, SecParentEquity)
            else None
        )
        actual_clocks = [
            original_cover.received_at,
            period.capture.received_at,
            recent.received_at,
        ]
        for witness in (period, year):
            if witness is not None and witness.publicly_observed_by is not None:
                actual_clocks.append(witness.publicly_observed_by.observed_at)

        operands: dict[str, USFinancialOperands] = {}
        cover_reader = SecFilingCoverReader(original_cover, period.filing, primary, cutoff)
        for instrument_id, association in stocks[cik]:
            if association.listing_key[0] not in US_PRIMARY_VENUES:
                continue
            observed = cover_reader.observe(association)
            if not isinstance(observed, SecCoverSecurity):
                continue
            operands[instrument_id] = USFinancialOperands(
                issuer_cik=cik,
                reference=reference,
                available_at=max(actual_clocks),
                common_stock=observed.common_stock,
                operating_margin_applicable=margin_applicable,
                equity=equity if not balance_only or observed.common_stock is True else None,
                annual=USTTMOperatingIncome(ttm.issuer_cik, ttm.period, ttm.amount_usd)
                if isinstance(ttm, SecTTMOperatingIncome)
                else None,
            )
        if balance_only and not any(stock.equity is not None for stock in operands.values()):
            # No comparable statements or usable balance independently worth publishing.
            return None, {}
        return observed_issuer, operands

    work = (
        (cik, refs, sec.by_issuer[cik], reusable.pop(cik, None))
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
        return sum(ref.size for ref in (refs.submissions, refs.companyfacts, *originals) if ref)

    for observation, issuer_operands in _ordered_read_waves(
        work, replay_one, width=width, weight=bytes_for
    ):
        if observation is not None:
            validated = True
            sec.by_issuer[observation.issuer_cik] = observation
        operands.update(issuer_operands)
    if not validated:
        return None
    if unavailable:
        # Keep independent verified outputs without claiming that every named original
        # was reopened. A recovered read of the same bundle must not be deduplicated.
        reference += _INCOMPLETE_REPLAY + sha256(canonical_json(sorted(unavailable))).hexdigest()
        if reference == previous_reference:
            return None
        operands = {key: replace(value, reference=reference) for key, value in operands.items()}
    return USFinancialPublicationInput(reference, sec, operands)

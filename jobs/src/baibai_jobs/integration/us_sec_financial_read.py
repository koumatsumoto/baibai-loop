"""Read SEC financial operands from the immutable originals, not the live API."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from functools import partial
from hashlib import sha256
from typing import Protocol

from baibai_engine.data_collection.providers.nasdaq_symbols import US_PRIMARY_VENUES
from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
    read_sec_observed_annual_amendment_ends,
    read_sec_periodic_submission,
)
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SecIssuerReceipts,
    SecOriginalStore,
    SecPrecloseIdentity,
    SecRawReceipt,
    read_sec_intake_current,
    read_sec_original,
)
from baibai_engine.data_collection.providers.sec_sic import observe_sec_issuer_industry
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecCompanyFactsCapture,
    SecFilingWitness,
    SecPublicFilingObservation,
)
from baibai_engine.machine_analysis.observations.financials.sec_filing_cover import (
    SecCoverSecurity,
    SecFilingCoverCapture,
    observe_sec_cover_security,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
    observe_sec_issuer_financials,
)
from baibai_engine.machine_analysis.observations.financials.sec_operands import (
    SecParentEquity,
    SecTTMOperatingIncome,
    observe_sec_financial_operands,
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
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget
from baibai_jobs.integration.us_sec_source import read_saved_sec_directory, read_saved_sec_json

_FIXED_REPLAY = "sec:fixed:v2:"
_INCOMPLETE_REPLAY = ":incomplete:"
_REPLAY_RECIPE = ":recipe:"
# The original native bundle ID used this wire profile. Its digest stays stable
# when the evaluator changes; the recipe is named separately in the replay ID.
_NATIVE_BUNDLE_PROFILE = "native-fiscal-v5"
_NATIVE_REPLAY_SUFFIX = _REPLAY_RECIPE + "native-fiscal-v8"
_MAX_REUSED_SUBMISSIONS_BYTES = 16 * 1024 * 1024


def incomplete_sec_replay_base(reference: str) -> str | None:
    """Map a partial reopen to its complete bundle; normal source absence is not partial."""
    complete, separator, _ = reference.partition(_INCOMPLETE_REPLAY)
    return complete if separator else None


def would_downgrade_sec_replay(incomplete_base: str | None, previous_reference: str | None) -> bool:
    if (
        incomplete_base is None
        or previous_reference is None
        or _INCOMPLETE_REPLAY in previous_reference
    ):
        return False
    # V1 used the same bundle digest without identifying a failed reopen. Only
    # this veto recognizes it; a successful V2 replay still repairs a saved V1.
    if previous_reference.startswith("sec:fixed:v1:"):
        previous_reference = _FIXED_REPLAY + previous_reference.removeprefix("sec:fixed:v1:")
    return (
        incomplete_base.partition(_REPLAY_RECIPE)[0]
        == previous_reference.partition(_REPLAY_RECIPE)[0]
    )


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


def _body(store: SecOriginalStore, ref: SecRawReceipt) -> bytes:
    return read_sec_original(store, body_sha256=ref.body_sha256, size=ref.size)


def _eligible(ref: SecRawReceipt | None, cutoff: datetime) -> bool:
    return ref is not None and ref.received_at <= cutoff


def _issuer_refs(
    proof: SecPrecloseIdentity,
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
) -> tuple[USSecIssuerPeriods, str] | None:
    if refs.companyfacts is None:
        return None
    cik = submissions.request.cik
    evidence: list[SecPeriodicFiling] = []
    filenames = {}
    for accession, original in refs.filings.items():
        if original.index is None:
            continue
        source = read_sec_periodic_submission(submissions, accession, cutoff=cutoff)
        if source is None:
            continue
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
        index = _read_public_index(body, original.index, filing, cutoff=cutoff)
        if index is None or index.report_end != source.report_end:
            raise ValueError("SEC Submissions and public index disagree on the report period")
        evidence.append((filing, index))
        filenames[accession] = source.primary_document
    if not evidence:
        return None
    facts = read_json(refs.companyfacts, SecEdgarQuery("companyfacts", cik))
    capture = SecCompanyFactsCapture(
        facts.receipt_id, facts.received_at, facts.body_sha256, facts.body
    )
    result = select_sec_fiscal_periods(capture, evidence, expected_cik=cik, cutoff=cutoff)
    return (result, filenames[result.periodic.filing.accession]) if result is not None else None


def _confirm_period(
    body: Callable[[SecRawReceipt], bytes],
    period: SecFiscalQuarterInput | SecFiscalYearInput,
    *,
    issuer_cik: str,
    refs: SecIssuerReceipts,
    cutoff: datetime,
    submissions: SecEdgarReceipt,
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
    declared = read_sec_periodic_submission(submissions, filing.accession, cutoff=cutoff)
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
) -> USFinancialPublicationInput | None:
    """Reopen exact receipts; an optional runtime budget never alters the evidence cutoff.

    A budget stop returns no candidate, not a smaller, differently qualified
    publication. It does not cancel a checkpoint/original read already in flight.
    """
    if cutoff.utcoffset() is None:
        raise ValueError("SEC evidence cutoff requires an offset")

    def check_budget() -> None:
        if within_budget is not None and not within_budget():
            raise _ReplayBudgetExhausted

    try:
        result = _read_fixed(
            store,
            target,
            cutoff=cutoff,
            previous_reference=previous_reference,
            read_periods=read_periods,
            check_budget=check_budget,
        )
        check_budget()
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
    check_budget: Callable[[], None],
) -> USFinancialPublicationInput | None:
    unavailable: set[tuple[str, str]] = set()

    def checked[T](read: Callable[[], T]) -> T:
        check_budget()
        result = read()
        check_budget()
        return result

    def reopen[T](stage: str, ref: SecRawReceipt, read: Callable[[], T]) -> T:
        try:
            return checked(read)
        except (OSError, ValueError, LakePublishError):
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
    proof = checkpoint.preclose_identity(
        listing_session=target.listing.slice.session,
        listing_sha256=target.listing_sha256,
        price_close_at=target.price_close_at,
        previous_session=target.previous_session,
    )
    if proof is None or proof.directory.received_at > cutoff:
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
    submitted = {}
    for cik in sorted(by_cik):
        ref = proof.submissions[cik]
        try:
            submitted[cik] = reopen(
                "identity",
                ref,
                partial(read_saved_sec_json, store, ref, SecEdgarQuery("submissions", cik)),
            )
        except (OSError, ValueError, LakePublishError):
            continue  # A missing issuer identity does not invalidate the other originals.
    directory = checked(partial(read_saved_sec_directory, store, proof.directory))
    sec = bind_us_sec_inputs(
        target.listing,
        price_session=target.price_session,
        price_close_at=target.price_close_at,
        previous_session=target.previous_session,
        cutoff=cutoff,
        directory=directory,
        submissions=submitted,
        filings={},
        deferred_period_ciks=proof.submissions.keys() - by_cik.keys(),
    )
    industries = {
        cik: observe_sec_issuer_industry(
            receipt, expected_cik=cik, cutoff=min(cutoff, target.price_close_at)
        )
        for cik, receipt in submitted.items()
    }
    stocks: dict[str, list[tuple[str, SecListingIssuer]]] = defaultdict(list)
    for instrument_id, binding in sec.by_instrument.items():
        stocks[binding.issuer_cik].append((instrument_id, binding))

    # The preclose and financial checkpoints may name the very same immutable receipt.
    # Keep the smallest matches to avoid the most GETs without retaining all issuer bodies.
    reusable = {}
    remaining = _MAX_REUSED_SUBMISSIONS_BYTES
    for cik in sorted(stocks, key=lambda key: proof.submissions[key].size):
        ref = proof.submissions[cik]
        if ref.size > remaining:
            break
        financial = by_cik[cik].submissions
        # Receipt IDs sign the clock's ISO representation; equal instants can sign differently.
        if financial is not None and ref.model_dump_json() == financial.model_dump_json():
            reusable[cik] = submitted[cik]
            remaining -= ref.size
    del submitted

    validated = False
    operands: dict[str, USFinancialOperands] = {}
    for cik, refs in sorted(by_cik.items()):
        check_budget()
        if cik not in stocks or refs.submissions is None:
            continue
        recent = reusable.pop(cik, None)
        if recent is None:
            try:
                recent = read_json(refs.submissions, SecEdgarQuery("submissions", cik))
            except (OSError, ValueError, LakePublishError):
                continue
        if read_periods is None:
            try:
                native = _read_native_periods(read_json, body, refs, recent, cutoff=cutoff)
            except (OSError, ValueError, LakePublishError):
                continue
            if native is None:
                continue
            selected, primary = native
        else:
            explicit = read_periods(cik, refs, cutoff=cutoff)
            if explicit is None:
                continue
            selected = explicit
            primary = _confirm_period(
                body,
                selected.periodic,
                issuer_cik=cik,
                refs=refs,
                cutoff=cutoff,
                submissions=recent,
            )
            if selected.preceding_year is not None:
                _confirm_period(
                    body,
                    selected.preceding_year,
                    issuer_cik=cik,
                    refs=refs,
                    cutoff=cutoff,
                    submissions=recent,
                )
        period, year = selected.periodic, selected.preceding_year
        amended_years = read_sec_observed_annual_amendment_ends(recent, cutoff=cutoff)
        if isinstance(period, SecFiscalYearInput) and period.report_end in amended_years:
            # Publish a deliberate unavailable year so a saved, now-questioned value cannot survive.
            sec.by_issuer[cik] = replace(sec.by_issuer[cik], periodic="annual_amendment_unresolved")
            validated = True
            continue
        if year is not None and year.report_end in amended_years:
            year = None  # Quarterly statements and quarter-end equity remain independently valid.
        (replayed,) = observe_sec_issuer_financials(
            tuple(binding.reported_ticker for _, binding in stocks[cik]),
            {cik: period},
            cutoff=cutoff,
        )
        sec.by_issuer[cik] = replace(replayed, symbols=sec.by_issuer[cik].symbols)
        validated = True
        cover = refs.filings[period.filing.accession].cover
        if cover is None:
            continue
        try:
            cover_bytes = body(cover)
        except (OSError, ValueError, LakePublishError):
            continue  # Preserve the verified issuer periods without guessing a security class.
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
        # A verified 10-K cover identifies a security even without a supported Q4 comparison.
        eq, ttm = None, None
        if isinstance(period, SecFiscalQuarterInput):
            derived = observe_sec_financial_operands(period, year, expected_cik=cik, cutoff=cutoff)
            eq, ttm = derived.equity, derived.ttm_operating_income
        industry = industries.get(cik)
        margin_applicable = (
            None
            if industry is None or industry.category == "unknown"
            else industry.category == "non_financial"
        )
        actual_clocks = [
            original_cover.received_at,
            period.capture.received_at,
            recent.received_at,
        ]
        for witness in (period, year):
            if witness is not None and witness.publicly_observed_by is not None:
                actual_clocks.append(witness.publicly_observed_by.observed_at)

        for instrument_id, association in stocks[cik]:
            if association.listing_key[0] not in US_PRIMARY_VENUES:
                continue
            observed = observe_sec_cover_security(
                original_cover,
                filing=period.filing,
                primary_document=primary,
                association=association,
                cutoff=cutoff,
            )
            if not isinstance(observed, SecCoverSecurity):
                continue
            operands[instrument_id] = USFinancialOperands(
                issuer_cik=cik,
                reference=reference,
                available_at=max(actual_clocks),
                common_stock=observed.common_stock,
                operating_margin_applicable=margin_applicable,
                equity=USQuarterEndEquity(eq.issuer_cik, eq.accession, eq.period_end, eq.amount_usd)
                if isinstance(eq, SecParentEquity)
                else None,
                annual=USTTMOperatingIncome(ttm.issuer_cik, ttm.period, ttm.amount_usd)
                if isinstance(ttm, SecTTMOperatingIncome)
                else None,
            )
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

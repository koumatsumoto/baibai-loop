"""Read SEC financial operands from the immutable originals, not the live API."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from typing import Protocol

from baibai_engine.data_collection.providers.nasdaq_symbols import US_PRIMARY_VENUES
from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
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
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget
from baibai_jobs.integration.us_sec_source import read_saved_sec_directory, read_saved_sec_json


@dataclass(frozen=True, slots=True)
class USSecIssuerPeriods:
    """A column owner's selection from the issuer's already acquired original filings."""

    periodic: SecFiscalQuarterInput | SecFiscalYearInput
    preceding_year: SecFiscalYearInput | None = None


class ReadUSSecIssuerPeriods(Protocol):
    def __call__(
        self,
        issuer_cik: str,
        refs: SecIssuerReceipts,
        *,
        cutoff: datetime,
    ) -> USSecIssuerPeriods | None: ...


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
    # A Submissions receipt proves acceptance metadata, not independently witnessed publication.
    # Require the original index even when the column selector happens to know the report date.
    public = read_sec_public_filing_index(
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
    read_periods: ReadUSSecIssuerPeriods,
) -> USFinancialPublicationInput | None:
    """Reopen the exact old SEC roster and period receipts without changing any source."""
    if cutoff.utcoffset() is None:
        raise ValueError("SEC evidence cutoff requires an offset")
    saved = read_sec_intake_current(store)
    if saved is None:
        return None
    checkpoint = saved.checkpoint
    proof = checkpoint.preclose_identity(
        listing_session=target.listing.slice.session,
        listing_sha256=target.listing_sha256,
        price_close_at=target.price_close_at,
    )
    if proof is None or proof.directory.received_at > cutoff:
        return None
    by_cik = _issuer_refs(proof, checkpoint.issuers, cutoff)
    if not by_cik:
        return None
    reference = (
        "sec:fixed:v1:"
        + sha256(
            canonical_json(
                {
                    "identity": proof.model_dump(mode="json"),
                    "filings": {cik: refs.model_dump(mode="json") for cik, refs in by_cik.items()},
                }
            )
        ).hexdigest()
    )
    if reference == previous_reference:
        return None
    submitted = {
        cik: read_saved_sec_json(store, ref, SecEdgarQuery("submissions", cik))
        for cik, ref in proof.submissions.items()
    }
    directory = read_saved_sec_directory(store, proof.directory)
    sec = bind_us_sec_inputs(
        target.listing,
        price_session=target.listing.slice.session,
        price_close_at=target.price_close_at,
        cutoff=cutoff,
        directory=directory,
        submissions=submitted,
        filings={},
    )
    del submitted  # Never keep both the entire Submissions and CompanyFacts bodies in memory.
    stocks: dict[str, list[tuple[str, SecListingIssuer]]] = defaultdict(list)
    for instrument_id, binding in sec.by_instrument.items():
        stocks[binding.issuer_cik].append((instrument_id, binding))

    validated = False
    operands: dict[str, USFinancialOperands] = {}
    for cik, refs in sorted(by_cik.items()):
        if cik not in stocks or refs.submissions is None:
            continue
        selected = read_periods(cik, refs, cutoff=cutoff)
        if selected is None:
            continue
        recent = read_saved_sec_json(store, refs.submissions, SecEdgarQuery("submissions", cik))
        period = selected.periodic
        primary = _confirm_period(
            lambda ref: _body(store, ref),
            period,
            issuer_cik=cik,
            refs=refs,
            cutoff=cutoff,
            submissions=recent,
        )
        year = selected.preceding_year
        if year is not None:
            _confirm_period(
                lambda ref: _body(store, ref),
                year,
                issuer_cik=cik,
                refs=refs,
                cutoff=cutoff,
                submissions=recent,
            )
        (replayed,) = observe_sec_issuer_financials(
            tuple(binding.reported_ticker for _, binding in stocks[cik]),
            {cik: period},
            cutoff=cutoff,
        )
        sec.by_issuer[cik] = replace(replayed, symbols=sec.by_issuer[cik].symbols)
        validated = True
        cover = refs.filings[period.filing.accession].cover
        if not isinstance(period, SecFiscalQuarterInput) or cover is None:
            continue
        original_cover = SecFilingCoverCapture(
            cover.url,
            cover.url,
            cover.received_at,
            200,
            True,
            False,
            cover.body_sha256,
            _body(store, cover),
        )
        derived = observe_sec_financial_operands(
            period,
            year,
            expected_cik=cik,
            cutoff=cutoff,
        )
        eq, ttm = derived.equity, derived.ttm_operating_income
        actual_clocks = [
            original_cover.received_at,
            period.capture.received_at,
            recent.received_at,
        ]
        for witness in (period, year):
            if witness is not None and witness.publicly_observed_by is not None:
                actual_clocks.append(witness.publicly_observed_by.observed_at)

        for instrument_id, association in stocks[cik]:
            mic = association.listing_key[0]
            if mic not in US_PRIMARY_VENUES:
                continue
            observed = observe_sec_cover_security(
                original_cover,
                filing=period.filing,
                primary_document=primary,
                primary_mic=mic,
                sec_symbol=association.reported_ticker.symbol,
                cutoff=cutoff,
            )
            if not isinstance(observed, SecCoverSecurity):
                continue
            operands[instrument_id] = USFinancialOperands(
                issuer_cik=cik,
                reference=reference,
                available_at=max(actual_clocks),
                common_stock=observed.common_stock,
                equity=USQuarterEndEquity(eq.issuer_cik, eq.accession, eq.period_end, eq.amount_usd)
                if isinstance(eq, SecParentEquity)
                else None,
                annual=USTTMOperatingIncome(ttm.issuer_cik, ttm.period, ttm.amount_usd)
                if isinstance(ttm, SecTTMOperatingIncome)
                else None,
            )
    return USFinancialPublicationInput(reference, sec, operands) if validated else None

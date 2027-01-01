"""Connect the pinned US listing, SEC issuer facts and the common discovery policy."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime

from pydantic import TypeAdapter

from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.machine_analysis.observations.financials.sec_filing_cover import SecCoverSecurity
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecIssuerFinancialObservations,
)
from baibai_engine.machine_analysis.observations.financials.us_sec_inputs import USSecInputs
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingKey
from baibai_engine.machine_analysis.screening.financial_discovery_contract import (
    GrowthDiscovery,
    USFinancialDiscovery,
)
from baibai_engine.machine_analysis.screening.policies.us_financial_discovery import (
    USIssuerCapitalization,
    USQuarterEndEquity,
    USTTMOperatingIncome,
    evaluate_us_financial_discovery,
)

US_FINANCIAL_REVISION = "sec-issuer-comparatives-v37"


@dataclass(frozen=True, slots=True)
class USFinancialOperands:
    """Already-observed auxiliary facts; each stock keeps its own classification.

    reference identifies the fixed source input (including its publication/capture
    witnesses); this boundary does not manufacture any of these facts from Alpaca.
    """

    issuer_cik: str
    reference: str
    available_at: datetime
    common_stock: bool | None = None
    operating_margin_applicable: bool | None = None
    equity: USQuarterEndEquity | None = None
    annual: USTTMOperatingIncome | None = None
    capitalization: USIssuerCapitalization | None = None
    listing_cover_witness: SecCoverSecurity | None = None


_ISSUER = TypeAdapter(SecIssuerFinancialObservations)
_OPERANDS = TypeAdapter(USFinancialOperands)


@dataclass(frozen=True, slots=True)
class USFinancialPublicationInput:
    """An acquisition caller may attach an actual fixed native input; absence is not zero."""

    reference: str
    sec: USSecInputs
    operands_by_instrument: Mapping[str, USFinancialOperands]

    def __post_init__(self) -> None:
        # A prepared read must bind the projected amounts to the same native
        # bundle as a freshly built handoff, independently of when they arrived.
        if not self.reference.strip():
            raise ValueError("US financial input requires a fixed SEC source")
        for instrument_id, binding in self.sec.by_instrument.items():
            if binding.family_venue is not None:
                operand = self.operands_by_instrument.get(instrument_id)
                if operand is None or operand.listing_cover_witness is None:
                    raise ValueError(
                        "SEC listing family hint requires its exact admitted filing cover"
                    )
        for instrument_id, operand in self.operands_by_instrument.items():
            if operand.reference != self.reference:
                raise ValueError("US stock operands differ from the fixed SEC source")
            if any(
                amount is not None and amount.issuer_cik != operand.issuer_cik
                for amount in (operand.annual, operand.equity, operand.capitalization)
            ):
                raise ValueError("US stock operands include an amount for a different issuer")
            witness = operand.listing_cover_witness
            if witness is not None:
                association = self.sec.by_instrument.get(instrument_id)
                issuer = self.sec.by_issuer.get(operand.issuer_cik)
                if (
                    association is None
                    or association.family_venue is None
                    or issuer is None
                    or association.issuer_cik != operand.issuer_cik
                    or witness.issuer_cik != operand.issuer_cik
                    or association.listing_key != (association.family_venue, witness.symbol)
                    or witness.primary_mic != association.family_venue
                    or association.directory_ticker != witness.symbol
                    or association.reported_ticker.symbol != witness.symbol
                    or witness.common_stock is not True
                    or operand.common_stock is not True
                    or witness.received_at.utcoffset() is None
                    or operand.available_at.utcoffset() is None
                    or not witness.received_at <= operand.available_at <= self.sec.cutoff
                    or issuer.periodic_accession != witness.accession
                    or (
                        operand.equity is not None and operand.equity.accession != witness.accession
                    )
                ):
                    raise ValueError(
                        "SEC listing family hint requires its exact admitted filing cover"
                    )


@dataclass(frozen=True, slots=True)
class USListingFinancialResult:
    discovery: USFinancialDiscovery
    model: GeneratedModel | None
    common_stock: bool | None = None


def project_us_listing_financials(
    instrument_id: str,
    listing: ListingKey,
    *,
    price_session: date,
    price_ready: bool,
    cutoff: datetime,
    sec: USSecInputs,
    operands_by_instrument: Mapping[str, USFinancialOperands],
) -> USListingFinancialResult:
    """Project one member without requiring a technical signal or an observed price."""
    if cutoff.utcoffset() is None:
        raise ValueError("US financial input cutoff requires an offset")
    if (sec.price_session, sec.cutoff) != (price_session, cutoff):
        raise ValueError("US financial inputs belong to a different session or evidence cutoff")
    association = sec.by_instrument.get(instrument_id)
    if association is None:
        reason = sec.unbound.get(instrument_id)
        if reason is None:
            raise ValueError("US stock is outside the bound SEC input universe")
        return USListingFinancialResult(
            USFinancialDiscovery(GrowthDiscovery("input_unresolved", (), (reason,))), None
        )
    if (
        association.listing_key != listing
        or sec.directory_received_at is None
        or sec.directory_sha256 is None
        or sec.directory_received_at > cutoff
        or association.reported_ticker.received_at > cutoff
    ):
        raise ValueError("US stock differs from its fixed SEC listing association")
    issuer = sec.by_issuer.get(association.issuer_cik)
    if issuer is None or issuer.issuer_cik != association.issuer_cik:
        raise ValueError("US listing has no corresponding SEC issuer input")
    operands = operands_by_instrument.get(instrument_id)
    if operands is not None:
        if operands.issuer_cik != issuer.issuer_cik or not operands.reference.strip():
            raise ValueError("US stock operands require a fixed source for the same issuer")
        if operands.available_at.utcoffset() is None:
            raise ValueError("US stock operands require a receipt clock")
        if operands.available_at > cutoff:
            operands = None
    if association.family_venue is not None and (
        operands is None or operands.listing_cover_witness is None
    ):
        raise ValueError("SEC listing family hint requires its exact admitted filing cover")
    common_stock = operands.common_stock if operands else None
    discovery = evaluate_us_financial_discovery(
        listing[1],
        issuer=issuer,
        common_stock=common_stock,
        operating_margin_applicable=operands.operating_margin_applicable if operands else None,
        equity=operands.equity if operands else None,
        annual=operands.annual if operands else None,
        capitalization=operands.capitalization if operands else None,
        price_ready=price_ready,
        price_close_at=sec.price_close_at,
    )
    # Save the observed inputs as a financial model; candidate policy is saved separately.
    omitted_issuer_fields = {
        field
        for field in (
            "year_end_release",
            "reported_common_shares",
            "reported_balance_facts",
            "preceding_annual_cash",
        )
        if getattr(issuer, field) is None
    }
    model = GeneratedModel(
        model_id="company_financials",
        subject=instrument_id,
        calculation_revision=US_FINANCIAL_REVISION,
        payload={
            "market": "US",
            "source": "sec_edgar",
            "primary_mic": listing[0],
            "ticker": listing[1],
            "issuer_cik": issuer.issuer_cik,
            "directory_sha256": sec.directory_sha256,
            "directory_pointer": association.directory_pointer,
            **(
                {"directory_match_basis": association.directory_match_basis}
                if association.family_venue is not None
                else {}
            ),
            "submissions_ticker": association.reported_ticker.symbol,
            "submissions_ref": association.reported_ticker.identity_ref,
            "submissions_sha256": association.reported_ticker.body_sha256,
            "issuer_observations": _ISSUER.dump_python(
                issuer,
                mode="json",
                exclude=omitted_issuer_fields or None,
            ),
            "operands": _OPERANDS.dump_python(
                operands,
                mode="json",
                exclude={"listing_cover_witness"}
                if operands.listing_cover_witness is None
                else None,
            )
            if operands
            else None,
        },
    )
    return USListingFinancialResult(discovery, model, common_stock)

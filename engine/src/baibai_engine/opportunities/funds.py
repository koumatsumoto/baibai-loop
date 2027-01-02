"""Reviewed country ETF research, separate from corporate value and personal positions."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_serializer, model_validator

from baibai_engine.opportunities.collections import serving_generation
from baibai_engine.opportunities.model import (
    _PUBLIC_RATIO_CONTEXT,
    Evidence,
    Nonnegative,
    OpportunityReview,
    Positive,
    Text,
    _number,
)
from baibai_engine.opportunities.public_evidence import projected_public_permalink
from baibai_engine.primitives.json import encode_json, unique_json_object
from baibai_engine.primitives.stocks import PrimaryUSVenue, normalize_ticker
from baibai_engine.primitives.time import JST

type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type Currency = Literal["JPY", "USD"]
type Units = Annotated[int, Field(strict=True, gt=0)]
type SourceIds = Annotated[tuple[Text, ...], Field(min_length=1)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class FundSourcePublic(Evidence):
    """The checked citation date is not a source publication or raw receipt time."""

    id: Text
    checked_on: date
    observed_on: date | None
    received_at: AwareDatetime | None
    sha256: Digest | None

    @model_validator(mode="after")
    def paired_receipt(self) -> Self:
        if (self.received_at is None) != (self.sha256 is None):
            raise ValueError("a retained source requires its actual receipt clock and body SHA")
        return self


class FundSource(FundSourcePublic):
    # Fixed raw/derived source witness; never expose private archive paths in Web.
    reference: Text | None

    @model_validator(mode="after")
    def reference_for_receipt(self) -> Self:
        if self.sha256 is not None and self.reference is None:
            raise ValueError("a retained source requires a fixed reference")
        return self

    def public_source(self) -> FundSourcePublic:
        return FundSourcePublic.model_validate(
            self.model_dump(exclude={"reference", "public_url"})
            | {"public_url": projected_public_permalink(self.public_url)}
        )


class FundBenchmark(_Record):
    name: Text
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None
    return_basis: Literal[
        "price", "net_total_return", "gross_total_return", "total_return_unspecified", "unknown"
    ]
    source_ids: SourceIds


class FundFee(_Record):
    annual_fraction: Annotated[Nonnegative, Field(lt=1)]
    # Stated expense ratio, management fee incl. tax, and other cost estimates differ.
    basis: Text
    as_of: date | None
    source_ids: SourceIds


class FundBroker(_Record):
    status: Literal["available", "unavailable", "unverified"]
    checked_on: date
    detail: Text
    source_ids: tuple[Text, ...]

    @model_validator(mode="after")
    def confirmed_requires_source(self) -> Self:
        if self.status != "unverified" and not self.source_ids:
            raise ValueError("confirmed broker availability requires attributed evidence")
        return self


class FundQuote(_Record):
    price: Positive
    currency: Currency
    date: date
    basis: Literal["unadjusted_close", "split_adjusted_close"]
    daily_volume_units: Annotated[int, Field(strict=True, ge=0)] | None
    source_ids: SourceIds


class FundNav(_Record):
    price: Positive
    currency: Currency
    date: date
    units: Units
    basis: Text
    source_ids: SourceIds


class FundIndexValuation(_Record):
    """The named index's valuation, not NAV or an intrinsic value of the fund."""

    as_of: date
    pe: Positive | None
    pb: Positive | None
    basis: Text
    source_ids: SourceIds

    @model_validator(mode="after")
    def observed_measure(self) -> Self:
        if self.pe is None and self.pb is None:
            raise ValueError("omit an index valuation without an observed measure")
        return self


class FundScenario(_Record):
    label: Text
    # Conditional exit value per originally bought unit, after fund-internal costs.
    # A reinvested-distribution equivalent is not a future market quote.
    terminal_price: Nonnegative
    # Eligible separate distributions, retained in listing currency to the horizon;
    # never add these to a terminal equivalent that already includes them.
    distributions_per_unit: Nonnegative
    sell_fee: Nonnegative  # Total modeled execution cost for this quantity, in listing currency.
    exit_fx_jpy_per_currency: Positive  # Effective sell-side rate including FX costs.
    basis: Text  # Assumption/provenance; not an observed return or a forecast.


class _ComparisonTerms(_Record):
    units: Units
    buy_fee: Nonnegative  # Modeled total execution cost; not necessarily a broker commission.
    entry_fx_jpy_per_currency: Positive  # Effective buy-side rate including FX costs.
    cash_annual_fraction: Annotated[Nonnegative, Field(lt=1)]


class FundComparison(_ComparisonTerms):
    scenarios: Annotated[tuple[FundScenario, ...], Field(min_length=1)]


class FundScenarioResult(FundScenario):
    return_jpy_fraction: Text
    profit_jpy: Text
    cash_meets: bool


class FundComparisonResult(_ComparisonTerms):
    cash_period_return_fraction: Text
    scenarios: Annotated[tuple[FundScenarioResult, ...], Field(min_length=1)]


class _FundFacts(_Record):
    exposure_country: Literal["IN", "ID"]
    market: Literal["JP", "US"]  # Venue; not the exposure country.
    ticker: Annotated[Text, Field(pattern=r"^[A-Z0-9]+(?:[.-][A-Z0-9]+)*$")]
    name: Text
    mic: Literal["XTKS"] | PrimaryUSVenue
    instrument_id: Text  # Exact ISIN or regulatory series/class witness, not a fund trust ID.
    listing_currency: Currency
    fund_currency: Currency | None
    # Reference currency of the underlying country equity, not a complete fund FX exposure.
    underlying_currency: Literal["INR", "IDR"] | None
    benchmark: FundBenchmark
    structure: Literal["physical", "futures", "synthetic", "mixed", "unknown"]
    hedge: Literal["hedged_to_jpy", "hedged_other", "unhedged", "unknown"]
    product_source_ids: SourceIds
    fee: FundFee | None
    broker: FundBroker
    quote: FundQuote | None
    nav: FundNav | None
    lot_size: Units | None
    index_valuation: FundIndexValuation | None
    as_of: date  # Decision day in JST; quote.date is the venue-local session.
    known_at: AwareDatetime
    horizon_end: date
    conclusion: Literal["supported", "not_supported", "undetermined"]
    rationale: Text
    countercase: Text
    revisit_when: Text
    risks: Annotated[tuple[Text, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def coherent_facts(self) -> Self:
        if self.market == "JP":
            if normalize_ticker(self.ticker) != self.ticker or self.mic != "XTKS":
                raise ValueError("JP fund requires an exact TSE ticker and MIC")
        elif self.mic == "XTKS":
            raise ValueError("US fund requires a US listing MIC")
        if (
            self.underlying_currency is not None
            and self.underlying_currency != {"IN": "INR", "ID": "IDR"}[self.exposure_country]
        ):
            raise ValueError("underlying reference currency differs from country exposure")
        if self.listing_currency != {"JP": "JPY", "US": "USD"}[self.market]:
            raise ValueError("the listing currency differs from its venue")
        if (
            not self.as_of <= self.known_at.astimezone(JST).date()
            or not self.as_of < self.horizon_end
        ):
            raise ValueError("fund decision day, cutoff and horizon are inconsistent")
        if self.quote is not None and (
            self.quote.currency != self.listing_currency or self.quote.date > self.as_of
        ):
            raise ValueError("fund quote currency or date differs from its decision inputs")
        if (
            any(
                stamp is not None and stamp > self.as_of
                for stamp in (
                    self.fee.as_of if self.fee else None,
                    self.nav.date if self.nav else None,
                    self.index_valuation.as_of if self.index_valuation else None,
                )
            )
            or self.broker.checked_on > self.known_at.astimezone(JST).date()
        ):
            raise ValueError("fund facts follow the assessment cutoff")
        return self

    def key(self) -> tuple[str, str, str, str]:
        return self.market, self.mic, self.ticker, self.instrument_id

    def validate_sources(self, sources: tuple[FundSourcePublic, ...]) -> None:
        by_id = {source.id: source for source in sources}
        groups = (
            self.product_source_ids,
            self.benchmark.source_ids,
            self.broker.source_ids,
            self.fee.source_ids if self.fee else (),
            self.quote.source_ids if self.quote else (),
            self.nav.source_ids if self.nav else (),
            self.index_valuation.source_ids if self.index_valuation else (),
        )
        if (
            len(by_id) != len(sources)
            or any(len(set(group)) != len(group) for group in groups)
            or not {source_id for group in groups for source_id in group} <= set(by_id)
        ):
            raise ValueError("fund source references differ from the reviewed facts")
        for source in sources:
            if (
                source.checked_on > self.known_at.astimezone(JST).date()
                or (source.observed_on is not None and source.observed_on > self.as_of)
                or (source.received_at is not None and source.received_at > self.known_at)
            ):
                raise ValueError("fund source follows the decision cutoff")
        if self.broker.status != "unverified" and any(
            by_id[source_id].checked_on != self.broker.checked_on
            for source_id in self.broker.source_ids
        ):
            raise ValueError("broker availability requires the stated check date")
        if self.quote is not None and not any(
            by_id[source_id].observed_on == self.quote.date for source_id in self.quote.source_ids
        ):
            # A source must report this specific venue session, not an older retained price.
            raise ValueError("fund quote sources do not attest the stated session")

    def validate_comparison(self, comparison: FundComparison | FundComparisonResult | None) -> None:
        if comparison is not None:
            if (
                self.quote is None
                or self.quote.basis != "unadjusted_close"
                or (self.lot_size is not None and comparison.units % self.lot_size)
            ):
                raise ValueError("fund comparison requires an unadjusted quote and valid lot size")
            scenarios = comparison.scenarios
            if len({scenario.label for scenario in scenarios}) != len(scenarios):
                raise ValueError("fund comparison scenario labels repeat")
            if self.market == "JP" and (
                comparison.entry_fx_jpy_per_currency != 1
                or any(scenario.exit_fx_jpy_per_currency != 1 for scenario in scenarios)
            ):
                raise ValueError(
                    "JPY-listed funds must not apply an additional investor FX conversion"
                )
            if any(
                Fraction(scenario.sell_fee) > Fraction(scenario.terminal_price) * comparison.units
                for scenario in scenarios
            ):
                raise ValueError("scenario sale costs exceed gross sale proceeds")
        if self.conclusion == "supported" and (
            comparison is None
            or self.broker.status != "available"
            or self.broker.checked_on != self.known_at.astimezone(JST).date()
            or self.lot_size is None
            or self.fee is None
        ):
            raise ValueError(
                "investment support requires current eligibility, a priced comparison and fees"
            )


def _decimal_ratio(value: Fraction) -> str:
    with localcontext(_PUBLIC_RATIO_CONTEXT):
        return _number(Decimal(value.numerator) / Decimal(value.denominator))


def _comparison_result(assessment: _FundFacts, comparison: FundComparison) -> FundComparisonResult:
    # The input amounts are quote currency, except explicitly effective conversion rates.
    # Compare the identical initial JPY outlay for the decision-to-horizon period (ACT/365).
    # Never apply an INR/IDR shock on top of a terminal price that already includes it.
    assert assessment.quote is not None
    days = (assessment.horizon_end - assessment.as_of).days
    cash = Fraction(comparison.cash_annual_fraction) * days / 365
    outlay = (
        Fraction(assessment.quote.price) * comparison.units + Fraction(comparison.buy_fee)
    ) * Fraction(comparison.entry_fx_jpy_per_currency)
    results = []
    for scenario in comparison.scenarios:
        proceeds = (
            (Fraction(scenario.terminal_price) + Fraction(scenario.distributions_per_unit))
            * comparison.units
            - Fraction(scenario.sell_fee)
        ) * Fraction(scenario.exit_fx_jpy_per_currency)
        profit = proceeds - outlay
        rate = profit / outlay
        results.append(
            FundScenarioResult(
                **scenario.model_dump(),
                return_jpy_fraction=_decimal_ratio(rate),
                profit_jpy=_decimal_ratio(profit),
                cash_meets=rate >= cash,
            )
        )
    return FundComparisonResult(
        units=comparison.units,
        buy_fee=comparison.buy_fee,
        entry_fx_jpy_per_currency=comparison.entry_fx_jpy_per_currency,
        cash_annual_fraction=comparison.cash_annual_fraction,
        cash_period_return_fraction=_decimal_ratio(cash),
        scenarios=tuple(results),
    )


class FundAssessment(_FundFacts):
    author: Text
    sources: Annotated[tuple[FundSource, ...], Field(min_length=1)]
    comparison: FundComparison | None

    @model_validator(mode="after")
    def validate_inputs(self) -> Self:
        self.validate_sources(self.sources)
        self.validate_comparison(self.comparison)
        return self

    def digest(self) -> str:
        return sha256(encode_json(self.model_dump(mode="json")).encode()).hexdigest()

    def public_view(self) -> FundItem:
        return FundItem.model_validate(
            self.model_dump(exclude={"author", "sources", "comparison"})
            | {
                "assessment_id": self.digest(),
                "sources": tuple(source.public_source() for source in self.sources),
                "comparison": (
                    _comparison_result(self, self.comparison) if self.comparison else None
                ),
            }
        )


class FundItem(_FundFacts):
    assessment_id: Digest
    sources: Annotated[tuple[FundSourcePublic, ...], Field(min_length=1)]
    comparison: FundComparisonResult | None

    @model_validator(mode="after")
    def verify_projection(self) -> Self:
        self.validate_sources(self.sources)
        self.validate_comparison(self.comparison)
        if any(
            source.public_url != projected_public_permalink(source.public_url)
            for source in self.sources
        ):
            raise ValueError("fund public sources require an allowlisted public permalink")
        if self.comparison is not None:
            comparison = self.comparison
            # Verify the exact projection; the Web reader never decides investment support.
            original = FundComparison.model_validate(
                comparison.model_dump(exclude={"cash_period_return_fraction", "scenarios"})
                | {
                    "scenarios": [
                        scenario.model_dump(
                            exclude={"return_jpy_fraction", "profit_jpy", "cash_meets"}
                        )
                        for scenario in comparison.scenarios
                    ]
                }
            )
            if _comparison_result(self, original) != comparison:
                raise ValueError("fund cash comparison differs from its assumptions")
        return self


class ReviewedFund(_Record):
    assessment: FundAssessment
    review: OpportunityReview

    @model_validator(mode="after")
    def bound_review(self) -> Self:
        if (
            self.assessment.author.casefold() == self.review.reviewer.casefold()
            or self.assessment.digest() != self.review.assessment_sha256
            or self.review.reviewed_at < self.assessment.known_at
        ):
            raise ValueError("fund review must bind the exact independent reviewed assessment")
        return self


def _check_membership(items: tuple[FundAssessment | FundItem, ...]) -> None:
    keys = [item.key() for item in items]
    if keys != sorted(set(keys)) or len({key[:3] for key in keys}) != len(keys):
        raise ValueError("fund collection requires sorted unique exact listing identities")


class FundArtifact(_Record):
    schema_version: Literal[1]
    records: tuple[ReviewedFund, ...]

    @model_validator(mode="after")
    def membership(self) -> Self:
        _check_membership(tuple(row.assessment for row in self.records))
        return self

    @property
    def generation(self) -> str:
        return sha256(artifact_bytes(self)).hexdigest()


class FundView(_Record):
    schema_version: Literal[1]
    status: Literal["ready", "empty"]
    generation: Digest
    artifact_generation: Digest
    published_at: AwareDatetime = Field(json_schema_extra={"format": "date-time"})
    items: tuple[FundItem, ...]

    @field_serializer("published_at", when_used="json")
    def publication_time(self, value: datetime) -> str:
        return value.isoformat()

    @model_validator(mode="after")
    def membership(self) -> Self:
        _check_membership(self.items)
        if (
            (self.status == "ready") != bool(self.items)
            or any(item.known_at > self.published_at for item in self.items)
            or len({item.assessment_id for item in self.items}) != len(self.items)
            or self.generation
            != serving_generation(
                self.model_dump(mode="json", exclude={"generation", "published_at"})
            )
        ):
            raise ValueError("fund view membership or generation differs")
        return self


def artifact_bytes(artifact: FundArtifact | FundView) -> bytes:
    return encode_json(artifact.model_dump(mode="json")).encode()


def _decode(payload: bytes) -> dict[str, object]:
    try:
        obj = json.loads(payload, object_pairs_hook=unique_json_object)
    except (ValueError, UnicodeDecodeError):
        raise ValueError("invalid fund JSON") from None
    if not isinstance(obj, dict) or type(obj.get("schema_version")) is not int:
        raise ValueError("invalid fund schema")
    return obj


def decode_fund_artifact(payload: bytes) -> FundArtifact:
    return FundArtifact.model_validate(_decode(payload))


def decode_fund_view(payload: bytes) -> FundView:
    obj = _decode(payload)
    core = {k: v for k, v in obj.items() if k not in {"generation", "published_at"}}
    if obj.get("generation") != serving_generation(core):
        raise ValueError("fund serving wire differs from its exact content generation")
    return FundView.model_validate(obj)


def publish_fund_view(artifact: FundArtifact, *, now: datetime) -> FundView:
    if now.utcoffset() is None or any(row.review.reviewed_at > now for row in artifact.records):
        raise ValueError("fund publication precedes its actual review")
    items = tuple(row.assessment.public_view() for row in artifact.records)
    core = {
        "schema_version": 1,
        "artifact_generation": artifact.generation,
        "status": "ready" if items else "empty",
        "items": [item.model_dump(mode="json") for item in items],
    }
    return FundView.model_validate(
        core | {"generation": serving_generation(core), "published_at": now}
    )

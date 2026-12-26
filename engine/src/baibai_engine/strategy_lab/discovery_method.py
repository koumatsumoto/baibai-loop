"""One historical discovery-method comparison, not a return simulation.

The finite v3/v4 experiment uses reduced rows exported from an independently
verified same-population comparison. It does not decode historical selections
for normal operation or re-evaluate either method against current data.
"""

from datetime import date
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator

from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    is_annual_period,
)
from baibai_engine.opportunities.model import Text
from baibai_engine.primitives.json import canonical_json

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
EdinetPublicFilingId = Annotated[str, Field(pattern=r"^S[0-9A-Z]{7}$")]
Ticker = Annotated[str, Field(pattern=r"^[A-Z0-9]{4}$")]
Count = Annotated[int, Field(strict=True, ge=0)]
PositiveCount = Annotated[int, Field(strict=True, gt=0)]
Yen = Annotated[int, Field(strict=True)]
NonnegativeYen = Annotated[int, Field(strict=True, ge=0)]
type PreviousFinancialPath = Literal[
    "business_expansion", "capital_productivity", "earning_power", "operating_recovery"
]
type ResearchLane = Literal[
    "alternative_financial_research",
    "conditional_event_research",
    "growth_research",
    "input_review",
    "no_current_hypothesis",
]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


def _digest(value: object) -> str:
    return sha256(canonical_json(value).encode()).hexdigest()


class DiscoverySelectionReceipt(_Record):
    generation_id: Text
    selection_id: Text
    method: Literal["opportunity-discovery-v3", "opportunity-discovery-v4"]
    header_sha256: Digest
    selection_sha256: Digest
    evaluation_time: AwareDatetime
    published_at: AwareDatetime

    @model_validator(mode="after")
    def _selection_identity(self) -> Self:
        if self.selection_id != f"selection-{self.generation_id}-{self.method}":
            raise ValueError("discovery receipt differs from its selection identity")
        if self.published_at < self.evaluation_time:
            raise ValueError("discovery receipt publication precedes generation evaluation")
        return self


class DiscoveryMethodScope(_Record):
    market: Literal["JP"] = "JP"
    as_of: date
    population_count: PositiveCount
    before: DiscoverySelectionReceipt
    after: DiscoverySelectionReceipt
    # Proof digests of the fixed compared inputs, independently established by
    # the source comparison. They are not a claim all generation input SHAs match.
    stock_plan_sha256: Digest
    universe_sha256: Digest
    price_inputs_sha256: Digest
    common_rows_sha256: Digest
    financial_economics_receipt_sha256: Digest

    @model_validator(mode="after")
    def _method_pair(self) -> Self:
        if (
            self.before.method != "opportunity-discovery-v3"
            or self.after.method != "opportunity-discovery-v4"
            or self.before.generation_id == self.after.generation_id
            or self.before.selection_sha256 == self.after.selection_sha256
            or self.before.evaluation_time >= self.after.evaluation_time
        ):
            raise ValueError("comparison requires the historical v3 to v4 method pair")
        return self


class DiscoveryMethodRow(_Record):
    """Reduced membership, after removing the added coordinate from the new row."""

    ticker: Ticker
    prior_financial_paths: tuple[PreviousFinancialPath, ...]
    reported_cash_added: StrictBool
    prior_lane: ResearchLane
    new_lane: ResearchLane
    nonpublic_event: StrictBool

    @model_validator(mode="after")
    def _additive_change(self) -> Self:
        if tuple(sorted(set(self.prior_financial_paths))) != self.prior_financial_paths:
            raise ValueError("prior financial paths must be unique and canonical")
        if self.prior_lane != self.new_lane and (
            not self.reported_cash_added
            or self.prior_financial_paths
            or self.prior_lane != "no_current_hypothesis"
            or self.nonpublic_event
        ):
            raise ValueError("lane change must arise from the independent added cash path")
        return self


class ReportedAnnualCashView(_Record):
    """Same-filing reported cash amounts, not ordinary-shareholder cash."""

    source_doc_id: EdinetPublicFilingId
    period_start: date
    period_end: date
    consolidation_basis: Literal["consolidated", "non_consolidated"]
    operating_cash_yen: Yen
    capex_yen: NonnegativeYen
    cash_after_capex_yen: Yen
    reported_cash_yield: Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]

    @model_validator(mode="after")
    def _arithmetic(self) -> Self:
        if not is_annual_period(self.period_start, self.period_end):
            raise ValueError("annual reported cash needs a valid period")
        if (
            self.cash_after_capex_yen != self.operating_cash_yen - self.capex_yen
            or self.cash_after_capex_yen <= 0
        ):
            raise ValueError("annual cash after capex differs from its reported arithmetic")
        return self


class ReportedAnnualCashCase(ReportedAnnualCashView):
    financial_payload_sha256: Digest


class HistoricalCashSensitivity(_Record):
    """A particular researcher's retrospective adjustment, not a recorded fact."""

    cash_after_adjustments_yen: Yen
    prior_year_cash_after_adjustments_yen: Yen
    adjustment_basis: Text
    decision_question: Text
    research_conclusion: Text


class DiscoveryResearchCase(_Record):
    ticker: Ticker
    company_name: Text
    reported: ReportedAnnualCashCase
    interpretation: HistoricalCashSensitivity


class DiscoveryMethodInput(_Record):
    source: DiscoveryMethodScope
    rows: tuple[DiscoveryMethodRow, ...]
    research_case: DiscoveryResearchCase | None = None

    @model_validator(mode="after")
    def _coverage(self) -> Self:
        tickers = tuple(row.ticker for row in self.rows)
        if (
            len(tickers) != self.source.population_count
            or tuple(sorted(set(tickers))) != tickers
            or _digest(tickers) != self.source.universe_sha256
        ):
            raise ValueError("discovery comparison differs from its fixed complete universe")
        research_case = self.research_case
        if research_case is not None:
            matches = [row for row in self.rows if row.ticker == research_case.ticker]
            if (
                len(matches) != 1
                or not matches[0].reported_cash_added
                or research_case.reported.period_end > self.source.as_of
            ):
                raise ValueError("research example must bind the changed historical population")
        return self


class DiscoveryMethodCounts(_Record):
    reported_cash_added: Count
    ordinary_added: Count
    nonpublic_event_overlap: Count
    prior_finance_paths_absent: Count
    lane_changed: Count
    # The two destination counts describe workload, not buy eligibility.
    changed_to_research: Count
    changed_to_input_review: Count

    @model_validator(mode="after")
    def _consistent_measures(self) -> Self:
        if (
            self.reported_cash_added != self.ordinary_added + self.nonpublic_event_overlap
            or self.prior_finance_paths_absent > self.reported_cash_added
            or self.lane_changed > self.prior_finance_paths_absent
            or self.lane_changed != self.changed_to_research + self.changed_to_input_review
        ):
            raise ValueError("inconsistent discovery coverage measures")
        return self


class DiscoveryMethodCaseResult(_Record):
    ticker: Ticker
    company_name: Text
    reported: ReportedAnnualCashView
    interpretation: HistoricalCashSensitivity
    prior_lane: ResearchLane
    new_lane: ResearchLane
    prior_finance_paths_absent: bool


class DiscoveryMethodViewScope(_Record):
    market: Literal["JP"]
    as_of: date
    population_count: PositiveCount
    before_method: Literal["opportunity-discovery-v3"]
    after_method: Literal["opportunity-discovery-v4"]
    before_published_at: AwareDatetime
    after_published_at: AwareDatetime


class DiscoveryMethodComparison(_Record):
    source: DiscoveryMethodViewScope
    counts: DiscoveryMethodCounts
    research_case: DiscoveryMethodCaseResult | None
    input_sha256: Digest

    @model_validator(mode="after")
    def _scope_size(self) -> Self:
        if self.counts.reported_cash_added > self.source.population_count:
            raise ValueError("discovery coverage exceeds its compared population")
        return self


def compare_discovery_method(fixed: DiscoveryMethodInput) -> DiscoveryMethodComparison:
    """Count changes in research coverage; never derive suitability or return."""
    added = tuple(row for row in fixed.rows if row.reported_cash_added)
    changed = tuple(row for row in fixed.rows if row.prior_lane != row.new_lane)
    if any(
        row.new_lane not in {"alternative_financial_research", "input_review"} for row in changed
    ):
        raise ValueError("unexpected destination for the additive annual cash method")
    overlap = sum(row.nonpublic_event for row in added)
    example = fixed.research_case
    case = None
    if example is not None:
        row = next(row for row in added if row.ticker == example.ticker)
        case = DiscoveryMethodCaseResult(
            ticker=example.ticker,
            company_name=example.company_name,
            reported=ReportedAnnualCashView.model_validate(
                example.reported.model_dump(exclude={"financial_payload_sha256"})
            ),
            interpretation=example.interpretation,
            prior_lane=row.prior_lane,
            new_lane=row.new_lane,
            prior_finance_paths_absent=not row.prior_financial_paths,
        )
    return DiscoveryMethodComparison(
        source=DiscoveryMethodViewScope(
            market=fixed.source.market,
            as_of=fixed.source.as_of,
            population_count=fixed.source.population_count,
            before_method="opportunity-discovery-v3",
            after_method="opportunity-discovery-v4",
            before_published_at=fixed.source.before.published_at,
            after_published_at=fixed.source.after.published_at,
        ),
        counts=DiscoveryMethodCounts(
            reported_cash_added=len(added),
            ordinary_added=len(added) - overlap,
            nonpublic_event_overlap=overlap,
            prior_finance_paths_absent=sum(not row.prior_financial_paths for row in added),
            lane_changed=len(changed),
            changed_to_research=sum(
                row.new_lane == "alternative_financial_research" for row in changed
            ),
            changed_to_input_review=sum(row.new_lane == "input_review" for row in changed),
        ),
        research_case=case,
        input_sha256=_digest(fixed.model_dump(mode="json")),
    )

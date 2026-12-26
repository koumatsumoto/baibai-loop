"""The typed public projection used by the opportunity writer and Web contract."""

from datetime import date, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, field_serializer

from baibai_engine.primitives.perspectives import PerspectiveModel
from baibai_engine.primitives.stocks import PrimaryUSVenue


class OpportunityEvidence(BaseModel):
    label: str
    public_url: str | None = None


class OpportunityScenario(BaseModel):
    label: str
    terminal_value: str
    distributions: str
    probability: str | None = None
    profit_per_share: str
    return_fraction: str
    price_return_fraction: str = Field(
        description="同じ基準価格と期末価格の配当抜き累計収益率（現地通貨、税・売買費用前）。"
    )


class OpportunityModelAssessment(BaseModel):
    model_id: PerspectiveModel
    strength: Literal[-2, -1, 0, 1, 2]
    confidence: Literal["low", "medium", "high"]
    summary: str = Field(min_length=1)


class OpportunityReportContext(BaseModel):
    company_overview: str = Field(min_length=1)
    company_background: str | None = Field(
        default=None, min_length=1, exclude_if=lambda background: background is None
    )
    finance_and_growth: str = Field(min_length=1)


class OpportunityItem(BaseModel):
    assessment_id: str
    market: Literal["JP", "US"]
    ticker: str
    company_name: str | None = Field(
        default=None, min_length=1, exclude_if=lambda name: name is None
    )
    sector: str | None = Field(default=None, min_length=1, exclude_if=lambda sector: sector is None)
    share_class: str
    primary_mic: PrimaryUSVenue | None = Field(default=None, exclude_if=lambda mic: mic is None)
    currency: Literal["JPY", "USD"]
    as_of: date
    quote_date: date
    quote_price: str
    horizon_end: date
    conclusion: Literal["supported", "not_supported", "undetermined"]
    report_context: OpportunityReportContext | None = Field(
        default=None, exclude_if=lambda context: context is None
    )
    rationale: str
    countercase: str
    revisit_when: str
    evidence: list[OpportunityEvidence]
    gi_effect: str | None = None
    model_assessments: list[OpportunityModelAssessment] = Field(
        default_factory=list, exclude_if=lambda rows: not rows
    )
    scenarios: list[OpportunityScenario]
    probability_kind: Literal["subjective", "observed"] | None = None
    probability_basis: str | None = None
    expected_profit_per_share: str | None = None
    expected_return: str | None = None
    probability_of_gain: str | None = None
    current_value_per_share: str | None = None
    comparison_quote_price: str | None = None
    value_discount: str | None = None
    value_upside: str | None


class OpportunityView(BaseModel):
    schema_version: Literal[1]
    market: Literal["JP", "US"]
    status: Literal["ready", "empty"]
    generation: str
    published_at: AwareDatetime = Field(json_schema_extra={"format": "date-time"})
    items: list[OpportunityItem]

    # Publication records use the explicit UTC offset; preserve that wire spelling.
    @field_serializer("published_at", when_used="json")
    def _iso_publication_time(self, value: datetime) -> str:
        return value.isoformat()

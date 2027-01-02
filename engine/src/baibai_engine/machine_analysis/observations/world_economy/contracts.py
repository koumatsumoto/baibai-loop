"""The small, source-bound vocabulary for world economic observations."""

from __future__ import annotations

import calendar
import math
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument

AreaId = Annotated[str, Field(pattern=r"^[A-Z]{2}$")]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Text = Annotated[str, Field(min_length=1)]
Metric = Literal[
    "real_gdp_qoq",
    "real_gdp_yoy",
    "real_gdp_acceleration_pp",
    "real_exports_qoq",
    "real_exports_yoy",
    "real_imports_qoq",
    "real_imports_yoy",
    "real_household_consumption_qoq",
    "real_household_consumption_yoy",
    "headline_cpi_yoy",
    "policy_rate",
    "policy_rate_change_bp",
    "industrial_production_yoy",
    "manufacturing_production_yoy",
    "retail_trade_volume_yoy",
    "pmi_manufacturing",
    "pmi_services",
]
Frequency = Literal["quarterly", "monthly", "daily"]
Unit = Literal["percent", "percentage_point", "basis_point", "index"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class WorldReceipt(_Record):
    """The exact retained original, not a reconstructed vintage or a new receipt."""

    source_id: Text
    request_key: Text
    source_url: Text
    body_sha256: Digest
    received_at: AwareDatetime
    released_at: AwareDatetime | None = None
    edition: str | None = None

    @field_validator("source_url")
    @classmethod
    def source_link(cls, value: str) -> str:
        link = urlsplit(value)
        if (
            link.scheme != "https"
            or not link.hostname
            or link.username is not None
            or link.password is not None
            or any(
                character.isspace() or ord(character) < 32 or ord(character) == 127
                for character in value
            )
        ):
            raise ValueError("world source URL must identify an HTTPS source")
        return value

    @model_validator(mode="after")
    def chronology(self) -> Self:
        if self.released_at is not None and self.released_at > self.received_at:
            raise ValueError("source release is later than its actual receipt")
        return self

    @classmethod
    def from_document(
        cls,
        document: SourceDocument,
        *,
        released_at: datetime | None = None,
        edition: str | None = None,
    ) -> Self:
        return cls(
            source_id=document.source_id,
            request_key=document.request_key,
            source_url=document.source_url,
            body_sha256=sha256(document.payload).hexdigest(),
            received_at=document.fetched_at,
            released_at=released_at,
            edition=edition,
        )


def quarter_start(day: date) -> date:
    return day.replace(month=(day.month - 1) // 3 * 3 + 1, day=1)


def quarter_end(day: date) -> date:
    month = quarter_start(day).month + 2
    return date(day.year, month, calendar.monthrange(day.year, month)[1])


def _period(start: date, end: date, frequency: Frequency) -> None:
    if frequency == "quarterly":
        valid = start == quarter_start(start) and end == quarter_end(start)
    elif frequency == "monthly":
        valid = start.day == 1 and end == start.replace(
            day=calendar.monthrange(start.year, start.month)[1]
        )
    else:
        valid = start == end
    if not valid:
        raise ValueError("observation requires its exact inclusive period")


class WorldObservation(_Record):
    """An actual measure on its own definition. No score or national ranking."""

    area_id: AreaId
    metric: Metric
    period_start: date
    period_end: date
    frequency: Frequency
    unit: Unit
    value: float | None
    upper_value: float | None = None
    status: Literal["observed", "missing", "not_supported", "withdrawn"]
    definition: Text
    receipt: WorldReceipt | None = None

    @model_validator(mode="after")
    def measure(self) -> Self:
        _period(self.period_start, self.period_end, self.frequency)
        if (self.value is not None) != (self.status == "observed") or (
            self.status == "observed" and self.receipt is None
        ):
            raise ValueError("observed value requires its receipt; missing is not zero")
        if self.upper_value is not None and (
            self.metric != "policy_rate" or self.value is None or self.upper_value < self.value
        ):
            raise ValueError("only a reported policy rate range has an upper value")
        if (
            self.metric
            in (
                "real_gdp_qoq",
                "real_gdp_yoy",
                "real_exports_qoq",
                "real_exports_yoy",
                "real_imports_qoq",
                "real_imports_yoy",
                "real_household_consumption_qoq",
                "real_household_consumption_yoy",
                "headline_cpi_yoy",
                "industrial_production_yoy",
                "manufacturing_production_yoy",
                "retail_trade_volume_yoy",
                "policy_rate",
            )
            and self.unit != "percent"
        ):
            raise ValueError("rate observation unit differs from its metric")
        if (
            self.metric
            in (
                "industrial_production_yoy",
                "manufacturing_production_yoy",
                "retail_trade_volume_yoy",
            )
            and self.frequency != "monthly"
        ):
            raise ValueError("volume change requires a calendar month")
        if self.metric.startswith("real_gdp_") and self.frequency != "quarterly":
            raise ValueError("GDP comparison requires a common calendar quarter")
        if (
            self.metric.startswith(("real_exports_", "real_imports_"))
            and self.frequency != "quarterly"
        ):
            raise ValueError("real trade comparison requires a common calendar quarter")
        if self.metric.startswith("real_household_consumption_") and self.frequency != "quarterly":
            raise ValueError("real household consumption requires a common calendar quarter")
        if self.metric == "real_gdp_acceleration_pp" and self.unit != "percentage_point":
            raise ValueError("GDP acceleration is a percentage-point difference")
        if self.metric == "policy_rate_change_bp" and self.unit != "basis_point":
            raise ValueError("policy rate change is measured in basis points")
        if self.metric.startswith("pmi_") and self.unit != "index":
            raise ValueError("PMI is an index, not a growth percentage")
        return self


class WorldCapitalFlow(_Record):
    """Quarterly financial transactions in full currency units, never IIP stocks."""

    area_id: AreaId
    period_start: date
    period_end: date
    category: Literal["direct", "portfolio", "other"]
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    assets: float | None = None
    liabilities: float | None = None
    net_inflow: float | None
    reported_net: float | None = None
    reported_net_basis: Literal["liabilities_minus_assets", "assets_minus_liabilities"] | None = (
        None
    )
    net_reconciliation: Literal["inconsistent_reported_net"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    definition: Text
    receipt: WorldReceipt

    @model_validator(mode="after")
    def sign_convention(self) -> Self:
        _period(self.period_start, self.period_end, "quarterly")
        if (self.reported_net is None) != (self.reported_net_basis is None):
            raise ValueError("a reported net must retain its original sign convention")
        if self.net_reconciliation is not None:
            # Source-specific reported precision determines inconsistency before
            # native decimal values are converted to this public wire type.
            if (
                self.assets is None
                or self.liabilities is None
                or self.reported_net is None
                or self.reported_net_basis is None
                or self.net_inflow is not None
            ):
                raise ValueError(
                    "inconsistent reported net must retain all raw amounts, no usable inflow"
                )
            return self
        expected = None
        if self.assets is not None and self.liabilities is not None:
            expected = self.liabilities - self.assets
        elif self.reported_net is not None:
            expected = (
                self.reported_net
                if self.reported_net_basis == "liabilities_minus_assets"
                else -self.reported_net
            )
        if (self.net_inflow is None) != (expected is None) or (
            self.net_inflow is not None
            and expected is not None
            and not math.isclose(self.net_inflow, expected, rel_tol=1e-12, abs_tol=1e-6)
        ):
            raise ValueError(
                "net inflow is the actual liabilities minus assets or oriented reported net"
            )
        return self


class WorldTradeObservation(_Record):
    """One official monthly principal-commodity trade observation, not company sales."""

    reporter_area_id: Literal["JP"]
    partner_code: Literal["WORLD", "US", "CN", "KR", "EU", "ASIA", "ASEAN", "MIDDLE_EAST"]
    partner_label: Text
    partner_kind: Literal["country", "aggregate"]
    direction: Literal["export", "import"]
    commodity_id: Text
    commodity_label: Text
    period_start: date
    period_end: date
    published_on: date
    edition_status: Literal["detailed", "provisional", "fixed", "revised"]
    value_basis: Literal["FOB", "CIF"]
    value_million_jpy: Annotated[int, Field(strict=True, ge=0)] | None
    quantity: Annotated[int, Field(strict=True, ge=0)] | None
    quantity_unit: Text | None
    value_yoy_percent: Annotated[float, Field(ge=-100)] | None
    quantity_yoy_percent: Annotated[float, Field(ge=-100)] | None
    definition: Text
    receipt: WorldReceipt

    @model_validator(mode="after")
    def source_dimensions(self) -> Self:
        _period(self.period_start, self.period_end, "monthly")
        if self.published_on < self.period_end:
            raise ValueError("trade publication is earlier than its completed month")
        if (self.partner_kind == "country") != (self.partner_code in {"US", "CN", "KR"}):
            raise ValueError("trade partner kind differs from the source geography")
        if self.value_basis != ("FOB" if self.direction == "export" else "CIF"):
            raise ValueError("trade valuation must preserve its export or import basis")
        if self.quantity is not None and self.quantity_unit is None:
            raise ValueError("trade quantity requires its reported unit")
        if (self.value_yoy_percent is not None and self.value_million_jpy is None) or (
            self.quantity_yoy_percent is not None and self.quantity is None
        ):
            raise ValueError("trade year-on-year change requires its reported operand")
        return self


class WorldTradeIndex(_Record):
    """Published monthly trade index series, not a product unit price or nominal amount."""

    reporter_area_id: Literal["JP"]
    partner_code: Literal["WORLD", "US", "CN", "EU", "ASIA"]
    partner_label: Text
    partner_kind: Literal["country", "aggregate"]
    direction: Literal["export", "import"]
    period_start: date
    period_end: date
    published_on: date
    base_year: Literal[2020]
    observation_status: Literal["reported", "provisional"]
    value_index: Annotated[float, Field(ge=0)] | None
    quantity_index: Annotated[float, Field(ge=0)] | None
    price_index: Annotated[float, Field(ge=0)] | None
    value_yoy_percent: Annotated[float, Field(ge=-100)] | None
    quantity_yoy_percent: Annotated[float, Field(ge=-100)] | None
    price_yoy_percent: Annotated[float, Field(ge=-100)] | None
    definition: Text
    receipt: WorldReceipt

    @model_validator(mode="after")
    def source_dimensions(self) -> Self:
        _period(self.period_start, self.period_end, "monthly")
        if self.published_on < self.period_end:
            raise ValueError("trade index publication is earlier than its completed month")
        if (self.partner_kind == "country") != (self.partner_code in {"US", "CN"}):
            raise ValueError("trade index geography differs from its reported partner kind")
        if any(
            level is None and change is not None
            for level, change in (
                (self.value_index, self.value_yoy_percent),
                (self.quantity_index, self.quantity_yoy_percent),
                (self.price_index, self.price_yoy_percent),
            )
        ):
            raise ValueError("trade index year-on-year change requires its reported level")
        return self


class WorldTicObservation(_Record):
    """One official monthly US TIC line, not a quarterly BOP flow or a holding."""

    reporter_area_id: Literal["US"]
    series_id: Text
    source_label: Text
    source_line: Annotated[int, Field(gt=0)]
    measure: Literal[
        "securities_transaction",
        "other_acquisition_adjustment",
        "adjusted_acquisition",
        "custody_liability_change",
        "bank_liability_change",
        "mixed_portfolio_inflow",
    ]
    sector: Literal["total", "private", "official"]
    basis: Literal[
        "foreign_net_us_acquisition",
        "us_net_foreign_sales",
        "net_long_term_inflow",
        "foreign_liability_increase",
        "bank_net_liability_increase",
        "net_dollar_portfolio_inflow",
    ]
    period_start: date
    period_end: date
    published_on: date
    value_usd_billion: float
    definition: Text
    receipt: WorldReceipt

    @model_validator(mode="after")
    def source_dimensions(self) -> Self:
        _period(self.period_start, self.period_end, "monthly")
        if self.published_on < self.period_end:
            raise ValueError("TIC release is earlier than its completed month")
        bases = {
            "securities_transaction": {
                "foreign_net_us_acquisition",
                "us_net_foreign_sales",
                "net_long_term_inflow",
            },
            "other_acquisition_adjustment": {"net_long_term_inflow"},
            "adjusted_acquisition": {"net_long_term_inflow"},
            "custody_liability_change": {"foreign_liability_increase"},
            "bank_liability_change": {"bank_net_liability_increase"},
            "mixed_portfolio_inflow": {"net_dollar_portfolio_inflow"},
        }
        if self.basis not in bases[self.measure]:
            raise ValueError("TIC direction basis differs from the reported measure")
        return self


class WorldPolicyFact(_Record):
    label: Text
    value: float
    unit: Text
    meaning: Literal["upper_limit", "paid", "approved", "actual", "target", "statutory_rate"]


class WorldPolicyEvent(_Record):
    """One source's stated policy event, not an inferred implementation outcome."""

    event_id: Text
    area_id: AreaId
    title: Text
    status: Literal["announced", "effective", "expired", "implementation_reported"]
    published_on: date
    effective_from: date | None = None
    effective_through: date | None = None
    sector: Text
    scope: Text
    facts: tuple[WorldPolicyFact, ...] = ()
    receipt: WorldReceipt
    next_research: str | None = None

    @model_validator(mode="after")
    def interval(self) -> Self:
        if (
            self.effective_from is not None
            and self.effective_through is not None
            and self.effective_through < self.effective_from
        ):
            raise ValueError("policy effective interval is reversed")
        return self


class WorldArea(_Record):
    area_id: AreaId
    name: Text
    kind: Literal["country", "aggregate"]
    # Only members displayed in the current profile, not the complete currency union.
    member_area_ids: tuple[AreaId, ...] = ()


def previous_quarter(start: date) -> date:
    return quarter_start(start - timedelta(days=1))

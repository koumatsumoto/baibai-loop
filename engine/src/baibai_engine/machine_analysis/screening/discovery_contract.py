"""全普通株の保存探索索引。観測の違いを投資判断にしない。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Annotated, Final, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt, TypeAdapter, with_config

from baibai_engine.machine_analysis.models.market_context.listed_successor_plan import (
    ListedSuccessorPlan,
)
from baibai_engine.machine_analysis.models.market_context.listing_exit_designation import (
    ListingExitDesignation,
    SpecialCautionDesignation,
)
from baibai_engine.machine_analysis.models.market_context.nonpublic_event import NonpublicEvent

if TYPE_CHECKING:
    from baibai_engine.machine_analysis.generation.contracts import GenerationMetadata

DISCOVERY_METHOD: Final = "opportunity-discovery-v6"
REPORTED_CASH_GENERATION: Final = "reported_cash_generation"
REPORTED_ANNUAL_SALES_UNAVAILABLE: Final = "reported_annual_sales_unavailable"


class DiscoveryPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    method: Literal["opportunity-discovery-v6"] = DISCOVERY_METHOD


_OBSERVATION = ConfigDict(strict=True, allow_inf_nan=False)
type ObservedNumber = StrictInt | Annotated[float, Field(strict=True, allow_inf_nan=False)]
type EventCount = Annotated[int, Field(strict=True, ge=0)]


@with_config(_OBSERVATION)
class MatchedPaths(TypedDict):
    financial: list[str]
    growth: list[str]


@with_config(_OBSERVATION)
class EconomicCoordinate(TypedDict):
    path_id: str
    variant: str
    price_group: str
    business_group: str
    price_value: ObservedNumber | None
    business_value: ObservedNumber | None
    business_value_reason: NotRequired[
        Literal[
            "cash_margin_scope_unconfirmed_discontinued_operations",
            "reported_annual_sales_unavailable",
        ]
    ]


@with_config(_OBSERVATION)
class CapitalActionCounts(TypedDict):
    observations: EventCount | None
    share_basis_adjustments: EventCount | None


@with_config(_OBSERVATION)
class BookEquity(TypedDict, total=False):
    amount_yen: ObservedNumber | None
    method: str | None
    measurement_date: str | None
    statement_basis: str | None
    disclosed_at: str | None


@with_config(_OBSERVATION)
class DiscoveryRow(TypedDict):
    ticker: str
    models_recorded: bool
    name: str | None
    sector: str | None
    screening_lane: str
    technical_state: str
    financial_state: str
    matched_paths: MatchedPaths
    missing: list[str]
    coordinates: list[EconomicCoordinate]
    book_equity: BookEquity | None
    capital_action: CapitalActionCounts | None
    price: ObservedNumber | None
    price_date: str | None
    expected_price_date: str | None
    basis: str | None
    price_ready: bool
    # Omission is no positive saved evidence (not proof that a TOB is absent).
    nonpublic_event: NotRequired[NonpublicEvent]
    listing_exit_designation: NotRequired[ListingExitDesignation]
    special_caution_designation: NotRequired[SpecialCautionDesignation]
    listed_successor_plan: NotRequired[ListedSuccessorPlan]


@dataclass(frozen=True, slots=True)
class DiscoveryIndexRead:
    status: Literal["no_publication", "noncurrent_index", "indexed"]
    selection_id: str | None = None
    generation_id: str | None = None
    as_of: date | None = None
    evaluation_time: datetime | None = None
    published_at: datetime | None = None
    rows: tuple[DiscoveryRow, ...] = ()
    universe_tickers: tuple[str, ...] = ()

    def listing_dates(self) -> dict[str, tuple[str | None, str | None, str | None]]:
        """参照日照合用。財務モデルの株価を差し替えない。"""
        return {
            r["ticker"]: (r["sector"], r["price_date"], r["expected_price_date"]) for r in self.rows
        }


@dataclass(frozen=True, slots=True)
class DiscoverySelection:
    policy: DiscoveryPolicy
    rows: tuple[DiscoveryRow, ...]
    summary: dict[str, JsonValue]

    @property
    def tickers(self) -> tuple[str, ...]:
        """旧レーン外・未観測も探索母集団。順位・買い適格集合ではない。"""
        return tuple(row["ticker"] for row in self.rows)


def discovery_publication_id(generation_id: str) -> str:
    return f"selection-{generation_id}-{DISCOVERY_METHOD}"


_ROW_CODEC = TypeAdapter(tuple[DiscoveryRow, ...])


def require_publishable_rows(result: DiscoverySelection) -> None:
    # TypedDict values can change between projection and publication.
    _ROW_CODEC.validate_python(result.rows, strict=True)


def require_discovery_stock_plan(
    metadata: GenerationMetadata, universe_tickers: tuple[str, ...]
) -> None:
    plan = metadata.subject_plan
    if set(universe_tickers) != {
        ticker for ticker, definition in plan.items() if definition.scope == "stock"
    }:
        raise ValueError("discovery universe differs from the saved stock plan")

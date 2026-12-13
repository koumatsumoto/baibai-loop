"""保存した候補政策の結果と、根拠にした生成世代。投資採否ではない。"""

from dataclasses import dataclass
from typing import Annotated, Final, Literal, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    field_validator,
    model_validator,
)

from baibai_engine.data_collection.providers.alpaca import is_alpaca_symbol
from baibai_engine.machine_analysis.generation.contracts import GenerationMarket
from baibai_engine.machine_analysis.screening.discovery_contract import (
    DiscoverySelection as DiscoverySelection,
)
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.policies.financial_growth import GrowthDiscovery
from baibai_engine.machine_analysis.screening.policies.us_financial_discovery import (
    RecoveryInputGap,
    USOperatingRecovery,
    admits_financial_research,
)
from baibai_engine.primitives.stocks import PrimaryUSVenue

US_TECHNICAL_METHOD: Final = "us-technical-discovery-v1"


class USTechnicalPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    method: Literal["us-technical-discovery-v1"] = US_TECHNICAL_METHOD


US_MULTI_PATH_METHOD: Final = "us-multi-path-discovery-v1"


class USMultiPathPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    method: Literal["us-multi-path-discovery-v1"] = US_MULTI_PATH_METHOD


class USFinancialSelection(BaseModel):
    """Persist policy output separately from the observed SEC evidence in Generation."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    growth: GrowthDiscovery
    operating_recovery: USOperatingRecovery | None
    common_stock: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    recovery_input_gap: RecoveryInputGap | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def admits_research(self) -> bool:
        return self.common_stock is not False and admits_financial_research(
            self.growth, self.operating_recovery
        )


class USSelectionRow(BaseModel):
    """Technical screen for one current Alpaca target, not trade eligibility."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    instrument_id: Annotated[
        str, Field(pattern=r"^us:alpaca:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    ]
    primary_mic: PrimaryUSVenue
    symbol: str
    technical_state: Literal["matched", "not_matched", "unavailable"]
    price_ready: bool
    missing_current: bool
    financial: USFinancialSelection | None = Field(default=None, exclude_if=lambda x: x is None)

    @property
    def financial_input_unresolved(self) -> bool:
        return self.financial is not None and (
            self.financial.growth.state == "input_unresolved"
            or self.financial.recovery_input_gap is not None
        )

    @property
    def financial_candidate(self) -> bool:
        return self.financial is not None and self.financial.admits_research

    @property
    def admits_research(self) -> bool:
        # Keep the measured technical state even when a proved non-common class is excluded.
        if self.technical_state == "matched":
            return self.financial is None or self.financial.common_stock is not False
        return self.financial_candidate

    @field_validator("symbol")
    @classmethod
    def canonical_symbol(cls, value: str) -> str:
        if not is_alpaca_symbol(value):
            raise ValueError("US selection requires the exact Alpaca symbol")
        return value

    @model_validator(mode="after")
    def observation_state(self) -> Self:
        if self.missing_current and self.price_ready:
            raise ValueError("US selection cannot mark a missing price as ready")
        if not self.price_ready and self.technical_state != "unavailable":
            raise ValueError("US technical selection requires a current observed price")
        return self


@dataclass(frozen=True, slots=True)
class USDiscoverySelection:
    policy: USTechnicalPolicy | USMultiPathPolicy
    rows: tuple[USSelectionRow, ...]

    @property
    def includes_financial_screening(self) -> bool:
        return isinstance(self.policy, USMultiPathPolicy)

    @property
    def tickers(self) -> tuple[str, ...]:
        return tuple(row.instrument_id for row in self.rows if row.admits_research)


type ScreeningResult = DiscoverySelection | USDiscoverySelection


def us_technical_publication_id(generation_id: str) -> str:
    return f"selection-{generation_id}-{US_TECHNICAL_METHOD}"


@dataclass(frozen=True, slots=True)
class ScreeningSelection[Result: ScreeningResult = ScreeningResult]:
    generation_id: str
    universe_tickers: tuple[str, ...]
    result: Result
    # 集計しない政策では、欠測を0件として渡さない。
    price_inputs: Annotated[
        dict[str, JsonValue] | None, Field(exclude_if=lambda value: value is None)
    ] = None


JP_DISCOVERY_CODEC: Final = TypeAdapter(ScreeningSelection[DiscoverySelection])

# 保存世代の市場と本文の型は、入出力の境界で突き合わせる。
SELECTION_CODECS: Final[dict[GenerationMarket, TypeAdapter[ScreeningSelection]]] = {
    "JP": cast("TypeAdapter[ScreeningSelection]", JP_DISCOVERY_CODEC),
    "US": TypeAdapter(ScreeningSelection[USDiscoverySelection]),
}


def validate_selection_generation(
    selection: ScreeningSelection, *, generation_id: str, market: GenerationMarket | None
) -> None:
    if selection.generation_id != generation_id:
        raise ValueError("screening selection differs from the chosen generation")
    us = isinstance(selection.result, USDiscoverySelection)
    if market is not None and us != (market == "US"):
        raise ValueError("screening selection differs from the generation market")


def validate_selection_source(
    selection: ScreeningSelection,
    *,
    selection_id: str,
    generation_id: str,
    market: GenerationMarket | None = None,
) -> None:
    validate_selection_generation(selection, generation_id=generation_id, market=market)
    result = selection.result
    us_id = us_technical_publication_id(generation_id)
    multi_id = f"selection-{generation_id}-{US_MULTI_PATH_METHOD}"
    if isinstance(result, USDiscoverySelection):
        multi = result.includes_financial_screening
        if any((r.financial is not None) != multi for r in result.rows):
            raise ValueError("financial screening rows differ from the saved US policy")
        if selection_id != (multi_id if multi else us_id):
            raise ValueError("US technical selection identity differs from its policy")
        instruments = tuple(row.instrument_id for row in result.rows)
        if (
            not instruments
            or instruments != selection.universe_tickers
            or len(set(instruments)) != len(instruments)
            or len({(row.primary_mic, row.symbol) for row in result.rows}) != len(instruments)
        ):
            raise ValueError("US technical selection differs from the exact listing universe")
        return
    if selection_id in {us_id, multi_id}:
        raise ValueError("US technical selection identity differs from its format")
    if selection_id != discovery_publication_id(generation_id):
        raise ValueError("discovery publication identity differs from its policy")
    tickers = result.tickers
    if tickers != selection.universe_tickers or len(set(tickers)) != len(tickers):
        raise ValueError("discovery result differs from the exact stock universe")

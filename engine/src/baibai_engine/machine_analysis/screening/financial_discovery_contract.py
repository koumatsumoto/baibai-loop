"""Stored financial discovery result types, independent of policy evaluation."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal


@dataclass(frozen=True, slots=True)
class GrowthDiscovery:
    state: Literal["research_candidate", "input_unresolved", "not_selected"]
    matched_paths: tuple[str, ...]
    missing: tuple[str, ...]


type RecoveryInputGap = Literal["issuer_capitalization_unverified"]


@dataclass(frozen=True, slots=True)
class USOperatingRecovery:
    """Observed business improvement, not a price coordinate or a valuation."""

    operating_income_improvement_usd: Decimal
    operating_margin_improvement: Decimal


@dataclass(frozen=True, slots=True)
class USFinancialDiscovery:
    growth: GrowthDiscovery
    operating_recovery: USOperatingRecovery | None = None
    recovery_input_gap: RecoveryInputGap | None = None

    @property
    def admits_research(self) -> bool:
        return admits_financial_research(self.growth, self.operating_recovery)


def admits_financial_research(
    growth: GrowthDiscovery, operating_recovery: USOperatingRecovery | None
) -> bool:
    return growth.state == "research_candidate" or operating_recovery is not None

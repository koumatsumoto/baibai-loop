"""Code-owned portfolio policy thresholds used by validators."""

from __future__ import annotations

from typing import TypedDict


class CashManagementPolicy(TypedDict):
    dry_powder_warning_pct: float
    override_max_days: int


class RiskBudgetPolicy(TypedDict):
    max_ticker_concentration_pct: float
    max_sector_concentration_pct: float
    max_common_factor_concentration_pct: float


class OrderConstraints(TypedDict):
    board_lot: int


class ValuationPolicy(TypedDict):
    market_price_max_age_days: int


class PolicyConfig(TypedDict):
    cash_management: CashManagementPolicy
    risk_budget: RiskBudgetPolicy
    order_constraints: OrderConstraints
    valuation: ValuationPolicy


# 資金配分は本人が決めるため、残高や集中度の警告は銘柄の選定・割安評価に使わない。
PORTFOLIO_POLICY: PolicyConfig = {
    "cash_management": {
        "dry_powder_warning_pct": 20.0,
        "override_max_days": 31,
    },
    "risk_budget": {
        "max_ticker_concentration_pct": 10.0,
        "max_sector_concentration_pct": 40.0,
        "max_common_factor_concentration_pct": 35.0,
    },
    "order_constraints": {"board_lot": 100},
    "valuation": {
        "market_price_max_age_days": 7,
    },
}

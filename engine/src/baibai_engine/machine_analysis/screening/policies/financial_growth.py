"""保存した成長の観測から、通常探索で使う二つの調査経路を区別する。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Literal

from pydantic import JsonValue

from baibai_engine.machine_analysis.models.company_growth.models import (
    FINANCIAL_SECTOR_INAPPLICABLE,
    Metric,
    Observation,
)
from baibai_engine.machine_analysis.models.company_growth.reading import (
    CompanyGrowthReader,
    metric_value,
    same_comparison_endpoints,
)


@dataclass(frozen=True, slots=True)
class GrowthDiscovery:
    state: Literal["research_candidate", "input_unresolved", "not_selected"]
    matched_paths: tuple[str, ...]
    missing: tuple[str, ...]


type GrowthCheck = Literal["met", "not_met", "missing", "not_applicable"]
_ROUTES = {
    "profit_growth": (
        "net_assets_observed",
        "positive_annual_operating_profit",
        "positive_quarter_operating_profit",
        "quarter_sales_increase",
        "quarter_operating_profit_increase",
        "balance_quarter_basis",
        "annual_quarter_basis",
        "growth_comparison_interval",
        "full_fy_without_newer_income_reversal",
    ),
    "operating_recovery": (
        "positive_net_assets",
        "quarter_operating_profit_observed",
        "quarter_operating_margin_observed",
        "quarter_operating_profit_increase",
        "quarter_operating_margin_increase",
        "balance_quarter_basis",
        "recovery_comparison_interval",
    ),
}


def read_growth_discovery(
    ticker: str, growth: dict[str, JsonValue] | None, *, as_of: date
) -> tuple[GrowthDiscovery, CompanyGrowthReader]:
    # 保存した選抜の読取りには、選抜を作るための価格・財務の計算は不要。
    from baibai_engine.machine_analysis.screening.policies.economic_path_inputs import (
        _can_use_full_fy,
        _change,
        has_disclosed_income_reversal,
        read_policy_growth,
    )

    # F/G share the source's exact saved keys. An unrelated old operand is not a
    # normal discovery input; explicit full-company reads retain their own contract.
    reader = read_policy_growth(growth)
    if reader.model is not None and reader.model.ticker != ticker:
        raise ValueError("growth payload belongs to a different subject")
    anchor = reader.latest_period
    latest_ttm = reader.observation(anchor, "annual_ttm")
    full_fy = reader.latest_full_fy
    uses_fy = _can_use_full_fy(anchor, latest_ttm, full_fy)
    annual = full_fy if uses_fy else latest_ttm
    quarter = reader.observation(anchor, "quarter")
    reported = reader.observation(anchor, "reported")
    balance = reader.observation(anchor, "balance")
    sales = _change(reader, quarter, "sales")
    profit = _change(reader, quarter, "operating_profit")
    margin = _change(reader, quarter, "operating_margin")
    margin_observed = _metric_check(quarter, "operating_margin", positive=False)
    # 当期に非該当なら、前年の利益率を取得しても比較には使えない。
    margin_change = _change_check(margin)
    if margin_observed == "not_applicable" or (
        margin_observed == "met"
        and margin_change == "missing"
        and _prior_nonpositive_sales(reader, quarter, as_of=as_of)
    ):
        margin_change = "not_applicable"
    adverse = uses_fy and has_disclosed_income_reversal(quarter, reported, as_of=as_of)
    checks: dict[str, GrowthCheck] = {
        "positive_net_assets": _metric_check(balance, "net_assets"),
        "positive_annual_operating_profit": _metric_check(
            annual, "operating_profit", disclosed_by=as_of if uses_fy else None
        ),
        "positive_quarter_operating_profit": _metric_check(quarter, "operating_profit"),
        "quarter_sales_increase": _change_check(sales),
        "quarter_operating_profit_increase": _change_check(profit),
        "quarter_operating_margin_increase": margin_change,
        "quarter_operating_profit_observed": _metric_check(
            quarter, "operating_profit", positive=False
        ),
        "quarter_operating_margin_observed": margin_observed,
        "balance_quarter_basis": _basis_check(balance, quarter, same_end=True),
        "annual_quarter_basis": _basis_check(annual, quarter, same_end=not uses_fy),
        "growth_comparison_interval": _interval_check(
            sales, profit, cohort_bound=reader.cohort_bound
        ),
        "recovery_comparison_interval": _interval_check(
            profit, margin, cohort_bound=reader.cohort_bound
        ),
        "full_fy_without_newer_income_reversal": "not_met" if adverse else "met",
    }
    return growth_discovery_from_checks(checks), reader


def growth_discovery_from_checks(checks: Mapping[str, GrowthCheck]) -> GrowthDiscovery:
    """Keep the two routes and missing-input semantics common across markets."""
    # 増益の比較で純資産は分母ではない。負の実額も、未観測とは区別する。
    equity = checks["positive_net_assets"]
    route_checks = dict(checks)
    route_checks["net_assets_observed"] = "met" if equity in {"met", "not_met"} else equity
    states = {route: {route_checks[name] for name in names} for route, names in _ROUTES.items()}
    matched = tuple(route for route, values in states.items() if values == {"met"})
    if matched:
        return GrowthDiscovery("research_candidate", matched, ())
    # 非該当の条件は、追加の入力を取得しても成立しない。
    if all("not_met" in values or "not_applicable" in values for values in states.values()):
        return GrowthDiscovery("not_selected", (), ())
    # In an unresolved company, an input can be missing even on the other,
    # already-failed route. A sector N/A is not a failed data acquisition.
    missing = tuple(sorted(name for name, state in checks.items() if state == "missing"))
    return GrowthDiscovery("input_unresolved", (), missing)


def _prior_nonpositive_sales(
    reader: CompanyGrowthReader, quarter: Observation | None, *, as_of: date
) -> bool:
    # 既知の0以下は前年にも適用するが、当期の未観測まで解決したとはしない。
    if not reader.cohort_bound or quarter is None or quarter.period_end > as_of:
        return False
    current_margin = metric_value(quarter, "operating_margin", disclosed_by=as_of)
    if current_margin is None:
        return False
    matches = reader.year_over_year(quarter, "operating_margin")
    if len(matches) != 1:
        return False
    change = matches[0]
    if (
        change.source_sha256 is not None
        or len(change.native_prior_cohorts or ()) != 1
        or change.reason != "operand_unavailable"
        or change.difference is not None
        or change.from_value is not None
        or change.to_value != current_margin
    ):
        return False
    priors = reader.comparison_prior(quarter, change)
    if len(priors) != 1:
        return False
    prior = priors[0]
    margin = prior.metrics.get("operating_margin")
    return (
        margin is not None
        and margin.reason == "nonpositive_sales"
        and _metric_check(prior, "operating_margin", positive=False, disclosed_by=as_of)
        == "not_applicable"
    )


def _metric_check(
    observation: Observation | None,
    metric: Metric,
    *,
    positive: bool = True,
    disclosed_by: date | None = None,
) -> GrowthCheck:
    if observation is None or observation.period_status in {
        "matching_period_not_observed",
        "accounting_periods_incomparable",
    }:
        return "missing"
    value = metric_value(observation, metric, disclosed_by=disclosed_by)
    if value is None:
        item = observation.metrics.get(metric)
        if item is None or item.value is not None:
            return "missing"
        if item.reason == FINANCIAL_SECTOR_INAPPLICABLE:
            return "not_applicable"
        # 分母の実額が0以下なら、営業利益率の取得漏れではない。
        if (
            metric == "operating_margin"
            and item.reason == "nonpositive_sales"
            and (sales := metric_value(observation, "sales", disclosed_by=disclosed_by)) is not None
            and sales <= 0
        ):
            return "not_applicable"
        return "missing"
    return "met" if not positive or value > 0 else "not_met"


def _change_check(change: dict[str, JsonValue]) -> GrowthCheck:
    value = change.get("difference")
    if not isinstance(value, (float, int)) or isinstance(value, bool):
        return (
            "not_applicable" if change.get("reason") == FINANCIAL_SECTOR_INAPPLICABLE else "missing"
        )
    # A nonpositive denominator can invalidate the rate, not the observed difference.
    return "met" if value > 0 else "not_met"


def _basis_check(
    left: Observation | None, right: Observation | None, *, same_end: bool
) -> GrowthCheck:
    aligned = (
        left is not None
        and right is not None
        and left.statement_basis in {"consolidated", "nonconsolidated"}
        and left.statement_basis == right.statement_basis
        and left.accounting_standard is not None
        and left.accounting_standard == right.accounting_standard
        and (not same_end or left.period_end == right.period_end)
    )
    return "met" if aligned else "missing"


def _interval_check(
    a: dict[str, JsonValue], b: dict[str, JsonValue], *, cohort_bound: bool
) -> GrowthCheck:
    return "met" if same_comparison_endpoints(a, b, cohort_bound=cohort_bound) else "missing"

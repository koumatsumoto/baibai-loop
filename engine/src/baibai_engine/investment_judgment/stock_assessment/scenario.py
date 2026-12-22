"""個別銘柄の一株価値と条件付きリターンを計算する。

換算は条件付き、税費用控除前、分配再投資なし。期待値や IRR ではない。
企業調査の根拠に基づく仮定は Stock Assessment で評価し、Independent Review で検証する。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

from baibai_engine.primitives.numbers import finite_decimal

FIXED_VALUE_DELAY_MONTHS = 12


class Projection(BaseModel):
    """起点の未調整価格一株に対応する分配後の残余価値と期間内累積分配。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", allow_inf_nan=False)
    terminal_value_per_share_yen: Annotated[Decimal, Field(ge=0)]
    cash_distribution_per_share_yen: Annotated[Decimal, Field(ge=0)]
    calculation: Annotated[str, Field(min_length=1, pattern=r"\S")]
    source_ids: Annotated[tuple[str, ...], Field(min_length=1)]

    @field_validator(
        "terminal_value_per_share_yen", "cash_distribution_per_share_yen", mode="before"
    )
    @classmethod
    def _number(cls, value: object) -> Decimal:
        return finite_decimal(value)

    @field_validator("source_ids", mode="before")
    @classmethod
    def _sources(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


def _horizon(months: object) -> Decimal:
    if isinstance(months, bool) or not isinstance(months, int) or months <= 0:
        raise ValueError("horizon_months must be a positive integer")
    return Decimal(months) / 12


def _positive(value: object, name: str) -> Decimal:
    number = finite_decimal(value)
    if number <= 0:
        raise ValueError(f"{name} must be positive")
    return number


@dataclass(frozen=True, slots=True)
class ReturnProjection:
    total_value_yen: Decimal
    total_return_pct: Decimal
    annualized_return_pct: Decimal


def proportional_fee_factors(entry_bps: Decimal, sale_bps: Decimal) -> tuple[Decimal, Decimal]:
    """Convert explicit buy and sale fees from basis points to amount factors."""
    if not (0 <= entry_bps < 10000 and 0 <= sale_bps < 10000):
        raise ValueError("entry and terminal sale fees must be at least 0 and below 10000 bps")
    return 1 + entry_bps / 10000, 1 - sale_bps / 10000


def _terminal_wealth(projection: Projection) -> Decimal:
    return projection.terminal_value_per_share_yen + projection.cash_distribution_per_share_yen


def project_return(
    projection: Projection, *, price_yen: Decimal, horizon_months: int
) -> ReturnProjection:
    """表示丸めをBaseとDownsideの年率比較へ持ち込まない。"""
    with localcontext() as context:
        context.prec = 50
        price = _positive(price_yen, "price_yen")
        horizon = _horizon(horizon_months)
        wealth = _terminal_wealth(projection)
        ratio = wealth / price
        return ReturnProjection(
            wealth,
            (ratio - 1) * 100,
            (ratio ** (1 / horizon) - 1) * 100 if wealth else Decimal(-100),
        )


def maximum_entry_price(
    projection: Projection, *, horizon_months: int, required_annual_return_pct: Decimal
) -> Decimal:
    """Return raw Pmax; broker tick rounding is outside valuation."""
    with localcontext() as context:
        context.prec = 50
        horizon = _horizon(horizon_months)
        rate = _positive(required_annual_return_pct, "required_annual_return_pct") / 100
        wealth = _terminal_wealth(projection)
        return wealth / (1 + rate) ** horizon


def required_total_value(
    *, price_yen: Decimal, horizon_months: int, required_annual_return_pct: Decimal
) -> Decimal:
    """Value needed at a price, using the requirement recorded in the Stock Assessment."""
    with localcontext() as context:
        context.prec = 50
        return required_value_over_years(
            price_yen=price_yen,
            years=_horizon(horizon_months),
            required_annual_return_pct=required_annual_return_pct,
        )


def required_value_over_years(
    *, price_yen: Decimal, years: Decimal, required_annual_return_pct: Decimal
) -> Decimal:
    with localcontext() as context:
        context.prec = 50
        price = _positive(price_yen, "price_yen")
        horizon = _positive(years, "years")
        rate = _positive(required_annual_return_pct, "required_annual_return_pct") / 100
        return price * (1 + rate) ** horizon


def two_case_balance(
    base: Projection,
    downside: Projection,
    *,
    price_yen: Decimal,
    horizon_months: int,
    required_annual_return_pct: Decimal,
) -> dict[str, object]:
    """同期間の二ケースだけで終価合計を混合する条件。観測確率・採否を推定しない。"""
    with localcontext() as context:
        context.prec = 50
        price = _positive(price_yen, "price_yen")
        required = required_total_value(
            price_yen=price,
            horizon_months=horizon_months,
            required_annual_return_pct=required_annual_return_pct,
        )
        base_total = _terminal_wealth(base)
        downside_total = _terminal_wealth(downside)

        def condition(target: Decimal) -> dict[str, object]:
            weight = None
            if min(base_total, downside_total) >= target:
                relation = "any_base_weight"
            elif max(base_total, downside_total) < target:
                relation = "no_base_weight"
            else:
                # ケース名だけで大小を決めず、端点の等号も保つ。年率は混合しない。
                boundary = (target - downside_total) * 100 / (base_total - downside_total)
                weight = str(boundary if boundary else Decimal(0))
                relation = (
                    "minimum_base_weight" if base_total > downside_total else "maximum_base_weight"
                )
            return {
                "comparator_total_value_yen": str(target),
                "condition": relation,
                "break_even_base_weight_pct": weight,
            }

        return {
            "scope": "base_downside_only",
            "outcome_assumption": "exactly_base_or_downside",
            "weight_basis": "algebraic_not_estimated_probability",
            "criterion": "weighted_total_value_at_least_comparator",
            "return_basis": "conditional_pretax_without_reinvestment",
            "investor_taxes_and_fees_included": False,
            "cash_basis": "constant_nominal_without_interest",
            "base_profit_loss_per_share_yen": str(base_total - price),
            "downside_profit_loss_per_share_yen": str(downside_total - price),
            "nominal_cash": condition(price),
            "required_return": condition(required),
        }


@dataclass(frozen=True, slots=True)
class ValuationConditions:
    required_total_value_yen: Decimal
    required_terminal_value_per_share_yen: Decimal
    total_value_surplus_yen: Decimal
    returns: ReturnProjection
    delayed_returns: ReturnProjection


def valuation_conditions(
    projection: Projection,
    *,
    price_yen: Decimal,
    horizon_months: int,
    required_annual_return_pct: Decimal,
) -> ValuationConditions:
    """Recorded price requirements and h+12 sensitivity with terminal/cash held fixed."""
    with localcontext() as context:
        context.prec = 50
        required = required_total_value(
            price_yen=price_yen,
            horizon_months=horizon_months,
            required_annual_return_pct=required_annual_return_pct,
        )
        returns = project_return(projection, price_yen=price_yen, horizon_months=horizon_months)
        # 価値固定の時間感応度であり、遅延による利益・資金の悪化は仮定しない。
        delayed = project_return(
            projection,
            price_yen=price_yen,
            horizon_months=horizon_months + FIXED_VALUE_DELAY_MONTHS,
        )
        return ValuationConditions(
            required,
            max(Decimal(0), required - projection.cash_distribution_per_share_yen),
            returns.total_value_yen - required,
            returns,
            delayed,
        )

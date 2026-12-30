"""同じ元手・終期で、仮の指値が成立する場合としない場合を別に計算する。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, localcontext
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from baibai_engine.investment_judgment.contracts import _date
from baibai_engine.investment_judgment.stock_assessment.scenario import (
    Projection,
    proportional_fee_factors,
    required_total_value,
    required_value_over_years,
)
from baibai_engine.primitives.dates import add_months_clamped
from baibai_engine.primitives.numbers import finite_decimal


class WaitingTerms(BaseModel):
    """作者が指定する研究上の期限、資金、単元と費用・権利。実口座ではない。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", allow_inf_nan=False)
    initial_cash_yen: Annotated[Decimal, Field(gt=0)]
    deadline: date
    fixed_terminal_date: date | None = None
    lot_size: Annotated[int, Field(gt=0)]
    partial_fill_quantity: Annotated[int, Field(gt=0)] | None = None
    entry_fee_bps: Annotated[Decimal, Field(ge=0, lt=10000)]
    terminal_sale_fee_bps: Annotated[Decimal, Field(ge=0, lt=10000)]
    base_missed_distribution_per_share_yen: Annotated[Decimal, Field(ge=0)]
    downside_missed_distribution_per_share_yen: Annotated[Decimal, Field(ge=0)]
    cash_period_return_fraction: Annotated[Decimal, Field(gt=-1)] | None = None
    cash_post_deadline_return_fraction: Annotated[Decimal, Field(gt=-1)] | None = None

    @field_validator("deadline", mode="before")
    @classmethod
    def _deadline(cls, value: object) -> date:
        return _date(value)

    @field_validator("fixed_terminal_date", mode="before")
    @classmethod
    def _fixed_terminal_date(cls, value: object) -> date | None:
        return None if value is None else _date(value)

    @field_validator(
        "initial_cash_yen",
        "entry_fee_bps",
        "terminal_sale_fee_bps",
        "base_missed_distribution_per_share_yen",
        "downside_missed_distribution_per_share_yen",
        mode="before",
    )
    @classmethod
    def _decimal(cls, value: object) -> Decimal:
        return finite_decimal(value)

    @field_validator(
        "cash_period_return_fraction", "cash_post_deadline_return_fraction", mode="before"
    )
    @classmethod
    def _optional_decimal(cls, value: object) -> Decimal | None:
        return None if value is None else finite_decimal(value)

    @model_validator(mode="after")
    def _cash_return_pair(self) -> Self:
        if (self.cash_period_return_fraction is None) != (
            self.cash_post_deadline_return_fraction is None
        ):
            raise ValueError(
                "waiting cash sensitivity requires both period and post-deadline returns"
            )
        return self


def waiting_paths(
    terms: WaitingTerms,
    *,
    reference_price: Decimal,
    reference_price_as_of: date,
    limit: Decimal,
    quantity: int | None,
    as_of: date,
    horizon_months: int,
    required_annual_return_pct: Decimal,
    base: Projection,
    downside: Projection,
) -> dict[str, object]:
    end_date = add_months_clamped(as_of, horizon_months)
    fixed = terms.fixed_terminal_date
    if fixed is not None:
        # 切上げ・切下げのいずれも許すが、別の整数月に達した終価は流用しない。
        if (
            fixed <= as_of
            or (fixed < end_date and fixed <= add_months_clamped(as_of, horizon_months - 1))
            or (fixed > end_date and fixed >= add_months_clamped(as_of, horizon_months + 1))
        ):
            raise ValueError("fixed terminal date must be within adjacent assessment month bounds")
        end_date = fixed
    if not as_of < terms.deadline <= end_date:
        boundary = "fixed terminal date" if fixed is not None else "assessment month horizon"
        raise ValueError(
            f"wait deadline must follow the valuation date and not exceed the {boundary} {end_date}"
        )
    if terms.deadline == end_date and terms.cash_post_deadline_return_fraction not in (None, 0):
        raise ValueError("cash return after a deadline at the terminal date must be zero")
    if limit >= reference_price:
        raise ValueError("waiting comparison requires a price below the reference")
    if quantity is None or quantity <= 0 or quantity % terms.lot_size:
        raise ValueError("waiting comparison requires a positive whole-lot quantity")
    partial = terms.partial_fill_quantity
    if partial is not None and (partial >= quantity or partial % terms.lot_size):
        raise ValueError("partial fill must be a smaller positive whole-lot quantity")
    with localcontext() as context:
        context.prec = 50
        cash = terms.initial_cash_yen
        days = (end_date - as_of).days
        if fixed is None:
            target_wealth = required_total_value(
                price_yen=cash,
                horizon_months=horizon_months,
                required_annual_return_pct=required_annual_return_pct,
            )
        else:
            target_wealth = required_value_over_years(
                price_yen=cash,
                years=Decimal(days) / 365,
                required_annual_return_pct=required_annual_return_pct,
            )
        entry_factor, exit_factor = proportional_fee_factors(
            terms.entry_fee_bps, terms.terminal_sale_fee_bps
        )
        now_outlay = quantity * reference_price * entry_factor
        limit_outlay = quantity * limit * entry_factor
        if limit_outlay > cash:
            raise ValueError("initial cash cannot cover the intended limit and its fee")
        now_cash = cash - now_outlay if now_outlay <= cash else None
        fills = [0, quantity] if partial is None else [0, partial, quantity]
        cases = {}
        cash_period = terms.cash_period_return_fraction
        cash_post_deadline = terms.cash_post_deadline_return_fraction
        cash_return_cases: dict[str, object] = {}
        for name, projection, missed in (
            ("base", base, terms.base_missed_distribution_per_share_yen),
            ("downside", downside, terms.downside_missed_distribution_per_share_yen),
        ):
            dist = projection.cash_distribution_per_share_yen
            if missed > dist:
                raise ValueError(f"{name} foregone distribution exceeds its total projection")
            net_sale = projection.terminal_value_per_share_yen * exit_factor
            now_wealth = None if now_cash is None else now_cash + quantity * (net_sale + dist)
            paths = []
            for count in fills:
                unspent = cash - count * limit * entry_factor
                wealth = unspent + count * (net_sale + dist - missed)
                paths.append(
                    {
                        "filled_quantity": count,
                        "cash_after_deadline_yen": str(unspent),
                        "terminal_wealth_yen": str(wealth),
                        "difference_vs_buy_now_yen": None
                        if now_wealth is None
                        else str(wealth - now_wealth),
                        "difference_vs_cash_yen": str(wealth - cash),
                    }
                )
            cases[name] = {
                "buy_now_terminal_wealth_yen": None if now_wealth is None else str(now_wealth),
                "wait_paths": paths,
            }
            if cash_period is not None and cash_post_deadline is not None:
                cash_factor = 1 + cash_period
                post_factor = 1 + cash_post_deadline
                cash_terminal = cash * cash_factor
                now_cash_terminal = (
                    None
                    if now_cash is None
                    else now_cash * cash_factor + quantity * (net_sale + dist)
                )
                cash_paths = []
                for count in fills:
                    # Every funded purchase is assumed to fill at the deadline. The
                    # foregone terminal value of the purchase outlay is its remaining
                    # cash return, not the full-period return or a second fee.
                    foregone_cash = count * limit * entry_factor * post_factor
                    after_cash = cash_terminal - foregone_cash
                    funded = after_cash >= 0
                    cash_wealth = (
                        after_cash + count * (net_sale + dist - missed) if funded else None
                    )
                    cash_paths.append(
                        {
                            "filled_quantity": count,
                            "deadline_cash_status": "sufficient" if funded else "insufficient",
                            "cash_after_deadline_yen": str(after_cash / post_factor)
                            if funded
                            else None,
                            "terminal_wealth_yen": None
                            if cash_wealth is None
                            else str(cash_wealth),
                            "difference_vs_buy_now_yen": None
                            if cash_wealth is None or now_cash_terminal is None
                            else str(cash_wealth - now_cash_terminal),
                            "difference_vs_cash_yen": None
                            if cash_wealth is None
                            else str(cash_wealth - cash_terminal),
                        }
                    )
                cash_return_cases[name] = {
                    "buy_now_terminal_wealth_yen": None
                    if now_cash_terminal is None
                    else str(now_cash_terminal),
                    "wait_paths": cash_paths,
                }
        result: dict[str, object] = {
            "scope": "hypothetical_cash_only_no_orders_or_fill_probabilities",
            "wealth_basis": "conditional_terminal_sale_plus_eligible_distributions",
            "cash_basis": "constant_nominal_without_interest_or_reinvestment",
            "taxes_spread_and_market_impact_included": False,
            "assumptions": terms.model_dump(
                mode="json",
                exclude={"cash_period_return_fraction", "cash_post_deadline_return_fraction"},
            ),
            "valuation_as_of": as_of.isoformat(),
            "terminal_date": end_date.isoformat(),
            "terminal_date_basis": (
                "assessment_month_approximation_months_over_12"
                if fixed is None
                else "author_fixed_assumption_act_365"
            ),
            "elapsed_calendar_days": days,
            "reference_price_yen": str(reference_price),
            "reference_price_as_of": reference_price_as_of.isoformat(),
            "comparison_limit_yen": str(limit),
            "intended_quantity": quantity,
            "cash_only_terminal_wealth_yen": str(cash),
            "required_annual_return_pct": str(required_annual_return_pct),
            "whole_cash_required_terminal_wealth_yen": str(target_wealth),
            "buy_now_cash_status": "sufficient" if now_cash is not None else "insufficient",
            "buy_now_unspent_cash_yen": None if now_cash is None else str(now_cash),
            "cash_outside_full_limit_set_aside_yen": str(cash - limit_outlay),
            "cases": cases,
        }
        if cash_period is not None and cash_post_deadline is not None:
            cash_terminal = cash * (1 + cash_period)
            result["cash_return_sensitivity"] = {
                "cash_basis": "cash_available_for_withdrawal_at_hypothetical_deadline",
                "hypothetical_fill_date": terms.deadline.isoformat(),
                "cash_period_return_fraction": str(cash_period),
                "cash_post_deadline_return_fraction": str(cash_post_deadline),
                "cash_only_terminal_wealth_yen": str(cash_terminal),
                "cash_available_at_deadline_yen": str(cash_terminal / (1 + cash_post_deadline)),
                "cases": cash_return_cases,
            }
        return result

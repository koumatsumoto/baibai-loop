"""Compare holding, cash, and explicitly sized replacement at a common valuation horizon."""

from decimal import Decimal, localcontext
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from baibai_engine.investment_judgment.stock_assessment.scenario import proportional_fee_factors
from baibai_engine.opportunities.model import (
    Amount,
    Nonnegative,
    Probability,
    ReviewedOpportunity,
    Scenario,
    Text,
)


class _Terms(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


FeeBps = Annotated[Nonnegative, Field(lt=10000)]
Quantity = Annotated[int, Field(strict=True, gt=0)]
CashPeriodReturn = Annotated[Amount, Field(gt=-1)]


class ConditionalDistributions(_Terms):
    holding_per_share: Nonnegative
    replacement_per_share: Nonnegative
    eligibility_basis: Text


class ScenarioPair(_Terms):
    holding_label: Text
    replacement_label: Text
    comparison_basis: Text
    conditional_distributions: ConditionalDistributions | None = None


class TaxSensitivity(_Terms):
    """Hypothetical taxes on positive gains, distributions, and cash returns."""

    holding_acquisition_basis_per_share: Nonnegative
    gain_rate_fraction: Probability
    distribution_rate_fraction: Probability
    cash_positive_return_rate_fraction: Probability | None = None


class CapitalReplacementInput(_Terms):
    holding_reviewed: Text
    replacement_reviewed: Text
    comparison_known_at: AwareDatetime
    holding_quantity: Quantity
    replacement_quantity: Quantity
    replacement_lot_size: Quantity
    additional_cash: Nonnegative
    sell_now_bps: FeeBps
    replacement_buy_bps: FeeBps
    terminal_sale_bps: FeeBps
    scenario_pairs: Annotated[tuple[ScenarioPair, ...], Field(min_length=1)]
    cash_period_return_fraction: CashPeriodReturn = Decimal(0)
    tax_sensitivity: TaxSensitivity | None = None


def _case(opportunity: ReviewedOpportunity, label: str) -> Scenario:
    cases = [case for case in opportunity.assessment.scenarios if case.label == label]
    if len(cases) != 1:
        raise ValueError(
            "each scenario label must identify exactly one case in its reviewed assessment"
        )
    return cases[0]


def _source(reviewed: ReviewedOpportunity) -> dict[str, object]:
    return {
        **reviewed.assessment.model_dump(
            mode="json",
            include={"ticker", "share_class", "as_of", "quote_date", "quote_price", "horizon_end"},
        ),
        "assessment_id": reviewed.assessment_id,
        "reviewed_at": reviewed.review.reviewed_at.isoformat(),
    }


def _gain_tax(net_sale: Decimal, basis_amount: Decimal, rate: Decimal) -> Decimal:
    return max(Decimal(0), net_sale - basis_amount) * rate


def _outcomes(
    hold_value: Decimal, replace_value: Decimal | None, cash: Decimal
) -> dict[str, str | None]:
    return {
        "holding_terminal_cash": str(hold_value),
        "holding_difference_vs_cash": str(hold_value - cash),
        "replacement_terminal_cash": str(replace_value) if replace_value is not None else None,
        "replacement_difference_vs_cash": str(replace_value - cash)
        if replace_value is not None
        else None,
        "replacement_difference_vs_holding": str(replace_value - hold_value)
        if replace_value is not None
        else None,
    }


def _comparison(
    terms: CapitalReplacementInput,
    holding: ReviewedOpportunity,
    replacement: ReviewedOpportunity,
    pairs: list[tuple[ScenarioPair, Scenario, Scenario]],
    tax: TaxSensitivity | None,
) -> dict[str, object]:
    entry, current_exit = proportional_fee_factors(terms.replacement_buy_bps, terms.sell_now_bps)
    _, terminal_exit = proportional_fee_factors(Decimal(0), terms.terminal_sale_bps)
    holding_count = terms.holding_quantity
    replacement_count = terms.replacement_quantity
    current_sale = holding.assessment.quote_price * holding_count * current_exit
    replacement_outlay = replacement.assessment.quote_price * replacement_count * entry
    gain_rate = tax.gain_rate_fraction if tax else Decimal(0)
    distribution_rate = tax.distribution_rate_fraction if tax else Decimal(0)
    holding_basis = tax.holding_acquisition_basis_per_share * holding_count if tax else Decimal(0)
    cash = terms.additional_cash + current_sale - _gain_tax(current_sale, holding_basis, gain_rate)
    remainder = cash - replacement_outlay
    affordable = remainder >= 0
    cash_return = terms.cash_period_return_fraction
    if tax is not None and cash_return > 0:
        assert tax.cash_positive_return_rate_fraction is not None
        cash_return *= 1 - tax.cash_positive_return_rate_fraction
    # Only cash already available at the comparison date earns this return.
    cash_factor = 1 + cash_return if cash_return else Decimal(1)
    cash_terminal = cash * cash_factor
    holding_cash_terminal = terms.additional_cash * cash_factor
    remainder_terminal = remainder * cash_factor if affordable else None
    rows = []
    for pair, old_case, new_case in pairs:
        old_sale = old_case.terminal_value * holding_count * terminal_exit
        new_sale = new_case.terminal_value * replacement_count * terminal_exit
        hold = holding_cash_terminal + old_sale - _gain_tax(old_sale, holding_basis, gain_rate)
        replace = (
            remainder_terminal + new_sale - _gain_tax(new_sale, replacement_outlay, gain_rate)
            if remainder_terminal is not None
            else None
        )

        row: dict[str, object] = {
            "holding_label": pair.holding_label,
            "replacement_label": pair.replacement_label,
            "d0": _outcomes(hold, replace, cash_terminal),
        }
        if (dist := pair.conditional_distributions) is not None:
            row["conditional_distributions"] = _outcomes(
                hold + dist.holding_per_share * holding_count * (1 - distribution_rate),
                replace + dist.replacement_per_share * replacement_count * (1 - distribution_rate)
                if replace is not None
                else None,
                cash_terminal,
            )
        rows.append(row)
    return {
        "cash_period_return_fraction": str(cash_return if cash_return else Decimal(0)),
        "cash_if_sold_now": str(cash),
        "cash_terminal_value": str(cash_terminal),
        "holding_additional_cash_terminal_value": str(holding_cash_terminal),
        "replacement_purchase_outlay": str(replacement_outlay),
        "replacement_cash_remaining": str(remainder) if affordable else None,
        "replacement_cash_remaining_terminal_value": str(remainder_terminal)
        if remainder_terminal is not None
        else None,
        "replacement_cash_shortfall": str(-remainder) if not affordable else None,
        "cases": rows,
    }


def calculate_capital_replacement(
    terms: CapitalReplacementInput,
    holding: ReviewedOpportunity,
    replacement: ReviewedOpportunity,
) -> dict[str, object]:
    if (
        terms.cash_period_return_fraction > 0
        and terms.tax_sensitivity is not None
        and terms.tax_sensitivity.cash_positive_return_rate_fraction is None
    ):
        raise ValueError("positive cash return requires an explicit cash tax sensitivity rate")
    old, new = holding.assessment, replacement.assessment
    if (old.market, old.currency, old.quote_date, old.horizon_end) != (
        new.market,
        new.currency,
        new.quote_date,
        new.horizon_end,
    ):
        raise ValueError("replacement requires matching market, currency, quote date and horizon")
    market_date = terms.comparison_known_at.astimezone(
        ZoneInfo("Asia/Tokyo" if old.market == "JP" else "America/New_York")
    ).date()
    if market_date >= old.horizon_end:
        raise ValueError("comparison date must precede the assessment horizon")
    if any(
        item.assessment.as_of > market_date or item.review.reviewed_at > terms.comparison_known_at
        for item in (holding, replacement)
    ):
        raise ValueError("both assessments and reviews must precede or equal the comparison cutoff")
    if (old.ticker, old.share_class) == (new.ticker, new.share_class):
        raise ValueError("replacement requires a different security")
    if terms.replacement_quantity % terms.replacement_lot_size:
        raise ValueError("replacement quantity must be a whole specified lot")
    pairs = []
    for pair in terms.scenario_pairs:
        old_case = _case(holding, pair.holding_label)
        new_case = _case(replacement, pair.replacement_label)
        if (dist := pair.conditional_distributions) is not None and (
            dist.holding_per_share > old_case.distributions
            or dist.replacement_per_share > new_case.distributions
        ):
            raise ValueError(
                "conditional distributions cannot exceed the reviewed scenario amounts"
            )
        pairs.append((pair, old_case, new_case))
    with localcontext() as arithmetic:
        arithmetic.prec = 50
        result: dict[str, object] = {
            "scope": "hypothetical_research_no_orders_or_allocations",
            "market": old.market,
            "comparison_market_date": market_date.isoformat(),
            "quote_age_calendar_days": (market_date - old.quote_date).days,
            "horizon_end": old.horizon_end.isoformat(),
            "cash_return_period_days": (old.horizon_end - market_date).days,
            "currency": old.currency,
            "share_basis": "each_reviewed_original_share",
            "cash_basis": "explicit_period_cash_return_without_distribution_reinvestment"
            if terms.cash_period_return_fraction
            else "constant_nominal_without_interest_or_reinvestment",
            "scenario_pairing": "explicit_conditions_without_joint_probability",
            "holding": _source(holding),
            "replacement": _source(replacement),
            "assumptions": terms.model_dump(
                mode="json", exclude={"holding_reviewed", "replacement_reviewed", "tax_sensitivity"}
            ),
            "pretax": _comparison(terms, holding, replacement, pairs, None),
        }
        if terms.tax_sensitivity is not None:
            result["tax_sensitivity"] = {
                "basis": "hypothetical_positive_gain_distributions_and_cash_return_no_loss_offsets"
                if terms.cash_period_return_fraction > 0
                else "hypothetical_positive_gain_and_distributions_no_loss_offsets",
                "assumptions": terms.tax_sensitivity.model_dump(mode="json"),
                **_comparison(terms, holding, replacement, pairs, terms.tax_sensitivity),
            }
    return result

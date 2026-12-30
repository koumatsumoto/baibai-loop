"""Compare holding, cash, and explicitly sized replacement at a common valuation horizon."""

from decimal import Decimal, localcontext
from typing import Annotated, Self
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from baibai_engine.investment_judgment.stock_assessment.scenario import (
    d0_yen_cash_sensitivity,
    proportional_fee_factors,
)
from baibai_engine.opportunities.model import (
    Amount,
    Nonnegative,
    Positive,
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


class HypotheticalReplacementPrices(_Terms):
    holding_sell_now_price: Positive
    replacement_buy_price: Positive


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
    hypothetical_prices: HypotheticalReplacementPrices | None = None


class HoldingDistribution(_Terms):
    holding_label: Text
    holding_per_share: Nonnegative
    eligibility_basis: Text


class HoldingCashInput(_Terms):
    """One reviewed holding compared with selling it and keeping proceeds."""

    holding_reviewed: Text
    comparison_known_at: AwareDatetime
    holding_quantity: Quantity
    additional_cash: Nonnegative
    sell_now_bps: FeeBps
    terminal_sale_bps: FeeBps
    cash_period_return_fraction: CashPeriodReturn = Decimal(0)
    conditional_distributions: tuple[HoldingDistribution, ...] = ()
    tax_sensitivity: TaxSensitivity | None = None
    hypothetical_sell_now_price: Positive | None = None
    yen_cash_period_return_fraction: CashPeriodReturn | None = None
    effective_jpy_per_usd_exit_now_ratio: Positive | None = None

    @model_validator(mode="after")
    def require_yen_cash(self) -> Self:
        if (
            self.effective_jpy_per_usd_exit_now_ratio is not None
            and self.yen_cash_period_return_fraction is None
        ):
            raise ValueError("effective JPY per USD exit/now ratio requires yen cash")
        return self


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


def _holding_outcomes(hold_value: Decimal, cash: Decimal) -> dict[str, str]:
    return {
        "holding_terminal_cash": str(hold_value),
        "holding_difference_vs_cash": str(hold_value - cash),
    }


def _outcomes(
    hold_value: Decimal, replace_value: Decimal | None, cash: Decimal
) -> dict[str, str | None]:
    return {
        **_holding_outcomes(hold_value, cash),
        "replacement_terminal_cash": str(replace_value) if replace_value is not None else None,
        "replacement_difference_vs_cash": str(replace_value - cash)
        if replace_value is not None
        else None,
        "replacement_difference_vs_holding": str(replace_value - hold_value)
        if replace_value is not None
        else None,
    }


def _holding_sale(
    quantity: int,
    price: Decimal,
    sale_factor: Decimal,
    available_cash: Decimal,
    tax: TaxSensitivity | None,
) -> Decimal:
    sale = price * quantity * sale_factor
    basis = tax.holding_acquisition_basis_per_share * quantity if tax else Decimal(0)
    gain_rate = tax.gain_rate_fraction if tax else Decimal(0)
    return available_cash + sale - _gain_tax(sale, basis, gain_rate)


def _cash_return_after_tax(rate: Decimal, tax: TaxSensitivity | None) -> Decimal:
    if tax is not None and rate > 0:
        if tax.cash_positive_return_rate_fraction is None:
            raise ValueError("positive cash return requires an explicit cash tax sensitivity rate")
        rate *= 1 - tax.cash_positive_return_rate_fraction
    return rate


def _comparison(
    terms: CapitalReplacementInput,
    pairs: list[tuple[ScenarioPair, Scenario, Scenario]],
    tax: TaxSensitivity | None,
    *,
    holding_price: Decimal,
    replacement_price: Decimal,
) -> dict[str, object]:
    entry, current_exit = proportional_fee_factors(terms.replacement_buy_bps, terms.sell_now_bps)
    _, terminal_exit = proportional_fee_factors(Decimal(0), terms.terminal_sale_bps)
    holding_count = terms.holding_quantity
    replacement_count = terms.replacement_quantity
    replacement_outlay = replacement_price * replacement_count * entry
    gain_rate = tax.gain_rate_fraction if tax else Decimal(0)
    distribution_rate = tax.distribution_rate_fraction if tax else Decimal(0)
    cash = _holding_sale(
        terms.holding_quantity,
        holding_price,
        current_exit,
        terms.additional_cash,
        tax,
    )
    remainder = cash - replacement_outlay
    affordable = remainder >= 0
    cash_return = _cash_return_after_tax(terms.cash_period_return_fraction, tax)
    # Only cash already available at the comparison date earns this return.
    cash_factor = 1 + cash_return if cash_return else Decimal(1)
    cash_terminal = cash * cash_factor
    holding_cash_terminal = terms.additional_cash * cash_factor
    remainder_terminal = remainder * cash_factor if affordable else None
    rows = []
    for pair, old_case, new_case in pairs:
        new_sale = new_case.terminal_value * replacement_count * terminal_exit
        hold = _holding_sale(
            terms.holding_quantity,
            old_case.terminal_value,
            terminal_exit,
            holding_cash_terminal,
            tax,
        )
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


def _replacement_results(
    terms: CapitalReplacementInput,
    pairs: list[tuple[ScenarioPair, Scenario, Scenario]],
    holding_price: Decimal,
    replacement_price: Decimal,
) -> dict[str, object]:
    result: dict[str, object] = {
        "pretax": _comparison(
            terms, pairs, None, holding_price=holding_price, replacement_price=replacement_price
        ),
    }
    if terms.tax_sensitivity is not None:
        result["tax_sensitivity"] = {
            "basis": "hypothetical_positive_gain_distributions_and_cash_return_no_loss_offsets"
            if terms.cash_period_return_fraction > 0
            else "hypothetical_positive_gain_and_distributions_no_loss_offsets",
            "assumptions": terms.tax_sensitivity.model_dump(mode="json"),
            **_comparison(
                terms,
                pairs,
                terms.tax_sensitivity,
                holding_price=holding_price,
                replacement_price=replacement_price,
            ),
        }
    return result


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
                mode="json",
                exclude={
                    "holding_reviewed",
                    "replacement_reviewed",
                    "tax_sensitivity",
                    "hypothetical_prices",
                },
            ),
            **_replacement_results(terms, pairs, old.quote_price, new.quote_price),
        }
        if (prices := terms.hypothetical_prices) is not None:
            # Change both entry/exit assumptions, never the signed cases or original quotes.
            result["hypothetical_prices"] = {
                "holding_sell_now_price_per_share": str(prices.holding_sell_now_price),
                "replacement_buy_price_per_share": str(prices.replacement_buy_price),
                "price_basis": "explicit_hypothetical_prices_same_reviewed_cases",
                **_replacement_results(
                    terms, pairs, prices.holding_sell_now_price, prices.replacement_buy_price
                ),
            }
    return result


def _holding_cash_comparison(
    terms: HoldingCashInput,
    holding: ReviewedOpportunity,
    distributions: dict[str, HoldingDistribution],
    sell_now_price: Decimal,
    tax: TaxSensitivity | None,
) -> dict[str, object]:
    _, current_exit = proportional_fee_factors(Decimal(0), terms.sell_now_bps)
    _, terminal_exit = proportional_fee_factors(Decimal(0), terms.terminal_sale_bps)
    cash = _holding_sale(
        terms.holding_quantity,
        sell_now_price,
        current_exit,
        terms.additional_cash,
        tax,
    )
    cash_return = _cash_return_after_tax(terms.cash_period_return_fraction, tax)
    cash_factor = 1 + cash_return if cash_return else Decimal(1)
    cash_terminal = cash * cash_factor
    holding_cash_terminal = terms.additional_cash * cash_factor
    distribution_rate = tax.distribution_rate_fraction if tax else Decimal(0)
    rows: list[dict[str, object]] = []
    for case in holding.assessment.scenarios:
        hold = _holding_sale(
            terms.holding_quantity, case.terminal_value, terminal_exit, holding_cash_terminal, tax
        )
        row: dict[str, object] = {
            "holding_label": case.label,
            "d0": _holding_outcomes(hold, cash_terminal),
        }
        if dist := distributions.get(case.label):
            row["conditional_distributions"] = _holding_outcomes(
                hold + dist.holding_per_share * terms.holding_quantity * (1 - distribution_rate),
                cash_terminal,
            )
        rows.append(row)
    return {
        "cash_period_return_fraction": str(cash_return if cash_return else Decimal(0)),
        "cash_if_sold_now": str(cash),
        "cash_terminal_value": str(cash_terminal),
        "holding_additional_cash_terminal_value": str(holding_cash_terminal),
        "cases": rows,
    }


def _holding_yen_cash_sensitivity(
    terms: HoldingCashInput,
    holding: ReviewedOpportunity,
    sell_now_price: Decimal,
    yen_cash_return: Decimal,
) -> dict[str, object]:
    _, current_exit = proportional_fee_factors(Decimal(0), terms.sell_now_bps)
    _, terminal_exit = proportional_fee_factors(Decimal(0), terms.terminal_sale_bps)
    now_net = sell_now_price * current_exit
    fx_ratio = terms.effective_jpy_per_usd_exit_now_ratio
    rows = []
    for case in holding.assessment.scenarios:
        minimum_ratio, yen_return = d0_yen_cash_sensitivity(
            base_net_usd=now_net,
            terminal_net_usd=case.terminal_value * terminal_exit,
            yen_cash_period_return=yen_cash_return,
            effective_jpy_per_usd_ratio=fx_ratio,
        )
        row: dict[str, object] = {
            "holding_label": case.label,
            "minimum_effective_jpy_per_usd_exit_now_ratio_to_match_yen_cash": (
                str(minimum_ratio) if minimum_ratio is not None else None
            ),
        }
        if yen_return is not None:
            row["d0_yen_return_fraction_after_fees"] = str(yen_return)
            row["d0_yen_return_fraction_vs_cash"] = str(yen_return - yen_cash_return)
        rows.append(row)
    return {
        "basis": "hypothetical_per_original_share_d0_pretax_no_additional_cash",
        "sell_now_net_usd_per_share": str(now_net),
        "yen_cash_period_return_fraction": str(yen_cash_return),
        **({"effective_jpy_per_usd_exit_now_ratio": str(fx_ratio)} if fx_ratio is not None else {}),
        "cases": rows,
    }


def _holding_cash_results(
    terms: HoldingCashInput,
    holding: ReviewedOpportunity,
    distributions: dict[str, HoldingDistribution],
    sell_now_price: Decimal,
) -> dict[str, object]:
    result: dict[str, object] = {
        "pretax": _holding_cash_comparison(terms, holding, distributions, sell_now_price, None),
    }
    if terms.tax_sensitivity is not None:
        result["tax_sensitivity"] = {
            "basis": "hypothetical_positive_gain_distributions_and_cash_return_no_loss_offsets"
            if terms.cash_period_return_fraction > 0
            else "hypothetical_positive_gain_and_distributions_no_loss_offsets",
            "assumptions": terms.tax_sensitivity.model_dump(mode="json"),
            **_holding_cash_comparison(
                terms, holding, distributions, sell_now_price, terms.tax_sensitivity
            ),
        }
    if terms.yen_cash_period_return_fraction is not None:
        result["yen_cash_fx_sensitivity"] = _holding_yen_cash_sensitivity(
            terms, holding, sell_now_price, terms.yen_cash_period_return_fraction
        )
    return result


def calculate_holding_cash(
    terms: HoldingCashInput, holding: ReviewedOpportunity
) -> dict[str, object]:
    """Compare selling one reviewed holding now with its original terminal cases."""
    old = holding.assessment
    if terms.yen_cash_period_return_fraction is not None and (
        old.market != "US" or old.currency != "USD"
    ):
        raise ValueError("yen cash FX comparison requires a US assessment in USD")
    market_date = terms.comparison_known_at.astimezone(
        ZoneInfo("Asia/Tokyo" if old.market == "JP" else "America/New_York")
    ).date()
    if market_date >= old.horizon_end:
        raise ValueError("comparison date must precede the assessment horizon")
    if old.as_of > market_date or holding.review.reviewed_at > terms.comparison_known_at:
        raise ValueError("assessment and review must precede or equal the comparison cutoff")
    if not old.scenarios:
        raise ValueError("holding cash comparison requires at least one original scenario")
    distributions: dict[str, HoldingDistribution] = {}
    for dist in terms.conditional_distributions:
        if dist.holding_label in distributions:
            raise ValueError("conditional distribution labels must be unique")
        if dist.holding_per_share > _case(holding, dist.holding_label).distributions:
            raise ValueError(
                "conditional distributions cannot exceed the reviewed scenario amounts"
            )
        distributions[dist.holding_label] = dist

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
            "share_basis": "reviewed_original_share",
            "cash_basis": "explicit_period_cash_return_without_distribution_reinvestment"
            if terms.cash_period_return_fraction
            else "constant_nominal_without_interest_or_reinvestment",
            "holding": _source(holding),
            "assumptions": terms.model_dump(
                mode="json",
                exclude={
                    "holding_reviewed",
                    "tax_sensitivity",
                    "hypothetical_sell_now_price",
                    "yen_cash_period_return_fraction",
                    "effective_jpy_per_usd_exit_now_ratio",
                },
            ),
            **_holding_cash_results(terms, holding, distributions, old.quote_price),
        }
        if terms.hypothetical_sell_now_price is not None:
            # Price sensitivity only: the reviewed cases and their original quote stay intact.
            price = terms.hypothetical_sell_now_price
            result["hypothetical_sell_now"] = {
                "price_per_share": str(price),
                "price_basis": "explicit_hypothetical_price_same_reviewed_cases",
                **_holding_cash_results(terms, holding, distributions, price),
            }
        return result

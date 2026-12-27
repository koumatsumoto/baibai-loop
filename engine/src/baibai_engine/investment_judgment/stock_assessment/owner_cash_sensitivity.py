"""Explicit going-concern owner cash arithmetic; not appraisal, screening or publication."""

from datetime import date
from decimal import Decimal, localcontext
from typing import Annotated, Literal, Self

from pydantic import BaseModel, BeforeValidator, Field, model_validator

from baibai_engine.investment_judgment.contracts import _CONFIG, NonEmptyStr, _date, _tuple
from baibai_engine.investment_judgment.stock_assessment.scenario import proportional_fee_factors
from baibai_engine.primitives.numbers import finite_decimal

_Amount = Annotated[
    Decimal, BeforeValidator(finite_decimal), Field(max_digits=40, decimal_places=18)
]
_Positive = Annotated[_Amount, Field(gt=0)]
_Nonnegative = Annotated[_Amount, Field(ge=0)]
_Date = Annotated[date, BeforeValidator(_date)]
_FeeBps = Annotated[_Amount, Field(ge=0, lt=10000)]
_TargetReturn = Annotated[_Amount, Field(gt=-1)]
_Parameter = Literal[
    "next_annual_owner_cash",
    "terminal_net_capital",
    "terminal_required_return_fraction",
    "perpetual_growth_fraction",
    "additional_recurring_reinvestment",
]


class _Record(BaseModel):
    model_config = _CONFIG


class OwnerCashTerms(_Record):
    """Whole currency units at the horizon; each amount/rate is an author's assumption."""

    # The next full year's ordinary-shareholder cash AFTER that horizon, after
    # interest, tax, and required sustaining/growth reinvestment. Not trailing CFO/FCF.
    next_annual_owner_cash: _Positive
    cash_basis: NonEmptyStr
    # Net available capital at that horizon; negative means a one-time reserve.
    # Do not repeat in C or include cash already needed to generate C.
    terminal_net_capital: _Amount
    capital_basis: NonEmptyStr
    terminal_required_return_fraction: _Positive
    terminal_return_basis: NonEmptyStr
    perpetual_growth_fraction: _Amount
    growth_basis: NonEmptyStr

    @model_validator(mode="after")
    def _spread(self) -> Self:
        if self.perpetual_growth_fraction <= -1:
            raise ValueError("perpetual growth must exceed -1")
        if self.terminal_required_return_fraction <= self.perpetual_growth_fraction:
            raise ValueError("terminal required return must exceed perpetual growth")
        return self


class EquityDiscount(_Record):
    annual_fraction: _Positive
    basis: NonEmptyStr


class ConditionalDistribution(_Record):
    amount_per_original_share: _Nonnegative
    # Eligibility, payment by the horizon, and no inclusion in terminal capital.
    eligibility_basis: NonEmptyStr


class OneFactorAlternative(_Record):
    label: NonEmptyStr
    parameter: _Parameter
    amount: _Amount
    basis: NonEmptyStr


class OwnerCashSensitivityInput(_Record):
    market: Literal["JP", "US"]
    ticker: NonEmptyStr
    share_class: NonEmptyStr
    currency: Literal["JPY", "USD"]
    quote_date: _Date
    as_of: _Date
    horizon_end: _Date
    quote_price_per_original_share: _Positive
    quote_price_basis: Literal["unadjusted_original_share"]
    quote_basis: NonEmptyStr
    # Horizon equity divided by this count gives a price per ORIGIN share. An
    # authored future split must already be translated to that share basis.
    terminal_original_share_equivalent_count: _Positive
    share_basis: NonEmptyStr
    terms: OwnerCashTerms
    buy_fee_bps: _FeeBps
    sell_fee_bps: _FeeBps
    target_period_d0_return_fraction: _TargetReturn
    equity_discount: EquityDiscount | None = None
    conditional_distribution: ConditionalDistribution | None = None
    alternatives: Annotated[tuple[OneFactorAlternative, ...], BeforeValidator(_tuple)] = ()

    @model_validator(mode="after")
    def _context(self) -> Self:
        if not self.quote_date <= self.as_of < self.horizon_end:
            raise ValueError(
                "quote date must not follow evaluation, and horizon must follow evaluation"
            )
        if (self.market, self.currency) not in {("JP", "JPY"), ("US", "USD")}:
            raise ValueError("market and quote currency differ")
        if len({case.label for case in self.alternatives}) != len(self.alternatives):
            raise ValueError("alternative labels must be unique")
        return self


def _decimal(value: Decimal) -> str:
    return format(value, "f")


def _alternative(terms: OwnerCashTerms, change: OneFactorAlternative) -> OwnerCashTerms:
    raw = terms.model_dump()
    if change.parameter == "additional_recurring_reinvestment":
        if change.amount < 0:
            raise ValueError("additional recurring reinvestment must be nonnegative")
        raw["next_annual_owner_cash"] = terms.next_annual_owner_cash - change.amount
        raw["cash_basis"] = change.basis
    else:
        raw[change.parameter] = change.amount
        basis_key = {
            "next_annual_owner_cash": "cash_basis",
            "terminal_net_capital": "capital_basis",
            "terminal_required_return_fraction": "terminal_return_basis",
            "perpetual_growth_fraction": "growth_basis",
        }[change.parameter]
        raw[basis_key] = change.basis
    return OwnerCashTerms.model_validate(raw)


def _case(
    inputs: OwnerCashSensitivityInput,
    terms: OwnerCashTerms,
    entry_factor: Decimal,
    sale_factor: Decimal,
    years: Decimal,
) -> dict[str, object]:
    cash = terms.next_annual_owner_cash
    capital = terms.terminal_net_capital
    required = terms.terminal_required_return_fraction
    growth = terms.perpetual_growth_fraction
    spread = required - growth
    shares = inputs.terminal_original_share_equivalent_count
    price = inputs.quote_price_per_original_share
    target = inputs.target_period_d0_return_fraction
    terminal = (cash / spread + capital) / shares
    if terminal < 0:
        raise ValueError(
            "negative residual equity: going-concern owner cash formula not applicable"
        )
    outlay = price * entry_factor
    required_terminal = outlay * (1 + target) / sale_factor
    required_business_value = required_terminal * shares - capital
    # Signed algebra, not minimum forecast or proof free capital can be recovered.
    cash_required = required_business_value * spread
    spread_max = cash / required_business_value if required_business_value > 0 else None
    result: dict[str, object] = {
        "terms": terms.model_dump(mode="json"),
        "terminal_value_per_original_share": _decimal(terminal),
        "d0_return_fraction_after_fees": _decimal(terminal * sale_factor / outlay - 1),
        "target_d0_entry_price_max": _decimal(
            terminal * sale_factor / (entry_factor * (1 + target))
        ),
        "required_terminal_value_per_original_share": _decimal(required_terminal),
        "next_annual_owner_cash_required_at_target": _decimal(cash_required),
        "required_business_value_at_target": _decimal(required_business_value),
        "terminal_spread_max_at_target": _decimal(spread_max) if spread_max is not None else None,
        "terminal_return_max_at_target": (
            _decimal(growth + spread_max) if spread_max is not None else None
        ),
        "perpetual_growth_required_at_target": (
            _decimal(required - spread_max) if spread_max is not None else None
        ),
        "reverse_spread_basis": (
            "positive_required_business_value"
            if spread_max is not None
            else "assumed_net_capital_covers_target_before_business_value"
        ),
    }
    if discount := inputs.equity_discount:
        discount_factor = (1 + discount.annual_fraction) ** years
        value = terminal / discount_factor
        result["current_d0_value_per_original_share"] = _decimal(value)
        result["current_d0_value_difference_per_original_share"] = _decimal(value - price)
        # Match today's unadjusted price to discounted, distribution-free value.
        # Unlike the holding-return target, this is independent of entry/sale fees,
        # eligible receipts and the target period return. The equity discount stays
        # fixed when solving for the terminal growth assumption.
        parity_terminal = price * discount_factor
        parity_equity = parity_terminal * shares
        parity_business = parity_equity - capital
        result["current_price_parity_d0"] = {
            "required_terminal_value_per_original_share": _decimal(parity_terminal),
            "required_business_value": _decimal(parity_business),
            "next_annual_owner_cash_required": _decimal(parity_business * spread),
            "terminal_net_capital_required": _decimal(parity_equity - cash / spread),
            "perpetual_growth_required": (
                _decimal(required - cash / parity_business) if parity_business > 0 else None
            ),
            "reverse_spread_basis": (
                "positive_required_business_value"
                if parity_business > 0
                else "assumed_net_capital_covers_current_price_before_business_value"
            ),
        }
    if distribution := inputs.conditional_distribution:
        result["conditional_distribution_return_fraction_after_fees"] = _decimal(
            (terminal * sale_factor + distribution.amount_per_original_share) / outlay - 1
        )
    return result


def calculate_owner_cash_sensitivity(inputs: OwnerCashSensitivityInput) -> dict[str, object]:
    """Compare explicit assumptions, never select a case or infer values from a report."""
    with localcontext() as ctx:
        ctx.prec = 50
        years = Decimal((inputs.horizon_end - inputs.as_of).days) / 365
        entry_factor, sale_factor = proportional_fee_factors(
            inputs.buy_fee_bps, inputs.sell_fee_bps
        )
        context = inputs.model_dump(mode="json", exclude={"terms", "alternatives"})
        return {
            **context,
            "basis": "hypothetical_owner_cash_after_fees_before_investor_tax",
            "years_actual_days_divided_by_365": _decimal(years),
            "base": _case(inputs, inputs.terms, entry_factor, sale_factor, years),
            "alternatives": [
                {
                    **change.model_dump(mode="json"),
                    **_case(
                        inputs, _alternative(inputs.terms, change), entry_factor, sale_factor, years
                    ),
                }
                for change in inputs.alternatives
            ],
        }

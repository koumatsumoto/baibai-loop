"""Explicit going-concern owner cash arithmetic; not appraisal, screening or publication."""

from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal, getcontext, localcontext
from fractions import Fraction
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


class NegativeResidualEquityError(ValueError):
    """The going-concern formula cannot price an ordinary share here."""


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


class CashRecoverySensitivity(_Record):
    """Flat depressed cash, then restored annual cash followed by mature growth."""

    depressed_annual_owner_cash: _Amount
    depressed_cash_assumption: NonEmptyStr
    depressed_years: Annotated[
        tuple[Annotated[int, Field(strict=True, gt=0)], ...], BeforeValidator(_tuple)
    ] = ()
    temporary_cash_funding_assumption: NonEmptyStr | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _temporary_loss(self) -> Self:
        if self.depressed_annual_owner_cash < 0:
            if self.temporary_cash_funding_assumption is None or not self.depressed_years:
                raise ValueError(
                    "temporary negative cash requires a funding assumption and finite years"
                )
        elif self.temporary_cash_funding_assumption is not None:
            raise ValueError("temporary cash funding assumption requires negative depressed cash")
        return self


class FiniteGrowthSensitivity(_Record):
    """Annual cash at the horizon, before a finite higher-growth path."""

    starting_annual_owner_cash: _Positive
    starting_cash_assumption: NonEmptyStr
    high_growth_fraction: _Amount
    high_growth_years: Annotated[int, Field(strict=True, gt=0)]
    high_growth_basis: NonEmptyStr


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
    cash_recovery: CashRecoverySensitivity | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    finite_growth: FiniteGrowthSensitivity | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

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
        if recovery := self.cash_recovery:
            if recovery.depressed_annual_owner_cash >= self.terms.next_annual_owner_cash:
                raise ValueError("depressed cash must be lower than recovered base cash")
            # The duration comparison assumes a non-increasing value as recovery is delayed.
            # With negative mature growth, a larger annual C need not yield a larger
            # perpetuity than flat depressed cash. Compare the exact endpoints, allowing equality.
            cash, depressed, rate, mature_growth = map(
                Fraction,
                (
                    self.terms.next_annual_owner_cash,
                    recovery.depressed_annual_owner_cash,
                    self.terms.terminal_required_return_fraction,
                    self.terms.perpetual_growth_fraction,
                ),
            )
            if cash * rate < depressed * (rate - mature_growth):
                raise ValueError(
                    "recovered cash value must not be below permanent depressed cash value"
                )
            if len(set(recovery.depressed_years)) != len(recovery.depressed_years):
                raise ValueError("depressed years must be unique")
        if growth := self.finite_growth:
            if self.cash_recovery is not None:
                raise ValueError("finite growth and cash recovery are separate cash paths")
            if growth.high_growth_fraction < self.terms.perpetual_growth_fraction:
                raise ValueError("finite growth must not be below mature growth")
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


def _valuation_fields(
    inputs: OwnerCashSensitivityInput,
    terminal: Decimal,
    entry_factor: Decimal,
    sale_factor: Decimal,
    discount_factor: Decimal | None,
) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    price = inputs.quote_price_per_original_share
    outlay = price * entry_factor
    period: dict[str, object] = {
        "terminal_value_per_original_share": _decimal(terminal),
        "d0_return_fraction_after_fees": _decimal(terminal * sale_factor / outlay - 1),
        "target_d0_entry_price_max": _decimal(
            terminal * sale_factor / (entry_factor * (1 + inputs.target_period_d0_return_fraction))
        ),
    }
    current: dict[str, object] = {}
    if discount_factor is not None:
        value = terminal / discount_factor
        current = {
            "current_d0_value_per_original_share": _decimal(value),
            "current_d0_value_difference_per_original_share": _decimal(value - price),
        }
    conditional: dict[str, object] = {}
    if distribution := inputs.conditional_distribution:
        conditional["conditional_distribution_return_fraction_after_fees"] = _decimal(
            (terminal * sale_factor + distribution.amount_per_original_share) / outlay - 1
        )
    return period, current, conditional


def _required_terminal(
    inputs: OwnerCashSensitivityInput, entry_factor: Decimal, sale_factor: Decimal
) -> Decimal:
    return (
        inputs.quote_price_per_original_share
        * entry_factor
        * (1 + inputs.target_period_d0_return_fraction)
        / sale_factor
    )


def _unchanged_price_target(
    inputs: OwnerCashSensitivityInput, entry_factor: Decimal, sale_factor: Decimal
) -> dict[str, object]:
    """A flat-price holding sensitivity independent of the assumed terminal valuation."""
    price = inputs.quote_price_per_original_share
    outlay = price * entry_factor
    required_proceeds = outlay * (1 + inputs.target_period_d0_return_fraction)
    flat_sale = price * sale_factor
    result: dict[str, object] = {
        "basis": "hypothetical_unchanged_original_share_price_in_quote_currency",
        "d0_return_fraction_after_fees": _decimal(flat_sale / outlay - 1),
        "minimum_distribution_per_original_share_at_target": _decimal(
            max(Decimal(0), required_proceeds - flat_sale)
        ),
    }
    if distribution := inputs.conditional_distribution:
        # The same explicit eligible receipt, without a second fee or reinvestment.
        # A negative allowable decline means a price increase is required.
        amount = distribution.amount_per_original_share
        minimum_terminal = max(Decimal(0), (required_proceeds - amount) / sale_factor)
        result.update(
            conditional_distribution_return_fraction_after_fees=_decimal(
                (flat_sale + amount) / outlay - 1
            ),
            conditional_minimum_terminal_price_per_original_share_at_target=_decimal(
                minimum_terminal
            ),
            conditional_maximum_terminal_price_decline_fraction_at_target=_decimal(
                1 - minimum_terminal / price
            ),
        )
    return result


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
    terminal = (cash / spread + capital) / shares
    if terminal < 0:
        raise NegativeResidualEquityError(
            "negative residual equity: going-concern owner cash formula not applicable"
        )
    required_terminal = _required_terminal(inputs, entry_factor, sale_factor)
    required_business_value = required_terminal * shares - capital
    # Signed algebra, not minimum forecast or proof free capital can be recovered.
    cash_required = required_business_value * spread
    spread_max = cash / required_business_value if required_business_value > 0 else None
    discount = inputs.equity_discount
    discount_factor = (1 + discount.annual_fraction) ** years if discount is not None else None
    period, current, conditional = _valuation_fields(
        inputs, terminal, entry_factor, sale_factor, discount_factor
    )
    result: dict[str, object] = {
        "terms": terms.model_dump(mode="json"),
        **period,
        "required_terminal_value_per_original_share": _decimal(required_terminal),
        "next_annual_owner_cash_required_at_target": _decimal(cash_required),
        "terminal_net_capital_required_at_target": _decimal(
            required_terminal * shares - cash / spread
        ),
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
    if discount_factor is not None:
        result.update(current)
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
    result.update(conditional)
    return result


def _fraction_decimal(value: Fraction) -> Decimal:
    return Decimal(value.numerator) / Decimal(value.denominator)


def _log_bounds(value: Fraction) -> tuple[Decimal, Decimal]:
    # Decimal.ln is correctly rounded to nearest; enclose each logarithm
    # before subtracting, then use directed rounding for the interval.
    with localcontext() as ctx:
        ctx.rounding = ROUND_HALF_EVEN
        numerator = Decimal(value.numerator).ln()
        denominator = Decimal(value.denominator).ln()
        ctx.rounding = ROUND_FLOOR
        lower = numerator.next_minus() - denominator.next_plus()
        ctx.rounding = ROUND_CEILING
        upper = numerator.next_plus() - denominator.next_minus()
    return lower, upper


def _power_order(base: Fraction, years: int, ratio: Fraction) -> int:
    """Compare base**years with ratio, without building an enormous rational."""
    # The base and ratio are reduced. Equality is impossible if the numerator
    # of base**years must have more bits than the ratio's numerator. When
    # equality is possible, exact exponentiation is bounded by the ratio size.
    if years * (base.numerator.bit_length() - 1) < ratio.numerator.bit_length():
        power = base**years
        return (power > ratio) - (power < ratio)
    # Equality is impossible. Refine enclosed logarithms until ordered.
    precision = getcontext().prec
    with localcontext() as ctx:
        while True:
            ctx.prec = precision
            lower, upper = _log_bounds(base)
            ratio_lower, ratio_upper = _log_bounds(ratio)
            ctx.rounding = ROUND_FLOOR
            if lower * years > ratio_upper:
                return 1
            ctx.rounding = ROUND_CEILING
            if upper * years < ratio_lower:
                return -1
            precision *= 2


def _recovery_equity(
    normal: Fraction,
    permanent: Fraction,
    base: Fraction,
    depressed_years: int | None,
    targets: tuple[Fraction, ...],
) -> Fraction | Decimal:
    # Annual owner cash begins the year AFTER the unchanged valuation horizon.
    # Capital is already included in both endpoints and is never added twice.
    if depressed_years is None:
        return permanent
    if depressed_years == 0 or normal == permanent:
        return normal
    delta = normal - permanent
    # Small powers can be exact at a cost bounded by the display precision.
    # Also compute exactly whenever equality to a comparison target (including
    # zero) is possible, bounded by that target ratio's numerator size.
    exact_bits = max(
        (
            4 * getcontext().prec,
            *(
                (delta / (target - permanent)).numerator.bit_length()
                for target in targets
                if permanent < target <= normal
            ),
        ),
    )
    if depressed_years * (base.numerator.bit_length() - 1) < exact_bits:
        return permanent + delta / base**depressed_years
    # Very long durations need no giant Fraction power. The total is a
    # display approximation; the whole-year decision is independently exact.
    # Refine the forward value if cancellation obscures its nonzero sign.
    expected_sign = (
        -_power_order(base, depressed_years, delta / -permanent) if permanent < 0 < normal else None
    )
    precision = getcontext().prec
    with localcontext() as ctx:
        while True:
            ctx.prec = precision
            residual = _fraction_decimal(permanent) + _fraction_decimal(delta) * (
                _fraction_decimal(base) ** -depressed_years
            )
            if expected_sign is None or (residual > 0) - (residual < 0) == expected_sign:
                break
            precision *= 2
    return +residual


def _duration_log_ratio(ratio: Fraction, base: Fraction) -> Decimal:
    return _fraction_decimal(ratio).ln() / _fraction_decimal(base).ln()


def _allowable_depressed_years(
    normal: Fraction,
    permanent: Fraction,
    base: Fraction,
    required_equity: Fraction,
    *,
    temporary_loss: bool = False,
) -> dict[str, object]:
    # Distinguish a permanent-low endpoint that already suffices from a normal
    # endpoint that cannot meet the hurdle even with immediate recovery.
    if permanent >= required_equity:
        state = (
            "all_finite_depressed_years_meet_hurdle_if_funded"
            if temporary_loss
            else "permanent_cash_meets_hurdle"
        )
        limit, complete_years = None, None
    elif normal < required_equity:
        state, limit, complete_years = "even_immediate_recovery_misses_hurdle", None, None
    else:
        state = "finite_cash_duration_limit"
        ratio = (normal - permanent) / (required_equity - permanent)
        limit = _duration_log_ratio(ratio, base)
        complete_years = int(limit.to_integral_value(rounding=ROUND_FLOOR))
        # The logarithm proposes a year; neither the estimate nor a rounded
        # forward equity decides which whole years actually meet the hurdle.
        while _power_order(base, complete_years, ratio) > 0:
            complete_years -= 1
        while _power_order(base, complete_years + 1, ratio) <= 0:
            complete_years += 1
        if _power_order(base, complete_years, ratio) == 0:
            limit = Decimal(complete_years)
        else:
            # A rounded displayed limit must not contradict the exact year.
            with localcontext() as ctx:
                while int(limit.to_integral_value(rounding=ROUND_FLOOR)) != complete_years:
                    ctx.prec *= 2
                    limit = _duration_log_ratio(ratio, base)
    return {
        "state": state,
        "required_terminal_equity": _decimal(_fraction_decimal(required_equity)),
        "algebraic_depressed_years_limit": _decimal(limit) if limit is not None else None,
        "maximum_complete_depressed_years": complete_years,
    }


def _cash_recovery(
    inputs: OwnerCashSensitivityInput,
    recovery: CashRecoverySensitivity,
    entry_factor: Decimal,
    sale_factor: Decimal,
    years: Decimal,
) -> dict[str, object]:
    terms = inputs.terms
    rate = terms.terminal_required_return_fraction
    capital = terms.terminal_net_capital
    shares = inputs.terminal_original_share_equivalent_count
    growth = terms.perpetual_growth_fraction
    exact_rate, exact_growth = Fraction(rate), Fraction(growth)
    base = 1 + exact_rate
    # Restore C in the first year after the flat low-cash period, then grow at g.
    # No catch-up for growth foregone during the depression.
    normal = Fraction(terms.next_annual_owner_cash) / (exact_rate - exact_growth) + Fraction(
        capital
    )
    # With temporary negative cash this endpoint is only the algebraic limit
    # for the finite-duration hurdle, not a sustainable going-concern value.
    permanent = Fraction(recovery.depressed_annual_owner_cash) / exact_rate + Fraction(capital)
    temporary_loss = recovery.depressed_annual_owner_cash < 0
    discount = inputs.equity_discount
    discount_factor = (1 + discount.annual_fraction) ** years if discount is not None else None
    price = Fraction(inputs.quote_price_per_original_share)
    exact_shares = Fraction(shares)
    required_equity = (
        price
        * Fraction(entry_factor)
        * (1 + Fraction(inputs.target_period_d0_return_fraction))
        / Fraction(sale_factor)
        * exact_shares
    )
    parity_equity = (
        price * Fraction(discount_factor) * exact_shares if discount_factor is not None else None
    )
    targets = (
        (Fraction(0), required_equity, parity_equity)
        if parity_equity is not None
        else (Fraction(0), required_equity)
    )

    def case(depressed_years: int | None) -> dict[str, object]:
        result: dict[str, object] = {"depressed_years_after_horizon": depressed_years}
        if temporary_loss:
            if depressed_years is None:
                result["unavailable_reason"] = "negative_cash_perpetuity_not_supported"
                return result
            # Nominal cumulative shortfall, not an additional valuation deduction
            # or evidence that actual funding is sufficient.
            result["nominal_temporary_cash_funding_need"] = _decimal(
                -recovery.depressed_annual_owner_cash * depressed_years
            )
        residual = _recovery_equity(normal, permanent, base, depressed_years, targets)
        if residual < 0:
            # A negative residual is not a negative ordinary share price.
            result["unavailable_reason"] = "negative_residual_equity"
            return result
        if depressed_years == 0 and residual not in targets:
            # Match the unchanged base projection when no exact hurdle is at stake.
            terminal = (terms.next_annual_owner_cash / (rate - growth) + capital) / shares
        else:
            terminal = (
                _fraction_decimal(residual / exact_shares)
                if isinstance(residual, Fraction)
                else residual / shares
            )
        period, current, conditional = _valuation_fields(
            inputs, terminal, entry_factor, sale_factor, discount_factor
        )
        # Preserve the exact equality in both the whole-year limit and the case
        # table, even if the per-share terminal is itself a repeating decimal.
        if isinstance(residual, Fraction) and residual == required_equity:
            period["d0_return_fraction_after_fees"] = _decimal(
                inputs.target_period_d0_return_fraction
            )
            period["target_d0_entry_price_max"] = _decimal(inputs.quote_price_per_original_share)
        if (
            isinstance(residual, Fraction)
            and parity_equity is not None
            and residual == parity_equity
        ):
            current["current_d0_value_per_original_share"] = _decimal(
                inputs.quote_price_per_original_share
            )
            current["current_d0_value_difference_per_original_share"] = "0"
        return {**result, **period, **current, **conditional}

    result: dict[str, object] = {
        "basis": "hypothetical_post_horizon_cash_recovery_on_base_terms_not_a_forecast",
        "depressed_annual_owner_cash": _decimal(recovery.depressed_annual_owner_cash),
        "depressed_cash_assumption": recovery.depressed_cash_assumption,
        "immediate_recovery": case(0),
        "finite_depressed_cash_cases": [case(duration) for duration in recovery.depressed_years],
        "permanent_depressed_cash": case(None),
        "target_d0_return_duration_limit": _allowable_depressed_years(
            normal,
            permanent,
            base,
            required_equity,
            temporary_loss=temporary_loss,
        ),
    }
    if temporary_loss:
        result["temporary_cash_funding_assumption"] = recovery.temporary_cash_funding_assumption
    if parity_equity is not None:
        result["current_price_parity_d0_duration_limit"] = _allowable_depressed_years(
            normal,
            permanent,
            base,
            parity_equity,
            temporary_loss=temporary_loss,
        )
    return result


def _finite_growth_factor(q: Decimal, years: int, mature_factor: Decimal) -> Decimal:
    # Sum q^1 ... q^years and the discounted mature continuation. Doubling
    # the geometric blocks avoids cancellation near q=1 and a loop over years.
    power, total = Decimal(1), Decimal(0)
    block_power, block_sum = q, q
    while years:
        if years & 1:
            total += power * block_sum
            power *= block_power
        years >>= 1
        if years:
            block_sum *= 1 + block_power
            block_power *= block_power
    return total + power * mature_factor


def _required_finite_growth(
    multiple: Decimal, rate: Decimal, mature: Decimal, years: int, mature_factor: Decimal
) -> Decimal:
    # The caller has established that the value with mature growth is too low.
    # The mature continuation alone brackets the root from above, so no
    # arbitrary growth-rate ceiling or searching over candidate durations.
    lower = (1 + mature) / (1 + rate)
    upper = max(Decimal(1), (2 * multiple / mature_factor) ** (Decimal(1) / years))
    while True:
        middle = (lower + upper) / 2
        if middle in (lower, upper):
            break
        value = _finite_growth_factor(middle, years, mature_factor)
        if value == multiple:
            upper = middle
            break
        if value < multiple:
            lower = middle
        else:
            upper = middle
    return max(mature, upper * (1 + rate) - 1)


def _finite_growth(
    inputs: OwnerCashSensitivityInput,
    growth: FiniteGrowthSensitivity,
    entry_factor: Decimal,
    sale_factor: Decimal,
    years: Decimal,
) -> dict[str, object]:
    terms = inputs.terms
    rate, mature = terms.terminal_required_return_fraction, terms.perpetual_growth_fraction
    capital, shares = terms.terminal_net_capital, inputs.terminal_original_share_equivalent_count
    cash, duration = growth.starting_annual_owner_cash, growth.high_growth_years
    mature_factor = (1 + mature) / (rate - mature)
    factor = (
        mature_factor
        if growth.high_growth_fraction == mature
        else _finite_growth_factor(
            (1 + growth.high_growth_fraction) / (1 + rate), duration, mature_factor
        )
    )
    equity = cash * factor + capital
    discount = inputs.equity_discount
    discount_factor = (1 + discount.annual_fraction) ** years if discount is not None else None

    def hurdle(terminal: Decimal) -> dict[str, object]:
        business = terminal * shares - capital
        minimum = None
        if business <= 0:
            state = "assumed_net_capital_covers_hurdle"
        elif business <= cash * mature_factor:
            state, minimum = "mature_growth_meets_hurdle", mature
        else:
            state = "finite_higher_growth_required"
            minimum = _required_finite_growth(
                business / cash, rate, mature, duration, mature_factor
            )
        return {
            "required_terminal_value_per_original_share": _decimal(terminal),
            "required_business_value": _decimal(business),
            "starting_annual_owner_cash_required": _decimal(business / factor),
            "high_growth_required_fraction": _decimal(minimum) if minimum is not None else None,
            "growth_hurdle_state": state,
        }

    result = {
        "basis": "hypothetical_post_horizon_finite_growth_then_mature_not_a_forecast",
        **growth.model_dump(mode="json"),
        "target_d0_hurdle": hurdle(_required_terminal(inputs, entry_factor, sale_factor)),
    }
    if equity < 0:
        result["unavailable_reason"] = "negative_residual_equity"
    else:
        period, current, conditional = _valuation_fields(
            inputs, equity / shares, entry_factor, sale_factor, discount_factor
        )
        result.update({**period, **current, **conditional})
    if discount_factor is not None:
        result["current_price_parity_d0"] = hurdle(
            inputs.quote_price_per_original_share * discount_factor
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
        context = inputs.model_dump(
            mode="json", exclude={"terms", "alternatives", "cash_recovery", "finite_growth"}
        )
        result = {
            **context,
            "basis": "hypothetical_owner_cash_after_fees_before_investor_tax",
            "years_actual_days_divided_by_365": _decimal(years),
            "base": _case(inputs, inputs.terms, entry_factor, sale_factor, years),
            "unchanged_price_target": _unchanged_price_target(inputs, entry_factor, sale_factor),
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
        if recovery := inputs.cash_recovery:
            result["cash_recovery"] = _cash_recovery(
                inputs, recovery, entry_factor, sale_factor, years
            )
        if growth := inputs.finite_growth:
            result["finite_growth"] = _finite_growth(
                inputs, growth, entry_factor, sale_factor, years
            )
        return result

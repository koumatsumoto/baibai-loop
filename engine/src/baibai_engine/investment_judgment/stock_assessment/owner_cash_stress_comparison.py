"""Apply common one-factor stress operations to explicitly authored owner-cash cases.

The same arithmetic changes across names, not the same forecast of an economic
shock. Comparison is read-only; it neither revalues a reviewed report nor
selects a stock, and it does not give the stress scenarios probabilities.
"""

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Annotated, Literal, Self, cast
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, BeforeValidator, Field, model_validator

from baibai_engine.investment_judgment.contracts import _CONFIG, NonEmptyStr, _datetime, _tuple
from baibai_engine.investment_judgment.stock_assessment.owner_cash_sensitivity import (
    NegativeResidualEquityError,
    OneFactorAlternative,
    OwnerCashSensitivityInput,
    OwnerCashTerms,
    calculate_owner_cash_sensitivity,
)
from baibai_engine.opportunities.model import OpportunityAssessment, ReviewedOpportunity
from baibai_engine.opportunities.public_view import OpportunityItem
from baibai_engine.primitives.numbers import finite_decimal

_Fraction = Annotated[Decimal, BeforeValidator(finite_decimal), Field(ge=0, le=1)]
_CashReduction = Annotated[Decimal, BeforeValidator(finite_decimal), Field(ge=0, lt=1)]
_RateIncrease = Annotated[Decimal, BeforeValidator(finite_decimal), Field(ge=0)]
_KnownAt = Annotated[AwareDatetime, BeforeValidator(_datetime)]
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class _Record(BaseModel):
    model_config = _CONFIG


class CommonOwnerCashStress(_Record):
    """The caller states comparison operations, not estimated macro elasticities."""

    owner_cash_reduction_fraction: _CashReduction
    terminal_return_increase_fraction: _RateIncrease
    positive_net_capital_retained_fraction: _Fraction


class ReviewedCashReference(_Record):
    kind: Literal["reviewed_assessment"]
    record: ReviewedOpportunity


class PublicCashReference(_Record):
    # A previously published projection is a reference, not a recreated signature.
    kind: Literal["public_projection_reference"]
    # This is the clock of the held collection, not an item's inferred first publication.
    published_generation: _Digest
    published_at: _KnownAt
    item: OpportunityItem


_Reference = Annotated[ReviewedCashReference | PublicCashReference, Field(discriminator="kind")]


class OwnerCashStressSubject(_Record):
    reference: _Reference
    center_label: NonEmptyStr
    # Authors specify the precision of the recorded per-share values, not a
    # tolerance around the underlying assumptions.
    recorded_value_decimal_places: Annotated[int, Field(ge=0, le=18)]
    assumptions: OwnerCashSensitivityInput


def _scope(inputs: OwnerCashSensitivityInput) -> tuple[object, ...]:
    return (
        inputs.market,
        inputs.currency,
        inputs.quote_date,
        inputs.horizon_end,
        inputs.buy_fee_bps,
        inputs.sell_fee_bps,
    )


def _market_date(at: datetime, market: str) -> date:
    zone = ZoneInfo("Asia/Tokyo" if market == "JP" else "America/New_York")
    return at.astimezone(zone).date()


class OwnerCashStressComparisonInput(_Record):
    comparison_known_at: _KnownAt
    stress: CommonOwnerCashStress
    subjects: Annotated[
        tuple[OwnerCashStressSubject, ...], BeforeValidator(_tuple), Field(min_length=2)
    ]

    @model_validator(mode="after")
    def _comparable(self) -> Self:
        first = self.subjects[0].assumptions
        scope = _scope(first)
        comparison_date = _market_date(self.comparison_known_at, first.market)
        if comparison_date >= first.horizon_end:
            raise ValueError("comparison known-at must precede the horizon")
        subjects = set()
        for subject in self.subjects:
            a = subject.assumptions
            if _scope(a) != scope:
                raise ValueError(
                    "stress comparison requires the same market, currency, quote date, "
                    "horizon and fees"
                )
            ref = subject.reference
            available_at = (
                ref.record.review.reviewed_at
                if isinstance(ref, ReviewedCashReference)
                else ref.published_at
            )
            if available_at > self.comparison_known_at or a.as_of > _market_date(
                available_at, a.market
            ):
                raise ValueError(
                    "reference was not assessed, reviewed or published by comparison known-at"
                )
            key = (a.ticker, a.share_class)
            if key in subjects:
                raise ValueError("stress comparison requires one reference per security")
            subjects.add(key)
            if (
                a.target_period_d0_return_fraction != 0
                or a.conditional_distribution is not None
                or a.alternatives
                or a.cash_recovery is not None
                or a.finite_growth is not None
            ):
                raise ValueError(
                    "stress comparison requires D0 break-even assumptions "
                    "and only common alternatives"
                )
        return self


def _rounded(value: object, places: int) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 50
        return finite_decimal(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def _native_base(result: dict[str, object]) -> dict[str, object]:
    return cast("dict[str, object]", result["base"])


def _source(subject: OwnerCashStressSubject, base: dict[str, object]) -> dict[str, object]:
    a = subject.assumptions
    ref = subject.reference
    report: OpportunityAssessment | OpportunityItem
    if isinstance(ref, ReviewedCashReference):
        record = ReviewedOpportunity.model_validate(ref.record.model_dump())
        report = record.assessment
        assessment_id = record.assessment_id
        review_context: dict[str, object] = {
            "private_review_matched": True,
            "reviewed_at": record.review.reviewed_at.isoformat(),
        }
    else:
        report = ref.item
        assessment_id = report.assessment_id
        review_context = {
            "private_review_matched": False,
            "published_generation": ref.published_generation,
            "published_at": ref.published_at.isoformat(),
        }
        # Do not infer the review from an ID carried by a public projection.
        if len(assessment_id) != 64 or any(c not in "0123456789abcdef" for c in assessment_id):
            raise ValueError("public comparison reference requires its assessment ID")
    if (
        report.market,
        report.ticker,
        report.share_class,
        report.currency,
        report.quote_date,
        report.as_of,
        report.horizon_end,
        finite_decimal(report.quote_price),
    ) != (
        a.market,
        a.ticker,
        a.share_class,
        a.currency,
        a.quote_date,
        a.as_of,
        a.horizon_end,
        a.quote_price_per_original_share,
    ):
        raise ValueError(
            "owner-cash assumptions differ from the reference security, dates or price"
        )
    matched = [case for case in report.scenarios if case.label == subject.center_label]
    if len(matched) != 1:
        raise ValueError("center label must identify one reference scenario")
    places = subject.recorded_value_decimal_places
    terminal = finite_decimal(matched[0].terminal_value)
    if _rounded(base["terminal_value_per_original_share"], places) != terminal:
        raise ValueError("owner-cash terms do not reproduce the reference center terminal value")
    if a.equity_discount is not None and (
        report.current_value_per_share is None
        or _rounded(base["current_d0_value_per_original_share"], places)
        != finite_decimal(report.current_value_per_share)
    ):
        raise ValueError("equity discount does not reproduce the reference current D0 value")
    return {
        "kind": ref.kind,
        "assessment_id": assessment_id,
        **review_context,
        "as_of": report.as_of.isoformat(),
        "center_label": subject.center_label,
        "recorded_value_decimal_places": places,
        "terminal_value_per_original_share": str(terminal),
        "current_value_per_original_share": (
            None if report.current_value_per_share is None else str(report.current_value_per_share)
        ),
        "current_value_reproduced": a.equity_discount is not None,
        "original_conclusion": report.conclusion,
    }


def _stress_result(inputs: OwnerCashSensitivityInput) -> dict[str, object]:
    # Only derived, individually valid hypothetical terms may be unavailable.
    # The authored center and reference have already been matched, and invalid
    # input or a broken comparison must still reject the entire request.
    try:
        result = calculate_owner_cash_sensitivity(inputs)
    except NegativeResidualEquityError:
        return {"result": None, "unavailable_reason": "negative_residual_equity"}
    if inputs.alternatives:
        (case,) = cast("list[dict[str, object]]", result["alternatives"])
        return {"result": {key: value for key, value in case.items() if key != "label"}}
    return {"result": _native_base(result)}


def _row(
    subject: OwnerCashStressSubject, stress: CommonOwnerCashStress, comparison_date: date
) -> dict[str, object]:
    a = subject.assumptions
    original = a.terms
    # These are independent operations on the authored next-year cash, terminal
    # pricing rate and available capital. The current discount and growth stay
    # fixed. In particular, repricing actual debt is not this rate operation.
    with localcontext() as ctx:
        ctx.prec = 50
        cash = original.next_annual_owner_cash * (1 - stress.owner_cash_reduction_fraction)
        terminal_rate = (
            original.terminal_required_return_fraction + stress.terminal_return_increase_fraction
        )
        has_positive_capital = original.terminal_net_capital > 0
        capital = (
            original.terminal_net_capital * stress.positive_net_capital_retained_fraction
            if has_positive_capital
            else original.terminal_net_capital
        )
    changes = [
        OneFactorAlternative(
            label="owner_cash_reduction",
            parameter="next_annual_owner_cash",
            amount=cash,
            basis="common comparison reduction in the authored next-year owner cash",
        ),
        OneFactorAlternative(
            label="terminal_return_increase",
            parameter="terminal_required_return_fraction",
            amount=terminal_rate,
            basis="common terminal pricing-rate increase, not an issuer borrowing rate",
        ),
    ]
    if has_positive_capital:
        changes.append(
            OneFactorAlternative(
                label="positive_net_capital_haircut",
                parameter="terminal_net_capital",
                amount=capital,
                basis="common haircut of positive authored realizable net capital",
            )
        )
    base = _native_base(calculate_owner_cash_sensitivity(a))
    source = _source(subject, base)
    one_factor = [
        {
            "label": change.label,
            **_stress_result(a.model_copy(update={"alternatives": (change,)})),
        }
        for change in changes
    ]
    if not has_positive_capital:
        one_factor.append(
            {
                "label": "positive_net_capital_haircut",
                "result": None,
                "unavailable_reason": "no_positive_terminal_net_capital",
            }
        )
    combined_terms = OwnerCashTerms.model_validate(
        {
            **original.model_dump(),
            "next_annual_owner_cash": cash,
            "cash_basis": changes[0].basis,
            "terminal_required_return_fraction": terminal_rate,
            "terminal_return_basis": changes[1].basis,
            "terminal_net_capital": capital,
            "capital_basis": changes[2].basis if has_positive_capital else original.capital_basis,
        }
    )
    return {
        "ticker": a.ticker,
        "share_class": a.share_class,
        "reference": source,
        "assessment_age_calendar_days": (comparison_date - a.as_of).days,
        "quote_price_per_original_share": str(a.quote_price_per_original_share),
        "quote_basis": a.quote_basis,
        "terminal_original_share_equivalent_count": str(a.terminal_original_share_equivalent_count),
        "share_basis": a.share_basis,
        "equity_discount": None
        if a.equity_discount is None
        else a.equity_discount.model_dump(mode="json"),
        "base": base,
        "one_factor": one_factor,
        "combined": {
            "applied_operations": [change.label for change in changes],
            **_stress_result(a.model_copy(update={"terms": combined_terms})),
        },
    }


def compare_owner_cash_stresses(inputs: OwnerCashStressComparisonInput) -> dict[str, object]:
    """Native-currency, pretax D0 comparison; preserve each report's own date and assumptions."""
    a = inputs.subjects[0].assumptions
    comparison_date = _market_date(inputs.comparison_known_at, a.market)
    return {
        "basis": "common_hypothetical_operations_not_a_macro_forecast",
        # Reproducing a reference value is not proof of the author's economic inputs.
        "assumptions_basis": "explicit_author_terms_not_independently_signed_terms",
        "comparison_known_at": inputs.comparison_known_at.isoformat(),
        "comparison_market_date": comparison_date.isoformat(),
        "market": a.market,
        "currency": a.currency,
        "quote_date": a.quote_date.isoformat(),
        "quote_age_calendar_days": (comparison_date - a.quote_date).days,
        "horizon_end": a.horizon_end.isoformat(),
        "buy_fee_bps": str(a.buy_fee_bps),
        "sell_fee_bps": str(a.sell_fee_bps),
        "target_period_d0_return_fraction": "0",
        "stress": inputs.stress.model_dump(mode="json"),
        "rows": [_row(subject, inputs.stress, comparison_date) for subject in inputs.subjects],
    }

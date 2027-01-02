"""One-condition strategy trials, independent of signed assessments and orders."""

from collections import Counter
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PlainSerializer, model_validator

from baibai_engine.opportunities.model import Amount, Nonnegative, Positive, Text
from baibai_engine.primitives.json import canonical_json

type Market = Literal["JP", "US"]
type Conclusion = Literal["supported", "undetermined", "not_supported"]
type RuleStatus = Literal["meets", "not_meet", "unavailable"]
type Cohort = Literal["both", "baseline_only", "proposal_only", "neither", "unknown"]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Count = Annotated[int, Field(ge=0)]
Fee = Annotated[Amount, Field(ge=0, lt=1)]
MinimumReturn = Annotated[Amount, Field(ge=-1)]
# Computed ratios need not have the precision of a signed source amount. Emit
# decimal strings without scientific notation, never a binary-float percentage.
ReturnFraction = Annotated[Decimal, PlainSerializer(lambda x: format(x, "f"), when_used="json")]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class BoundScenario(_Record):
    """A role explicitly bound by the researcher to one original scenario."""

    index: Count
    label: Text
    terminal_value: Nonnegative


class StrategySubject(_Record):
    assessment_id: Digest
    market: Market
    ticker: Text
    company_name: Text | None
    share_class: Text
    quote_price: Positive
    as_of: date
    quote_date: date
    horizon_end: date
    reviewed_at: AwareDatetime
    conclusion: Conclusion
    usual: BoundScenario | None
    recession: BoundScenario | None
    recession_unavailable_reason: Text | None = None

    @model_validator(mode="after")
    def bound_roles(self) -> Self:
        if not self.quote_date <= self.as_of < self.horizon_end:
            raise ValueError("strategy subject dates differ from an eligible assessment")
        if self.usual and self.recession and self.usual.index == self.recession.index:
            raise ValueError("usual and recession roles must identify distinct original scenarios")
        if (self.recession is None) != (self.recession_unavailable_reason is not None):
            raise ValueError("unbound recession role requires its reason only")
        return self


class StrategyScope(_Record):
    """One comparable recorded slice, not the whole market or historical backtest."""

    market: Market
    as_of: date
    quote_date: date
    horizon_end: date
    collection_sha256: Digest
    report_count: Annotated[int, Field(gt=0)]


class StrategyCost(_Record):
    """Illustrative proportional cost per side, not a recorded execution."""

    buy_fraction: Fee
    sell_fraction: Fee


class StrategyPolicy(_Record):
    label: Text
    usual_minimum_return: MinimumReturn
    recession_minimum_return: MinimumReturn | None


class StrategyProposal(_Record):
    baseline: StrategyPolicy
    proposal: StrategyPolicy
    cost: StrategyCost
    change_reason: Text

    @model_validator(mode="after")
    def one_changed_condition(self) -> Self:
        changed = sum(
            (
                self.baseline.usual_minimum_return != self.proposal.usual_minimum_return,
                self.baseline.recession_minimum_return != self.proposal.recession_minimum_return,
            )
        )
        if changed != 1:
            raise ValueError("compare one changed condition on the same evidence and costs")
        return self


class ReferenceCounts(_Record):
    supported: Count
    undetermined: Count
    not_supported: Count


class ComparisonCounts(_Record):
    both: Count
    baseline_only: Count
    proposal_only: Count
    neither: Count
    unknown: Count


class ComparisonCoverage(_Record):
    total: Count
    usual_bound: Count
    recession_bound: Count
    paired_decidable: Count


class ProposalEntryBound(_Record):
    """Reference buy-price ceiling for the trial at the display unit, not an order."""

    status: Literal["bounded", "below_display_unit", "unbounded", "unavailable"]
    maximum_price: ReturnFraction | None

    @model_validator(mode="after")
    def bound_price(self) -> Self:
        if (self.status == "bounded") != (self.maximum_price is not None) or (
            self.maximum_price is not None and self.maximum_price < 0
        ):
            raise ValueError("strategy entry bound differs from its status")
        return self


class ComparisonRow(_Record):
    assessment_id: Digest
    ticker: Text
    company_name: Text | None
    share_class: Text
    conclusion: Conclusion
    quote_price: Positive
    usual_label: Text | None
    recession_label: Text | None
    usual_terminal_value: Nonnegative | None
    recession_terminal_value: Nonnegative | None
    usual_return: ReturnFraction | None
    recession_return: ReturnFraction | None
    recession_unavailable_reason: Text | None
    baseline_status: RuleStatus
    proposal_status: RuleStatus
    cohort: Cohort
    proposal_entry_bound: ProposalEntryBound


class StrategyComparison(_Record):
    source: StrategyScope
    cost: StrategyCost
    baseline: StrategyPolicy
    proposal: StrategyPolicy
    change_reason: Text
    reference: ReferenceCounts
    counts: ComparisonCounts
    coverage: ComparisonCoverage
    rows: tuple[ComparisonRow, ...]
    input_sha256: Digest


def _price_factors(cost: StrategyCost) -> tuple[Fraction, Fraction]:
    return 1 + Fraction(cost.buy_fraction), 1 - Fraction(cost.sell_fraction)


def net_price_return(quote: Decimal, terminal: Decimal, cost: StrategyCost) -> Fraction:
    # The original-share price is neither an adjusted quote comparator nor
    # distribution cash. Fractions keep threshold and outcome comparisons exact.
    buy, sell = _price_factors(cost)
    entry = Fraction(quote) * buy
    proceeds = Fraction(terminal) * sell
    return (proceeds - entry) / entry


def _proposal_entry_bound(
    subject: StrategySubject, policy: StrategyPolicy, cost: StrategyCost
) -> ProposalEntryBound:
    terms = [(subject.usual, policy.usual_minimum_return)]
    if policy.recession_minimum_return is not None:
        terms.append((subject.recession, policy.recession_minimum_return))
    buy, sell = _price_factors(cost)
    ceilings = []
    for scenario, minimum in terms:
        if scenario is None:
            return ProposalEntryBound(status="unavailable", maximum_price=None)
        # With a nonnegative terminal value, a -100% threshold cannot impose a
        # finite maximum. The scenario still has to be bound to the original.
        if minimum == -1:
            continue
        ceilings.append(Fraction(scenario.terminal_value) * sell / (buy * (1 + Fraction(minimum))))
    if not ceilings:
        return ProposalEntryBound(status="unbounded", maximum_price=None)
    # Round downward only to the display unit, not an exchange tick. The
    # largest displayed price must never exceed the exact condition ceiling.
    return display_entry_bound(min(ceilings), subject.market)


def display_entry_bound(ceiling: Fraction, market: Market) -> ProposalEntryBound:
    """Floor a reference price to its currency display unit, not an exchange tick."""
    scale = 1 if market == "JP" else 100
    units = ceiling * scale
    floored = units.numerator // units.denominator
    if floored == 0 and units > 0:
        return ProposalEntryBound(status="below_display_unit", maximum_price=None)
    price = Decimal(floored) if scale == 1 else Decimal(f"{floored // 100}.{floored % 100:02d}")
    return ProposalEntryBound(status="bounded", maximum_price=price)


def display_return(value: Fraction | None) -> Decimal | None:
    if value is None:
        return None
    # This projection is for reading/plotting only; decisions use exact fractions.
    with localcontext() as ctx:
        ctx.prec = 50
        ctx.rounding = ROUND_HALF_EVEN
        return Decimal(value.numerator) / Decimal(value.denominator)


def _passes(value: Fraction | None, minimum: Decimal) -> bool | None:
    return None if value is None else value >= Fraction(minimum)


def _status(
    policy: StrategyPolicy, usual: Fraction | None, recession: Fraction | None
) -> RuleStatus:
    conditions = [_passes(usual, policy.usual_minimum_return)]
    if policy.recession_minimum_return is not None:
        conditions.append(_passes(recession, policy.recession_minimum_return))
    # A known false condition decides the conjunction, even with another missing
    # role. Missing values are never zero, and never count as failed on their own.
    if False in conditions:
        return "not_meet"
    if None in conditions:
        return "unavailable"
    return "meets"


def _cohort(baseline: RuleStatus, proposal: RuleStatus) -> Cohort:
    if "unavailable" in (baseline, proposal):
        return "unknown"
    if baseline == "meets":
        return "both" if proposal == "meets" else "baseline_only"
    return "proposal_only" if proposal == "meets" else "neither"


def compare_strategy(
    subjects: tuple[StrategySubject, ...], proposal: StrategyProposal, scope: StrategyScope
) -> StrategyComparison:
    """Compute matched policy results from the same fixed, review-bound price cases."""
    ordered = tuple(
        sorted(subjects, key=lambda item: (item.ticker, item.share_class, item.assessment_id))
    )
    if len(ordered) != scope.report_count:
        raise ValueError("strategy comparison differs from its fixed report count")
    if len({x.assessment_id for x in ordered}) != len(ordered) or len(
        {(x.ticker, x.share_class) for x in ordered}
    ) != len(ordered):
        raise ValueError("strategy comparison requires one fixed assessment per security")
    if any(
        (x.market, x.as_of, x.quote_date, x.horizon_end)
        != (scope.market, scope.as_of, scope.quote_date, scope.horizon_end)
        for x in ordered
    ):
        raise ValueError(
            "strategy comparison requires a single comparable market/date/horizon slice"
        )
    rows = []
    for subject in ordered:
        usual, recession = (
            None
            if case is None
            else net_price_return(subject.quote_price, case.terminal_value, proposal.cost)
            for case in (subject.usual, subject.recession)
        )
        baseline_status = _status(proposal.baseline, usual, recession)
        proposal_status = _status(proposal.proposal, usual, recession)
        rows.append(
            ComparisonRow(
                assessment_id=subject.assessment_id,
                ticker=subject.ticker,
                company_name=subject.company_name,
                share_class=subject.share_class,
                conclusion=subject.conclusion,
                quote_price=subject.quote_price,
                usual_label=subject.usual.label if subject.usual else None,
                recession_label=subject.recession.label if subject.recession else None,
                usual_terminal_value=subject.usual.terminal_value if subject.usual else None,
                recession_terminal_value=subject.recession.terminal_value
                if subject.recession
                else None,
                usual_return=display_return(usual),
                recession_return=display_return(recession),
                recession_unavailable_reason=subject.recession_unavailable_reason,
                baseline_status=baseline_status,
                proposal_status=proposal_status,
                cohort=_cohort(baseline_status, proposal_status),
                proposal_entry_bound=_proposal_entry_bound(
                    subject, proposal.proposal, proposal.cost
                ),
            )
        )
    reference = Counter(item.conclusion for item in ordered)
    cohorts = Counter(item.cohort for item in rows)
    fixed_input = {
        "source": scope.model_dump(mode="json"),
        "rules": proposal.model_dump(mode="json"),
        "subjects": [item.model_dump(mode="json") for item in ordered],
    }
    return StrategyComparison(
        source=scope,
        cost=proposal.cost,
        baseline=proposal.baseline,
        proposal=proposal.proposal,
        change_reason=proposal.change_reason,
        reference=ReferenceCounts(
            supported=reference["supported"],
            undetermined=reference["undetermined"],
            not_supported=reference["not_supported"],
        ),
        counts=ComparisonCounts(
            both=cohorts["both"],
            baseline_only=cohorts["baseline_only"],
            proposal_only=cohorts["proposal_only"],
            neither=cohorts["neither"],
            unknown=cohorts["unknown"],
        ),
        coverage=ComparisonCoverage(
            total=len(rows),
            usual_bound=sum(x.usual is not None for x in ordered),
            recession_bound=sum(x.recession is not None for x in ordered),
            paired_decidable=len(rows) - cohorts["unknown"],
        ),
        rows=tuple(rows),
        input_sha256=sha256(canonical_json(fixed_input).encode()).hexdigest(),
    )

"""Synthetic role-bound cases; no real reviewed assessment or account data."""

from datetime import UTC, date, datetime
from decimal import Decimal, localcontext

import pytest

from baibai_engine.strategy_lab.comparison import (
    BoundScenario,
    ProposalEntryBound,
    StrategyComparison,
    StrategyCost,
    StrategyPolicy,
    StrategyProposal,
    StrategyScope,
    StrategySubject,
    compare_strategy,
)

AS_OF = date(2026, 1, 5)
QUOTE_DATE = date(2026, 1, 5)
HORIZON = date(2027, 12, 31)
REVIEWED = datetime(2026, 1, 6, tzinfo=UTC)


def sample(ticker, usual, recession, *, quote="100", conclusion="undetermined"):
    return StrategySubject(
        assessment_id=f"{int(ticker):064x}",
        market="JP",
        ticker=ticker,
        company_name=f"Synthetic {ticker}",
        share_class="ordinary",
        quote_price=Decimal(quote),
        as_of=AS_OF,
        quote_date=QUOTE_DATE,
        horizon_end=HORIZON,
        reviewed_at=REVIEWED,
        conclusion=conclusion,
        usual=None
        if usual is None
        else BoundScenario(index=0, label="usual", terminal_value=Decimal(usual)),
        recession=None
        if recession is None
        else BoundScenario(index=3, label="particular downturn", terminal_value=Decimal(recession)),
        recession_unavailable_reason="two incomparable labels" if recession is None else None,
    )


def scope(size):
    return StrategyScope(
        market="JP",
        as_of=AS_OF,
        quote_date=QUOTE_DATE,
        horizon_end=HORIZON,
        collection_sha256="c" * 64,
        report_count=size,
    )


def rules(*, before="0.10", after="0.10", weak="-0.10"):
    return StrategyProposal(
        cost=StrategyCost(buy_fraction=Decimal("0.003"), sell_fraction=Decimal("0.003")),
        baseline=StrategyPolicy(
            label="B0", usual_minimum_return=Decimal(before), recession_minimum_return=None
        ),
        proposal=StrategyPolicy(
            label="B1",
            usual_minimum_return=Decimal(after),
            recession_minimum_return=None if weak is None else Decimal(weak),
        ),
        change_reason="Synthetic rule change, not an actual investment decision",
    )


def test_three_valued_rule_and_exclusive_partition_with_reference_not_baseline():
    subjects = (
        sample("1001", "125", "100", conclusion="not_supported"),
        sample("1002", "125", "70", conclusion="supported"),
        sample("1003", "80", "100"),
        sample("1004", "80", None),
        sample("1005", "125", None),
        sample("1006", None, "70"),
    )
    actual = compare_strategy(subjects, rules(), scope(len(subjects)))
    assert actual.reference.model_dump() == {"supported": 1, "undetermined": 4, "not_supported": 1}
    assert actual.counts.model_dump() == {
        "both": 1,
        "baseline_only": 1,
        "proposal_only": 0,
        "neither": 2,
        "unknown": 2,
    }
    assert actual.coverage.model_dump() == {
        "total": 6,
        "usual_bound": 5,
        "recession_bound": 4,
        "paired_decidable": 4,
    }
    by_ticker = {item.ticker: item for item in actual.rows}
    assert by_ticker["1001"].cohort == "both"
    assert by_ticker["1001"].conclusion == "not_supported"
    assert by_ticker["1002"].cohort == "baseline_only"
    assert by_ticker["1002"].conclusion == "supported"
    assert by_ticker["1004"].recession_return is None
    assert by_ticker["1004"].proposal_status == "not_meet"
    assert by_ticker["1005"].proposal_status == "unavailable"
    assert by_ticker["1005"].cohort == "unknown"
    assert by_ticker["1006"].baseline_status == "unavailable"
    assert by_ticker["1006"].proposal_status == "not_meet"
    assert by_ticker["1001"].recession_label == "particular downturn"


def test_loosened_one_condition_can_add_an_opportunity_not_assume_all_stricter():
    actual = compare_strategy(
        (sample("1001", "108", None),), rules(after="0.05", weak=None), scope(1)
    )
    assert actual.rows[0].cohort == "proposal_only"
    assert actual.counts.proposal_only == 1


@pytest.mark.parametrize(
    ("price", "terminal", "expected"),
    [
        ("997", "1103.3", "meets"),  # exactly +10% after both sides' costs
        ("100", "110.6619", "not_meet"),
        ("100", "110.6620", "meets"),
        ("100", "0", "not_meet"),
    ],
)
def test_exact_decimal_boundary_is_not_rounded_before_decision(price, terminal, expected):
    subject = sample("1001", terminal, "100", quote=price)
    with localcontext() as ctx:
        ctx.prec = 8  # result must not depend on caller arithmetic precision
        result = compare_strategy((subject,), rules(), scope(1))
    assert result.rows[0].baseline_status == expected
    if terminal == "1103.3":
        assert result.rows[0].usual_return == Decimal("0.10")
    if terminal == "0":
        assert result.rows[0].usual_return == Decimal("-1")


@pytest.mark.parametrize(
    ("market", "quote", "usual", "recession", "expected", "step"),
    [
        ("JP", "347.25", "399.6123", "311.4812", "344", "1"),
        ("US", "12.5", "15.25", "10.4", "11.48", "0.01"),
    ],
)
def test_proposal_entry_ceiling_uses_exact_thresholds_and_rounds_only_down(
    market, quote, usual, recession, expected, step
):
    subject = sample("1001", usual, recession, quote=quote).model_copy(update={"market": market})
    fixed = scope(1).model_copy(update={"market": market})
    rule = rules()
    result = compare_strategy((subject,), rule, fixed)
    bound = result.rows[0].proposal_entry_bound
    assert bound == ProposalEntryBound(status="bounded", maximum_price=Decimal(expected))
    at_limit = subject.model_copy(update={"quote_price": Decimal(expected)})
    above_limit = subject.model_copy(update={"quote_price": Decimal(expected) + Decimal(step)})
    assert compare_strategy((at_limit,), rule, fixed).rows[0].proposal_status == "meets"
    assert compare_strategy((above_limit,), rule, fixed).rows[0].proposal_status == "not_meet"
    assert result.rows[0].quote_price == Decimal(quote)
    assert result.rows[0].usual_terminal_value == Decimal(usual)
    assert result.rows[0].recession_terminal_value == Decimal(recession)


@pytest.mark.parametrize(
    ("usual", "recession", "before", "after", "weak", "status", "maximum"),
    [
        ("1103.3", None, "0.05", "0.10", None, "bounded", "997"),
        ("0", None, "0.05", "0.10", None, "bounded", "0"),
        ("0", None, "0.10", "-1", None, "unbounded", None),
        ("0", "100", "-1", "-1", "-0.10", "bounded", "110"),
        ("120", None, "0.10", "0.10", "-1", "unavailable", None),
        (None, "120", "0.10", "0.10", "-0.10", "unavailable", None),
        (None, None, "0.10", "-1", None, "unavailable", None),
    ],
)
def test_entry_ceiling_distinguishes_inactive_missing_zero_and_unbounded_conditions(
    usual, recession, before, after, weak, status, maximum
):
    subject = sample("1001", usual, recession)
    rule = rules(before=before, after=after, weak=weak)
    result = compare_strategy((subject,), rule, scope(1))
    assert result.rows[0].proposal_entry_bound == ProposalEntryBound(
        status=status, maximum_price=None if maximum is None else Decimal(maximum)
    )


@pytest.mark.parametrize(("market", "terminal"), [("JP", "0.5"), ("US", "0.005")])
def test_entry_ceiling_below_display_unit_is_not_a_zero_terminal(market, terminal):
    subject = sample("1001", terminal, None).model_copy(update={"market": market})
    fixed = scope(1).model_copy(update={"market": market})
    rule = rules(before="0.05", after="0.10", weak=None)
    result = compare_strategy((subject,), rule, fixed)
    assert result.rows[0].proposal_entry_bound == ProposalEntryBound(
        status="below_display_unit", maximum_price=None
    )


def test_entry_ceiling_projection_keeps_precision_outside_decimal_context():
    subject = sample("1001", "999999999999999999999999999999", None)
    rule = rules(before="0.1", after="-0.999999999999999999", weak=None)
    expected = compare_strategy((subject,), rule, scope(1)).rows[0].proposal_entry_bound
    with localcontext() as ctx:
        ctx.prec = 8
        actual = compare_strategy((subject,), rule, scope(1)).rows[0].proposal_entry_bound
    assert actual == expected
    assert actual is not None
    assert actual.maximum_price is not None
    assert actual.maximum_price > Decimal("1e47")


def test_input_order_does_not_change_digest_or_output_wire_and_amounts_remain_strings():
    first = sample("1001", "125", "100")
    second = sample("1002", "125", None)
    one = compare_strategy((first, second), rules(), scope(2))
    two = compare_strategy((second, first), rules(), scope(2))
    assert one == two
    body = one.model_dump(mode="json")
    assert StrategyComparison.model_validate(body) == one
    assert body["cost"] == {"buy_fraction": "0.003", "sell_fraction": "0.003"}
    assert body["rows"][0]["quote_price"] == "100"
    assert isinstance(body["rows"][0]["usual_return"], str)
    assert isinstance(body["rows"][0]["proposal_entry_bound"]["maximum_price"], str)
    assert body["rows"][1]["proposal_entry_bound"] == {
        "status": "unavailable",
        "maximum_price": None,
    }
    # Source identity, not a current quote or an implicit latest revaluation.
    assert (
        compare_strategy(
            (first, second), rules(), scope(2).model_copy(update={"collection_sha256": "d" * 64})
        ).input_sha256
        != one.input_sha256
    )


@pytest.mark.parametrize("bad", ["count", "date", "duplicate"])
def test_scope_mismatch_does_not_compare_different_slices_or_double_count_security(bad):
    subject = sample("1001", "125", "100")
    if bad == "count":
        subjects, fixed = (subject,), scope(2)
    elif bad == "date":
        subjects, fixed = (subject.model_copy(update={"quote_date": date(2026, 1, 4)}),), scope(1)
    else:
        subjects, fixed = (
            (subject, subject.model_copy(update={"assessment_id": "e" * 64})),
            scope(2),
        )
    with pytest.raises(ValueError, match="strategy comparison"):
        compare_strategy(subjects, rules(), fixed)


def test_reject_zero_or_two_condition_changes_and_ambiguous_roles():
    with pytest.raises(ValueError, match="one changed condition"):
        rules(weak=None)
    with pytest.raises(ValueError, match="one changed condition"):
        rules(after="0.05", weak="-0.10")
    original = sample("1001", "125", "100")
    raw = original.model_dump(mode="json")
    raw["recession"]["index"] = 0
    with pytest.raises(ValueError, match="distinct original scenarios"):
        StrategySubject.model_validate(raw)

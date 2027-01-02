from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256

import pytest
from pydantic import ValidationError

from baibai_engine.primitives.json import canonical_json
from baibai_engine.strategy_lab.comparison import StrategyCost
from baibai_engine.strategy_lab.historical_price import (
    HistoricalPriceCashAssumptions,
    HistoricalPriceInput,
    HistoricalPriceObservation,
    compare_historical_price_cash,
    observe_historical_prices,
    read_historical_price_input,
)


def _digest(value):
    return sha256(canonical_json(value).encode()).hexdigest()


def _input():
    sessions = (date(2026, 4, 2), date(2026, 4, 3))
    rows = [
        {
            "ticker": ticker,
            "lane": "growth_research",
            "current_roster_absent": False,
            "first_open": "100",
            "last_close": str(end),
            "unresolved": [],
        }
        for ticker, end in zip(("1001", "1002", "1003", "1004"), (80, 90, 110, 130), strict=True)
    ]
    # The old member survives the denominator, not a later roster filter.
    rows.extend(
        [
            {
                "ticker": "1005",
                "lane": "alternative_financial_research",
                "current_roster_absent": True,
                "first_open": None,
                "last_close": None,
                "unresolved": [
                    {
                        "session": sessions[0],
                        "reasons": ["action_or_unproved_share_unit", "reported_no_trade"],
                    },
                    {"session": sessions[1], "reasons": ["missing_primary_row"]},
                ],
            },
            {
                "ticker": "1006",
                "lane": "input_review",
                "current_roster_absent": False,
                "first_open": "100",
                "last_close": "105",
                "unresolved": [],
            },
        ]
    )
    tickers = [row["ticker"] for row in rows]
    current_only = ["2001", "2002"]
    source = {
        "market": "JP",
        "method": "opportunity-discovery-v3",
        "as_of": date(2026, 4, 1),
        "selection_published_at": datetime(2026, 4, 1, 12, tzinfo=UTC),
        "first_verified_readback_at": datetime(2026, 4, 1, 13, tzinfo=UTC),
        "first_session": sessions[0],
        "last_session": sessions[1],
        "session_count": len(sessions),
        "population_count": len(rows),
        "outcome_received_through": datetime(2026, 4, 3, 8, tzinfo=UTC),
    }
    lineage = {
        "old_generation_id": "old",
        "old_selection_id": "selection-old-opportunity-discovery-v3",
        "old_header_sha256": "a" * 64,
        "old_selection_sha256": "b" * 64,
        "old_readback_receipt_sha256": "c" * 64,
        "old_evaluation_time": datetime(2026, 4, 1, 11, tzinfo=UTC),
        "old_universe_sha256": _digest(tickers),
        "current_generation_id": "current",
        "current_header_sha256": "d" * 64,
        "current_selection_sha256": "e" * 64,
        "current_universe_sha256": _digest(
            sorted(
                [row["ticker"] for row in rows if not row["current_roster_absent"]] + current_only
            )
        ),
        "outcome_fixed_at": datetime(2026, 4, 3, 9, tzinfo=UTC),
        "calendar_input_sha256": "f" * 64,
        "price_head_sha256": "1" * 64,
        "sessions": [
            {
                "session": day,
                "request_id": f"day-{index}",
                "pack_sha256": "2" * 64,
                "receipt_fingerprint_sha256": str(index + 3) * 64,
                "received_at": datetime.combine(day, datetime.min.time(), tzinfo=UTC).replace(
                    hour=8
                ),
            }
            for index, day in enumerate(sessions)
        ],
    }
    return {
        "source": source,
        "lineage": lineage,
        "rows": rows,
        "current_only_tickers": current_only,
    }


def test_observed_nearest_rank_and_all_original_members(tmp_path):
    fixed = HistoricalPriceInput.model_validate(_input())
    result = observe_historical_prices(fixed)
    assert tuple(group.lane for group in result.groups) == (
        "growth_research",
        "alternative_financial_research",
        "input_review",
        "no_current_hypothesis",
    )
    growth, alternative, review, no_hypothesis = result.groups
    assert (growth.p25, growth.median, growth.p75) == (
        Decimal("-0.2"),
        Decimal("-0.1"),
        Decimal("0.1"),
    )
    assert alternative.population == alternative.unresolved == 1
    assert alternative.observed == 0
    assert alternative.p25 is alternative.median is alternative.p75 is None
    assert review.median == Decimal("0.05")
    assert no_hypothesis.population == 0
    assert no_hypothesis.median is None
    assert result.coverage.population == 6
    assert result.coverage.observed == 5
    assert result.coverage.unresolved == result.coverage.old_only_current == 1
    assert result.coverage.current_only_excluded == 2
    assert result.coverage.unresolved_reasons.reported_no_trade == 1
    assert result.coverage.unresolved_reasons.missing_primary_row == 1
    assert result.coverage.unresolved_reasons.action_or_unproved_share_unit == 1
    # Overlapping reasons explain one unresolved member, rather than three failed outcomes.
    assert result.input_sha256 == _digest(fixed.model_dump(mode="json"))
    public = result.model_dump(mode="json")
    assert set(public) == {
        "source",
        "basis",
        "dividends_excluded",
        "groups",
        "coverage",
        "input_sha256",
    }
    assert "rows" not in public
    assert "lineage" not in public
    assert public["groups"][0]["median"] == "-0.1"
    assert HistoricalPriceObservation.model_validate_json(result.model_dump_json()) == result
    path = tmp_path / "input.json"
    path.write_text(fixed.model_dump_json())
    assert read_historical_price_input(path) == fixed


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("lost_member", "fixed original universe"),
        ("new_member", "fixed original universe"),
        ("duplicate_member", "fixed original universe"),
        ("current_only_overlap", "roster comparison"),
        ("current_roster_flag", "roster comparison"),
        ("outcome_missing_endpoint", "all-or-none"),
        ("unresolved_endpoints", "not observed endpoints"),
        ("no_reason", "must have reasons"),
        ("outside_session", "outside its sessions"),
        ("duplicate_session", "fixed source chronology"),
        ("received_before_close", "after-close receipt"),
        ("published_after_entry", "forward, observed interval"),
        ("outcome_future", "fixed source chronology"),
        ("wrong_selection_id", "fixed source chronology"),
        ("unrecognized_lane", "literal_error"),
    ],
)
def test_bad_fixed_input_rejects(change, error):
    value = _input()
    if change == "lost_member":
        value["rows"].pop()
    elif change == "new_member":
        value["rows"][0]["ticker"] = "9001"
    elif change == "duplicate_member":
        value["rows"][1]["ticker"] = "1001"
    elif change == "current_only_overlap":
        value["current_only_tickers"][0] = "1006"
    elif change == "current_roster_flag":
        value["rows"][0]["current_roster_absent"] = True
    elif change == "outcome_missing_endpoint":
        value["rows"][0]["last_close"] = None
    elif change == "unresolved_endpoints":
        value["rows"][4]["first_open"] = "100"
        value["rows"][4]["last_close"] = "100"
    elif change == "no_reason":
        value["rows"][4]["unresolved"] = []
    elif change == "outside_session":
        value["rows"][4]["unresolved"][1]["session"] = date(2026, 4, 4)
    elif change == "duplicate_session":
        value["lineage"]["sessions"][1]["session"] = value["lineage"]["sessions"][0]["session"]
    elif change == "received_before_close":
        value["lineage"]["sessions"][0]["received_at"] = datetime(2026, 4, 2, 6, tzinfo=UTC)
    elif change == "published_after_entry":
        value["source"]["first_verified_readback_at"] = datetime(2026, 4, 2, tzinfo=UTC)
    elif change == "outcome_future":
        value["lineage"]["outcome_fixed_at"] = datetime(2026, 4, 3, 7, tzinfo=UTC)
    elif change == "wrong_selection_id":
        value["lineage"]["old_selection_id"] = "selection-other-opportunity-discovery-v3"
    elif change == "unrecognized_lane":
        value["rows"][0]["lane"] = "conditional_event_research"
    with pytest.raises(ValidationError, match=error):
        HistoricalPriceInput.model_validate(value)


def test_quantiles_use_exact_fraction_order_before_decimal_display():
    value = _input()
    value["rows"][0].update(first_open="999", last_close="1000")
    value["rows"][1].update(first_open="997", last_close="998")
    value["rows"][2].update(first_open="995", last_close="996")
    value["rows"][3].update(first_open="993", last_close="994")
    result = observe_historical_prices(HistoricalPriceInput.model_validate(value))
    growth = result.groups[0]
    assert Decimal("0.001003") < growth.median < Decimal("0.001004")
    assert growth.p25 < growth.median < growth.p75


def test_public_group_cannot_assert_values_for_unobserved_members():
    result = observe_historical_prices(HistoricalPriceInput.model_validate(_input()))
    invalid = result.model_dump(mode="json")
    invalid["groups"][1]["median"] = "0.1"
    with pytest.raises(ValidationError, match="unobserved group"):
        HistoricalPriceObservation.model_validate(invalid)


def test_private_reader_rejects_duplicate_member(tmp_path):
    fixed = HistoricalPriceInput.model_validate(_input())
    raw = fixed.model_dump_json().replace('"market":"JP"', '"market":"JP","market":"JP"')
    path = tmp_path / "duplicate.json"
    path.write_text(raw)
    with pytest.raises(ValueError, match="ambiguous JSON object"):
        read_historical_price_input(path)


def test_historical_price_cost_sensitivity_keeps_scope_and_exact_zero():
    from baibai_engine.strategy_lab.comparison import StrategyCost
    from baibai_engine.strategy_lab.historical_price import historical_price_cost_sensitivity

    value = _input()
    value["rows"][2]["last_close"] = "120"
    fixed = HistoricalPriceInput.model_validate(value)
    old = observe_historical_prices(fixed)
    result = historical_price_cost_sensitivity(
        fixed, StrategyCost(buy_fraction=Decimal(".08"), sell_fraction=Decimal(".10"))
    )
    assert (
        result["scope"] == "descriptive_unmatched_cohort_cost_sensitivity_not_trading_performance"
    )
    assert result["source"] == old.source.model_dump(mode="json")
    assert result["input_sha256"] == old.input_sha256
    assert result["cost"] == {"buy_fraction": "0.08", "sell_fraction": "0.1"}
    p10 = "-0." + "3" * 50
    growth, alternative, review, none = result["groups"]
    assert growth["lane"] == "growth_research"
    assert growth["members"] == {
        "population": 4,
        "observed": 4,
        "unresolved": 0,
        "positive_observed": 1,
        "zero_observed": 1,
        "possible_positive_population_count": [1, 1],
        "p10": {"observed": p10, "population_lower": p10, "population_upper": p10},
        "median": {"observed": "-0.25", "population_lower": "-0.25", "population_upper": "-0.25"},
    }
    whole = result["all_lanes"]
    assert (whole["population"], whole["observed"], whole["unresolved"]) == (6, 5, 1)
    assert whole["possible_positive_population_count"] == [1, 2]
    assert whole["p10"] == {"observed": p10, "population_lower": None, "population_upper": p10}
    assert whole["median"] == {
        "observed": "-0.125",
        "population_lower": "-0.25",
        "population_upper": "-0.125",
    }
    assert growth["other_lanes"]["median"] == {
        "observed": "-0.125",
        "population_lower": None,
        "population_upper": "-0.125",
    }
    assert alternative["members"]["population"] == 1
    assert alternative["members"]["observed"] == 0
    assert alternative["members"]["possible_positive_population_count"] == [0, 1]
    assert alternative["members"]["p10"] == {
        "observed": None,
        "population_lower": None,
        "population_upper": None,
    }
    assert review["members"]["median"]["observed"] == "-0.125"
    assert none["members"]["population"] == 0
    assert none["members"]["possible_positive_population_count"] == [0, 0]
    assert none["other_lanes"] == whole
    assert observe_historical_prices(fixed) == old
    zero = historical_price_cost_sensitivity(
        fixed, StrategyCost(buy_fraction=Decimal(0), sell_fraction=Decimal(0))
    )
    for group, legacy in zip(zero["groups"], old.groups, strict=True):
        assert group["lane"] == legacy.lane
        assert group["members"]["median"]["observed"] == (
            format(legacy.median, "f") if legacy.median is not None else None
        )


def test_historical_cash_comparison_keeps_raw_scope_exact_threshold_and_missing_bounds():
    value = _input()
    # One elapsed calendar day, two observed sessions. At these illustrative
    # costs and cash return, 120.12 is exactly at parity; the next is below it.
    value["rows"][2]["last_close"] = "120.12"
    value["rows"][3]["last_close"] = "120.119999"
    fixed = HistoricalPriceInput.model_validate(value)
    raw = observe_historical_prices(fixed)
    comparison = compare_historical_price_cash(
        fixed,
        HistoricalPriceCashAssumptions(
            cash_annual_return=Decimal(".365"),
            cost=StrategyCost(buy_fraction=Decimal(".08"), sell_fraction=Decimal(".1")),
        ),
    )
    assert comparison.matches_observation(raw)
    assert comparison.input_sha256 == raw.input_sha256
    assert comparison.period_days == 1
    assert comparison.cash_period_return == Decimal(".001")
    assert comparison.minimum_price_return == Decimal(".2012")
    growth, alternative, review, empty = comparison.groups
    assert growth.cash_meets_observed == 1
    assert growth.median_cash_excess == Decimal("-.251")
    assert growth.possible_cash_meets_population_max == 1
    assert alternative.median_cash_excess is None
    assert alternative.cash_meets_observed == 0
    assert alternative.possible_cash_meets_population_max == 1
    assert review.cash_meets_observed == 0
    assert empty.median_cash_excess is None
    assert empty.cash_meets_observed == 0
    assert empty.possible_cash_meets_population_max == 0
    assert observe_historical_prices(fixed) == raw
    assert "rows" not in comparison.model_dump(mode="json")


def test_historical_price_cost_cli_reads_exact_input_only(tmp_path, capsys):
    import json

    from baibai_engine.cli.strategy import main

    fixed = HistoricalPriceInput.model_validate(_input())
    path = tmp_path / "input.json"
    path.write_text(fixed.model_dump_json())
    original = path.read_bytes()
    args = ["price-cost", "--input", str(path), "--buy-fraction", ".003", "--sell-fraction", ".02"]
    assert main(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["input_sha256"] == observe_historical_prices(fixed).input_sha256
    assert out["cost"] == {"buy_fraction": "0.003", "sell_fraction": "0.02"}
    assert "rows" not in out
    assert "lineage" not in out
    assert '"ticker"' not in json.dumps(out)
    assert path.read_bytes() == original
    with pytest.raises(SystemExit) as missing:
        main(args[:-2])
    assert missing.value.code == 2
    assert capsys.readouterr().out == ""
    for bad in ("-0.01", "1", "NaN", "Infinity", "not-a-rate"):
        assert main([*args[:-1], bad]) == 2
        assert capsys.readouterr().out == ""
        assert path.read_bytes() == original

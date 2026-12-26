"""Synthetic reduced method comparisons; no production reports or rows."""

from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256

import pytest
from pydantic import ValidationError

from baibai_engine.primitives.json import canonical_json
from baibai_engine.strategy_lab.discovery_method import (
    DiscoveryMethodComparison,
    DiscoveryMethodInput,
    DiscoveryMethodRow,
    DiscoveryMethodScope,
    DiscoveryResearchCase,
    DiscoverySelectionReceipt,
    HistoricalCashSensitivity,
    ReportedAnnualCashCase,
    compare_discovery_method,
)


def receipt(version):
    return DiscoverySelectionReceipt(
        generation_id=f"synthetic-{version}",
        selection_id=f"selection-synthetic-{version}-opportunity-discovery-v{version}",
        method=f"opportunity-discovery-v{version}",
        header_sha256=str(version) * 64,
        selection_sha256=str(version + 1) * 64,
        evaluation_time=datetime(2026, 1, 5, version, tzinfo=UTC),
        published_at=datetime(2026, 1, 5, version, 20, tzinfo=UTC),
    )


def sample(
    ticker, *, added=True, paths=(), before="no_current_hypothesis", after=None, event=False
):
    return DiscoveryMethodRow(
        ticker=ticker,
        prior_financial_paths=paths,
        reported_cash_added=added,
        prior_lane=before,
        new_lane=after or before,
        nonpublic_event=event,
    )


def example(ticker="1001"):
    return DiscoveryResearchCase(
        ticker=ticker,
        company_name="Synthetic cash company",
        reported=ReportedAnnualCashCase(
            source_doc_id="SABC1234",
            financial_payload_sha256="f" * 64,
            period_start=date(2024, 11, 1),
            period_end=date(2025, 10, 31),
            consolidation_basis="consolidated",
            operating_cash_yen=120_000_000,
            capex_yen=20_000_000,
            cash_after_capex_yen=100_000_000,
            reported_cash_yield=Decimal("0.075"),
        ),
        interpretation=HistoricalCashSensitivity(
            cash_after_adjustments_yen=20_000_000,
            prior_year_cash_after_adjustments_yen=15_000_000,
            adjustment_basis="Synthetic working-capital and tax sensitivity, not recorded cash.",
            decision_question="Can recurring cash fund future investment?",
            research_conclusion="No purchase conclusion; one filing is insufficient.",
        ),
    )


def fixed(rows=None, case=None):
    if rows is None:
        rows = (
            sample("1001", after="alternative_financial_research"),
            sample("1002", paths=("earning_power",), before="growth_research"),
            sample("1003", before="conditional_event_research", event=True),
            sample("1004", after="input_review"),
            sample("1005", added=False),
            sample("1006", before="growth_research"),
        )
    return DiscoveryMethodInput(
        source=DiscoveryMethodScope(
            as_of=date(2026, 1, 5),
            population_count=len(rows),
            before=receipt(3),
            after=receipt(4),
            stock_plan_sha256="a" * 64,
            universe_sha256=sha256(
                canonical_json(tuple(x.ticker for x in rows)).encode()
            ).hexdigest(),
            price_inputs_sha256="b" * 64,
            common_rows_sha256="c" * 64,
            financial_economics_receipt_sha256="d" * 64,
        ),
        rows=rows,
        research_case=case,
    )


def test_distinct_research_coverage_measures_and_private_input_not_in_view():
    source = fixed(case=example())
    result = compare_discovery_method(source)
    assert result.counts.model_dump() == {
        "reported_cash_added": 5,
        "ordinary_added": 4,
        "nonpublic_event_overlap": 1,
        "prior_finance_paths_absent": 4,
        "lane_changed": 2,
        "changed_to_research": 1,
        "changed_to_input_review": 1,
    }
    assert result.research_case is not None
    assert result.research_case.prior_lane == "no_current_hypothesis"
    assert result.research_case.new_lane == "alternative_financial_research"
    assert result.research_case.prior_finance_paths_absent
    assert result.research_case.reported.cash_after_capex_yen == 100_000_000
    assert result.research_case.interpretation.cash_after_adjustments_yen == 20_000_000
    wire = result.model_dump_json()
    assert "financial_payload_sha256" not in wire
    assert "generation_id" not in wire
    assert '"rows"' not in wire
    assert DiscoveryMethodComparison.model_validate_json(wire) == result
    assert (
        compare_discovery_method(DiscoveryMethodInput.model_validate_json(source.model_dump_json()))
        == result
    )
    b = source.model_dump(mode="json")
    b["source"]["common_rows_sha256"] = "1" * 64
    assert (
        compare_discovery_method(DiscoveryMethodInput.model_validate(b)).input_sha256
        != result.input_sha256
    )


@pytest.mark.parametrize(
    "bad", ["duplicate", "missing", "universe", "order", "unadded_case", "bad_receipt"]
)
def test_reject_wrong_scope_row_or_receipt(bad):
    source = fixed(case=example()).model_dump(mode="json")
    if bad == "duplicate":
        source["rows"][1] = source["rows"][0]
    elif bad == "missing":
        source["rows"].pop()
    elif bad == "universe":
        source["source"]["universe_sha256"] = "1" * 64
    elif bad == "order":
        source["rows"] = list(reversed(source["rows"]))
    elif bad == "bad_receipt":
        source["source"]["before"]["selection_id"] = "wrong"
    else:
        source["research_case"]["ticker"] = "1005"
    with pytest.raises(ValidationError):
        DiscoveryMethodInput.model_validate(source)


def test_old_lanes_and_paths_not_claimed_changed_without_added_coordinate():
    with pytest.raises(ValueError, match="lane change"):
        sample("1001", added=False, after="input_review")
    with pytest.raises(ValueError, match="lane change"):
        sample("1001", paths=("earning_power",), after="input_review")
    with pytest.raises(ValueError, match="lane change"):
        sample("1001", before="growth_research", after="input_review")
    with pytest.raises(ValueError, match="lane change"):
        sample("1001", event=True, after="input_review")
    with pytest.raises(ValueError, match="canonical"):
        sample("1001", paths=("earning_power", "earning_power"))


def test_reported_annual_arithmetic_and_analyst_sensitivity_are_separate():
    report = example().reported.model_dump(mode="json")
    report["cash_after_capex_yen"] = 20_000_000
    with pytest.raises(ValueError, match="arithmetic"):
        ReportedAnnualCashCase.model_validate(report)
    report = example().reported.model_dump(mode="json")
    report["period_start"] = "2025-08-01"
    with pytest.raises(ValueError, match="period"):
        ReportedAnnualCashCase.model_validate(report)


def test_no_new_coordinates_is_a_valid_experiment_not_performance():
    result = compare_discovery_method(fixed(rows=(sample("1001", added=False),)))
    assert result.counts.reported_cash_added == result.counts.lane_changed == 0
    assert result.research_case is None


@pytest.mark.parametrize(
    "invalid", ["SABC123", "Sabc1234", "SABC1234.pdf", "SABC1234?x=1", "S/../123"]
)
def test_reported_filing_identity_matches_only_canonical_public_edinet_path(invalid):
    report = example().reported.model_dump(mode="json")
    report["source_doc_id"] = invalid
    with pytest.raises(ValidationError):
        ReportedAnnualCashCase.model_validate(report)

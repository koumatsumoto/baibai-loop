"""資本異動後の自己株未確認は事業否定ではなく、既存の入力確認へ残す。"""

from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from tests.engine.machine_analysis.screening.test_economic_path_inputs import (
    _reported_cash_payload,
    active,
    project,
)
from tests.engine.machine_analysis.screening.test_financial_input_review import (
    case,
    current,
    project_unchanged,
)
from tests.engine.machine_analysis.screening.test_full_fy_fallback import AS_OF, documents
from tests.engine.machine_analysis.screening.test_unresolved_financial_input_review import (
    unresolved_case,
)
from tests.helpers.model_generation import materialize_generation

from baibai_engine.machine_analysis.generation.assembly import CompanyModelInputs, generate_models
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    CapitalAction,
    CompletedOrdinaryIssueDelta,
    CompletedOrdinaryTreasuryPurchase,
    CompletedStockExchange,
    EdinetCompletedTreasuryDisposalAction,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetCompletedPostPeriodTreasuryDisposal,
    EdinetPaidPairCorrectionBarrier,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.screening.policies.discovery import project_discovery_row

REASON = "indeterminate_treasury_after_capital_action"


@pytest.mark.parametrize("unresolved", [False, True])
@pytest.mark.parametrize("expansion", [False, True])
@pytest.mark.parametrize("technical", [False, True])
def test_capital_action_gap_keeps_existing_hypothesis_without_clearing_failures(
    unresolved, expansion, technical
):
    data = (
        unresolved_case(expansion=expansion, technical=technical)
        if unresolved
        else case(expansion=expansion, technical=technical, reason="missing_capital_basis")
    )
    expected = project_unchanged(data)
    data["company_financials"]["earnings_price"]["unavailable_reason"] = REASON
    actual = project_unchanged(data)
    assert "financial:missing_capital_basis" in expected["missing"]
    assert actual == {
        **expected,
        "missing": sorted(
            f"financial:{REASON}" if v == "financial:missing_capital_basis" else v
            for v in expected["missing"]
        ),
    }
    assert actual["matched_paths"]["financial"] == actual["coordinates"] == []
    assert actual["screening_lane"] == "input_review"
    assert data["company_financials"]["earnings_price"]["shares_ex_treasury"] is None
    assert data["company_financials"]["earnings_price"]["market_cap_yen"] is None


@pytest.mark.parametrize(
    "problem",
    ["conflicting_actions", "invalid_shares", "unknown_reason", "missing_business", "old_price"],
)
def test_action_word_or_missing_coordinate_is_not_blanket_input_review(problem):
    data = case(reason=REASON, technical=False)
    earnings = data["company_financials"]["earnings_price"]
    if problem == "conflicting_actions":
        earnings["unavailable_reason"] = "conflicting_capital_actions"
    elif problem == "invalid_shares":
        earnings["shares_ex_treasury"] = 0.0
    elif problem == "unknown_reason":
        earnings["unavailable_reason"] = "unknown_capital_action_failure"
    elif problem == "missing_business":
        current(data, "annual_ttm")["metrics"]["operating_margin"].update(
            value=None, reason="not_observed"
        )
    else:
        earnings["price_date"] = "2026-11-12"
    row = project_unchanged(data)
    assert row["screening_lane"] == "no_current_hypothesis"
    assert not any(k.startswith("financial:") for k in row["missing"])


@pytest.mark.parametrize("expansion", [False, True])
def test_complete_share_basis_does_not_stay_in_input_review(expansion):
    missing = case(reason=REASON, expansion=expansion, technical=False)
    valid = case(expansion=expansion, technical=False)
    before = project_unchanged(missing)
    after = project_unchanged(valid)
    assert before["financial_state"] == after["financial_state"]
    assert before["technical_state"] == after["technical_state"]
    assert before["screening_lane"] == "input_review"
    assert after["screening_lane"] == "alternative_financial_research"
    assert after["matched_paths"]["financial"] == [
        "business_expansion" if expansion else "earning_power"
    ]
    assert not any(k.startswith("financial:") for k in after["missing"])


def native_generation(
    *, completed_action, delta=False, exchange=None, treasury_event=None, company_documents=None
):
    action = CapitalAction(
        ticker="1001",
        issued_shares=130,
        effective_date=date(2025, 7, 1),
        published_on=date(2025, 7, 2),
        received_at=datetime(2025, 7, 2, tzinfo=UTC),
        source_url="https://example.invalid/synthetic",
        source_sha256="a" * 64,
        disclosure_number="synthetic-completed-conversion",
        description="completed common-share conversion",
    )
    if delta:
        action = CompletedOrdinaryIssueDelta(
            ticker=action.ticker,
            issued_shares_delta=30,
            source_period_end=date(2025, 3, 31),
            paid_on=action.effective_date,
            published_on=date(2025, 7, 2),
            received_at=action.received_at,
            source_url=action.source_url,
            source_sha256=action.source_sha256,
            disclosure_number=action.disclosure_number,
        )
    if exchange is not None:
        action = exchange
    if treasury_event is not None:
        action = treasury_event
    release = InputRelease(release_id="capital-review-fixture", manifest_sha256="b" * 64)
    return materialize_generation(
        generate_models(
            generation_id="capital-review-fixture-generation",
            as_of=AS_OF,
            evaluation_time=datetime(2025, 9, 1, tzinfo=UTC),
            inputs={
                "market": InputSnapshot(
                    kind="lake_release",
                    reference=release.release_id,
                    sha256=release.manifest_sha256,
                )
            },
            financial_release=release,
            subjects=("1001",),
            companies=(
                CompanyModelInputs(
                    ticker="1001",
                    financial_documents=documents()
                    if company_documents is None
                    else company_documents,
                    adjusted_bars=(PriceBar(AS_OF, 10.0, None),),
                    adjustment_events=(),
                    sector="情報・通信業",
                    capital_actions=(action,) if completed_action else (),
                    market_context={"master": {"sector_33": "情報・通信業"}},
                ),
            ),
            trading_dates=(AS_OF,),
            expected_price_date=AS_OF,
            ttm_rules=DEFAULT_TTM_RULES,
            external_observations={},
            market_context=None,
            market_context_revision="synthetic-v1",
        )
    )


def test_normal_generation_retains_action_unknown_in_review_not_pricing():
    control = native_generation(completed_action=False)
    fixed = native_generation(completed_action=True)
    before = fixed.model_dump_json()
    row = project_discovery_row("1001", models=fixed.models, metadata=fixed)
    original = project_discovery_row("1001", models=control.models, metadata=control)
    assert row["financial_state"] == original["financial_state"] == "input_unresolved"
    assert row["technical_state"] == "unavailable"
    assert row["screening_lane"] == "input_review"
    assert row["matched_paths"]["financial"] == row["coordinates"] == []
    assert [s for s in row["missing"] if s.startswith("financial:")] == [f"financial:{REASON}"]
    assert row["capital_action"]["observations"] == 1
    cf = next(model.payload for model in fixed.models if model.model_id == "company_financials")
    assert cf["earnings_price"]["unavailable_reason"] == REASON
    for key in ("shares_ex_treasury", "market_cap_yen", "earnings_yield"):
        assert cf["earnings_price"][key] is None
    assert cf["capital_action_evidence"][0]["issued_shares"] == 130
    assert fixed.model_dump_json() == before


def test_normal_generation_exposes_delta_source_without_inventing_new_basis():
    fixed = native_generation(completed_action=True, delta=True)
    row = project_discovery_row("1001", models=fixed.models, metadata=fixed)
    assert row["screening_lane"] == "input_review"
    assert row["coordinates"] == []
    assert row["capital_action"]["observations"] == 1
    assert [s for s in row["missing"] if s.startswith("financial:")] == [f"financial:{REASON}"]
    cf = next(model.payload for model in fixed.models if model.model_id == "company_financials")
    assert cf["earnings_price"]["unavailable_reason"] == REASON
    assert cf["earnings_price"]["market_cap_yen"] is None
    source = cf["capital_action_evidence"][0]
    assert source["description"] == "completed_post_period_ordinary_issue_delta"
    assert source["issued_shares_delta"] == 30
    assert source["paid_on"] == "2025-07-01"
    assert source["source_period_end"] == "2025-03-31"
    assert "issued_shares" not in source


def completed_exchange(*, effective, new_group):
    return CompletedStockExchange(
        ticker="1001",
        effective_date=effective,
        received_at=datetime(2025, 8, 20, tzinfo=UTC),
        source_url="https://example.invalid/synthetic",
        source_sha256="a" * 64,
        disclosure_number="synthetic-completed-stock-exchange",
        documented_on=effective,
        parent_legal_name="親株式会社",
        child_legal_name="子株式会社",
        ordinary_shares_delivered=30,
        new_consolidation=new_group,
        description="completed_stock_exchange_notice"
        if new_group
        else "completed_stock_exchange_legal_post",
    )


def positive_growth_documents():
    rows = []
    for row in documents(prior_quarter=True):
        edits = {"equity": 800.0, "total_assets": 2000.0, "equity_to_asset_ratio": 0.4}
        if row.fiscal_period == "1Q" and row.period_end == date(2024, 6, 30):
            edits.update(sales=300.0, operating_profit=45.0, profit=30.0)
        rows.append(replace(row, **edits))
    return rows


@pytest.mark.parametrize("observed_scope_flag", [False, True])
def test_exchange_keeps_real_price_and_history_but_not_old_scope_growth_or_ratios(
    observed_scope_flag,
):
    rows = positive_growth_documents()
    effective = date(2025, 5, 1) if observed_scope_flag else date(2025, 7, 1)
    if observed_scope_flag:
        # Post-event reporting of an actual new capital pair, with the filing's
        # explicit changed-consolidation flag. Annual operands still belong to
        # the old group, as in the 2689 balance-only first consolidation.
        rows = [
            replace(
                row,
                shares_outstanding=140.0,
                treasury_shares=20.0,
                document_payload='{"SigChgInC":"true"}',
            )
            if row.period_end == date(2025, 6, 30)
            else row
            for row in rows
        ]
    action = completed_exchange(
        effective=effective, new_group=None if observed_scope_flag else True
    )
    control = native_generation(completed_action=False, company_documents=rows)
    fixed = native_generation(completed_action=True, exchange=action, company_documents=rows)
    before = project_discovery_row("1001", models=control.models, metadata=control)
    after = project_discovery_row("1001", models=fixed.models, metadata=fixed)
    assert before["financial_state"] == "research_candidate"
    assert after["financial_state"] == "input_unresolved"
    assert after["screening_lane"] == "input_review"
    assert after["matched_paths"] == {"financial": [], "growth": []}
    assert after["coordinates"] == []
    assert "financial:post_combination_scope_unobserved" in after["missing"]
    assert after["price"] == before["price"]
    assert after["price_ready"] == before["price_ready"]
    assert fixed.result("company_growth", "1001") == control.result("company_growth", "1001")
    cf = fixed.result("company_financials", "1001").payload
    baseline = control.result("company_financials", "1001").payload
    assert cf["earnings_price"]["profit_ttm_yen"] == baseline["earnings_price"]["profit_ttm_yen"]
    assert cf["earnings_price"]["earnings_yield"] is None
    assert cf["financial"]["per_trailing"] is None
    assert cf["financial"]["p_s"] is None
    assert cf["financial"]["sales_ttm"] == baseline["financial"]["sales_ttm"]
    if observed_scope_flag:
        assert cf["earnings_price"]["market_cap_yen"] == 1200.0
        assert cf["financial"]["pbr"] is not None
    else:
        assert cf["earnings_price"]["market_cap_yen"] is None


def test_existing_consolidated_exchange_does_not_invent_new_operating_scope():
    rows = positive_growth_documents()
    action = completed_exchange(effective=date(2025, 5, 1), new_group=False)
    # Explicit prior group witness is not overridden by an unrelated native
    # change flag within the interval.
    rows = [
        replace(row, document_payload='{"SigChgInC":"true"}')
        if row.period_end == date(2025, 6, 30)
        else row
        for row in rows
    ]
    control = native_generation(completed_action=False, company_documents=rows)
    fixed = native_generation(completed_action=True, exchange=action, company_documents=rows)
    before = project_discovery_row("1001", models=control.models, metadata=control)
    after = project_discovery_row("1001", models=fixed.models, metadata=fixed)
    assert after["financial_state"] == before["financial_state"] == "research_candidate"
    cf = fixed.result("company_financials", "1001").payload
    assert (
        cf["earnings_price"]["unavailable_reason"]
        == "post_exchange_ordinary_attribution_unobserved"
    )
    assert cf["earnings_price"]["market_cap_yen"] == 800.0
    assert cf["earnings_price"]["earnings_yield"] is None
    assert cf["financial"]["per_trailing"] is None
    assert "consolidation_scope_boundary_on" not in cf["earnings_price"]
    assert cf["financial"]["p_s"] is not None
    assert "financial:post_exchange_ordinary_attribution_unobserved" in after["missing"]


def test_legal_completion_without_prior_group_witness_is_not_known_existing_scope():
    rows = positive_growth_documents()
    action = completed_exchange(effective=date(2025, 5, 1), new_group=None)
    control = native_generation(completed_action=False, company_documents=rows)
    fixed = native_generation(completed_action=True, exchange=action, company_documents=rows)
    row = project_discovery_row("1001", models=fixed.models, metadata=fixed)
    cf = fixed.result("company_financials", "1001").payload
    assert row["financial_state"] == "input_unresolved"
    assert row["coordinates"] == []
    assert "financial:post_exchange_consolidation_scope_unconfirmed" in row["missing"]
    assert cf["earnings_price"]["market_cap_yen"] == 800.0
    assert (
        cf["earnings_price"]["unavailable_reason"]
        == "post_exchange_consolidation_scope_unconfirmed"
    )
    assert cf["financial"]["p_s"] is None
    assert fixed.result("company_growth", "1001") == control.result("company_growth", "1001")


def test_complete_post_exchange_scope_and_comparators_recover_current_paths():
    rows = positive_growth_documents()
    action = completed_exchange(effective=date(2022, 6, 30), new_group=True)
    control = native_generation(completed_action=False, company_documents=rows)
    fixed = native_generation(completed_action=True, exchange=action, company_documents=rows)
    before = project_discovery_row("1001", models=control.models, metadata=control)
    after = project_discovery_row("1001", models=fixed.models, metadata=fixed)
    assert after["financial_state"] == before["financial_state"] == "research_candidate"
    assert after["coordinates"] == before["coordinates"]
    assert after["matched_paths"] == before["matched_paths"]
    assert after["missing"] == before["missing"]


def test_verified_post_scope_annual_cash_does_not_require_current_growth_or_profit():
    data = _reported_cash_payload()
    coordinate = active(project(data), "reported_cash_generation")
    assert coordinate is not None
    data.pop("company_growth")
    data["company_financials"]["earnings_price"].update(
        earnings_yield=None,
        profit_ttm_yen=None,
        profit_components=[],
        unavailable_reason="post_combination_scope_unobserved",
        stock_exchange_effective_on="2024-12-31",
        consolidation_scope_boundary_on="2025-01-01",
        consolidation_scope_reason="post_combination_scope_unobserved",
    )
    row = project(data)
    assert row["coordinates"] == [coordinate]
    assert row["matched_paths"]["financial"] == ["reported_cash_generation"]
    data["company_financials"]["earnings_price"]["consolidation_scope_boundary_on"] = "2025-02-01"
    assert project(data)["coordinates"] == []


@pytest.mark.parametrize("kind", ["purchase", "disposal", "corrected_paid_pair"])
def test_completed_treasury_event_keeps_independent_growth_and_price_in_normal_generation(kind):
    rows = positive_growth_documents()
    purchase = CompletedOrdinaryTreasuryPurchase(
        ticker="1001",
        purchased_on=date(2025, 7, 1),
        documented_on=date(2025, 7, 1),
        ordinary_shares_purchased=5,
        reported_unit_price_yen=10,
        reported_consideration_amount=50,
        reported_consideration_unit="円",
        received_at=datetime(2025, 7, 2, tzinfo=UTC),
        source_url="https://example.invalid/buyback.pdf",
        source_sha256="a" * 64,
        disclosure_number="synthetic-purchase",
    )
    event = (
        EdinetCompletedTreasuryDisposalAction(
            ticker="1001",
            source_doc_id="SYNTHETIC",
            source_submit_datetime="2025-07-10 15:30",
            disposal=EdinetCompletedPostPeriodTreasuryDisposal(
                period_start=date(2024, 4, 1),
                period_end=date(2025, 3, 31),
                filed_on=date(2025, 7, 10),
                delivered_on=date(2025, 7, 1),
                period_end_ordinary_shares=100,
                filing_date_ordinary_shares=100,
                period_end_treasury_shares=20,
                reported_subsequent_treasury_shares=15,
                ordinary_shares_delivered=5,
                cash_consideration_yen=50,
                reported_disposal_amount_yen=30,
                treasury_acquisitions_excluded_from=date(2025, 6, 1),
                archive_sha256="a" * 64,
                archive_received_at_utc=datetime(2025, 7, 11, tzinfo=UTC),
            ),
        )
        if kind == "disposal"
        else purchase
    )
    if kind == "corrected_paid_pair":
        event = EdinetPaidPairCorrectionBarrier(
            ticker="1001",
            edinet_code="E12345",
            doc_id="STEST180",
            original_submitted_at=datetime(2025, 7, 1, 7, tzinfo=UTC),
            original_completed_on=date(2025, 7, 1),
            original_list_receipt_id="synthetic-original",
            original_list_received_at=datetime(2025, 7, 1, 8, tzinfo=UTC),
            original_list_sha256="a" * 64,
            original_archive_sha256="b" * 64,
            original_archive_received_at=datetime(2025, 7, 1, 9, tzinfo=UTC),
            correction_doc_id="STEST190",
            correction_submitted_at=datetime(2025, 7, 2, 7, tzinfo=UTC),
            correction_list_receipt_id="synthetic-correction",
            correction_list_received_at=datetime(2025, 7, 2, 8, tzinfo=UTC),
            correction_list_sha256="c" * 64,
        )
    control = native_generation(completed_action=False, company_documents=rows)
    fixed = native_generation(completed_action=True, treasury_event=event, company_documents=rows)
    before = project_discovery_row("1001", models=control.models, metadata=control)
    after = project_discovery_row("1001", models=fixed.models, metadata=fixed)
    assert before["screening_lane"] == after["screening_lane"] == "growth_research"
    assert before["coordinates"]
    assert after["coordinates"] == []
    assert after["matched_paths"]["growth"] == before["matched_paths"]["growth"]
    assert after["price"] == before["price"]
    assert after["technical_state"] == before["technical_state"]
    assert fixed.result("company_growth", "1001") == control.result("company_growth", "1001")
    assert fixed.result("technical_analysis", "1001") == control.result(
        "technical_analysis", "1001"
    )
    model = fixed.result("company_financials", "1001")
    baseline = control.result("company_financials", "1001")
    revision = {
        "disposal": "edinet-completed-post-period-treasury-disposal-v1",
        "purchase": "completed-ordinary-treasury-purchase-v1",
        "corrected_paid_pair": "edinet-paid-pair-correction-barrier-v1",
    }[kind]
    assert revision in model.calculation_revision
    assert revision not in baseline.calculation_revision
    source = model.payload["capital_action_evidence"][0]
    if kind == "disposal":
        assert source["disposal"]["ordinary_shares_delivered"] == 5
        assert source["description"] == "completed_post_period_treasury_disposal"
    elif kind == "purchase":
        assert source["ordinary_shares_purchased"] == 5
    else:
        assert source["description"] == "edinet_paid_pair_correction_unresolved"
        assert "after_reported_allocation" not in source
    assert model.payload["financial"]["book_equity"] == baseline.payload["financial"]["book_equity"]
    assert model.payload["earnings_price"]["unavailable_reason"] == REASON
    assert "financial:" + REASON not in before["missing"]
    assert after["missing"] == [*before["missing"], "financial:" + REASON]

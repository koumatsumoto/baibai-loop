import zipfile
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from io import BytesIO

import pytest
from tests.helpers.edinet_csv_zip import _edinet_csv_zip
from tests.helpers.model_generation import fixture_plan

from baibai_engine.investment_judgment.workflow.generated_inputs import project_generated_inputs
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    InputSnapshot,
    ModelGeneration,
    ModelInputSlice,
)
from baibai_engine.machine_analysis.generation.financial_models import (
    generate_financial_and_price_models,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import TTMRules
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.financials import (
    capital_action_pdf,
    financial_documents,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import CapitalAction
from baibai_engine.machine_analysis.observations.financials.edinet_cash_evidence import (
    EdinetReportedCashFact,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import EdinetMetricRecord
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.metric_quality import TTMQuality
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar

ASOF = date(2026, 8, 31)
CALENDAR = tuple(ASOF - timedelta(days=252 - index) for index in range(253))
RELEASE = InputRelease(release_id="synthetic-release", manifest_sha256="a" * 64)
RULES = TTMRules(
    full_year_min_days=330,
    full_year_max_days=370,
    period_length_tolerance_ratio=0.1,
    period_end_tolerance_days=45,
)


def document(*, ticker="1001", profit=100.0):
    return JQuantsFinancialSummary(
        ticker=ticker,
        disclosed_at=date(2026, 5, 15),
        fiscal_period="FY",
        fiscal_year_end=date(2026, 3, 31),
        period_start=date(2025, 4, 1),
        period_end=date(2026, 3, 31),
        document_type="FYFinancialStatements_Consolidated_JP",
        disclosure_number="synthetic-annual",
        profit=profit,
        sales=1000.0,
        shares_outstanding=100.0,
        treasury_shares=20.0,
    )


def generate(
    *, documents, bars, growth_start=None, expected_price_date=ASOF, as_of=ASOF, edinet=None
):
    return generate_financial_and_price_models(
        ticker="1001",
        documents=documents,
        adjusted_bars=bars,
        adjustment_events=(),
        trading_dates=CALENDAR,
        expected_price_date=expected_price_date,
        sector=None,
        as_of=as_of,
        input_release=RELEASE,
        ttm_rules=RULES,
        growth_start=growth_start,
        edinet=edinet,
    )


def test_financial_generation_rejects_post_asof_capital_disclosure():
    action = CapitalAction(
        ticker="1001",
        issued_shares=130,
        effective_date=date(2026, 7, 1),
        received_at=datetime(2026, 11, 12, tzinfo=UTC),
        source_url="https://example.invalid",
        source_sha256="a" * 64,
        disclosure_number="synthetic",
        description="completed",
        published_on=date(2026, 9, 10),
    )
    with pytest.raises(ValueError, match="company model inputs"):
        generate_financial_and_price_models(
            ticker="1001",
            documents=(document(),),
            adjusted_bars=[PriceBar(ASOF, 10.0, None)],
            adjustment_events=(),
            trading_dates=CALENDAR,
            expected_price_date=ASOF,
            sector=None,
            as_of=ASOF,
            input_release=RELEASE,
            ttm_rules=RULES,
            capital_actions=[action],
        )


@pytest.mark.parametrize("from_pdf", [False, True])
def test_capital_action_reaches_saved_financial_model_without_claiming_current_treasury(
    monkeypatch, from_pdf
):
    event = CapitalAction(
        ticker="1001",
        issued_shares=130,
        effective_date=date(2026, 7, 1),
        received_at=datetime(2026, 7, 2, tzinfo=UTC),
        source_url="https://example.invalid",
        source_sha256="a" * 64,
        disclosure_number="synthetic",
        description="completed",
        published_on=date(2026, 7, 2),
    )
    if from_pdf:

        class Page:
            def extract_text(self):
                return (
                    "2026年7月2日（コード：1001 東証プライム市場）"
                    "本日、本株式交付の効力が発生し、完全子会社となりました。"
                    "本日、本株式交付の効力が発生いたしました。"
                    "本転換の結果、当社普通株式の発行済株式数は130株となり"
                )

        monkeypatch.setattr(
            capital_action_pdf, "PdfReader", lambda _: type("Reader", (), {"pages": [Page()]})()
        )
        event = capital_action_pdf.extract_capital_action_observation(
            b"%PDF-synthetic",
            source_url="https://www2.jpx.co.jp/disc/10010/140120260701123456.pdf",
            received_at=datetime(2026, 7, 2, tzinfo=UTC),
            as_of=ASOF,
            known_at=datetime(2026, 7, 2, tzinfo=UTC),
        )
        assert event is not None
    models = generate_financial_and_price_models(
        ticker="1001",
        documents=(document(),),
        adjusted_bars=[PriceBar(ASOF, 10.0, None)],
        adjustment_events=(),
        trading_dates=CALENDAR,
        expected_price_date=ASOF,
        sector=None,
        as_of=ASOF,
        input_release=RELEASE,
        ttm_rules=RULES,
        capital_actions=[event],
    )
    payload = next(model.payload for model in models if model.model_id == "company_financials")
    assert payload["capital_action_evidence"][0]["issued_shares"] == 130
    assert payload["capital_action_evidence"][0]["published_on"] == "2026-07-02"
    assert payload["earnings_price"]["market_cap_yen"] is None
    assert (
        payload["earnings_price"]["unavailable_reason"]
        == "indeterminate_treasury_after_capital_action"
    )
    assert payload["financial"]["market_cap"] is None
    assert payload["financial"]["shares_ex_treasury"] is None
    assert payload["earnings_price"]["profit_ttm_yen"] == 100
    assert payload["earnings_price"]["earnings_yield"] is None
    unmodified = generate(documents=(document(),), bars=[PriceBar(ASOF, 10.0, None)])
    assert models[1:] == unmodified[1:]


@pytest.mark.parametrize("profit", [-100.0, 0.0, 100.0])
def test_owner_results_round_trip_into_selection_without_legacy_er(profit):
    models = generate(
        documents=(document(profit=profit),),
        bars=[
            PriceBar(ASOF + timedelta(days=1), 999.0, None),
            *(PriceBar(day, 10.0, None) for day in reversed(CALENDAR)),
        ],
    )
    generated = ModelGeneration(
        schema_version=2,
        subject_plan=fixture_plan(models),
        generation_id="synthetic-generation",
        as_of=ASOF,
        evaluation_time=datetime(2026, 9, 1, tzinfo=UTC),
        inputs={
            "market": InputSnapshot(
                kind="lake_release", reference=RELEASE.release_id, sha256=RELEASE.manifest_sha256
            )
        },
        models=models,
    )
    saved = ModelGeneration.model_validate_json(generated.model_dump_json())
    assert saved == generated
    valuation = saved.result("company_financials", "1001").payload
    assert valuation["earnings_price"]["earnings_yield"] == profit / 800
    assert valuation["earnings_basis"] == "reported_profit_before_common_share_allocations"
    assert valuation["earnings_composition_basis"] == (
        "latest_reported_period_amounts_not_restatement_reconciled"
    )
    assert valuation["earnings_price"]["price_date"] == ASOF.isoformat()
    assert valuation["earnings_price"]["profit_components"][0]["disclosure_number"] == (
        "synthetic-annual"
    )
    assert valuation["financial"]["market_cap"] == 800
    assert "er_annual" not in valuation["financial"]
    assert not {
        "eps_yoy",
        "sales_yoy",
        "operating_profit_yoy",
        "cfo_yoy",
        "operating_profit_loss_narrowing",
    }.intersection(valuation["financial"])
    growth = saved.result("company_growth", "1001").payload
    assert growth["status"] == "available"
    assert growth["input_release"]["release_id"] == RELEASE.release_id
    technical = saved.result("technical_analysis", "1001").payload
    assert technical["price_momentum"]["value"] == 0
    assert technical["moving_averages"]["sma_200bar"]["value"] == 10


def test_parent_profit_is_not_published_as_common_eps():
    doc = replace(document(), average_shares=80, cumulative_eps=-0.25)
    models = {
        m.model_id: m.payload
        for m in generate(documents=(doc,), bars=(PriceBar(ASOF, 10.0, None),))
    }
    finance = models["company_financials"]
    assert "eps" not in finance["financial"]
    assert finance["earnings_price"]["profit_ttm_yen"] == 100
    assert finance["earnings_price"]["shares_ex_treasury"] == 80
    assert finance["earnings_price"]["earnings_yield"] == 0.125
    period = models["company_growth"]["periods"][0]
    reported = next(o for o in period["observations"] if o["measurement"] == "reported")
    assert reported["metrics"]["reported_basic_eps"]["value"] == -0.25
    assert reported["metrics"]["average_shares"]["value"] == 80


def test_missing_price_does_not_erase_the_financial_history_or_invent_zero_yield():
    models = {model.model_id: model.payload for model in generate(documents=(document(),), bars=())}
    assert models["company_financials"]["financial"]["market_price_yen"] is None
    assert models["company_financials"]["financial"]["market_cap"] is None
    assert models["company_financials"]["financial"]["sales"] == 1000.0
    assert models["company_financials"]["earnings_price"]["profit_ttm_yen"] == 100.0
    assert models["company_financials"]["earnings_price"]["earnings_yield"] is None
    assert models["company_financials"]["earnings_price"]["unavailable_reason"] == "missing_price"
    assert models["company_growth"]["status"] == "available"
    assert models["technical_analysis"]["price_momentum"]["status"] == "missing_endpoint"


def test_shared_input_cannot_mix_another_company_into_the_generated_models():
    with pytest.raises(ValueError, match="different ticker"):
        generate(documents=(document(ticker="1002"),), bars=())


def test_growth_display_range_does_not_truncate_valuation_inputs_or_retained_coverage():
    full = generate(documents=(document(),), bars=(PriceBar(ASOF, 10.0, None),))
    bounded = generate(
        documents=(document(),),
        bars=(PriceBar(ASOF, 10.0, None),),
        growth_start=date(2026, 4, 1),
    )
    assert full[0] == bounded[0]
    assert full[2] == bounded[2]
    assert full[1].payload["periods"]
    assert bounded[1].payload["periods"] == []
    assert full[1].payload["coverage"] == bounded[1].payload["coverage"]
    assert bounded[1].payload["requested_start"] == "2026-04-01"


def test_forecast_ratios_keep_their_numeric_inputs_not_only_warning_flags():
    forecast = replace(
        document(),
        forecast_status="confirmed",
        forecast_eps=2.0,
        forecast_profit=160.0,
        forecast_ordinary_profit=-10.0,
    )
    valuation = generate(documents=(forecast,), bars=(PriceBar(ASOF, 10.0, None),))[0]
    financial = valuation.payload["financial"]
    assert financial["forecast_eps_yen"] == 2.0
    assert financial["forecast_profit_yen"] == 160.0
    assert financial["forecast_ordinary_profit_yen"] == -10.0
    assert financial["per_forward"] == 5.0
    assert "forecast_special_gain_flag" not in financial
    assert financial["forecast_full_year_loss_flag"] is True


@pytest.mark.parametrize("profit", [0.0, 100.0])
@pytest.mark.parametrize("expected", [ASOF, None])
def test_unconfirmed_current_price_keeps_raw_facts_but_not_candidate_yield(profit, expected):
    old_day = ASOF - timedelta(days=3)
    valuation = generate(
        documents=(document(profit=profit),),
        bars=(PriceBar(old_day, 10.0, None),),
        expected_price_date=expected,
    )[0].payload
    earnings = valuation["earnings_price"]
    assert earnings["earnings_yield"] is None
    assert earnings["unavailable_reason"] == (
        "insufficient_calendar" if expected is None else "stale_price"
    )
    assert earnings["price_date"] == old_day.isoformat()
    assert earnings["profit_ttm_yen"] == profit
    assert earnings["market_cap_yen"] == 800
    assert valuation["financial"]["market_cap"] == 800


def test_latest_trading_close_remains_valid_on_a_later_nontrading_asof():
    friday = ASOF - timedelta(days=3)
    earnings = generate(
        documents=(document(),),
        bars=(PriceBar(friday, 10.0, None),),
        expected_price_date=friday,
        as_of=ASOF - timedelta(days=1),
    )[0].payload["earnings_price"]
    assert earnings["earnings_yield"] == 0.125


def test_optional_edinet_observations_reach_valuation_without_changing_y_growth_or_momentum():
    record = EdinetMetricRecord(
        ticker="1001",
        cash=100.0,
        debt=40.0,
        investment_securities=10.0,
        ocf_ttm=20.0,
        ebitda_ttm=30.0,
        fcf_ttm=12.0,
        capex_ttm=8.0,
        depreciation_and_amortization_ttm=5.0,
        consolidation_basis="consolidated",
        snapshot_asof=date(2026, 7, 1),
        snapshot_recorded_at_utc="2026-07-01T12:00:00Z",
        source_doc_id="S100TEST",
        document_type="120",
        source_period_start=date(2025, 4, 1),
        source_period_end=date(2026, 3, 31),
    )
    arguments = dict(documents=(document(),), bars=(PriceBar(ASOF, 10.0, None),))
    missing = generate(**arguments)
    present = generate(**arguments, edinet=record)
    financial = present[0].payload["financial"]
    assert financial["cash"] == 100
    assert financial["debt"] == 40
    assert financial["net_cash"] == 60
    assert financial["investment_securities"] == 10
    assert "asset_backed_ratio" not in financial
    assert financial["edinet_reported_flows"]["amounts"]["free_cash_flow"] == 12
    assert financial["edinet_reported_flows"]["amounts"]["capex"] == 8
    assert financial["edinet_reported_flows"]["amounts"]["depreciation_and_amortization"] == 5
    assert financial["edinet_source_doc_id"] == "S100TEST"
    assert financial["edinet_snapshot_asof"] == "2026-07-01"
    assert financial["edinet_source_period_end"] == "2026-03-31"
    assert financial["edinet_reported_balances"]["amounts"] == {
        "cash": 100.0,
        "debt": 40.0,
        "net_cash": 60.0,
        "investment_securities": 10.0,
    }
    assert missing[0].payload["financial"]["debt"] is None
    assert "ttm_quality_net_cash" not in missing[0].payload["financial"]
    assert missing[0].payload["financial"]["edinet_reported_flows"] is None
    assert missing[0].payload["financial"]["edinet_reported_balances"] is None
    assert present[0].payload["earnings_price"] == missing[0].payload["earnings_price"]
    assert present[1:] == missing[1:]
    assert "er_annual" not in financial
    assert "holder_capital_evidence" not in present[0].payload
    with pytest.raises(ValueError, match="different ticker"):
        generate(**arguments, edinet=replace(record, ticker="1002"))


@pytest.mark.parametrize("ratio", [0.6, 0.8])
def test_selected_book_survives_generation_serialization_and_l3_projection(ratio):
    models = generate(
        documents=(
            replace(document(), total_assets=4000.0, equity_to_asset_ratio=ratio, bps=30.0),
        ),
        bars=(PriceBar(ASOF, 10.0, None),),
    )
    generation = ModelGeneration(
        schema_version=2,
        subject_plan=fixture_plan(models),
        generation_id="book-source",
        as_of=ASOF,
        evaluation_time=datetime(2026, 9, 1, tzinfo=UTC),
        inputs={
            "market": InputSnapshot(
                kind="lake_release", reference=RELEASE.release_id, sha256=RELEASE.manifest_sha256
            )
        },
        models=models,
    )
    saved = ModelGeneration.model_validate_json(generation.model_dump_json())
    saved_financial = saved.result("company_financials", "1001")
    assert "-book-source-v6-" in saved_financial.calculation_revision
    financial = saved_financial.payload["financial"]
    book = financial["book_equity"]
    assert book["amount_yen"] == 2400.0
    assert book["measurement_date"] == "2026-03-31"
    assert book["disclosed_at"] == "2026-05-15"
    assert book["disclosure_number"] == "synthetic-annual"
    selected = ModelInputSlice(**saved.model_dump(), subjects=("1001",))
    projected = project_generated_inputs(selected)
    displayed = projected["securities"]["1001"]["models"]["company_financials"]["financial"]
    assert displayed["book_equity"] == book
    if ratio == 0.6:
        assert "same_state_equity_source" not in financial
        assert "same_state_equity_source" not in displayed
    else:
        assert financial["same_state_equity_yen"] == 3200.0
        source = financial["same_state_equity_source"]
        assert source["disclosure_number"] == "synthetic-annual"
        assert source["measurement_date"] == "2026-03-31"
        assert source["operands"] == {
            "total_assets_yen": 4000.0,
            "equity_to_asset_ratio": 0.8,
        }
        assert displayed["same_state_equity_source"] == source


def assert_unclassified_financial_facts(projected, raw):
    # These minimal generations have no dated industry master; verify every original figure.
    raw_fields = dict(raw)
    displayed = dict(projected)
    basis = displayed.pop("reported_cash_flow_basis")
    assert basis["reason"] == "business_model_unverified"
    assert basis["sector_33"] is None
    for source_field, reported_field in (
        ("fcf_yield", "reported_cfo_less_capex_to_market_cap"),
        ("ttm_quality_fcf_yield", "reported_fcf_period_quality"),
        ("ocf_yield", "reported_cfo_to_market_cap"),
        ("ttm_quality_ocf_yield", "reported_ocf_period_quality"),
        ("pcfr", "reported_market_cap_to_cfo"),
        ("ttm_quality_pcfr", "reported_pcfr_period_quality"),
    ):
        assert basis[reported_field] == raw_fields.pop(source_field)
    assert displayed == raw_fields


def test_actual_dividend_source_survives_generation_and_l3_without_claiming_forecast_zero():
    models = generate(
        documents=(replace(document(), dps_actual_annual=0.0),),
        bars=(PriceBar(ASOF, 10.0, None),),
    )
    generation = ModelGeneration(
        schema_version=2,
        subject_plan=fixture_plan(models),
        generation_id="actual-dividend-source",
        as_of=ASOF,
        evaluation_time=datetime(2026, 9, 1, tzinfo=UTC),
        inputs={
            "market": InputSnapshot(
                kind="lake_release", reference=RELEASE.release_id, sha256=RELEASE.manifest_sha256
            )
        },
        models=models,
    )
    saved = ModelGeneration.model_validate_json(generation.model_dump_json())
    selected = ModelInputSlice(**saved.model_dump(), subjects=("1001",))
    financial = project_generated_inputs(selected)["securities"]["1001"]["models"][
        "company_financials"
    ]["financial"]
    assert_unclassified_financial_facts(financial, models[0].payload["financial"])
    assert financial["dps_actual_annual"] == 0.0
    assert financial["dps_forecast_annual"] is None
    assert financial["dividend_actual_basis"] == "actual_reported"
    assert "dividend_yield" not in financial
    assert "dividend_basis" not in financial
    assert financial["dividend_actual_source"]["period_end"] == "2026-03-31"
    assert financial["dividend_actual_source"]["documents"][0]["disclosure_number"] == (
        "synthetic-annual"
    )


def test_edinet_entity_mismatch_keeps_provenance_without_filling_financial_values():
    record = EdinetMetricRecord(
        ticker="1001",
        cash=100.0,
        debt=40.0,
        consolidation_basis="non_consolidated",
        source_doc_id="S100MISMATCH",
    )
    result = generate(documents=(document(),), bars=(PriceBar(ASOF, 10.0, None),), edinet=record)[0]
    financial = result.payload["financial"]
    assert financial["cash"] is None
    assert financial["debt"] is None
    assert financial["edinet_source_doc_id"] == "S100MISMATCH"
    assert financial["edinet_failure_reasons"]
    balances = financial["edinet_reported_balances"]
    assert all(value is None for value in balances["amounts"].values())
    assert balances["consolidation_basis"] == "non_consolidated"
    assert balances["source_doc_id"] == "S100MISMATCH"
    assert balances["failure_reasons"] == financial["edinet_failure_reasons"]


@pytest.mark.parametrize("securities", [None, "0", "30"])
def test_native_balances_keep_source_scope_missing_zero_and_unknown_measurement_date(securities):
    rows = [
        ("jppfs_cor:CashAndDeposits", "InterimInstant", "100"),
        ("jppfs_cor:CashAndCashEquivalents", "InterimInstant", "60"),
        ("jppfs_cor:LongTermLoansPayable", "InterimInstant", "40"),
        # Current lease debt can be disclosed only in notes within this balance.
        ("jppfs_cor:OtherCL", "InterimInstant", "7"),
        # Neither a parent-only balance nor an associate is the selected security balance.
        ("jppfs_cor:InvestmentSecurities", "InterimInstant_NonConsolidatedMember", "999"),
        ("jppfs_cor:SharesOfSubsidiariesAndAssociates", "InterimInstant", "700"),
    ]
    if securities is not None:
        rows.append(("jppfs_cor:InvestmentSecurities", "InterimInstant", securities))
    record = parse_csv_zip_metric_record(
        ticker="1001",
        doc_id="S100BALANCE",
        doc_type_code="160",
        content=_edinet_csv_zip(rows),
        submit_datetime="2026-08-07 09:00",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 12, 31),
    )
    financial = generate(
        documents=(document(),), bars=(PriceBar(ASOF, 10.0, None),), edinet=record
    )[0].payload["financial"]
    balances = financial["edinet_reported_balances"]
    assert balances["amount_unit"] == "JPY"
    assert balances["amounts"] == {
        "cash": 100.0,
        "debt": 40.0,
        "net_cash": 60.0,
        "investment_securities": None if securities is None else float(securities),
    }
    assert balances["consolidation_basis"] == "consolidated"
    assert balances["source_doc_id"] == "S100BALANCE"
    assert balances["source_submit_datetime"] == "2026-08-07 09:00"
    assert balances["document_type"] == "160"
    assert balances["filing_fiscal_period"] == {"start": "2026-01-01", "end": "2026-12-31"}
    assert balances["measurement_date"] == {"date": None, "reason": "fact_date_not_retained"}
    assert record.ttm_quality_net_cash == "exact"
    assert "ttm_quality_net_cash" not in financial
    assert balances["interpretation"] == (
        "selected_debt_components_not_proof_of_total_debt_or_distributable_cash"
    )
    assert ("metric_unavailable:investment_securities" in balances["failure_reasons"]) == (
        securities is None
    )


@pytest.mark.parametrize("price", [None, 0.0, -1.0])
@pytest.mark.parametrize("dividend", [0.0, 2.0])
def test_missing_or_invalid_price_keeps_financial_observations_and_only_nulls_price_ratios(
    price, dividend
):
    annual = replace(
        document(),
        dps_actual_annual=dividend,
        cash_eq=100.0,
        total_assets=1000.0,
        forecast_status="confirmed",
        forecast_eps=2.0,
        forecast_profit=160.0,
        dividend_forecast_status="confirmed",
        dps_forecast_annual=dividend,
    )
    record = EdinetMetricRecord(
        ticker="1001",
        cash=100.0,
        debt=40.0,
        fcf_ttm=12.0,
        consolidation_basis="consolidated",
        source_doc_id="S100RETAINED",
    )
    bars = () if price is None else (PriceBar(ASOF, price, None),)
    result = generate(documents=(annual,), bars=bars, edinet=record)[0].payload
    financial = result["financial"]
    assert financial["cash_eq"] == 100
    assert financial["total_assets"] == 1000
    assert financial["dps_actual_annual"] == dividend
    assert financial["dps_forecast_annual"] == dividend
    assert financial["forecast_eps_yen"] == 2.0
    assert financial["forecast_profit_yen"] == 160.0
    assert financial["debt"] == 40
    assert financial["cash"] == 100
    assert financial["edinet_reported_flows"]["amounts"]["free_cash_flow"] == 12
    assert financial["edinet_source_doc_id"] == "S100RETAINED"
    for field in (
        "market_price_yen",
        "market_cap",
        "per_forward",
        "per_trailing",
        "pbr",
        "ev_ebitda",
        "p_s",
        "pcfr",
        "fcf_yield",
        "net_cash_to_market_cap",
    ):
        assert financial[field] is None, field
    assert result["earnings_price"]["earnings_yield"] is None
    assert result["earnings_price"]["unavailable_reason"] == (
        "missing_price" if price is None else "invalid_price"
    )
    assert result["earnings_price"]["price_yen"] == price


def reported_edinet(*, kind, start, end, ocf, capex, doc_id="S100SYNTHETIC", detail_rows=()):
    context = "CurrentYearDuration" if kind in {"120", "130"} else "InterimDuration"
    instant = "CurrentYearInstant" if kind in {"120", "130"} else "InterimInstant"
    # capex is the positive paid amount; the source payment row carries its negative sign.
    capex_raw = -capex if capex is not None else None
    rows = [
        "要素ID\tコンテキストID\tユニットID\t値",
        f"jppfs_cor:NetCashProvidedByUsedInOperatingActivities\t{context}\tJPY\t{ocf}",
        f"jppfs_cor:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsInvCF\t{context}\tJPY\t{capex_raw}",
        f"jppfs_cor:CashAndDeposits\t{instant}\tJPY\t100",
        f"jppfs_cor:ShortTermLoansPayable\t{instant}\tJPY\t100",
        f"jppfs_cor:OperatingIncome\t{context}\tJPY\t100000000",
        f"jppfs_cor:DepreciationAndAmortizationOpeCF\t{context}\tJPY\t10000000",
        *(f"jppfs_cor:{tag}\t{context}\tJPY\t{value}" for tag, value in detail_rows),
    ]
    content = BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("XBRL_TO_CSV/statement.csv", "\n".join(rows).encode("utf-16"))
    return parse_csv_zip_metric_record(
        ticker="1001",
        doc_id=doc_id,
        doc_type_code=kind,
        content=content.getvalue(),
        period_start=start,
        period_end=end,
        submit_datetime="2026-08-07T09:00:00+09:00",
    )


@pytest.mark.parametrize("kind", ["120", "130", "160", "170"])
def test_reported_cf_details_keep_sign_null_scope_and_totals_through_generation(kind):
    arguments = dict(
        kind=kind,
        start=date(2025, 4, 1),
        end=date(2026, 3, 31),
        ocf=100.0,
        capex=30.0,
        doc_id="S100DETAIL",
    )
    baseline_record = reported_edinet(**arguments)
    record = reported_edinet(
        **arguments,
        detail_rows=(
            ("DecreaseIncreaseInNotesAndAccountsReceivableTradeOpeCF", "-10"),
            ("DecreaseIncreaseInInventoriesOpeCF", "0"),
            ("IncreaseDecreaseInNotesAndAccountsPayableTradeOpeCF", "5"),
            ("IncreaseDecreaseInContractLiabilitiesOpeCF", "6"),
            ("IncreaseDecreaseInAdvancesReceivedOpeCF", "7"),
            ("PurchaseOfPropertyPlantAndEquipmentInvCF", "-20"),
            ("RepaymentsOfLeaseObligationsFinCF", "-4"),
            ("DividendsPaidToNonControllingInterestsFinCF", "0"),
        ),
    )
    expected = {
        "ocf_receivables_cash_effect": -10.0,
        "ocf_inventories_cash_effect": 0.0,
        "ocf_payables_cash_effect": 5.0,
        "ocf_contract_liabilities_cash_effect": 6.0,
        "ocf_advances_received_cash_effect": 7.0,
        "ocf_other_payables_cash_effect": None,
        "capex_ppe_reported": 20.0,
        "capex_intangible_reported": None,
        "financing_lease_repayments_cash_effect": -4.0,
        "financing_noncontrolling_dividends_cash_effect": 0.0,
    }
    if kind in {"160", "170"}:
        expected = {
            field: None if field.startswith("ocf_") else value for field, value in expected.items()
        }
    inputs = dict(documents=(document(),), bars=(PriceBar(ASOF, 10.0, None),))
    baseline = generate(**inputs, edinet=baseline_record)
    generated = generate(**inputs, edinet=record)
    saved = GeneratedModel.model_validate_json(generated[0].model_dump_json())
    flows = saved.payload["financial"]["edinet_reported_flows"]
    assert {field: flows["amounts"][field] for field in expected} == expected
    assert {field: getattr(record, field) for field in expected} == expected
    assert flows["amounts"]["operating_cash_flow"] == 100.0
    assert flows["amounts"]["capex"] == 30.0
    assert flows["amounts"]["free_cash_flow"] == 70.0
    assert flows["source_doc_id"] == "S100DETAIL"
    assert flows["consolidation_basis"] == "consolidated"
    assert flows["amount_unit"] == "JPY"
    assert flows["period_kind"] == ("annual" if kind in {"120", "130"} else "interim")
    assert flows["measurement_period"] == {
        "start": None,
        "end": None,
        "reason": "fact_dates_not_retained",
    }
    assert flows["filing_fiscal_period"] == {"start": "2025-04-01", "end": "2026-03-31"}
    assert generated[1:] == baseline[1:]
    # 他の金額・倍率・品質は完全一致し、内訳から総額や正常cashを作らない。
    for field in expected:
        assert baseline[0].payload["financial"]["edinet_reported_flows"]["amounts"][field] is None
        flows["amounts"][field] = None
    assert saved.payload == baseline[0].payload


@pytest.mark.parametrize(
    "field", ["ocf_unearned_revenue_cash_effect", "ocf_construction_advances_cash_effect"]
)
def test_separate_cash_detail_remains_only_a_reported_flow_detail(field):
    record = reported_edinet(
        kind="160",
        start=date(2025, 4, 1),
        end=date(2026, 3, 31),
        ocf=100.0,
        capex=30.0,
    )
    inputs = dict(documents=(document(),), bars=(PriceBar(ASOF, 10.0, None),))
    baseline = generate(**inputs, edinet=record)
    generated = generate(**inputs, edinet=replace(record, **{field: 80.0}))
    saved = GeneratedModel.model_validate_json(generated[0].model_dump_json())
    flows = saved.payload["financial"]["edinet_reported_flows"]
    assert flows["amounts"][field] == 80.0
    assert flows["amounts"]["free_cash_flow"] == 70.0
    assert flows["period_kind"] == "interim"
    flows["amounts"][field] = None
    assert saved.payload == baseline[0].payload
    assert generated[1:] == baseline[1:]


@pytest.mark.parametrize(
    ("source_doc_id", "ocf", "capex"),
    [
        ("S100YUMI", 812_758_000, 351_423_000),
        ("S100YVC0", 3_412_000_000, 8_175_000_000),
        ("S100XWND", None, None),
    ],
)
def test_interim_flows_are_reported_without_inventing_ttm_or_measurement_dates(
    source_doc_id, ocf, capex
):
    # #1638 の有限値を使った契約fixture。原本ZIPの再取得・実データ受入ではない。
    record = reported_edinet(
        kind="160",
        start=date(2026, 1, 1),
        end=date(2026, 12, 31),
        ocf=ocf,
        capex=capex,
        doc_id=source_doc_id,
    )
    financial = generate(
        documents=(document(),), bars=(PriceBar(ASOF, 10.0, None),), edinet=record
    )[0].payload["financial"]
    flows = financial["edinet_reported_flows"]
    assert flows["period_kind"] == "interim"
    assert flows["amounts"]["operating_cash_flow"] == ocf
    assert flows["amounts"]["capex"] == capex
    assert flows["amounts"]["free_cash_flow"] == (
        ocf - capex if ocf is not None and capex is not None else None
    )
    assert flows["measurement_period"] == {
        "start": None,
        "end": None,
        "reason": "fact_dates_not_retained",
    }
    assert flows["filing_fiscal_period"] == {"start": "2026-01-01", "end": "2026-12-31"}
    assert flows["annual_quality"]["free_cash_flow"] == (
        "approximated" if ocf is not None else "unavailable"
    )
    assert financial["fcf_yield"] is None
    assert financial["ev_ebitda"] is None
    assert not {
        "fcf_ttm",
        "edinet_ocf_ttm",
        "capex_ttm",
        "ebitda_ttm",
        "depreciation_and_amortization_ttm",
    }.intersection(financial)
    assert financial["ocf_ttm"] is None
    assert financial["ocf_ttm_period"] is None
    # The physical extracted record still retains exactly the reported amounts.
    assert record.ocf_ttm == ocf
    assert record.capex_ttm == capex


@pytest.mark.parametrize(
    ("kind", "start", "end", "quality"),
    [
        ("120", date(2025, 4, 1), date(2026, 3, 31), "exact"),
        ("130", date(2025, 4, 1), date(2026, 3, 31), "exact"),
        ("120", date(2025, 10, 1), date(2026, 3, 31), "approximated"),
        ("120", None, None, "approximated"),
        ("170", date(2026, 1, 1), date(2026, 12, 31), "approximated"),
    ],
)
def test_annual_interim_correction_and_unknown_period_keep_owner_quality(kind, start, end, quality):
    record = reported_edinet(kind=kind, start=start, end=end, ocf=100.0, capex=30.0)
    financial = generate(
        documents=(document(),), bars=(PriceBar(ASOF, 10.0, None),), edinet=record
    )[0].payload["financial"]
    flows = financial["edinet_reported_flows"]
    assert flows["amounts"]["free_cash_flow"] == 70.0
    assert flows["annual_quality"]["free_cash_flow"] == quality
    assert flows["filing_fiscal_period"] == {
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }
    assert flows["measurement_period"]["start"] is None
    assert flows["measurement_period"]["end"] is None
    assert financial["fcf_yield"] == (70.0 / 800 if quality == "exact" else None)
    assert (financial["ev_ebitda"] is not None) == (quality == "exact")


def cash_flow_documents():
    annual = replace(document(), cfo=5_297_000_000.0)
    current = replace(
        annual,
        disclosed_at=date(2026, 8, 6),
        disclosure_number="current-quarter",
        fiscal_period="Q1",
        fiscal_year_end=date(2027, 3, 31),
        period_start=date(2026, 4, 1),
        period_end=date(2026, 6, 30),
        document_type="1QFinancialStatements_Consolidated_JP",
        cfo=-5_602_092_000.0,
    )
    prior = replace(
        current,
        disclosed_at=date(2025, 8, 7),
        disclosure_number="prior-quarter",
        fiscal_year_end=date(2026, 3, 31),
        period_start=date(2025, 4, 1),
        period_end=date(2025, 6, 30),
        cfo=924_543_000.0,
    )
    return annual, current, prior


def test_march_reported_fcf_and_june_trailing_cfo_keep_distinct_periods_and_precision():
    record = reported_edinet(
        kind="120",
        start=date(2025, 4, 1),
        end=date(2026, 3, 31),
        ocf=5_297_471_000.0,
        capex=2_074_971_000.0,
        doc_id="S100YDEK",
    )
    financial = generate(
        documents=cash_flow_documents(), bars=(PriceBar(ASOF, 10.0, None),), edinet=record
    )[0].payload["financial"]
    assert financial["ocf_ttm"] == -1_229_635_000.0
    assert {
        key: value for key, value in financial["ocf_ttm_period"].items() if key != "components"
    } == {
        "start": "2025-07-01",
        "end": "2026-06-30",
        "method": "fy_plus_current_ytd_minus_prior_ytd",
        "statement_basis": "consolidated",
        "accounting_standard": "JP",
    }
    components = financial["ocf_ttm_period"]["components"]
    assert [row["disclosure_number"] for row in components] == [
        "current-quarter",
        "synthetic-annual",
        "prior-quarter",
    ]
    assert components[1]["amount_yen"] == 5_297_000_000.0
    assert components[1]["period_start"] == "2025-04-01"
    assert components[1]["period_end"] == "2026-03-31"
    assert components[1]["disclosed_at"] == "2026-05-15"
    flows = financial["edinet_reported_flows"]
    assert flows["amounts"]["operating_cash_flow"] == 5_297_471_000.0
    assert flows["amounts"]["free_cash_flow"] == 3_222_500_000.0
    assert flows["filing_fiscal_period"]["end"] == "2026-03-31"
    assert flows["annual_quality"]["free_cash_flow"] == "exact"
    assert flows["measurement_period"]["end"] is None
    assert financial["fcf_yield"] == 3_222_500_000.0 / 800


@pytest.mark.parametrize("barrier", ["basis_change", "missing_correction", "changed_correction"])
def test_cfo_interval_uses_the_same_basis_and_correction_as_its_value(barrier):
    annual, current, prior = cash_flow_documents()
    if barrier == "basis_change":
        prior = replace(prior, document_type="1QFinancialStatements_NonConsolidated_JP")
        documents = annual, current, prior
    else:
        correction = replace(
            current,
            disclosed_at=date(2026, 8, 10),
            disclosure_number="corrected-quarter",
            cfo=None if barrier == "missing_correction" else -6_000_000_000.0,
        )
        documents = annual, current, prior, correction
    financial = generate(documents=documents, bars=())[0].payload["financial"]
    if barrier == "changed_correction":
        assert financial["ocf_ttm"] == 5_297_000_000.0 - 6_000_000_000.0 - 924_543_000.0
        assert financial["ocf_ttm_period"]["end"] == "2026-06-30"
    else:
        assert financial["ocf_ttm"] is None
        assert financial["ocf_ttm_period"] is None


def test_reported_annual_cfo_interval_keeps_known_dates_and_source():
    financial = generate(documents=(replace(document(), cfo=100.0),), bars=())[0].payload[
        "financial"
    ]
    period = financial["ocf_ttm_period"]
    assert period["start"] == "2025-04-01"
    assert period["end"] == "2026-03-31"
    assert period["method"] == "reported_annual"
    assert len(period["components"]) == 1
    assert period["components"][0]["coefficient"] == 1
    assert period["components"][0]["disclosure_number"] == "synthetic-annual"
    assert period["components"][0]["amount_yen"] == financial["ocf_ttm"] == 100.0


@pytest.mark.parametrize("cfo", [100.0, 0.0, -100.0, None])
def test_reported_cfo_source_preserves_missing_dates_and_value_availability(cfo):
    row = replace(
        document(),
        cfo=cfo,
        period_start=None,
        period_end=None,
        document_type=None,
        disclosure_number=None,
    )
    financial = generate(documents=(row,), bars=())[0].payload["financial"]
    assert financial["cfo"] == cfo
    if cfo is None:
        assert financial["cfo_source"] is None
    else:
        assert financial["cfo_source"] == {
            "period_type": "FY",
            "period_start": None,
            "period_end": None,
            "statement_basis": "primary_unknown",
            "accounting_standard": None,
            "disclosure_number": None,
            "disclosed_at": "2026-05-15",
            "disclosed_time": None,
            "document_type": None,
        }
    assert financial["ocf_ttm"] is None


@pytest.mark.parametrize("correction", ["omitted", "changed", "new_basis", "conflict"])
def test_reported_cfo_trace_follows_the_selected_field_not_latest_disclosure(correction):
    annual, current, prior = cash_flow_documents()
    revised = replace(
        current,
        disclosed_at=date(2026, 8, 10),
        disclosed_time="15:31:00",
        disclosure_number="revised-cfo",
        cfo=-6_000_000_000.0 if correction in {"changed", "conflict"} else None,
        document_type=(
            "1QFinancialStatements_Consolidated_IFRS"
            if correction == "new_basis"
            else current.document_type
        ),
    )
    documents = (annual, current, prior, revised)
    if correction == "conflict":
        documents += (replace(revised, disclosure_number="conflicting-cfo", cfo=50.0),)
    financial = generate(documents=documents, bars=())[0].payload["financial"]
    assert financial["latest_financial_disclosure_date"] == "2026-08-10"
    if correction in {"new_basis", "conflict"}:
        assert financial["cfo"] is None
        assert financial["cfo_source"] is None
    else:
        selected = revised if correction == "changed" else current
        assert financial["cfo"] == selected.cfo
        assert financial["cfo_source"]["disclosure_number"] == selected.disclosure_number
        assert financial["cfo_source"]["disclosed_at"] == selected.disclosed_at.isoformat()
        assert financial["cfo_source"]["disclosed_time"] == selected.disclosed_time
        assert financial["cfo_source"]["period_start"] == "2026-04-01"
        assert financial["cfo_source"]["period_end"] == "2026-06-30"


def test_reported_cfo_source_survives_generation_and_l3_without_relabeling_edinet():
    annual, current, prior = cash_flow_documents()
    current = replace(current, cfo=None)
    record = reported_edinet(
        kind="160", start=date(2026, 1, 1), end=date(2026, 12, 31), ocf=-200.0, capex=30.0
    )
    models = generate(documents=(annual, current, prior), bars=(), edinet=record)
    generation = ModelGeneration(
        schema_version=2,
        subject_plan=fixture_plan(models),
        generation_id="reported-cfo-source",
        as_of=ASOF,
        evaluation_time=datetime(2026, 9, 1, tzinfo=UTC),
        inputs={
            "market": InputSnapshot(
                kind="lake_release", reference=RELEASE.release_id, sha256=RELEASE.manifest_sha256
            )
        },
        models=models,
    )
    saved = ModelGeneration.model_validate_json(generation.model_dump_json())
    selected = ModelInputSlice(**saved.model_dump(), subjects=("1001",))
    financial = project_generated_inputs(selected)["securities"]["1001"]["models"][
        "company_financials"
    ]["financial"]
    assert_unclassified_financial_facts(financial, models[0].payload["financial"])
    assert financial["cfo"] == annual.cfo
    assert financial["latest_financial_disclosure_date"] == "2026-08-06"
    assert financial["cfo_source"]["period_end"] == "2026-03-31"
    assert financial["cfo_source"]["disclosure_number"] == "synthetic-annual"
    assert financial["ocf_ttm"] is None
    assert financial["ocf_ttm_period"] is None
    assert financial["edinet_reported_flows"]["amounts"]["operating_cash_flow"] == -200.0
    assert financial["edinet_reported_flows"]["measurement_period"]["end"] is None


def test_saved_old_model_retains_its_payload_without_new_period_defaults():
    old = GeneratedModel(
        model_id="company_financials",
        subject="1001",
        calculation_revision="continuous-annual-input-v45-observations-v7",
        payload={"financial": {"edinet_ocf_ttm": 812_758_000.0, "fcf_ttm": 461_335_000.0}},
    )
    saved = old.model_dump_json()
    assert GeneratedModel.model_validate_json(saved).model_dump_json() == saved
    assert "edinet_reported_flows" not in saved
    assert "ocf_ttm_period" not in saved
    assert "cfo_source" not in saved
    assert "dividend_actual_source" not in saved
    assert "cash_eq_source" not in saved


@pytest.mark.parametrize("cash_eq", [100.0, 0.0, None])
def test_cash_equivalent_source_keeps_unknown_dates_and_zero(cash_eq):
    row = replace(
        document(),
        cash_eq=cash_eq,
        period_start=None,
        period_end=None,
        document_type=None,
        disclosure_number=None,
    )
    financial = generate(documents=(row,), bars=())[0].payload["financial"]
    assert financial["cash_eq"] == cash_eq
    if cash_eq is None:
        assert financial["cash_eq_source"] is None
    else:
        assert financial["cash_eq_source"] == {
            "period_type": "FY",
            "period_start": None,
            "period_end": None,
            "statement_basis": "primary_unknown",
            "accounting_standard": None,
            "disclosure_number": None,
            "disclosed_at": "2026-05-15",
            "disclosed_time": None,
            "document_type": None,
        }


def test_cash_equivalent_source_is_not_the_latest_or_maximum_carry_date():
    annual, current, _ = cash_flow_documents()
    annual = replace(annual, cash_eq=100.0, bps=2.0)
    current = replace(current, cash_eq=200.0, cfo=None)
    later = replace(
        current,
        disclosed_at=date(2026, 8, 10),
        disclosure_number="later-partial-report",
        cash_eq=None,
    )
    financial = generate(documents=(annual, current, later), bars=())[0].payload["financial"]
    assert financial["latest_financial_disclosure_date"] == "2026-08-10"
    assert financial["bs_carry_forward_fields"] == "bps,cash_eq"
    assert financial["bs_carry_forward_lag_days"] == 87
    assert financial["cash_eq"] == 200.0
    assert financial["cash_eq_source"]["disclosed_at"] == "2026-08-06"
    assert financial["cash_eq_source"]["disclosure_number"] == "current-quarter"
    assert financial["cash_eq_source"]["period_end"] == "2026-06-30"
    assert financial["cfo_source"]["period_end"] == "2026-03-31"


@pytest.mark.parametrize("correction", ["omitted", "changed", "new_basis", "conflict"])
def test_cash_equivalent_trace_follows_existing_field_selection(correction):
    annual, current, prior = cash_flow_documents()
    current = replace(current, cash_eq=200.0)
    revised = replace(
        current,
        disclosed_at=date(2026, 8, 10),
        disclosed_time="15:31:00",
        disclosure_number="revised-cash-equivalent",
        cash_eq=300.0 if correction in {"changed", "conflict"} else None,
        document_type=(
            "1QFinancialStatements_Consolidated_IFRS"
            if correction == "new_basis"
            else current.document_type
        ),
    )
    documents = (annual, current, prior, revised)
    if correction == "conflict":
        documents += (replace(revised, disclosure_number="conflicting-cash", cash_eq=400.0),)
    financial = generate(documents=documents, bars=())[0].payload["financial"]
    if correction in {"new_basis", "conflict"}:
        assert financial["cash_eq"] is None
        assert financial["cash_eq_source"] is None
    else:
        selected = revised if correction == "changed" else current
        assert financial["cash_eq"] == selected.cash_eq
        assert financial["cash_eq_source"]["disclosure_number"] == selected.disclosure_number
        assert financial["cash_eq_source"]["disclosed_at"] == selected.disclosed_at.isoformat()
        assert financial["cash_eq_source"]["disclosed_time"] == selected.disclosed_time
        assert financial["cash_eq_source"]["period_start"] == "2026-04-01"
        assert financial["cash_eq_source"]["period_end"] == "2026-06-30"


def test_cash_equivalent_source_uses_latest_period_and_respects_cutoff(mocker):
    annual, current, _ = cash_flow_documents()
    current = replace(current, cash_eq=200.0)
    late_annual = replace(
        annual,
        disclosed_at=date(2026, 8, 20),
        disclosure_number="late-annual",
        cash_eq=300.0,
    )
    future = replace(
        current,
        disclosed_at=date(2026, 9, 1),
        disclosure_number="future-correction",
        cash_eq=400.0,
        profit=300.0,
    )
    documents = (current, late_annual, future)
    project = mocker.spy(financial_documents, "project_financial_documents")
    owner, growth, _ = generate(documents=documents, bars=())
    project.assert_called_once_with(documents, ASOF, forecast_pdfs=())
    financial = owner.payload["financial"]
    # The retrospective model still reads the future correction for this old period.
    reported = next(
        item
        for item in growth.payload["periods"][-1]["observations"]
        if item["measurement"] == "reported"
    )
    assert reported["metrics"]["parent_profit"]["value"] == 300.0
    assert financial["cash_eq"] == 200.0
    assert financial["cash_eq_source"]["disclosure_number"] == "current-quarter"
    assert financial["cash_eq_source"]["disclosed_at"] == "2026-08-06"


def test_financial_cutoff_projection_cannot_be_relabelled():
    projected = financial_documents.FinancialDocumentsAt((document(),), ASOF)
    with pytest.raises(ValueError, match="different as-of date"):
        financial_documents.FinancialDocumentsAt.rows_for(projected, ASOF - timedelta(days=1))


def test_cash_equivalent_source_survives_l3_without_becoming_edinet_cash():
    annual, current, _ = cash_flow_documents()
    annual = replace(annual, cash_eq=100.0)
    current = replace(current, cash_eq=None)
    record = reported_edinet(
        kind="160", start=date(2026, 1, 1), end=date(2026, 12, 31), ocf=200.0, capex=30.0
    )
    models = generate(documents=(annual, current), bars=(), edinet=record)
    generation = ModelGeneration(
        schema_version=2,
        subject_plan=fixture_plan(models),
        generation_id="cash-equivalent-source",
        as_of=ASOF,
        evaluation_time=datetime(2026, 9, 1, tzinfo=UTC),
        inputs={
            "market": InputSnapshot(
                kind="lake_release", reference=RELEASE.release_id, sha256=RELEASE.manifest_sha256
            )
        },
        models=models,
    )
    saved = ModelGeneration.model_validate_json(generation.model_dump_json())
    selected = ModelInputSlice(**saved.model_dump(), subjects=("1001",))
    financial = project_generated_inputs(selected)["securities"]["1001"]["models"][
        "company_financials"
    ]["financial"]
    assert_unclassified_financial_facts(financial, models[0].payload["financial"])
    assert financial["cash_eq"] == 100.0
    assert financial["cash_eq_source"]["period_end"] == "2026-03-31"
    assert financial["cash_eq_source"]["disclosure_number"] == "synthetic-annual"
    assert financial["cash"] == record.cash
    assert financial["edinet_reported_balances"]["measurement_date"]["date"] is None


def test_old_cash_equivalent_payload_is_not_backfilled_with_a_source():
    old = GeneratedModel(
        model_id="company_financials",
        subject="1001",
        calculation_revision="continuous-annual-input-v55-dividend-actual-source",
        payload={
            "financial": {
                "cash_eq": 100.0,
                "latest_financial_disclosure_date": "2026-08-10",
                "bs_carry_forward_fields": "bps,cash_eq",
                "bs_carry_forward_lag_days": 87,
            }
        },
    )
    saved = old.model_dump_json()
    assert GeneratedModel.model_validate_json(saved).model_dump_json() == saved
    assert "cash_eq_source" not in saved


def test_source_cash_evidence_is_published_only_as_independent_reported_facts():
    record = reported_edinet(
        kind="160",
        start=date(2025, 4, 1),
        end=date(2026, 3, 31),
        ocf=100.0,
        capex=30.0,
    )
    facts = (
        EdinetReportedCashFact("jppfs_cor:IncomeTaxesPaidOpeCF", "InterimDuration", -20.0),
        EdinetReportedCashFact("jppfs_cor:IncomeTaxesRefundOpeCF", "InterimDuration", 5.0),
        EdinetReportedCashFact(
            "jppfs_cor:InterestAndDividendsIncomeReceivedOpeCFInvCF", "InterimDuration", 8.0
        ),
        EdinetReportedCashFact("jppfs_cor:InterestExpensesPaidOpeCFFinCF", "InterimDuration", -3.0),
    )
    inputs = dict(documents=(document(),), bars=(PriceBar(ASOF, 10.0, None),))
    baseline = generate(**inputs, edinet=record)
    generated = generate(**inputs, edinet=replace(record, reported_cash_flow_evidence=facts))
    saved = GeneratedModel.model_validate_json(generated[0].model_dump_json())
    flows = saved.payload["financial"]["edinet_reported_flows"]
    assert flows["amounts"]["operating_cash_flow"] == 100.0
    assert flows["amounts"]["free_cash_flow"] == 70.0
    assert flows["period_kind"] == "interim"
    assert flows["reported_cash_flow_evidence"] == [
        fact.evidence_payload() for fact in sorted(facts, key=lambda fact: fact.source_concept)
    ]
    assert (
        saved.calculation_revision
        == baseline[0].calculation_revision + "-edinet-reported-cash-evidence-v1"
    )
    flows.pop("reported_cash_flow_evidence")
    assert saved.payload == baseline[0].payload
    assert generated[1:] == baseline[1:]


@pytest.mark.parametrize(
    (
        "current_scope",
        "edinet_scope",
        "balance_date_known",
        "expected_current",
        "current_cash",
        "case",
    ),
    [
        ("Consolidated", "non_consolidated", True, False, None, "older_source"),
        ("NonConsolidated", "consolidated", True, False, None, "older_source"),
        ("Consolidated", "consolidated", True, True, None, "older_source"),
        ("NonConsolidated", "non_consolidated", True, True, None, "older_source"),
        # Unknown balance timing does not establish that the balance predates
        # the current reporting scope. The known older FY flow is separate.
        ("Consolidated", "non_consolidated", False, False, None, "older_source"),
        # A current-scope independently reported JQ cash value remains usable.
        ("Consolidated", "non_consolidated", True, False, 160.0, "older_source"),
        # A different but same-day/later EDINET source is not proven outdated.
        ("Consolidated", "non_consolidated", True, False, None, "same_source_day"),
        ("Consolidated", "non_consolidated", True, False, None, "later_source_day"),
        ("Consolidated", "non_consolidated", True, False, None, "late_old_correction"),
        ("NonConsolidated", "consolidated", True, True, None, "ambiguous_new_basis"),
    ],
)
def test_current_price_ratios_do_not_promote_an_older_opposite_reporting_scope(
    current_scope, edinet_scope, balance_date_known, expected_current, current_cash, case
):
    original_scope = "Consolidated" if edinet_scope == "consolidated" else "NonConsolidated"
    annual = replace(
        document(),
        document_type=f"FYFinancialStatements_{original_scope}_JP",
        cash_eq=200.0,
        total_assets=1000.0,
        equity_to_asset_ratio=0.6,
        cfo=150.0,
        disclosed_time="15:30:00",
    )
    quarterly = replace(
        annual,
        document_type=f"1QFinancialStatements_{current_scope}_JP",
        fiscal_period="1Q",
        fiscal_year_end=date(2027, 3, 31),
        period_start=date(2026, 4, 1),
        period_end=date(2026, 6, 30),
        disclosed_at=date(2026, 8, 13),
        disclosure_number="latest-q1",
        cash_eq=current_cash,
        cfo=None,
    )
    reported_start, reported_end, filing = {
        "same_source_day": (date(2025, 7, 1), quarterly.period_end, "2026-08-20 15:30"),
        "later_source_day": (date(2025, 8, 1), date(2026, 7, 31), "2026-08-20 15:30"),
    }.get(case, (annual.period_start, annual.period_end, "2026-06-25 15:30"))
    record = EdinetMetricRecord(
        ticker="1001",
        source_doc_id="S100OLD",
        document_type="120",
        source_period_start=reported_start,
        source_period_end=reported_end,
        source_submit_datetime=filing,
        consolidation_basis=edinet_scope,
        cash=250.0,
        debt=50.0,
        net_cash=200.0,
        total_assets=1000.0,
        sales_ttm=1000.0,
        ocf_ttm=150.0,
        capex_ttm=30.0,
        fcf_ttm=120.0,
        ebitda_ttm=100.0,
        ttm_quality_p_s=TTMQuality.EXACT,
        ttm_quality_pcfr=TTMQuality.EXACT,
        ttm_quality_fcf=TTMQuality.EXACT,
        ttm_quality_ev_ebitda=TTMQuality.EXACT,
        balance_sheet_date=reported_end if balance_date_known else None,
    )
    documents = (annual, quarterly)
    if case == "late_old_correction":
        documents += (replace(annual, disclosed_at=ASOF, disclosure_number="old-fy-correction"),)
    elif case == "ambiguous_new_basis":
        # An amountless scope amendment does not itself prove a compatible
        # current amount, and an older current-basis claim is not conclusive.
        documents += (
            replace(
                quarterly,
                document_type=f"1QFinancialStatements_{original_scope}_JP",
                disclosure_number="latest-q1-amendment",
                disclosed_time="16:00:00",
                total_assets=None,
                equity_to_asset_ratio=None,
                sales=None,
                profit=None,
                shares_outstanding=None,
                treasury_shares=None,
            ),
        )
    result = generate(
        documents=documents,
        bars=(PriceBar(ASOF, 10.0, None),),
        edinet=record,
    )[0].payload
    financial = result["financial"]
    assert financial["market_cap"] == 800.0
    if case != "ambiguous_new_basis":
        assert financial["book_equity"]["measurement_date"] == "2026-06-30"
    assert financial["cash_eq"] == (200.0 if current_cash is None else current_cash)
    assert financial["cash_eq_source"]["period_end"] == (
        "2026-03-31" if current_cash is None else "2026-06-30"
    )
    assert financial["cash"] == 250.0
    assert financial["debt"] == 50.0
    assert financial["net_cash"] == 200.0
    assert financial["edinet_reported_flows"]["amounts"]["free_cash_flow"] == 120.0
    assert financial["edinet_reported_flows"]["annual_quality"]["free_cash_flow"] == "exact"
    assert financial["edinet_reported_balances"]["consolidation_basis"] == edinet_scope
    assert financial["cash_to_market_cap"] == (
        current_cash / 800.0 if current_cash is not None else (0.25 if expected_current else None)
    )
    expect_edinet_ratio = expected_current or case in {"same_source_day", "later_source_day"}
    assert financial["net_cash_to_market_cap"] == (
        0.25 if expect_edinet_ratio or not balance_date_known else None
    )
    assert financial["fcf_yield"] == (0.15 if expect_edinet_ratio else None)
    assert financial["ev_ebitda"] == (6.0 if expect_edinet_ratio else None)

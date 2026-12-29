"""財務発見の2経路と、未確定時に次に確かめる事項。詳細数値は元の成長モデルにある。"""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.financial_growth import change, current, metadata, models, observation, payloads
from tests.helpers.technical_discovery import _models as technical_models

from baibai_engine.investment_judgment.workflow.discovery import _members
from baibai_engine.machine_analysis.models.company_growth.generation import generate_company_growth
from baibai_engine.machine_analysis.models.company_growth.models import (
    InputRelease,
    PeriodState,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.screening.policies.discovery import project_discovery_row
from baibai_engine.machine_analysis.screening.policies.financial_growth import read_growth_discovery


def add_prior_fy(data):
    values = {"sales": 3000.0, "operating_profit": 500.0, "operating_margin": 1 / 6}
    prior = PeriodState(
        fiscal_period="FY",
        fiscal_year_end=date(2025, 12, 31),
        period_start=date(2025, 1, 1),
        period_end=date(2025, 12, 31),
        observations=(
            observation("reported", "2025-01-01", "2025-12-31", values),
            observation("annual_ttm", "2025-01-01", "2025-12-31", values),
        ),
    ).model_dump(mode="json")
    data["company_growth"]["periods"].insert(0, prior)
    annual = current(data, "annual_ttm")
    annual["period_status"] = "matching_period_not_observed"
    for item in annual["metrics"].values():
        item.update(value=None, reason="matching_period_not_observed")


def add_prior_quarter(data):
    prior = PeriodState(
        fiscal_period="3Q",
        fiscal_year_end=date(2025, 12, 31),
        period_start=date(2025, 1, 1),
        period_end=date(2025, 9, 30),
        observations=(
            observation(
                "quarter",
                "2025-07-01",
                "2025-09-30",
                {"sales": 900.0, "operating_profit": 80.0, "operating_margin": 0.08},
            ),
        ),
    ).model_dump(mode="json")
    data["company_growth"]["periods"].insert(0, prior)
    return prior["observations"][0]


def mark_financial_margin_inapplicable(data, *, missing_op=False):
    for measurement in ("quarter", "annual_ttm"):
        current(data, measurement)["metrics"]["operating_margin"].update(
            value=None, reason="not_applicable_to_financial_sector"
        )
        if missing_op:
            current(data, measurement)["metrics"]["operating_profit"].update(
                value=None, reason="not_observed"
            )
    change(data, "operating_margin").update(
        difference=None, reason="not_applicable_to_financial_sector"
    )
    if missing_op:
        change(data, "operating_profit").update(difference=None, reason="operand_unavailable")


def read(data):
    return read_growth_discovery("1234", data.get("company_growth"), as_of=metadata().as_of)


def evaluate(data):
    return read(data)[0]


@pytest.mark.parametrize(
    ("annual_profit", "margin_change", "matched"),
    [
        (100.0, 0.02, ("profit_growth", "operating_recovery")),
        (100.0, 0.0, ("profit_growth",)),
        (-100.0, 0.02, ("operating_recovery",)),
        (-100.0, 0.0, ()),
    ],
)
def test_growing_profits_and_operating_recovery_are_independent(
    annual_profit, margin_change, matched
):
    data = payloads()
    current(data, "annual_ttm")["metrics"]["operating_profit"]["value"] = annual_profit
    change(data, "operating_margin")["difference"] = margin_change
    before = deepcopy(data)
    result = evaluate(data)
    assert result.matched_paths == matched
    assert result.state == ("research_candidate" if matched else "not_selected")
    assert result.missing == ()
    assert data == before


def test_financial_hypothesis_does_not_require_a_market_price_technical_signal_or_forecast():
    data = payloads()

    def project():
        return project_discovery_row("1234", models=models(data), metadata=metadata())

    original = project()
    assert not original["coordinates"]
    assert original["financial_state"] == "research_candidate"
    assert original["matched_paths"]["growth"]
    data["company_financials"]["expected_price_date"] = None
    data["company_financials"]["financial"]["forecast_profit_yen"] = 9999999
    data["market_context"] = {"master": {"sector_33": "その他"}}
    data["technical_analysis"] = {"arbitrary_score": -999999}
    with_others = project()
    del data["company_financials"]
    for row in (with_others, project()):
        assert row["financial_state"] == original["financial_state"]
        assert row["matched_paths"]["growth"] == original["matched_paths"]["growth"]


@pytest.mark.parametrize(
    ("prior", "profit"), [(-30.0, -10.0), (-30.0, 0.0), (-30.0, 10.0), (0.0, 10.0), (10.0, 20.0)]
)
def test_recovery_does_not_erase_an_annual_loss_or_relabel_reported_quarter_profits(prior, profit):
    data = payloads()
    current(data, "annual_ttm")["metrics"]["operating_profit"]["value"] = -100.0
    quarter = current(data, "quarter")["metrics"]
    quarter["operating_profit"]["value"] = profit
    quarter["operating_margin"]["value"] = profit / 1000
    change(data, "operating_profit").update(
        from_value=prior,
        to_value=profit,
        difference=profit - prior,
        rate=None,
        reason="nonpositive_base" if prior <= 0 else None,
    )
    change(data, "operating_margin").update(
        from_value=prior / 900, to_value=profit / 1000, difference=profit / 1000 - prior / 900
    )
    result, source = read(data)
    assert result.matched_paths == ("operating_recovery",)
    saved_quarter = source.observation(source.latest_period, "quarter")
    (comparison,) = source.year_over_year(saved_quarter, "operating_profit")
    assert (comparison.from_value, comparison.to_value) == (prior, profit)
    assert saved_quarter.metrics["operating_profit"].value == profit
    assert (
        source.observation(source.latest_period, "annual_ttm").metrics["operating_profit"].value
        == -100
    )


def test_observed_increase_can_use_its_difference_without_a_positive_denominator():
    data = payloads()
    change(data, "operating_margin")["difference"] = 0.0
    change(data, "sales").update(
        from_value=0.0, to_value=25.0, difference=25.0, rate=None, reason="nonpositive_base"
    )
    assert evaluate(data).matched_paths == ("profit_growth",)
    change(data, "sales").update(to_value=0.0, difference=0.0)
    assert evaluate(data).state == "not_selected"


def test_unresolved_reports_gaps_from_both_routes_even_if_one_already_has_a_known_failure():
    data = payloads()
    current(data, "annual_ttm")["metrics"]["operating_profit"]["value"] = -1
    current(data, "balance")["accounting_standard"] = None
    change(data, "sales").update(difference=None, reason="operand_unavailable")
    change(data, "operating_margin").update(difference=None, reason="operand_unavailable")
    result = evaluate(data)
    assert result.state == "input_unresolved"
    assert result.matched_paths == ()
    assert result.missing == (
        "balance_quarter_basis",
        "quarter_operating_margin_increase",
        "quarter_sales_increase",
    )
    row = project_discovery_row("1234", models=models(data), metadata=metadata())
    assert row["missing"] == ["growth:" + issue for issue in result.missing]
    # The annual loss rules out profit growth; negative equity rules out recovery.
    current(data, "balance")["metrics"]["net_assets"]["value"] = -1
    data["company_financials"]["financial"]["forecast_profit_yen"] = 10**9
    disqualified = evaluate(data)
    assert disqualified.state == "not_selected"
    assert disqualified.missing == ()


def test_missing_quarter_comparison_is_not_replaced_by_positive_cumulative_growth():
    data = payloads()
    for item in data["company_growth"]["changes"]:
        item.update(difference=None, reason="operand_unavailable")
    cumulative = deepcopy(change(data, "sales"))
    cumulative.update(
        measurement="reported",
        to_start="2026-01-01",
        from_start="2025-01-01",
        difference=1000.0,
        reason=None,
    )
    data["company_growth"]["changes"].append(cumulative)
    result = evaluate(data)
    assert result.state == "input_unresolved"
    assert result.missing == (
        "quarter_operating_margin_increase",
        "quarter_operating_profit_increase",
        "quarter_sales_increase",
    )


def test_explicitly_inapplicable_margin_neither_vetoes_growth_nor_becomes_a_data_gap():
    data = payloads()
    mark_financial_margin_inapplicable(data)
    assert evaluate(data).matched_paths == ("profit_growth",)
    mark_financial_margin_inapplicable(data, missing_op=True)
    # Available ordinary income must not silently replace the missing operating profit.
    data["company_financials"]["financial"].update(
        operating_profit=999, operating_profit_source="ordinary_profit"
    )
    current(data, "quarter")["metrics"]["parent_profit"] = {"value": 1234}
    result = evaluate(data)
    assert result.state == "input_unresolved"
    assert result.missing == (
        "positive_annual_operating_profit",
        "positive_quarter_operating_profit",
        "quarter_operating_profit_increase",
        "quarter_operating_profit_observed",
    )
    for measurement in ("quarter", "annual_ttm"):
        current(data, measurement)["metrics"]["operating_profit"]["reason"] = (
            "not_applicable_to_financial_sector"
        )
    change(data, "operating_profit")["reason"] = "not_applicable_to_financial_sector"
    all_inapplicable = evaluate(data)
    assert all_inapplicable.state == "not_selected"
    assert all_inapplicable.missing == ()


@pytest.mark.parametrize(
    ("sector", "sales", "profit", "state", "route", "gap"),
    [
        ("銀行業", 90, 25, "not_selected", None, False),
        ("証券・商品先物取引業", 90, 25, "not_selected", None, False),
        ("保険業", 90, 25, "not_selected", None, False),
        ("その他金融業", 90, 25, "not_selected", None, False),
        ("銀行業", 110, 25, "research_candidate", "profit_growth", False),
        ("銀行業", 110, None, "input_unresolved", None, True),
        ("情報・通信業", 90, 25, "research_candidate", "operating_recovery", False),
        ("その他製品", 90, 25, "research_candidate", "operating_recovery", False),
        ("その他", 90, 25, "input_unresolved", None, True),
        ("その他", 110, 25, "research_candidate", "profit_growth", False),
    ],
)
def test_generated_sector_margin_only_leads_to_a_gap_for_a_missing_viable_route(
    sector, sales, profit, state, route, gap
):
    meta = metadata()
    docs = []
    for end, revenue, op in (
        (date(2025, 3, 31), 100, 20),
        (date(2025, 12, 31), 450, 85),
        (date(2026, 3, 31), sales, profit),
    ):
        period = "FY" if end.month == 12 else "1Q"
        docs.append(
            JQuantsFinancialSummary(
                ticker="1234",
                disclosed_at=end + timedelta(days=20),
                disclosure_number=f"synthetic-{end}",
                document_type=f"{period}FinancialStatements_Consolidated_JP",
                fiscal_period=period,
                fiscal_year_end=date(end.year, 12, 31),
                period_start=date(end.year, 1, 1),
                period_end=end,
                sales=revenue,
                operating_profit=op,
                equity=500,
            )
        )
    growth = generate_company_growth(
        docs,
        ticker="1234",
        sector=sector,
        as_of=meta.as_of,
        input_release=InputRelease(release_id="fixture", manifest_sha256="a" * 64),
    )
    margin = next(
        c
        for c in growth.changes
        if c.metric == "operating_margin"
        and c.measurement == "quarter"
        and c.to_end == docs[-1].period_end
    )
    if sector == "その他":
        quarter = next(o for o in growth.periods[-1].observations if o.measurement == "quarter")
        assert quarter.metrics["sales"].value == sales
        assert quarter.metrics["operating_profit"].value == profit
        assert quarter.metrics["operating_margin"].reason == "sector_unverified"
        assert margin.difference is None
    elif sector not in {"情報・通信業", "その他製品"}:
        assert margin.difference is None
        assert margin.reason == "not_applicable_to_financial_sector"
    ta, market = technical_models()
    market.payload["master"]["sector_33"] = sector
    market.payload["price"].update(
        close=110, resolved_date=str(meta.as_of), price_basis="price_adjusted_close"
    )
    row = project_discovery_row(
        "1234",
        models=(*models({"company_growth": growth.model_dump(mode="json")}), ta, market),
        metadata=meta,
    )
    assert row["price_ready"]
    assert row["financial_state"] == state
    assert row["matched_paths"]["growth"] == ([route] if route else [])
    assert ("input_gap" in _members(row)) == gap
    assert row["technical_state"] == "matched"
    if sector == "その他":
        assert row["sector"] is None
        assert ("growth:quarter_operating_margin_increase" in row["missing"]) == gap
    else:
        assert "growth:quarter_operating_margin_increase" not in row["missing"]
    if gap and profit is None:
        assert "growth:quarter_operating_profit_increase" in row["missing"]


@pytest.mark.parametrize("reason", ["nonpositive_sales", "future_reason_not_yet_classified"])
def test_mismatched_or_unclassified_margin_reason_remains_a_gap(reason):
    data = payloads()
    current(data, "annual_ttm")["metrics"]["operating_profit"]["value"] = -1
    data["market_context"] = {"master": {"sector_33": "銀行業"}}
    current(data, "quarter")["metrics"]["operating_margin"].update(value=None, reason=reason)
    check = evaluate(data)
    assert check.state == "input_unresolved"
    assert check.missing == ("quarter_operating_margin_observed",)


@pytest.mark.parametrize(
    ("before", "after", "quarter_sales", "quarter_op", "margin", "reason", "state"),
    [
        ((467, -621), (467, -1131), 0, -510, None, "nonpositive_sales", "not_selected"),
        ((16, -1420), (16, -2181), 0, -761, None, "nonpositive_sales", "not_selected"),
        ((467, -621), (None, -1131), None, -510, None, "operand_unavailable", "input_unresolved"),
        ((467, -621), (480, -621), 13, 0, 0, None, "input_unresolved"),
    ],
)
def test_generated_quarter_margin_distinguishes_zero_sales_from_missing_or_zero_margin(
    before, after, quarter_sales, quarter_op, margin, reason, state
):
    meta = metadata()
    docs = [
        JQuantsFinancialSummary(
            ticker="1234",
            disclosed_at=end + timedelta(days=20),
            disclosure_number=f"synthetic-{end}",
            document_type=f"{period}FinancialStatements_NonConsolidated_JP",
            fiscal_period=period,
            fiscal_year_end=date(2026, 12, 31),
            period_start=date(2026, 1, 1),
            period_end=end,
            sales=sales,
            operating_profit=op,
            equity=500,
        )
        for end, period, (sales, op) in (
            (date(2026, 6, 30), "2Q", before),
            (date(2026, 9, 30), "3Q", after),
        )
    ]
    growth = generate_company_growth(
        docs,
        ticker="1234",
        sector="医薬品",
        as_of=meta.as_of,
        input_release=InputRelease(release_id="fixture", manifest_sha256="a" * 64),
    )
    quarter = next(o for o in growth.periods[-1].observations if o.measurement == "quarter")
    assert quarter.metrics["sales"].value == quarter_sales
    assert quarter.metrics["operating_profit"].value == quarter_op
    assert quarter.metrics["operating_margin"].value == margin
    assert quarter.metrics["operating_margin"].reason == reason

    ta, market = technical_models()
    market.payload["master"]["sector_33"] = "医薬品"
    market.payload["price"].update(
        close=110, resolved_date=str(meta.as_of), price_basis="price_adjusted_close"
    )
    row = project_discovery_row(
        "1234",
        models=(*models({"company_growth": growth.model_dump(mode="json")}), ta, market),
        metadata=meta,
    )
    assert row["price_ready"]
    assert row["financial_state"] == state
    assert row["matched_paths"] == {"financial": [], "growth": []}
    assert row["technical_state"] == "matched"
    assert "technical_only" in _members(row)
    assert ("input_gap" in _members(row)) == (state == "input_unresolved")
    assert ("growth:quarter_operating_margin_observed" in row["missing"]) == (
        reason == "operand_unavailable"
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("statement_basis", "nonconsolidated"),
        ("accounting_standard", None),
        ("period_end", "2026-06-30"),
    ],
)
def test_balance_basis_or_date_gap_is_unresolved_not_economic_failure(field, value):
    data = payloads()
    current(data, "balance")[field] = value
    result = evaluate(data)
    assert result.state == "input_unresolved"
    assert result.missing == ("balance_quarter_basis",)


def test_comparison_intervals_cannot_be_mixed():
    data = payloads()
    change(data, "operating_profit")["from_start"] = "2025-04-01"
    result = evaluate(data)
    assert result.state == "input_unresolved"
    assert result.missing == ("growth_comparison_interval", "recovery_comparison_interval")


def test_saved_comparison_key_and_conflicting_correction_are_not_interchangeable():
    data = payloads()
    change(data, "sales")["to_start"] = int(datetime(2026, 7, 1, tzinfo=UTC).timestamp())
    assert evaluate(data).matched_paths == ("operating_recovery",)
    data = payloads()
    duplicate = deepcopy(change(data, "operating_profit"))
    duplicate["difference"] = -50.0
    data["company_growth"]["changes"].append(duplicate)
    result = evaluate(data)
    assert result.state == "input_unresolved"
    assert result.missing == (
        "growth_comparison_interval",
        "quarter_operating_profit_increase",
        "recovery_comparison_interval",
    )


@pytest.mark.parametrize("mode", ["full_fy", "metric_missing", "basis_change", "later_disclosure"])
def test_full_fy_substitutes_only_for_an_unobserved_comparable_ttm(mode):
    data = payloads()
    add_prior_fy(data)
    change(data, "operating_margin")["difference"] = 0
    if mode == "metric_missing":
        current(data, "annual_ttm")["period_status"] = "available"
    elif mode == "basis_change":
        current(data, "annual_ttm")["accounting_standard"] = "IFRS"
    elif mode == "later_disclosure":
        for item in data["company_growth"]["periods"][0]["observations"]:
            item["metrics"]["operating_profit"]["documents"][0]["disclosed_at"] = "2026-11-15"
    result, source = read(data)
    assert source.latest_full_fy.metrics["operating_profit"].value == 500.0
    assert (
        source.observation(source.latest_period, "annual_ttm").metrics["operating_profit"].value
        is None
    )
    if mode == "full_fy":
        assert result.matched_paths == ("profit_growth",)
    else:
        assert result.state == "input_unresolved"
        assert "positive_annual_operating_profit" in result.missing


@pytest.mark.parametrize(
    ("disclosed_at", "state"),
    [("2026-11-13", "not_selected"), ("2026-11-14", "research_candidate")],
)
def test_latest_known_loss_blocks_the_fy_fallback_but_a_later_disclosure_does_not(
    disclosed_at, state
):
    data = payloads()
    add_prior_fy(data)
    change(data, "operating_margin")["difference"] = 0
    loss = deepcopy(current(data, "reported")["metrics"]["operating_profit"])
    loss["value"] = -5
    loss["documents"][0]["disclosed_at"] = disclosed_at
    current(data, "reported")["metrics"]["parent_profit"] = loss
    result = evaluate(data)
    assert result.state == state
    assert result.matched_paths == (("profit_growth",) if state == "research_candidate" else ())


@pytest.mark.parametrize("generated", [False, True])
def test_missing_or_empty_growth_model_is_unknown_not_negative_equity(generated):
    data = payloads()
    if generated:
        data["company_growth"].update(
            status="unavailable", reason="no_financial_inputs", periods=[], changes=[]
        )
    else:
        del data["company_growth"]
    result, source = read(data)
    assert result.state == "input_unresolved"
    assert "positive_net_assets" in result.missing
    assert (source.model is not None) == generated


def test_disclosed_prior_does_not_backfill_the_missing_comparable_operand():
    data = payloads()
    delta = change(data, "operating_profit")
    delta["from_value"] = None
    result, source = read(data)
    assert "operating_recovery" in result.matched_paths
    assert (
        source.year_over_year(
            source.observation(source.latest_period, "quarter"), "operating_profit"
        )[0].from_value
        is None
    )
    delta.update(difference=None, rate=None, reason="accounting_standard_incomparable")
    prior = add_prior_quarter(data)
    prior["accounting_standard"] = "IFRS"
    prior["metrics"]["operating_profit"]["value"] = 1234567
    result = evaluate(data)
    assert result.state == "input_unresolved"
    assert result.missing == ("quarter_operating_profit_increase",)


@pytest.mark.parametrize(
    ("control", "expected_missing"),
    [
        ("as_reported", ("quarter_accounting_standard_incomparable",)),
        (
            "equity_missing",
            ("positive_net_assets", "quarter_accounting_standard_incomparable"),
        ),
        ("current_operand_missing", None),
        ("prior_operand_missing", None),
        ("comparable", ()),
    ],
)
def test_material_group_quarter_basis_explains_only_proved_gaps(control, expected_missing):
    # マテリアルグループ 156A: FY2026からIFRS。両年の四半期は別基準で接続しない。
    as_of = date(2026, 12, 14)
    docs = [
        JQuantsFinancialSummary(
            ticker="156A",
            disclosed_at=date.fromisoformat(disclosed_at),
            disclosure_number=disclosure,
            disclosed_time="15:30:00",
            document_type=f"{period}FinancialStatements_Consolidated_{standard}",
            fiscal_period=period,
            fiscal_year_end=date(fy, 8, 31),
            period_start=date(fy - 1, 9, 1),
            period_end=date(fy, 5 if period == "3Q" else 8, 31),
            sales=None
            if control == "prior_operand_missing" and fy == 2025 and period == "FY"
            else sales * 1_000_000,
            operating_profit=(
                None
                if control == "current_operand_missing" and fy == 2026 and period == "3Q"
                else op * 1_000_000
            ),
            equity=None
            if control == "equity_missing" and fy == 2026 and period == "FY"
            else equity * 1_000_000,
        )
        for fy, period, standard, disclosed_at, disclosure, sales, op, equity in (
            (2025, "3Q", "JP", "2025-07-14", "20250714513847", 4708, 661, 2058),
            (2025, "FY", "JP", "2025-10-14", "20251014573098", 6288, 832, 2212),
            (2026, "3Q", "JP", "2026-07-14", "20260714593289", 6662, 1031, 2393),
            (
                2026,
                "FY",
                "JP" if control == "comparable" else "IFRS",
                "2026-11-24",
                "20261124585097",
                8714,
                1324,
                2402,
            ),
        )
    ]
    growth = generate_company_growth(
        docs,
        ticker="156A",
        sector="サービス業",
        as_of=as_of,
        input_release=InputRelease(release_id="fixture", manifest_sha256="a" * 64),
    ).model_dump(mode="json")
    before = deepcopy(growth)
    result, source = read_growth_discovery("156A", growth, as_of=as_of)
    quarter = source.observation(source.latest_period, "quarter")
    assert quarter is not None
    if control == "comparable":
        assert result.state == "research_candidate"
        assert result.matched_paths == ("profit_growth", "operating_recovery")
        assert quarter.metrics["sales"].value == 2_052_000_000
        assert quarter.metrics["operating_profit"].value == 293_000_000
    else:
        assert result.state == "input_unresolved"
        assert result.matched_paths == ()
        assert quarter.metrics["sales"].value is None
        assert quarter.metrics["operating_profit"].value is None
    if expected_missing is None:
        assert "quarter_accounting_standard_incomparable" not in result.missing
        assert "quarter_sales_increase" in result.missing
        assert "quarter_operating_profit_observed" in result.missing
    else:
        assert result.missing == expected_missing
    assert growth == before


def test_rejects_mixed_subjects_duplicate_growth_models_and_misattributed_payload():
    saved = models(payloads())
    with pytest.raises(ValueError, match="matching subject"):
        project_discovery_row("9999", models=saved, metadata=metadata())
    with pytest.raises(ValueError, match="unique"):
        project_discovery_row("1234", models=(*saved, saved[0]), metadata=metadata())
    data = payloads()
    data["company_growth"]["ticker"] = "9999"
    with pytest.raises(ValueError, match="different subject"):
        evaluate(data)


_SCOPE_CASES = (
    # ジンジブ: 初年度の中間連結、前年は単体。開示の千円表示によるfixture。
    # https://www2.jpx.co.jp/disc/142A0/140120261113577944.pdf
    # https://www2.jpx.co.jp/disc/142A0/140120260812518093.pdf
    # https://f.irbank.net/pdf/20251114/140120251114503260.pdf#page=9
    # https://tdnet-pdf.kabutan.jp/20250812/140120250812539054.pdf#page=8
    (
        "142A",
        "サービス業",
        3,
        (
            (2026, "1Q", "2025-08-12", "20250812539054", 635_282, -43_015, 319_374),
            (2026, "2Q", "2025-11-14", "20251114503260", 1_438_277, 80_147, None),
            (2026, "FY", "2026-05-15", "20260515538385", 2_687_952, 166_010, None),
            (2027, "1Q", "2026-08-12", "20260812518093", 991_553, 48_512, 588_278),
            (2027, "2Q", "2026-11-13", "20261113577944", 1_986_633, 144_910, 786_481),
        ),
    ),
    # ダイブ: 2026/11/12 初の連結四半期。前年は単体 (FYは短信の百万円表示)。
    # https://www2.jpx.co.jp/disc/151A0/140120261112575298.pdf
    (
        "151A",
        "サービス業",
        6,
        (
            (2026, "1Q", "2025-10-30", "20251030583448", 4_062_297, 418_688, None),
            (2026, "FY", "2026-08-13", "20260810517389", 15_325_000, 819_000, None),
            (2027, "1Q", "2026-11-12", "20261112575298", 4_473_438, 420_617, 3_042_458),
        ),
    ),
    # タウンズ: 2026/11/12 初の連結四半期。前年は単体 (FYは短信の百万円表示)。
    # https://www2.jpx.co.jp/disc/197A0/140120261112575940.pdf
    (
        "197A",
        "医薬品",
        6,
        (
            (2026, "1Q", "2025-11-14", "20251114503021", 2_368_410, 547_522, None),
            (2026, "FY", "2026-08-13", "20260813519300", 14_369_000, 4_200_000, None),
            (2027, "1Q", "2026-11-12", "20261112575940", 3_621_804, 925_826, 18_207_910),
        ),
    ),
)


def _scope_change_fixture(case, *, control="as_reported"):
    ticker, sector, fiscal_month, filings = case
    fiscal_day = 31 if fiscal_month == 3 else 30
    docs = []
    for fy, period, disclosed_at, disclosure, sales, profit, equity in filings:
        start = date(fy - 1, fiscal_month + 1, 1)
        end = date(fy, fiscal_month, fiscal_day)
        if period == "1Q":
            end = date(fy - 1, fiscal_month + 3, 30)
        elif period == "2Q":
            end = date(fy - 1, fiscal_month + 6, 30)
        basis = "Consolidated" if fy == 2027 else "NonConsolidated"
        standard = "JP"
        if control == "comparable":
            basis = "Consolidated"
        elif control == "unknown_prior_scope" and fy == 2026:
            basis = "Unknown"
        elif control == "different_standard" and fy == 2026:
            standard = "IFRS"
        elif control == "prior_profit_missing" and fy == 2026 and period != "FY":
            profit = None
        docs.append(
            JQuantsFinancialSummary(
                ticker=ticker,
                disclosed_at=date.fromisoformat(disclosed_at),
                disclosure_number=disclosure,
                document_type=f"{period}FinancialStatements_{basis}_{standard}",
                fiscal_period=period,
                fiscal_year_end=date(fy, fiscal_month, fiscal_day),
                period_start=start,
                period_end=end,
                sales=sales * 1000,
                operating_profit=profit * 1000 if profit is not None else None,
                equity=equity * 1000 if equity is not None else None,
            )
        )
    return generate_company_growth(
        docs,
        ticker=ticker,
        sector=sector,
        as_of=date(2026, 12, 28),
        input_release=InputRelease(release_id="fixture", manifest_sha256="a" * 64),
    ).model_dump(mode="json")


@pytest.mark.parametrize("case", _SCOPE_CASES, ids=["142A", "151A", "197A"])
def test_observed_quarters_with_changed_statement_scope_explain_growth_gap(case):
    ticker = case[0]
    growth = _scope_change_fixture(case)
    before = deepcopy(growth)
    result, reader = read_growth_discovery(ticker, growth, as_of=date(2026, 12, 28))
    quarter = reader.observation(reader.latest_period, "quarter")
    assert quarter is not None
    assert quarter.statement_basis == "consolidated"
    for metric in ("sales", "operating_profit", "operating_margin"):
        (comparison,) = reader.year_over_year(quarter, metric)
        assert comparison.reason == "statement_basis_incomparable"
        assert comparison.from_value is not None
        assert comparison.to_value == quarter.metrics[metric].value
        assert comparison.difference is None
    assert result.state == "input_unresolved"
    assert result.matched_paths == ()
    assert "quarter_statement_basis_incomparable" in result.missing
    assert "quarter_sales_increase" not in result.missing
    assert "quarter_operating_profit_increase" not in result.missing
    assert "quarter_operating_margin_increase" not in result.missing
    assert "positive_annual_operating_profit" in result.missing
    assert growth == before


@pytest.mark.parametrize(
    "control",
    ["unknown_prior_scope", "different_standard", "prior_profit_missing", "comparable"],
)
def test_statement_scope_reason_requires_known_native_comparison_operands(control):
    case = _SCOPE_CASES[-1]
    growth = _scope_change_fixture(case, control=control)
    result, _ = read_growth_discovery(case[0], growth, as_of=date(2026, 12, 28))
    if control == "comparable":
        assert result.state == "research_candidate"
        assert result.matched_paths
        assert not result.missing
    elif control == "prior_profit_missing":
        assert result.state == "input_unresolved"
        assert "quarter_statement_basis_incomparable" in result.missing
        assert "quarter_operating_profit_increase" in result.missing
        assert "quarter_operating_margin_increase" in result.missing
        assert "quarter_sales_increase" not in result.missing
    else:
        assert result.state == "input_unresolved"
        assert "quarter_statement_basis_incomparable" not in result.missing
        assert "quarter_sales_increase" in result.missing
        assert "quarter_operating_profit_increase" in result.missing
        assert "quarter_operating_margin_increase" in result.missing


@pytest.mark.parametrize("control", ["changed_saved_value", "no_prior", "no_documents"])
def test_statement_scope_reason_does_not_replace_an_unproved_operand(control):
    case = _SCOPE_CASES[-1]
    growth = _scope_change_fixture(case)
    prior = next(
        state
        for state in growth["periods"]
        if state["fiscal_period"] == "1Q" and state["fiscal_year_end"] == "2026-06-30"
    )
    if control == "no_prior":
        growth["periods"].remove(prior)
    elif control == "no_documents":
        quarter = next(item for item in prior["observations"] if item["measurement"] == "quarter")
        quarter["metrics"]["operating_profit"]["documents"] = []
    else:
        for item in growth["changes"]:
            if item["measurement"] == "quarter" and item["metric"] == "operating_profit":
                item["from_value"] = 0.0
    result, _ = read_growth_discovery(case[0], growth, as_of=date(2026, 12, 28))
    assert result.state == "input_unresolved"
    assert "quarter_operating_profit_increase" in result.missing
    assert ("quarter_statement_basis_incomparable" in result.missing) == (control != "no_prior")

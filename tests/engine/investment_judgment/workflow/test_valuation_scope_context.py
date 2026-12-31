"""An explicit cross-scope asset comparison is a reading warning, not a valuation change."""

import json
from datetime import UTC, date, datetime

import pytest
from tests.helpers.model_generation import fixture_plan, publish_generation

from baibai_engine.cli.investment_judgment import main
from baibai_engine.investment_judgment.workflow import generated_inputs
from baibai_engine.investment_judgment.workflow.generated_inputs import project_generated_inputs
from baibai_engine.investment_judgment.workflow.selection_query import _model_context
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationSubject,
    InputSnapshot,
    ModelGeneration,
)
from baibai_engine.machine_analysis.generation.query import read_model_inputs

_DAY = date(2026, 12, 1)
_FREEZE = datetime(2026, 12, 1, 8, tzinfo=UTC)
_NOW = datetime(2026, 12, 1, 9, tzinfo=UTC)


def _saved_models(path, ticker, *models):
    generation = ModelGeneration(
        schema_version=2,
        subject_plan=fixture_plan(models),
        generation_id="valuation-scope-fixture",
        as_of=_DAY,
        evaluation_time=_FREEZE,
        inputs={"market": InputSnapshot(kind="lake_release", reference="fixed", sha256="a" * 64)},
        models=models,
    )
    publish_generation(generation, path=path)
    return read_model_inputs(generation.generation_id, subjects=(ticker,), path=path)


def _financial_model(ticker, *, edinet_scope, book_scope, net_ratio=-0.2, ev_ratio=7.5):
    return GeneratedModel(
        model_id="company_financials",
        subject=ticker,
        calculation_revision="fixture",
        payload={
            "financial": {
                "net_cash_to_market_cap": net_ratio,
                "ev_ebitda": ev_ratio,
                "fcf_yield": 0.025,
                "per_forward": 10.0,
                "pbr": 0.6,
                "cash": 20,
                "debt": 40,
                "net_cash": -20,
                "book_equity": None if book_scope is None else {"statement_basis": book_scope},
                "edinet_reported_balances": None
                if edinet_scope is None
                else {"consolidation_basis": edinet_scope, "amounts": {"cash": 20, "debt": 40}},
                # An earlier cash-equivalents source or old top-level balance hints never
                # stand in for a missing/unknown basis of the two identified observations.
                "cash_eq_source": {"statement_basis": "consolidated"},
                "consolidation_basis": "non_consolidated",
            },
        },
    )


def test_selection_context_warns_only_on_reported_scope_conflicts_with_present_ratios(
    tmp_path, capsys
):
    cases = {
        "1001": {"edinet_scope": "non_consolidated", "book_scope": "consolidated"},
        "1002": {
            "edinet_scope": "consolidated",
            "book_scope": "nonconsolidated",
            "net_ratio": 0,
            "ev_ratio": None,
        },
        "1003": {"edinet_scope": "non_consolidated", "book_scope": "nonconsolidated"},
        "1004": {"edinet_scope": "consolidated", "book_scope": "consolidated"},
        "1005": {"edinet_scope": None, "book_scope": "consolidated"},
        "1006": {"edinet_scope": "consolidated", "book_scope": None},
        "1007": {"edinet_scope": "non_consolidated", "book_scope": "primary_unknown"},
        "1008": {
            "edinet_scope": "non_consolidated",
            "book_scope": "consolidated",
            "net_ratio": None,
            "ev_ratio": True,
        },
    }
    finances = tuple(_financial_model(ticker, **case) for ticker, case in cases.items())
    markets = (
        GeneratedModel(
            model_id="market_context",
            subject=ticker,
            calculation_revision="fixture",
            payload={"master": {"sector_33": "機械", "snapshot_date": _DAY.isoformat()}},
        )
        for ticker in cases
    )
    generation = ModelGeneration(
        schema_version=2,
        generation_id="valuation-scope-fixture",
        as_of=_DAY,
        evaluation_time=_FREEZE,
        inputs={"market": InputSnapshot(kind="lake_release", reference="fixed", sha256="a" * 64)},
        models=(*finances, *markets),
        subject_plan={
            ticker: GenerationSubject(
                scope="stock", model_ids=("company_financials", "market_context")
            )
            for ticker in cases
        },
    )
    runs, app = tmp_path / "runs.sqlite", tmp_path / "app.sqlite"
    publish_generation(generation, path=runs)
    before = runs.read_bytes()
    args = [
        "selection-context",
        "--market",
        "JP",
        "--scope",
        "specified_stocks",
        "--request",
        "資産と債務の対象範囲を確認",
        "--ticker",
        "1001",
        "--generation-id",
        generation.generation_id,
        "--runs-path",
        str(runs),
        "--db",
        str(app),
    ]
    for ticker in tuple(cases)[1:]:
        args += ["--compare-ticker", ticker]
    assert main(args, now=_NOW) == 0
    selected = json.loads(capsys.readouterr().out)
    assert selected["status"] == "ready"
    securities = selected["model_inputs"]["securities"]
    warning = securities["1001"]["valuation_scope_warning"]
    assert warning["edinet_balance_scope"] == "nonconsolidated"
    assert warning["jquants_book_scope"] == "consolidated"
    assert warning["affected_ratios"] == ["ev_ebitda", "net_cash_to_market_cap"]
    reverse = securities["1002"]["valuation_scope_warning"]
    assert reverse["edinet_balance_scope"] == "consolidated"
    assert reverse["jquants_book_scope"] == "nonconsolidated"
    assert reverse["affected_ratios"] == ["net_cash_to_market_cap"]
    assert all("valuation_scope_warning" not in securities[ticker] for ticker in tuple(cases)[2:])

    for model in finances:
        assert securities[model.subject]["models"]["company_financials"] == model.payload
    assert runs.read_bytes() == before
    assert not app.exists()


@pytest.mark.parametrize(
    ("sector", "scope", "value"),
    [("機械", "non_consolidated", 0.16), ("銀行業", "consolidated", 0.0), ("機械", None, 0.02)],
)
@pytest.mark.parametrize("ev_ratio", [None, 3.12])
def test_named_fcf_yield_uses_its_flow_scope_not_the_balance_or_book(
    tmp_path, sector, scope, value, ev_ratio, mocker
):
    financial = _financial_model("151A", edinet_scope="consolidated", book_scope="consolidated")
    period = {"start": "2025-07-01", "end": "2026-06-30"}
    financial.payload["financial"].update(
        ev_ebitda=ev_ratio,
        fcf_yield=value,
        ttm_quality_fcf_yield="exact",
        edinet_reported_flows={
            "period_kind": "annual",
            "filing_fiscal_period": period,
            "consolidation_basis": scope,
        },
    )
    market = GeneratedModel(
        model_id="market_context",
        subject="151A",
        calculation_revision="fixture",
        payload={"master": {"sector_33": sector, "snapshot_date": _DAY.isoformat()}},
    )
    generation = _saved_models(tmp_path / "runs", "151A", financial, market)
    raw = generation.model_dump_json()
    fixed = project_generated_inputs(generation)
    basis = mocker.spy(generated_inputs, "annual_flow_basis")
    shown = _model_context(generation, {"151A"})
    assert basis.call_count == 1

    def annual(view):
        ratios = view["securities"]["151A"]["models"]["company_financials"]["financial"]
        return ratios.get("reported_cash_flow_basis", ratios)["reported_annual_fcf_yield"]

    assert annual(fixed) == {
        "value": value,
        "filing_fiscal_period": period,
        "reported_period_quality": "exact",
    }
    assert annual(shown) == {**annual(fixed), **({"consolidation_basis": scope} if scope else {})}
    detail = shown["securities"]["151A"]["models"]["company_financials"]
    if ev_ratio is not None:
        assert detail["financial"]["ev_ebitda_denominator"] == {
            "filing_fiscal_period": period,
            **({"consolidation_basis": scope} if scope else {}),
            "reported_period_quality": None,
        }
    ref = detail["generation_model_ref"]
    assert ref["generation_id"] == generation.generation_id
    original = read_model_inputs(
        ref["generation_id"], subjects=(ref["subject"],), path=tmp_path / "runs"
    ).result(ref["model_id"], ref["subject"])
    assert original == financial
    assert generation.model_dump_json() == raw


@pytest.mark.parametrize("period_kind", ["annual", "interim"])
def test_named_ev_multiple_identifies_the_denominator_period_without_rewriting_fixed_inputs(
    tmp_path, period_kind
):
    financial = _financial_model("4391", edinet_scope="non_consolidated", book_scope="consolidated")
    period = {"start": "2025-07-01", "end": "2026-06-30"}
    del financial.payload["financial"]["fcf_yield"]
    financial.payload["financial"].update(
        ev_ebitda=3.12,
        ttm_quality_ev_ebitda="exact",
        edinet_reported_flows={
            "period_kind": period_kind,
            "filing_fiscal_period": period,
            "consolidation_basis": "non_consolidated",
        },
    )
    generation = _saved_models(tmp_path / "runs", "4391", financial)
    raw = generation.model_dump_json()
    fixed = project_generated_inputs(generation)

    def values(view):
        return view["securities"]["4391"]["models"]["company_financials"]["financial"]

    context = _model_context(generation, {"4391"})
    shown = values(context)
    ref = context["securities"]["4391"]["models"]["company_financials"].get("generation_model_ref")
    assert shown["ev_ebitda"] == values(fixed)["ev_ebitda"] == 3.12
    if period_kind == "annual":
        assert ref == {
            "generation_id": generation.generation_id,
            "subject": "4391",
            "model_id": "company_financials",
        }
        assert shown["ev_ebitda_denominator"] == {
            "filing_fiscal_period": period,
            "consolidation_basis": "non_consolidated",
            "reported_period_quality": "exact",
        }
        assert "ttm_quality_ev_ebitda" not in shown
    else:
        assert ref is None
        assert "ev_ebitda_denominator" not in shown
    assert "ev_ebitda_denominator" not in values(_model_context(generation, set()))
    assert values(fixed)["ttm_quality_ev_ebitda"] == "exact"
    assert generation.model_dump_json() == raw


def test_named_context_keeps_the_annual_balance_filing_and_later_book_date_separate(tmp_path):
    financial = _financial_model(
        "9627",
        edinet_scope="consolidated",
        book_scope="consolidated",
        net_ratio=-0.5744252301873337,
        ev_ratio=6.374232894195458,
    )
    values = financial.payload["financial"]
    values.update(
        cash=50_925_000_000,
        debt=171_883_000_000,
        net_cash=-120_958_000_000,
        edinet_reported_balances={
            "document_type": "120",
            "source_doc_id": "S100YSTQ",
            "filing_fiscal_period": {"start": "2025-05-01", "end": "2026-04-30"},
            "consolidation_basis": "consolidated",
            "measurement_date": {"date": None, "reason": "fact_date_not_retained"},
        },
        book_equity={"statement_basis": "consolidated", "measurement_date": "2026-10-31"},
    )
    generation = _saved_models(tmp_path / "runs", "9627", financial)
    original = generation.model_dump_json()
    named = _model_context(generation, {"9627"})["securities"]["9627"]
    assert named["reported_balance_filing"] == {
        "edinet_source_doc_id": "S100YSTQ",
        "edinet_fiscal_year_end": "2026-04-30",
        "jquants_book_measurement_date": "2026-10-31",
        "ratios": ["ev_ebitda", "net_cash_to_market_cap"],
    }
    assert "valuation_scope_warning" not in named
    shown = named["models"]["company_financials"]["financial"]
    assert shown["ev_ebitda"] == values["ev_ebitda"]
    assert shown["net_cash_to_market_cap"] == values["net_cash_to_market_cap"]
    assert "reported_balance_filing" not in _model_context(generation, set())["securities"]["9627"]
    assert generation.model_dump_json() == original


def test_reported_balance_date_is_preferred_to_later_filing_clock():
    financial = {
        "net_cash_to_market_cap": 0.5,
        "edinet_reported_balances": {
            "source_doc_id": "S100TEST",
            "document_type": "160",
            "consolidation_basis": "consolidated",
            "source_submit_datetime": "2026-11-16 15:53",
            "measurement_date": {"date": "2026-06-30", "reason": None},
        },
        "book_equity": {"statement_basis": "consolidated", "measurement_date": "2026-09-30"},
    }
    assert generated_inputs.reported_balance_filing(financial) == {
        "edinet_source_doc_id": "S100TEST",
        "edinet_balance_measurement_date": "2026-06-30",
        "jquants_book_measurement_date": "2026-09-30",
        "ratios": ["net_cash_to_market_cap"],
    }
    financial["edinet_reported_balances"]["measurement_date"] = {
        "date": "2026-09-30",
        "reason": None,
    }
    assert generated_inputs.reported_balance_filing(financial) is None


@pytest.mark.parametrize(
    ("period_end", "book_date", "doc_type", "ratio"),
    [
        ("2026-10-31", "2026-10-31", "120", 0),
        ("2026-11-30", "2026-10-31", "120", 0),
        ("2026-04-30", None, "120", 0),
        ("2026-04-31", "2026-10-31", "120", 0),
        ("2026-04-30", "2026-10-31", "120", float("inf")),
        ("2026-04-30", "2026-10-31", "160", 0),
        ("2026-04-30", "2026-10-31", "120", True),
    ],
)
def test_no_older_annual_balance_filing_is_inferred(period_end, book_date, doc_type, ratio):
    assert (
        generated_inputs.reported_balance_filing(
            {
                "net_cash_to_market_cap": ratio,
                "edinet_reported_balances": {
                    "source_doc_id": "S100YSTQ",
                    "document_type": doc_type,
                    "filing_fiscal_period": {"end": period_end},
                },
                "book_equity": {"measurement_date": book_date},
            }
        )
        is None
    )


def test_reported_cash_comparison_is_research_only_and_same_period(tmp_path):
    # 6186 FY2027 H1 actual statements: S100ZGXT and 20261109569537.
    model = _financial_model("6186", edinet_scope="consolidated", book_scope="consolidated")
    financial = model.payload["financial"]
    financial.update(
        cash=4_636_481_000,
        debt=4_184_471_000,
        net_cash=452_010_000,
        net_cash_to_market_cap=0.22100835363268895,
        cash_eq=547_262_000,
        edinet_reported_balances={
            "amount_unit": "JPY",
            "consolidation_basis": "consolidated",
            "source_doc_id": "S100ZGXT",
            "measurement_date": {"date": "2026-09-30", "reason": None},
            "amounts": {"cash": 4_636_481_000, "debt": 4_184_471_000, "net_cash": 452_010_000},
        },
        cash_eq_source={
            "period_end": "2026-09-30",
            "statement_basis": "consolidated",
            "disclosure_number": "20261109569537",
        },
    )
    path = tmp_path / "runs.sqlite"
    saved = _saved_models(path, model.subject, model)
    before = path.read_bytes()
    comparison = generated_inputs.evidence_notes(saved, model)["reported_cash_balance_comparison"]
    assert comparison["measurement_date"] == "2026-09-30"
    assert comparison["statement_basis"] == "consolidated"
    assert comparison["edinet_source_doc_id"] == "S100ZGXT"
    assert comparison["jquants_cash_equivalents_disclosure_number"] == "20261109569537"
    assert comparison["edinet_cash_minus_reported_debt_yen"] == 452_010_000
    assert comparison["jquants_cash_equivalents_minus_reported_debt_yen"] == -3_637_209_000
    assert comparison["edinet_cash_yen"] == 4_636_481_000
    assert comparison["jquants_cash_equivalents_yen"] == 547_262_000
    assert comparison["reported_debt_yen"] == 4_184_471_000
    detail = _model_context(saved, {model.subject})["securities"][model.subject]
    assert detail["reported_cash_balance_comparison"] == comparison
    projected = detail["models"]["company_financials"]["financial"]
    for field in (
        "cash",
        "cash_eq",
        "debt",
        "net_cash",
        "net_cash_to_market_cap",
        "edinet_reported_balances",
        "cash_eq_source",
    ):
        assert projected[field] == financial[field]
    assert (
        "reported_cash_balance_comparison"
        not in _model_context(saved, set())["securities"][model.subject]
    )
    assert path.read_bytes() == before

    # Opposite directions are both real, not grounds for choosing the smaller
    # amount automatically (7840, S100ZG2R and 20261104563921).
    opposite = model.model_copy(deep=True, update={"subject": "7840"})
    financial = opposite.payload["financial"]
    financial["edinet_reported_balances"]["source_doc_id"] = "S100ZG2R"
    financial["cash_eq_source"]["disclosure_number"] = "20261104563921"
    financial["edinet_reported_balances"]["amounts"].update(
        cash=6_700_000_000, debt=12_139_000_000, net_cash=-5_439_000_000
    )
    financial.update(
        cash=6_700_000_000,
        cash_eq=13_600_000_000,
        debt=12_139_000_000,
        net_cash=-5_439_000_000,
        net_cash_to_market_cap=-0.12614534794676102,
    )
    reverse = generated_inputs.valuation_warnings(opposite.payload)[
        "reported_cash_balance_comparison"
    ]
    assert reverse["edinet_cash_minus_reported_debt_yen"] == -5_439_000_000
    assert reverse["jquants_cash_equivalents_minus_reported_debt_yen"] == 1_461_000_000


@pytest.mark.parametrize(
    ("change", "value"),
    [
        ("period_end", "2026-03-31"),
        ("statement_basis", "consolidated"),
        ("disclosure_number", None),
        ("cash_eq", 130),
        ("cash_eq", 100),
        ("debt", None),
        ("net_cash_to_market_cap", None),
        ("measurement_date", {"date": None, "reason": "fact_date_not_retained"}),
    ],
)
def test_cash_comparison_does_not_promote_incomparable_or_same_sign_amounts(change, value):
    financial = {
        "net_cash_to_market_cap": 0.2,
        "cash_eq": 80,
        "cash_eq_source": {
            "period_end": "2026-09-30",
            "statement_basis": "nonconsolidated",
            "disclosure_number": "financial",
        },
        "edinet_reported_balances": {
            "amount_unit": "JPY",
            "consolidation_basis": "non_consolidated",
            "source_doc_id": "edinet",
            "measurement_date": {"date": "2026-09-30"},
            "amounts": {"cash": 120, "debt": 100},
        },
    }
    # Nonconsolidated spelling differences are the same reporting scope.
    assert "reported_cash_balance_comparison" in generated_inputs.valuation_warnings(
        {"financial": financial}
    )
    if change in financial["cash_eq_source"]:
        financial["cash_eq_source"][change] = value
    elif change == "measurement_date":
        financial["edinet_reported_balances"][change] = value
    elif change == "debt":
        financial["edinet_reported_balances"]["amounts"][change] = value
    else:
        financial[change] = value
    assert "reported_cash_balance_comparison" not in generated_inputs.valuation_warnings(
        {"financial": financial}
    )


def _cash_cover_model():
    # 7368 actual retained 9/30 balances and market-cap amounts; the test generation clock is synthetic.
    model = _financial_model("7368", edinet_scope="consolidated", book_scope="consolidated")
    model.payload.update(
        as_of=_DAY.isoformat(),
        expected_price_date=_DAY.isoformat(),
        earnings_price={
            "price_date": _DAY.isoformat(),
            "price_yen": 1784,
            "shares_ex_treasury": 4_720_166,
            "market_cap_yen": 8_420_776_144,
        },
    )
    model.payload["financial"].update(
        market_cap=8_420_776_144,
        market_price_yen=1784,
        cash=8_638_102_000,
        cash_eq=3_099_754_000,
        debt=74_059_000,
        net_cash=8_564_043_000,
        net_cash_to_market_cap=1.0170134977524703,
        edinet_reported_balances={
            "amount_unit": "JPY",
            "consolidation_basis": "consolidated",
            "source_doc_id": "S100ZEV4",
            "measurement_date": {"date": "2026-09-30"},
            "amounts": {"cash": 8_638_102_000, "debt": 74_059_000, "net_cash": 8_564_043_000},
        },
        cash_eq_source={
            "period_end": "2026-09-30",
            "statement_basis": "consolidated",
            "disclosure_number": "20261110572197",
        },
    )
    return model


def test_cash_comparison_crosses_price_cover_without_changing_financial_model(tmp_path):
    model = _cash_cover_model()
    path = tmp_path / "runs.sqlite"
    saved = _saved_models(path, model.subject, model)
    before = path.read_bytes()
    comparison = generated_inputs.evidence_notes(saved, model)["reported_cash_balance_comparison"]
    assert comparison["measurement_date"] == "2026-09-30"
    assert comparison["market_cap_price_date"] == _DAY.isoformat()
    assert comparison["market_cap_yen"] == 8_420_776_144
    assert comparison["edinet_cash_minus_reported_debt_yen"] == 8_564_043_000
    assert comparison["jquants_cash_equivalents_minus_reported_debt_yen"] == 3_025_695_000
    assert "時価総額" in comparison["interpretation"]
    detail = _model_context(saved, {model.subject})["securities"][model.subject]
    assert detail["reported_cash_balance_comparison"] == comparison
    assert detail["models"]["company_financials"]["financial"]["net_cash_to_market_cap"] == (
        1.0170134977524703
    )
    assert (
        "reported_cash_balance_comparison"
        not in _model_context(saved, set())["securities"][model.subject]
    )
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("change", "value"),
    [
        ("price_date", "2026-11-28"),
        ("expected_price_date", None),
        ("market_cap_yen", None),
        ("market_cap_yen", 8_421_776_144),
        ("shares_ex_treasury", None),
        ("price_yen", None),
        ("market_price_yen", 1785),
        ("as_of", "2026-11-30"),
        ("cash_eq", 8_638_102_000),
        ("cash_eq", 8_494_835_144),
    ],
)
def test_cash_price_cover_needs_known_current_cap_and_strict_crossing(change, value):
    model = _cash_cover_model()
    payload = model.payload
    if change in payload["earnings_price"]:
        payload["earnings_price"][change] = value
    elif change in payload:
        payload[change] = value
    else:
        payload["financial"][change] = value
    assert "reported_cash_balance_comparison" not in generated_inputs.valuation_warnings(payload)


def test_cash_price_cover_can_cross_in_the_other_direction():
    model = _cash_cover_model()
    financial = model.payload["financial"]
    financial["edinet_reported_balances"]["amounts"].update(
        cash=3_099_754_000, net_cash=3_025_695_000
    )
    financial.update(
        cash=3_099_754_000,
        net_cash=3_025_695_000,
        net_cash_to_market_cap=0.3593130785403764,
        cash_eq=8_638_102_000,
    )
    comparison = generated_inputs.valuation_warnings(model.payload)[
        "reported_cash_balance_comparison"
    ]
    assert comparison["edinet_cash_minus_reported_debt_yen"] == 3_025_695_000
    assert comparison["jquants_cash_equivalents_minus_reported_debt_yen"] == 8_564_043_000


def _debt_lower_bound_model(*, ticker="5940", cash=13_438_000_000, floor=34_143_000_000):
    return GeneratedModel(
        model_id="company_financials",
        subject=ticker,
        calculation_revision="fixed",
        payload={
            "financial": {
                "cash": cash,
                "debt": None,
                "net_cash": None,
                "net_cash_to_market_cap": None,
                "ev_ebitda": None,
                "edinet_reported_balances": {
                    "amount_unit": "JPY",
                    "consolidation_basis": "consolidated",
                    "source_doc_id": "S100ZBQM",
                    "measurement_date": {"date": "2026-09-30", "reason": None},
                    "amounts": {
                        "cash": cash,
                        "debt": None,
                        "net_cash": None,
                        "reported_debt_lower_bound": floor,
                    },
                },
            }
        },
    )


def test_named_research_retains_known_debt_floor_risk_without_estimating_net_cash(tmp_path):
    # Actual 5940 balance observation S100ZBQM: the debt floor already exceeds
    # the reported cash amount although total debt/net cash are unknown.
    model = _debt_lower_bound_model()
    path = tmp_path / "runs.sqlite"
    saved = _saved_models(path, model.subject, model)
    before = path.read_bytes()
    note = generated_inputs.evidence_notes(saved, model)["reported_debt_lower_bound_context"]
    assert note == {
        "measurement_date": "2026-09-30",
        "consolidation_basis": "consolidated",
        "edinet_source_doc_id": "S100ZBQM",
        "reported_cash_yen": 13_438_000_000,
        "reported_debt_lower_bound_yen": 34_143_000_000,
        "interpretation": (
            "この報告期末の現金額では確認済みの債務下限を賄えない。"
            "全債務額や現在の純現金・自由資金を確定するものではない。"
        ),
    }
    detail = _model_context(saved, {model.subject})["securities"][model.subject]
    assert detail["reported_debt_lower_bound_context"] == note
    assert detail["models"]["company_financials"]["financial"] == model.payload["financial"]
    assert (
        "reported_debt_lower_bound_context"
        not in _model_context(saved, set())["securities"][model.subject]
    )
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("cash", None),
        ("cash", -1),
        ("cash", 34_143_000_000),
        ("cash", 51_735_510_000),
        ("reported_debt_lower_bound", None),
        ("reported_debt_lower_bound", True),
        ("reported_debt_lower_bound", 0),
        ("measurement_date", {"date": None, "reason": "fact_date_not_retained"}),
        ("measurement_date", {"date": "2026-09-31"}),
        ("source_doc_id", None),
        ("consolidation_basis", None),
        ("amount_unit", "USD"),
    ],
)
def test_debt_floor_context_does_not_claim_risk_from_undated_or_inconclusive_balance(field, value):
    model = _debt_lower_bound_model()
    balances = model.payload["financial"]["edinet_reported_balances"]
    if field in balances["amounts"]:
        balances["amounts"][field] = value
    else:
        balances[field] = value
    assert "reported_debt_lower_bound_context" not in generated_inputs.valuation_warnings(
        model.payload
    )


def test_debt_floor_uses_only_the_same_reported_standalone_balance_and_allows_zero_cash():
    model = _debt_lower_bound_model(cash=0, floor=1)
    model.payload["financial"]["edinet_reported_balances"]["consolidation_basis"] = (
        "non_consolidated"
    )
    # The JQ cash-equivalents and book date/scope are irrelevant to this one EDINET balance.
    model.payload["financial"]["cash_eq"] = 100
    model.payload["financial"]["cash_eq_source"] = {
        "statement_basis": "consolidated",
        "period_end": "2026-06-30",
    }
    note = generated_inputs.valuation_warnings(model.payload)["reported_debt_lower_bound_context"]
    assert note["consolidation_basis"] == "non_consolidated"
    assert note["reported_cash_yen"] == 0
    assert note["reported_debt_lower_bound_yen"] == 1


def _dated_cash_crossing(ticker, *, cash_eq=1200, cash=200):
    model = _financial_model(ticker, edinet_scope="consolidated", book_scope="consolidated")
    model.payload.update(
        as_of="2026-12-01",
        expected_price_date="2026-11-30",
        earnings_price={
            "price_date": "2026-11-30",
            "price_yen": 100,
            "market_cap_yen": 1000,
            "shares_ex_treasury": 10,
        },
    )
    model.payload["financial"].update(
        market_cap=1000,
        market_price_yen=100,
        shares_ex_treasury=10,
        cash=cash,
        cash_eq=cash_eq,
        debt=None,
        net_cash=None,
        net_cash_to_market_cap=None,
        ev_ebitda=None,
        cash_to_market_cap=cash_eq / 1000,
        cash_eq_source={
            "accounting_standard": "JP",
            "statement_basis": "consolidated",
            "period_end": "2026-03-31",
            "disclosed_at": "2026-05-13",
            "disclosure_number": "20260513528851",
        },
        edinet_reported_balances={
            "amount_unit": "JPY",
            "consolidation_basis": "consolidated",
            "source_doc_id": "S100ZHAG",
            "source_submit_datetime": "2026-11-13 15:30",
            "measurement_date": {"date": "2026-09-30", "reason": None},
            "amounts": {"cash": cash, "debt": None, "net_cash": None},
        },
    )
    return model


@pytest.mark.parametrize(("cash_eq", "cash"), [(1200, 200), (600, 1200), (0, 1200)])
def test_named_cash_timing_comparison_warns_on_either_crossing_without_debt_inference(
    tmp_path, cash_eq, cash
):
    model = _dated_cash_crossing("7122", cash_eq=cash_eq, cash=cash)
    market = GeneratedModel(
        model_id="market_context",
        subject=model.subject,
        calculation_revision="fixture",
        # A cash timing/definition warning has no sector valuation or entry implication.
        payload={"master": {"sector_33": "銀行業", "snapshot_date": _DAY.isoformat()}},
    )
    path = tmp_path / "runs.sqlite"
    saved = _saved_models(path, model.subject, model, market)
    before = path.read_bytes()
    note = generated_inputs.evidence_notes(saved, model)["reported_cash_timing_comparison"]
    assert note["jquants_cash_equivalents_measurement_date"] == "2026-03-31"
    assert note["edinet_cash_measurement_date"] == "2026-09-30"
    assert note["jquants_cash_equivalents_disclosure_number"] == "20260513528851"
    assert note["edinet_source_doc_id"] == "S100ZHAG"
    assert note["jquants_cash_equivalents_yen"] == cash_eq
    assert note["edinet_cash_yen"] == cash
    assert note["market_cap_yen"] == 1000
    assert note["recorded_cash_to_market_cap"] == cash_eq / 1000
    assert "純現金" in note["interpretation"]
    assert "測定日" in note["interpretation"]
    named = _model_context(saved, {model.subject})["securities"][model.subject]
    assert named["reported_cash_timing_comparison"] == note
    projected = named["models"]["company_financials"]["financial"]
    assert projected["reported_cash_flow_basis"]["reason"] == "bank_funding_flows"
    # The pre-existing bank reader moves the FCF ratio to its own caveat.
    assert projected["reported_cash_flow_basis"]["reported_cfo_less_capex_to_market_cap"] == 0.025
    assert {
        key: value for key, value in projected.items() if key != "reported_cash_flow_basis"
    } == {key: value for key, value in model.payload["financial"].items() if key != "fcf_yield"}
    assert (
        "reported_cash_timing_comparison"
        not in _model_context(saved, set())["securities"][model.subject]
    )
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("financial", "cash_eq"), 1000),
        (("financial", "cash"), 1000),
        (("financial", "cash_to_market_cap"), 1.21),
        (("financial", "cash_to_market_cap"), None),
        (("financial", "cash_eq"), True),
        (("financial", "cash"), -200),
        (("financial", "cash_eq_source", "period_end"), "2026-09-30"),
        (("financial", "cash_eq_source", "period_end"), None),
        (("financial", "cash_eq_source", "disclosed_at"), "2026-03-30"),
        (("financial", "cash_eq_source", "disclosure_number"), None),
        (("financial", "cash_eq_source", "statement_basis"), "nonconsolidated"),
        (("financial", "cash_eq_source", "accounting_standard"), None),
        (("financial", "cash_eq_source", "accounting_standard"), "IFRS"),
        (("financial", "edinet_reported_balances", "amount_unit"), "USD"),
        (("financial", "edinet_reported_balances", "source_doc_id"), None),
        (("financial", "edinet_reported_balances", "measurement_date", "date"), None),
        (("financial", "edinet_reported_balances", "measurement_date", "date"), "2026-02-30"),
        (("financial", "edinet_reported_balances", "measurement_date", "date"), "2026-12-01"),
        (("financial", "edinet_reported_balances", "source_submit_datetime"), "2026-09-29 10:00"),
        (("financial", "edinet_reported_balances", "source_submit_datetime"), "2026-12-02 10:00"),
        (("financial", "edinet_reported_balances", "amounts", "cash"), 201),
        (("financial", "market_cap"), 999),
        (("financial", "shares_ex_treasury"), 9),
        (("earnings_price", "price_date"), "2026-11-27"),
        (("earnings_price", "price_yen"), 99),
        (("earnings_price", "market_cap_yen"), 999),
        (("expected_price_date",), None),
    ],
)
def test_cash_timing_comparison_refuses_unknown_mismatched_or_stale_source(path, value):
    model = _dated_cash_crossing("7122")
    node = model.payload
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    assert "reported_cash_timing_comparison" not in generated_inputs.valuation_warnings(
        model.payload
    )


@pytest.mark.parametrize(("cash_eq", "cash"), [(1000, 200), (1200, 1000), (1200, 1100)])
def test_cash_timing_comparison_only_strict_market_cap_crossing(cash_eq, cash):
    payload = _dated_cash_crossing("7122", cash_eq=cash_eq, cash=cash).payload
    assert "reported_cash_timing_comparison" not in generated_inputs.valuation_warnings(payload)

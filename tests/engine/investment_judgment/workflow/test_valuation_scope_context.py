"""An explicit cross-scope asset comparison is a reading warning, not a valuation change."""

import json
from datetime import UTC, date, datetime

import pytest
from tests.helpers.model_generation import publish_generation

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
        ratios = view["securities"]["151A"]["company_financials"]["financial"]
        return ratios.get("reported_cash_flow_basis", ratios)["reported_annual_fcf_yield"]

    assert annual(fixed) == {
        "value": value,
        "filing_fiscal_period": period,
        "reported_period_quality": "exact",
    }
    assert annual(shown) == {**annual(fixed), **({"consolidation_basis": scope} if scope else {})}
    detail = shown["securities"]["151A"]["company_financials"]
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
        return view["securities"]["4391"]["company_financials"]["financial"]

    context = _model_context(generation, {"4391"})
    shown = values(context)
    ref = context["securities"]["4391"]["company_financials"].get("generation_model_ref")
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

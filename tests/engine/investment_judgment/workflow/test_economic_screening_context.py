"""個社・対照・共有材料の根拠を、固定したL2世代から読み分ける。"""

import json
from datetime import UTC, date, datetime

from tests.helpers.model_generation import publish_generation
from tests.helpers.retained_model_generation import seed_generation

from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationSubject,
    ModelGeneration,
)
from baibai_engine.machine_analysis.models.company_growth.models import (
    COHORT_COMPARISON_REVISION,
    CompanyGrowth,
    Observation,
    PeriodState,
    Value,
)

NOW = datetime(2026, 10, 25, 9, tzinfo=UTC)
AS_OF = date(2026, 10, 23)


def seed_economic_generation(path, *, shared_market=None):
    original = seed_generation(path, now=NOW, as_of=AS_OF)
    stock_ids = tuple(model.model_id for model in original.models if model.subject == "1234")
    models = [
        model.model_copy(update={"payload": shared_market})
        if model.model_id == "market_context" and shared_market is not None
        else model
        for model in original.models
        if model.subject == "market"
    ]
    for ticker in ("1234", "5678", "9999"):
        for model in original.models:
            if model.subject != "1234":
                continue
            payload = model.payload
            if model.model_id == "company_growth":
                payload = CompanyGrowth(
                    calculation_method=COHORT_COMPARISON_REVISION,
                    ticker=ticker,
                    status="available",
                    requested_start=date(2005, 1, 1),
                    requested_end=AS_OF,
                    periods=tuple(
                        PeriodState(
                            fiscal_period="FY",
                            fiscal_year_end=date(year, 12, 31),
                            period_start=date(year, 1, 1),
                            period_end=date(year, 12, 31),
                            observations=(
                                Observation(
                                    period_start=date(year, 1, 1),
                                    period_end=date(year, 12, 31),
                                    measurement="annual_ttm",
                                    statement_basis="consolidated",
                                    accounting_standard="JP",
                                    metrics={"sales": Value(value=float(year))},
                                ),
                                Observation(
                                    period_start=date(year, 10, 1),
                                    period_end=date(year, 12, 31),
                                    measurement="quarter",
                                    statement_basis="consolidated",
                                    accounting_standard="JP",
                                    metrics={"sales": Value(value=year / 10)},
                                ),
                            ),
                        )
                        for year in range(2005, 2025)
                    ),
                ).model_dump(mode="json")
            elif model.model_id == "external_assessment":
                payload = {**payload, "ticker": ticker}
            models.append(
                GeneratedModel(
                    model_id=model.model_id,
                    subject=ticker,
                    calculation_revision=model.calculation_revision,
                    payload=payload,
                )
            )
        for model_id in ("stress_probe", "catalyst_probe"):
            models.append(
                GeneratedModel(
                    model_id=model_id,
                    subject=ticker,
                    calculation_revision="probe-v1",
                    payload={"ticker": ticker, "value": None, "reason": "not_observed"},
                )
            )
    plan = {
        ticker: GenerationSubject(
            scope="stock",
            model_ids=(*stock_ids, "stress_probe", "catalyst_probe"),
            related_subjects=("sector:food" if ticker != "9999" else "sector:other",),
        )
        for ticker in ("1234", "5678", "9999")
    }
    plan["market"] = GenerationSubject(scope="market", model_ids=("market_context",))
    for subject in ("sector:food", "sector:funding", "sector:other", "sector:unrelated"):
        plan[subject] = GenerationSubject(
            scope="sector",
            model_ids=("sector_probe",),
            related_subjects=("sector:funding",) if subject == "sector:food" else (),
        )
        models.append(
            GeneratedModel(
                model_id="sector_probe",
                subject=subject,
                calculation_revision="probe-v1",
                payload={"subject": subject, "value": -0.1},
            )
        )
    generation = ModelGeneration.model_validate(
        {
            **original.model_dump(),
            "generation_id": "economic-fixed",
            "subject_plan": plan,
            "models": models,
        }
    )
    publish_generation(generation, path=path)
    return generation


def test_generation_only_context_cli_keeps_complete_growth_and_all_detail_models(tmp_path, capsys):
    from baibai_engine.cli.investment_judgment import main

    runs = tmp_path / "runs"
    generation = seed_economic_generation(runs)
    before = runs.read_bytes()
    assert (
        main(
            [
                "selection-context",
                "--request",
                "指定銘柄と対照の長期変化を調べる",
                "--scope",
                "specified_stocks",
                "--ticker",
                "1234",
                "--compare-ticker",
                "9999",
                "--generation-id",
                generation.generation_id,
                "--runs-path",
                str(runs),
                "--db",
                str(tmp_path / "absent"),
            ],
            now=NOW,
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["screening_selection_id"] is None
    assert result["screening"] is None
    assert result["candidate_tickers"] == []
    assert result["requested_tickers"] == ["1234"]
    assert set(result["model_inputs"]["securities"]) == {"1234", "9999"}
    for ticker in ("1234", "9999"):
        detail = result["model_inputs"]["securities"][ticker]
        models = detail["models"]
        assert models["external_assessment"]["ticker"] == ticker
        assert models["stress_probe"] == generation.result("stress_probe", ticker).payload
        assert models["catalyst_probe"] == generation.result("catalyst_probe", ticker).payload
        growth = models["company_growth"]
        assert growth == generation.result("company_growth", ticker).payload
        assert "full_result_ref" not in growth
        assert len(growth["periods"]) == 20
        oldest = growth["periods"][0]["observations"]
        assert oldest[0]["measurement"] == "annual_ttm"
        assert oldest[0]["metrics"]["sales"]["value"] == 2005.0
        assert oldest[1]["measurement"] == "quarter"
        assert oldest[1]["metrics"]["sales"]["value"] == 200.5
        assert detail["not_generated"] == []
    assert runs.read_bytes() == before


def test_named_research_retains_shared_market_semantics_without_unrelated_companies(tmp_path):
    runs, app = tmp_path / "runs", tmp_path / "app"
    semantics = {"point_in_time_guaranteed": False, "known_at_applied": False}
    point = {
        "date": "2026-10-23",
        "observation_date": "2026-10-22",
        "benchmark_return_20d": 0.0,
        "benchmark_return_60d": None,
    }
    ranked = {
        "series_id": "vix",
        "latest_value": 16.0,
        "observed_at": "2026-10-21",
        "percentile": 9 / 11,
        "statistic": "level",
        "window_observations": 11,
    }
    unreadable = {
        "series_id": "jp.cpi.core_yoy",
        "latest_value": None,
        "observed_at": None,
        "percentile": None,
        "flags": ["source_unreadable"],
        "notes": ["synthetic CPI source unreadable"],
    }
    vintage = {"vintage_selection": "latest_stored_history", "vintage_cutoff": None}
    shared_market = {
        "market": {"benchmark_ticker": "1321", "points": [point]},
        "reading": {
            "read_semantics": semantics,
            "read_semantics_inheritance": "Synthetic series inherit common read semantics.",
            "series": [{**row, "read_semantics": vintage} for row in (ranked, unreadable)],
        },
    }
    generation = seed_economic_generation(runs, shared_market=shared_market)
    before = runs.read_bytes()
    result = load_generated_selection_context(
        request=ResearchRequest(
            text="会社と市場の根拠を比較する", scope="specified_stocks", requested_tickers=("1234",)
        ),
        generation_id=generation.generation_id,
        screening_selection_id=None,
        research_as_of=AS_OF,
        known_at=NOW,
        runs_path=runs,
        db_path=app,
    )
    inputs = result["model_inputs"]
    assert set(inputs["securities"]) == {"1234"}
    assert set(inputs["shared_subjects"]) == {"market", "sector:food", "sector:funding"}
    assert (
        inputs["securities"]["1234"]["models"]["company_growth"]
        == generation.result("company_growth", "1234").payload
    )
    shared_view = inputs["shared_subjects"]["market"]
    assert shared_view["not_generated"] == []
    fixed_market = shared_view["models"]["market_context"]
    assert fixed_market["market"] == {"benchmark_ticker": "1321", "points": [point]}
    assert type(fixed_market["market"]["points"][0]["benchmark_return_20d"]) is float
    reading = fixed_market["reading"]
    assert reading["read_semantics"]["point_in_time_guaranteed"] is False
    assert reading["read_semantics"]["known_at_applied"] is False
    assert reading["series"] == [
        {**ranked, "read_semantics": vintage},
        {**unreadable, "read_semantics": vintage},
    ]
    assert runs.read_bytes() == before
    assert not app.exists()

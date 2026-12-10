"""Research sees an earlier valuation price as an earlier quote, not a current multiple."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import yaml
from tests.engine.machine_analysis.generation.test_company_models import (
    ASOF,
    CALENDAR,
    RELEASE,
    RULES,
    document,
)
from tests.helpers.generated_selection import generated_draft_for, seed_generated_selection
from tests.helpers.model_generation import publish_generation

from baibai_engine.cli.investment_judgment import main
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationSubject,
    InputSnapshot,
    ModelGeneration,
)
from baibai_engine.machine_analysis.generation.financial_models import (
    generate_financial_and_price_models,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar

NOW = datetime(2026, 8, 31, 10, tzinfo=UTC)


def financial_model(
    ticker: str, observed_day: date | None, expected_day: date | None
) -> GeneratedModel:
    statement = replace(
        document(ticker=ticker, profit=None),
        forecast_status="confirmed",
        forecast_eps=2.0,
        forecast_period_start=date(2026, 4, 1),
        forecast_period_end=date(2027, 3, 31),
        forecast_basis="consolidated",
        forecast_target_basis="consolidated",
    )
    financial, *_ = generate_financial_and_price_models(
        ticker=ticker,
        documents=(statement,),
        adjusted_bars=() if observed_day is None else (PriceBar(observed_day, 10.0, None),),
        adjustment_events=(),
        trading_dates=CALENDAR,
        expected_price_date=expected_day,
        sector=None,
        as_of=ASOF,
        input_release=RELEASE,
        ttm_rules=RULES,
    )
    return financial


def test_jp_selection_context_warns_only_for_two_different_observed_and_expected_days(
    tmp_path, capsys
):
    earlier = ASOF - timedelta(days=3)
    cases = {
        "1001": (earlier, ASOF),
        "1002": (ASOF, ASOF),
        "1003": (earlier, earlier),  # A last eligible, earlier close isn't stale by itself.
        "1004": (earlier, None),
        "1005": (None, ASOF),
    }
    generation = ModelGeneration(
        schema_version=2,
        generation_id="valuation-price-fixture",
        as_of=ASOF,
        evaluation_time=datetime(2026, 8, 31, 9, tzinfo=UTC),
        inputs={"market": InputSnapshot(kind="lake_release", reference="fixed", sha256="a" * 64)},
        models=tuple(
            financial_model(ticker, observed, expected)
            for ticker, (observed, expected) in cases.items()
        ),
        subject_plan={
            ticker: GenerationSubject(scope="stock", model_ids=("company_financials",))
            for ticker in cases
        },
    )
    path = tmp_path / "runs.sqlite"
    publish_generation(generation, path=path)
    before = path.read_bytes()

    args = [
        "selection-context",
        "--market",
        "JP",
        "--scope",
        "specified_stocks",
        "--request",
        "同業比較",
        "--ticker",
        "1001",
        "--generation-id",
        generation.generation_id,
        "--research-asof",
        ASOF.isoformat(),
        "--runs-path",
        str(path),
        "--db",
        str(tmp_path / "app.sqlite"),
    ]
    for ticker in tuple(cases)[1:]:
        args += ["--compare-ticker", ticker]
    assert main(args, now=NOW) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ready"
    securities = payload["model_inputs"]["securities"]

    warning = securities["1001"]["valuation_price_warning"]
    assert warning["observed_price_date"] == earlier.isoformat()
    assert warning["expected_price_date"] == ASOF.isoformat()
    assert "do not compare" in warning["interpretation"]
    assert all("valuation_price_warning" not in securities[ticker] for ticker in tuple(cases)[1:])
    for ticker, (observed_day, _expected_day) in cases.items():
        data = securities[ticker]["models"]["company_financials"]
        assert "valuation_price_warning" not in data
        assert data["financial"]["forecast_eps_yen"] == 2.0
        assert data["financial"]["per_forward"] == (None if observed_day is None else 5.0)
    # A missing TTM denominator is separate from the actual quote date warning.
    assert (
        securities["1001"]["models"]["company_financials"]["earnings_price"]["unavailable_reason"]
        == "unavailable_annual_profit"
    )
    assert path.read_bytes() == before


def test_selection_quote_warning_does_not_change_fixed_workspace_inputs(tmp_path, capsys):
    old_close = ASOF - timedelta(days=3)
    runs = tmp_path / "runs"
    app = tmp_path / "app"
    workspace = tmp_path / "workspace"
    fixed = seed_generated_selection(
        indexed=True,
        runs=runs,
        now=NOW,
        tickers=("1001",),
        scope="specified_stocks",
        models=(financial_model("1001", old_close, ASOF),),
    )
    draft = tmp_path / "draft.json"
    draft.write_text(generated_draft_for(fixed).model_dump_json(), encoding="utf-8")
    paths = ["--db", str(app), "--workspace", str(workspace)]
    assert (
        main(["prepare", "--selection-file", str(draft), "--runs-path", str(runs), *paths], now=NOW)
        == 0
    )
    prepared = json.loads(capsys.readouterr().out)
    domain = workspace / "domain-inputs.yaml"
    before = domain.read_bytes()
    saved = yaml.safe_load(before)["securities"]["1001"]
    assert "valuation_price_warning" not in saved
    assert saved["company_financials"]["financial"]["per_forward"] == 5.0

    assert (
        main(
            [
                "selection-context",
                "--scope",
                "specified_stocks",
                "--request",
                "企業比較",
                "--ticker",
                "1001",
                "--generation-id",
                fixed.inputs.generation.generation_id,
                "--screening-selection-id",
                fixed.inputs.screening_selection_id,
                "--runs-path",
                str(runs),
                "--db",
                str(app),
            ],
            now=NOW,
        )
        == 0
    )
    selected = json.loads(capsys.readouterr().out)["model_inputs"]["securities"]["1001"]
    assert selected["valuation_price_warning"]["observed_price_date"] == old_close.isoformat()
    assert main(["status", *paths], now=NOW) == 0
    capsys.readouterr()
    assert main(["prepare", "--operation-id", prepared["operation_id"], *paths], now=NOW) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["status"] == "resumed"
    assert resumed["selection_sha256"] == prepared["selection_sha256"]
    assert domain.read_bytes() == before

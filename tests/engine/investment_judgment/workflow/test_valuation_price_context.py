"""Research sees an earlier valuation price as an earlier quote, not a current multiple."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.engine.machine_analysis.generation.test_company_models import (
    ASOF,
    CALENDAR,
    RELEASE,
    RULES,
    document,
)
from tests.helpers.model_generation import indexed_fixture_selection, publish_generation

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
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore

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


@pytest.mark.parametrize("use_index", [False, True], ids=["generation", "screening-index"])
def test_jp_selection_context_warns_only_for_two_different_observed_and_expected_days(
    tmp_path, capsys, use_index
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
    if use_index:
        selection_id, index = indexed_fixture_selection(generation, tuple(cases))
        ScreeningSelectionStore(path).publish(selection_id, index)
        # Make this fixed index visible at the research clock.
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                "UPDATE screening_selection SET published_at=? WHERE selection_id=?",
                (generation.evaluation_time.isoformat(), selection_id),
            )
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
    if use_index:
        args += ["--screening-selection-id", selection_id]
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
    assert not (tmp_path / "app.sqlite").exists()

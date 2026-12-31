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
from baibai_engine.cli.opportunity import main as evidence_main
from baibai_engine.investment_judgment.workflow.generated_inputs import valuation_warnings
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


def test_forecast_price_warning_uses_known_publication_clock_without_changing_prices(
    tmp_path, capsys
):
    previous = ASOF - timedelta(days=3)
    # As in year-end holidays, the last eligible close may itself not be stale.
    cases = (
        ("1001", ASOF, ASOF, "15:40:00", "confirmed", "same", 5.0, None, True),
        ("1002", ASOF, ASOF, "15:30:00", "confirmed", "same", 5.0, None, False),
        ("1003", ASOF, ASOF, "15:29:59", "confirmed", "same", 5.0, None, False),
        ("1004", ASOF, ASOF, None, "confirmed", "same", 5.0, None, False),
        ("1005", ASOF, ASOF, "invalid", "confirmed", "same", 5.0, None, False),
        ("1006", previous, ASOF, None, "confirmed", "same", 5.0, None, True),
        ("1007", ASOF, previous, "15:40:00", "confirmed", "same", 5.0, None, False),
        ("1008", ASOF, ASOF, "15:40:00", "confirmed", "other", 5.0, None, False),
        ("1009", ASOF, ASOF, "15:40:00", "confirmed", "same", None, None, False),
        ("1010", ASOF, ASOF, "15:40:00", "range", "same", None, [4.0, 6.0], True),
        ("1011", ASOF, ASOF, "15:40:00", "range", "same", None, [0.0, 6.0], False),
        ("1012", previous, ASOF, "invalid", "confirmed", "same", 5.0, None, True),
    )
    models = []
    for ticker, price_day, disclosed_day, clock, status, eps_record, ratio, bounds, _ in cases:
        model = financial_model(ticker, price_day, price_day)
        financial = model.payload["financial"]
        assert isinstance(financial, dict)
        financial["per_forward"] = ratio
        financial["earnings_forecast_ranges"] = {"per_forward": bounds} if bounds else None
        financial["earnings_forecast_source"] = {
            "status": status,
            "disclosure_number": "same",
            "forecast_eps_source_records": eps_record,
            "disclosed_at": disclosed_day.isoformat(),
            "disclosed_time": clock,
        }
        models.append(model)
    generation = ModelGeneration(
        schema_version=2,
        generation_id="valuation-forecast-fixture",
        as_of=ASOF,
        evaluation_time=datetime(2026, 8, 31, 9, tzinfo=UTC),
        inputs={"market": InputSnapshot(kind="lake_release", reference="fixed", sha256="a" * 64)},
        models=tuple(models),
        subject_plan={
            model.subject: GenerationSubject(scope="stock", model_ids=("company_financials",))
            for model in models
        },
    )
    path = tmp_path / "runs.sqlite"
    publish_generation(generation, path=path)
    before = path.read_bytes()
    common = [
        "--market",
        "JP",
        "--generation-id",
        generation.generation_id,
        "--runs-path",
        str(path),
    ]

    def warning_from(row):
        return row.get("valuation_forecast_price_warning")

    args = ["evidence", *common, "--model", "company_financials"]
    for model in models:
        args += ["--subject", model.subject]
    assert evidence_main(args) == 0
    rows = json.loads(capsys.readouterr().out)["observations"]
    assert len(rows) == len(models)
    direct = {row["subject"]: warning_from(row) for row in rows}
    for row, model in zip(rows, models, strict=True):
        assert row["observation"] == model.model_dump(mode="json")
    for ticker, price_day, disclosed_day, clock, _, _, ratio, _, expected in cases:
        warning = direct[ticker]
        assert (warning is not None) == expected
        if expected:
            assert warning["observed_price_date"] == price_day.isoformat()
            assert warning["forecast_disclosed_at"] == disclosed_day.isoformat()
            assert warning["forecast_disclosed_time"] == (None if clock == "invalid" else clock)
            assert warning["forecast_disclosure_number"] == "same"
            assert warning["affected_ratios"] == [
                "per_forward" if ratio is not None else "earnings_forecast_ranges.per_forward"
            ]
    args = [
        "selection-context",
        *common,
        "--scope",
        "specified_stocks",
        "--request",
        "予想倍率比較",
        "--ticker",
        models[0].subject,
        "--research-asof",
        ASOF.isoformat(),
        "--db",
        str(tmp_path / "app.sqlite"),
    ]
    for model in models[1:]:
        args += ["--compare-ticker", model.subject]
    assert main(args, now=NOW) == 0
    securities = json.loads(capsys.readouterr().out)["model_inputs"]["securities"]
    assert {ticker: warning_from(row) for ticker, row in securities.items()} == direct
    for model in models:
        shown = securities[model.subject]["models"]["company_financials"]
        assert "valuation_forecast_price_warning" not in shown
        assert shown["earnings_price"] == model.payload["earnings_price"]
        for field in ("per_forward", "earnings_forecast_ranges", "earnings_forecast_source"):
            assert shown["financial"][field] == model.payload["financial"][field]
    assert path.read_bytes() == before
    assert not (tmp_path / "app.sqlite").exists()


@pytest.mark.parametrize(
    ("start", "end", "status", "point", "bounds", "days", "affected"),
    [
        # Actual reported periods: 2301 17 months, 6890 nine months.
        ("2026-11-01", "2028-03-31", "confirmed", 9.677037, None, 517, "per_forward"),
        ("2026-04-01", "2026-12-31", "confirmed", 7.147365, None, 275, "per_forward"),
        (
            "2026-04-01",
            "2026-12-31",
            "range",
            None,
            [7.0, 9.0],
            275,
            "earnings_forecast_ranges.per_forward",
        ),
        ("2026-04-01", "2027-03-31", "confirmed", 5.0, None, None, None),
        ("2025-12-29", "2026-12-27", "confirmed", 5.0, None, None, None),
        ("2025-12-29", "2027-01-03", "confirmed", 5.0, None, None, None),
        (None, "2026-12-31", "confirmed", 5.0, None, None, None),
        ("2027-04-01", "2026-12-31", "confirmed", 5.0, None, None, None),
        ("2026-04-01", "2026-12-31", "range", None, [0.0, 9.0], None, None),
        ("2026-04-01", "2026-12-31", "confirmed", None, None, None, None),
    ],
)
def test_reported_forecast_period_is_not_an_annualized_multiple(
    start, end, status, point, bounds, days, affected
):
    financial = {
        "earnings_forecast_source": {"period_start": start, "period_end": end, "status": status},
        "per_forward": point,
        "earnings_forecast_ranges": {"per_forward": bounds},
    }
    payload = {"financial": financial}
    original = json.dumps(payload, sort_keys=True)
    note = valuation_warnings(payload).get("reported_forecast_period_basis")
    if days is None:
        assert note is None
    else:
        assert note["period_start"] == start
        assert note["period_end"] == end
        assert note["period_days"] == days
        assert note["affected_ratios"] == [affected]
    assert json.dumps(payload, sort_keys=True) == original


@pytest.mark.parametrize(
    ("role", "start", "end", "amount", "status", "days"),
    [
        # 9628 actual irregular FY; 2301 and 2871 confirmed irregular forecast.
        ("actual", "2025-04-01", "2026-08-31", 57, "actual_reported", 518),
        ("forecast", "2026-11-01", "2028-03-31", 120, "confirmed", 517),
        ("forecast", "2026-04-01", "2026-12-31", 50, "confirmed", 275),
        ("actual", "2025-04-01", "2026-08-31", 0, "actual_reported", 518),
        ("actual", "2025-04-01", "2026-08-31", None, "actual_reported", None),
        ("actual", "2025-04-01", "2026-08-31", 57, "unresolved_split_basis", None),
        ("forecast", "2026-04-01", "2026-12-31", 50, "unresolved", None),
        ("forecast", "2026-04-01", "2026-12-31", True, "confirmed", None),
        ("forecast", "2026-04-01", "2026-12-31", -1, "confirmed", None),
        ("actual", "2026-04-01", "2027-03-31", 57, "actual_reported", None),
        ("forecast", "2025-12-29", "2026-12-27", 50, "confirmed", None),
        ("forecast", "2025-12-29", "2027-01-03", 50, "confirmed", None),
        ("forecast", None, "2026-12-31", 50, "confirmed", None),
        ("forecast", "2027-04-01", "2026-12-31", 50, "confirmed", None),
    ],
)
def test_nonannual_dividend_note_distinguishes_actual_and_forecast_periods(
    role, start, end, amount, status, days
):
    amount_field = f"dps_{role}_annual"
    source_field = f"dividend_{role}_source"
    source = {
        "basis": "issuer_dividend",
        "period_start": start,
        "period_end": end,
        **(
            {"period_type": "FY"}
            if role == "actual"
            else {"status": status, "target_basis": "issuer_dividend"}
        ),
    }
    payload = {
        "financial": {
            amount_field: amount,
            source_field: source,
            "dividend_actual_basis": status if role == "actual" else "unavailable",
        }
    }
    original = json.dumps(payload, sort_keys=True)
    note = valuation_warnings(payload).get("reported_dividend_period_basis")
    if days is None:
        assert note is None
    else:
        assert note[role] == {
            "period_start": start,
            "period_end": end,
            "period_days": days,
            "reported_field": amount_field,
            "source_field": source_field,
        }
        assert ({"actual", "forecast"} - {role}).isdisjoint(note)
        assert "年率換算" in note["interpretation"]
    assert json.dumps(payload, sort_keys=True) == original


def test_nonannual_dividend_note_preserves_both_independent_report_periods():
    payload = {
        "financial": {
            "dividend_actual_basis": "actual_reported",
            "dps_actual_annual": 57,
            "dividend_actual_source": {
                "basis": "issuer_dividend",
                "period_type": "FY",
                "period_start": "2025-04-01",
                "period_end": "2026-08-31",
            },
            "dps_forecast_annual": 120,
            "dividend_forecast_source": {
                "basis": "issuer_dividend",
                "status": "confirmed",
                "target_basis": "issuer_dividend",
                "period_start": "2026-11-01",
                "period_end": "2028-03-31",
            },
        }
    }
    note = valuation_warnings(payload)["reported_dividend_period_basis"]
    assert note["actual"]["period_days"] == 518
    assert note["forecast"]["period_days"] == 517
    payload["financial"]["dividend_forecast_source"]["target_basis"] = "unresolved"
    assert "forecast" not in valuation_warnings(payload)["reported_dividend_period_basis"]
    payload["financial"]["dividend_actual_source"]["basis"] = "unavailable"
    assert "reported_dividend_period_basis" not in valuation_warnings(payload)


def _forecast_profit_payload(number, start, end, eps, profit, ordinary, ratio):
    return {
        "forecast_eps_yen": eps,
        "forecast_profit_yen": profit,
        "forecast_ordinary_profit_yen": ordinary,
        "per_forward": ratio,
        "earnings_forecast_source": {
            "status": "confirmed",
            "basis": "consolidated",
            "target_basis": "consolidated",
            "disclosure_number": number,
            "period_start": start,
            "period_end": end,
            "forecast_eps_source_records": number,
            "forecast_profit_source_records": number,
            "forecast_ordinary_profit_source_records": number,
        },
    }


@pytest.mark.parametrize(
    ("scope", "key", "value", "expected"),
    [
        ("", "forecast_ordinary_profit_yen", 0, True),
        ("", "forecast_ordinary_profit_yen", 1, False),
        ("", "forecast_ordinary_profit_yen", None, False),
        ("", "forecast_ordinary_profit_yen", False, False),
        ("", "forecast_profit_yen", 0, False),
        ("", "forecast_eps_yen", None, False),
        ("", "per_forward", None, False),
        ("source", "forecast_ordinary_profit_source_records", "other", False),
        ("source", "forecast_profit_source_records", "other", False),
        ("source", "forecast_eps_source_records", "other", False),
        ("source", "period_start", "2028-01-01", False),
        ("source", "target_basis", "nonconsolidated", False),
        ("source", "status", "range", False),
    ],
)
def test_forecast_profit_basis_requires_one_confirmed_comparable_period(
    scope, key, value, expected
):
    financial = _forecast_profit_payload(
        "20261015551759",
        "2026-03-01",
        "2027-02-28",
        1378.7,
        3573000000,
        -589000000,
        0.1885834481758178,
    )
    target = financial["earnings_forecast_source"] if scope else financial
    target[key] = value
    payload = {"financial": financial}
    original = json.dumps(payload, sort_keys=True)
    note = valuation_warnings(payload).get("reported_forecast_profit_basis")
    assert (note is not None) == expected
    if expected:
        assert note["forecast_ordinary_profit_yen"] == value
    assert json.dumps(payload, sort_keys=True) == original


def test_named_jp_forecast_profit_basis_preserves_saved_amounts_and_ratios(tmp_path, capsys):
    # Fixed JP 2026-12-30 closes and same-disclosure forecast values for actual
    # 7815 and 9305: positive forecast EPS does not prove positive ordinary profit.
    cases = (
        (
            "7815",
            "20261015551759",
            "2026-03-01",
            "2027-02-28",
            1378.7,
            3573000000,
            -589000000,
            260,
            0.1885834481758178,
        ),
        (
            "9305",
            "20261106567871",
            "2026-04-01",
            "2027-03-31",
            166.46,
            3500000000,
            -380000000,
            2131,
            12.801874324161961,
        ),
    )
    as_of = date(2027, 1, 1)
    evaluated = datetime(2026, 12, 31, 19, 36, tzinfo=UTC)
    models = []
    for ticker, number, start, end, eps, profit, ordinary, price, ratio in cases:
        financial = _forecast_profit_payload(number, start, end, eps, profit, ordinary, ratio)
        financial["market_price_yen"] = price
        models.append(
            GeneratedModel(
                subject=ticker,
                model_id="company_financials",
                calculation_revision="fixed-test",
                payload={
                    "as_of": as_of.isoformat(),
                    "financial": financial,
                    "expected_price_date": "2026-12-30",
                    "earnings_price": {"price_date": "2026-12-30", "price_yen": price},
                },
            )
        )
    generation = ModelGeneration(
        schema_version=2,
        generation_id="valuation-forecast-profit-basis-fixture",
        as_of=as_of,
        evaluation_time=evaluated,
        inputs={"market": InputSnapshot(kind="lake_release", reference="fixed", sha256="a" * 64)},
        models=tuple(models),
        subject_plan={
            model.subject: GenerationSubject(scope="stock", model_ids=("company_financials",))
            for model in models
        },
    )
    path = tmp_path / "runs.sqlite"
    publish_generation(generation, path=path)
    before = path.read_bytes()
    common = [
        "--market",
        "JP",
        "--generation-id",
        generation.generation_id,
        "--runs-path",
        str(path),
    ]
    assert (
        evidence_main(
            [
                "evidence",
                *common,
                "--model",
                "company_financials",
                "--subject",
                "7815",
                "--subject",
                "9305",
            ]
        )
        == 0
    )
    rows = json.loads(capsys.readouterr().out)["observations"]
    direct = {row["subject"]: row["reported_forecast_profit_basis"] for row in rows}
    for row, model, case in zip(rows, models, cases, strict=True):
        _, number, start, end, _, profit, ordinary, _, _ = case
        note = direct[model.subject]
        assert note["forecast_disclosure_number"] == number
        assert (note["period_start"], note["period_end"]) == (start, end)
        assert (note["forecast_profit_yen"], note["forecast_ordinary_profit_yen"]) == (
            profit,
            ordinary,
        )
        assert note["affected_ratios"] == ["per_forward"]
        assert row["observation"] == model.model_dump(mode="json")
    assert (
        main(
            [
                "selection-context",
                *common,
                "--scope",
                "specified_stocks",
                "--request",
                "予想利益比較",
                "--ticker",
                "7815",
                "--compare-ticker",
                "9305",
                "--research-asof",
                as_of.isoformat(),
                "--db",
                str(tmp_path / "app.sqlite"),
            ],
            now=evaluated + timedelta(hours=1),
        )
        == 0
    )
    securities = json.loads(capsys.readouterr().out)["model_inputs"]["securities"]
    for model in models:
        row = securities[model.subject]
        assert row["reported_forecast_profit_basis"] == direct[model.subject]
        shown = row["models"]["company_financials"]
        assert "reported_forecast_profit_basis" not in shown
        assert shown["financial"] == model.payload["financial"]
    assert path.read_bytes() == before
    assert not (tmp_path / "app.sqlite").exists()

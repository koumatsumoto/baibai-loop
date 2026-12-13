"""成長表示の一時copy削減は、保存入力と全投影の意味を変えない。"""

from datetime import UTC, date, datetime

import pytest
from tests.engine.machine_analysis.observations.financials.test_pdf_jp_restatement import (
    ASOF,
    docs,
    pdf,
)

from baibai_engine.investment_judgment.workflow import generated_inputs
from baibai_engine.investment_judgment.workflow.company_growth_projection import (
    project_company_growth,
)
from baibai_engine.machine_analysis.generation.contracts import ModelInputSlice
from baibai_engine.machine_analysis.models.company_growth.generation import generate_company_growth
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.financials.pdf_selection import (
    prepare_pdf_financials,
)
from baibai_engine.primitives.json import canonical_json


def growth_payload(kind):
    release = InputRelease(release_id="fixture", manifest_sha256="a" * 64)
    if kind == "pdf":
        return generate_company_growth(
            docs(),
            ticker="9127",
            sector=None,
            as_of=ASOF,
            input_release=release,
            pdf_input=prepare_pdf_financials(docs(), (pdf(), pdf(True)), as_of=ASOF),
        ).model_dump(mode="json")
    from calendar import monthrange

    from baibai_engine.machine_analysis.observations.financials.jquants_models import (
        JQuantsFinancialSummary,
    )

    # Calendar-year synthetic filings. The display must preserve reported zero and missing profit separately.
    rows = [
        JQuantsFinancialSummary(
            ticker="1234",
            disclosed_at=date(year + 1, 1, 15),
            disclosure_number=f"{year}-{quarter}",
            document_type=f"{quarter}QFinancialStatements_Consolidated_JP"
            if quarter < 4
            else "FYFinancialStatements_Consolidated_JP",
            period_start=date(year, 1, 1),
            period_end=date(year, quarter * 3, monthrange(year, quarter * 3)[1]),
            fiscal_year_end=date(year, 12, 31),
            fiscal_period="FY" if quarter == 4 else f"{quarter}Q",
            sales=1000 * quarter,
            profit=0,
            cfo={2020: -10, 2021: 20, 2022: 0}.get(year) if quarter == 4 else None,
        )
        for year in range(2020, 2024)
        for quarter in range(1, 5)
    ]
    payload = generate_company_growth(
        [] if kind == "unavailable" else rows,
        ticker="1234",
        sector=None,
        as_of=date(2026, 10, 24),
        input_release=release,
    ).model_dump(mode="json")
    if kind == "legacy":
        for period in payload["periods"]:
            for observation in period["observations"]:
                observation.pop("accounting_standard", None)
                observation.pop("period_status", None)
                for value in observation["metrics"].values():
                    if value["value"] is not None:
                        value["value"] = int(value["value"])
        for change in payload["changes"]:
            change.pop("comparison")
    return payload


@pytest.mark.parametrize(
    "recorded",
    [
        {},
        {"per": {"status": "not_provided", "reason": "old-share-basis"}},
        {"peer": {"reason": "recorded-without-status"}},
        {
            "per": {"reason": "older-price-basis"},
            "peer": {"status": "not_provided", "reason": "no-fixed-peers"},
        },
    ],
)
def test_growth_displays_only_valuation_notes_actually_saved(recorded):
    payload = growth_payload("unavailable")
    assert {"per", "peer"}.isdisjoint(payload)
    payload.update(recorded)
    displayed = project_company_growth(payload, ticker=payload["ticker"])
    assert {key: displayed[key] for key in ("per", "peer") if key in displayed} == recorded


def containers(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from containers(child)
    elif isinstance(value, list):
        yield value
        for child in value:
            yield from containers(child)


@pytest.mark.parametrize("kind", ["current", "legacy", "pdf", "unavailable"])
@pytest.mark.parametrize("periods", [12, None])
def test_shown_periods_keep_reported_values_and_their_fixed_input(kind, periods):
    payload = growth_payload(kind)
    ticker = payload["ticker"]
    saved = ModelInputSlice(
        generation_id="fixture",
        as_of=date(2026, 10, 24),
        evaluation_time=datetime(2026, 10, 24, tzinfo=UTC),
        inputs={"fixed": {"kind": "lake_release", "reference": "fixture", "sha256": "a" * 64}},
        subjects=(ticker,),
        models=(
            {
                "model_id": "company_growth",
                "subject": ticker,
                "calculation_revision": payload["calculation_method"],
                "payload": payload,
            },
        ),
    )
    before = canonical_json(saved.model_dump(mode="json"))
    actual = generated_inputs.project_generated_inputs(saved, company_growth_periods=periods)
    growth = actual["securities"][ticker]["company_growth"]
    assert growth["full_result_ref"] == "/inputs/generation/models/0/payload"
    shown = payload["periods"][-periods:] if periods else payload["periods"]
    assert growth["display_scope"]["period_count"] == len(shown)
    raw_sales = [
        (obs["period_end"], obs["metrics"]["sales"]["value"])
        for state in shown
        for obs in state["observations"]
        if obs["measurement"] == "reported"
    ]
    column = growth["reported"]["columns"].index("sales")
    assert [(row["period_end"], row["values"][column]) for row in growth["reported"]["rows"]] == (
        raw_sales
    )
    for value in list(containers(actual)):
        if isinstance(value, dict):
            value["mutation_probe"] = True
        else:
            value.append("mutation_probe")
    assert canonical_json(saved.model_dump(mode="json")) == before


def test_reported_cash_yoy_preserves_recovery_decline_and_missing_in_the_display_window():
    payload = growth_payload("current")

    def cash_changes(periods):
        table = project_company_growth(payload, ticker="1234", periods=periods)["reported_yoy"]
        changes = (dict(zip(table["columns"], row, strict=True)) for row in table["rows"])
        return [item for item in changes if item["metric"] == "operating_cash_flow"]

    recovered, declined, missing = cash_changes(9)
    assert (recovered["to_end"], recovered["from_value"], recovered["difference"]) == (
        "2021-12-31",
        -10,
        30,
    )
    assert recovered["sign_change"] == "negative_to_positive"
    assert recovered["rate"] is None
    assert recovered["reason"] == "nonpositive_base"
    assert (declined["difference"], declined["rate"]) == (-20, -1)
    assert missing["from_value"] == 0
    assert missing["difference"] is None
    assert missing["reason"] == "operand_unavailable"
    assert cash_changes(1) == [missing]
    for item in payload["changes"]:
        item.pop("comparison")
    assert not cash_changes(9)

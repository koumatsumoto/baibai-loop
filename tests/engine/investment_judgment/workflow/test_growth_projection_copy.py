"""銘柄調査は保存済み成長モデルの原文を返す。"""

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError
from tests.engine.machine_analysis.observations.financials.test_pdf_jp_restatement import (
    ASOF,
    docs,
    pdf,
)

from baibai_engine.investment_judgment.workflow import generated_inputs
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
                        if value.get("reason") is None:
                            value.pop("reason", None)
        for change in payload["changes"]:
            change.pop("comparison")
    return payload


@pytest.mark.parametrize("kind", ["current", "pdf", "unavailable"])
def test_current_growth_does_not_emit_archived_valuation_notes(kind):
    payload = growth_payload(kind)
    assert {"per", "peer"}.isdisjoint(payload)
    assert displayed_growth(payload) == payload


@pytest.mark.parametrize("field", ["per", "peer"])
def test_archived_valuation_note_is_not_a_current_growth_projection(field):
    payload = growth_payload("unavailable")
    payload[field] = {"status": "not_provided", "reason": "old valuation note"}
    original = canonical_json(payload)
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        displayed_growth(payload)
    assert canonical_json(payload) == original


def containers(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from containers(child)
    elif isinstance(value, list):
        yield value
        for child in value:
            yield from containers(child)


def _growth_inputs(payload):
    ticker = payload["ticker"]
    return ModelInputSlice(
        schema_version=2,
        subject_plan={ticker: {"scope": "stock", "model_ids": ("company_growth",)}},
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


def displayed_growth(payload):
    saved = _growth_inputs(payload)
    ticker = payload["ticker"]
    return generated_inputs.project_generated_inputs(saved, detail_targets={ticker})["securities"][
        ticker
    ]["models"]["company_growth"]


@pytest.mark.parametrize("kind", ["current", "legacy", "pdf", "unavailable"])
def test_shown_periods_keep_reported_values_and_their_fixed_input(kind):
    payload = growth_payload(kind)
    ticker = payload["ticker"]
    saved = _growth_inputs(payload)
    before = canonical_json(saved.model_dump(mode="json"))
    actual = generated_inputs.project_generated_inputs(saved, detail_targets={ticker})
    row = actual["securities"][ticker]
    growth = row["models"]["company_growth"]
    assert canonical_json(growth) == canonical_json(payload)
    if kind == "legacy":
        # Actual research projection, not a test-only alternate reader: retain
        # original integer cells and omitted reasons verbatim.
        assert any(
            type(value["value"]) is int and "reason" not in value
            for period in growth["periods"]
            for observation in period["observations"]
            for value in observation["metrics"].values()
        )
    assert "full_result_ref" not in growth
    assert "display_scope" not in growth
    for value in list(containers(actual)):
        if isinstance(value, dict):
            value["mutation_probe"] = True
        else:
            value.append("mutation_probe")
    assert canonical_json(saved.model_dump(mode="json")) == before


def test_reported_cash_yoy_preserves_recovery_decline_and_missing_in_the_saved_history():
    payload = growth_payload("current")
    shown = displayed_growth(payload)
    assert canonical_json(shown) == canonical_json(payload)
    recovered, declined, missing = (
        item
        for item in shown["changes"]
        if item["measurement"] == "reported"
        and item["metric"] == "operating_cash_flow"
        and item["to_end"] in {"2021-12-31", "2022-12-31", "2023-12-31"}
    )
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

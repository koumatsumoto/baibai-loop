"""銘柄調査へ精度・出典・未記録を保存した形のまま渡す。"""

from copy import deepcopy

import pytest
from tests.engine.investment_judgment.workflow.test_growth_projection_copy import displayed_growth
from tests.engine.machine_analysis.observations.financials.test_pdf_selection import models


def test_pdf_generated_values_keep_their_own_precision_and_source_clocks():
    _, growth, _ = models()
    original = deepcopy(growth.payload)
    projected = displayed_growth(growth.payload)
    latest = projected["periods"][-1]
    reported = next(o for o in latest["observations"] if o["measurement"] == "reported")
    assert reported["metrics"]["parent_profit"]["precision"] == "published_display_amounts"
    assert reported["metrics"]["operating_margin"]["precision"] == (
        "derived_from_truncated_display_amounts"
    )
    assert projected == original == growth.payload


def test_reported_changes_keep_precision_and_exact_comparative_source():
    _, growth, _ = models()
    projected = displayed_growth(growth.payload)
    latest = projected["periods"][-1]["period_end"]
    changes = [
        change
        for change in projected["changes"]
        if change["measurement"] == "reported" and change["to_end"] == latest
    ]
    assert any(change.get("precision") for change in changes)
    assert any(change.get("source_sha256") for change in changes)
    assert projected["changes"] == growth.payload["changes"]


@pytest.mark.parametrize(
    "precision",
    [
        "published_display_amounts",
        "derived_from_truncated_display_amounts",
        "derived_from_display_amounts_rounding_unspecified",
    ],
)
def test_recorded_precision_does_not_fill_missing_value_or_other_metric(precision):
    _, growth, _ = models(pdfs=[])
    payload = deepcopy(growth.payload)
    observation = next(
        value
        for value in payload["periods"][-1]["observations"]
        if value["measurement"] == "reported"
    )
    replacement = {
        "value": None,
        "reason": "operand_unavailable",
        "documents": [],
        "precision": precision,
    }
    observation["metrics"]["operating_cash_flow"] = replacement
    assert displayed_growth(payload) == payload


def test_unrecorded_legacy_precision_keeps_saved_payload_shape():
    _, growth, _ = models(pdfs=[])
    payload = deepcopy(growth.payload)
    payload["calculation_method"] = "company_growth_retrospective_v25"
    for period in payload["periods"]:
        period.pop("cohort")
    for change in payload["changes"]:
        change.pop("target_cohort")
        change.pop("native_prior_cohorts")
    original = deepcopy(payload)
    assert displayed_growth(payload) == original == payload


def test_absent_saved_metric_is_not_a_disclosure_reason_or_another_columns_source():
    _, growth, _ = models(pdfs=[])
    raw = deepcopy(growth.payload)
    latest = next(o for o in raw["periods"][-1]["observations"] if o["measurement"] == "reported")
    docs = latest["metrics"]["sales"]["documents"]
    assert docs
    latest["metrics"] = {
        "sales": {"value": 0, "documents": docs},
        "operating_profit": {"value": -12, "documents": docs},
        "parent_profit": {"value": None, "reason": "operand_unavailable", "documents": docs},
        "operating_margin": {"value": None, "documents": docs},
    }
    del raw["metric_units"]["reported_basic_eps"]
    original = deepcopy(raw)
    assert displayed_growth(raw) == original == raw

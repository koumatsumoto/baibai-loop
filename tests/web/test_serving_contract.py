"""Public routes bind each view to its actual producer and schema."""

import json
from pathlib import Path

from baibai_web.contracts_export import INDEPENDENT_VIEWS, ROOT_VIEWS, build_schema
from baibai_web.readmodel.models import DashboardView, OutcomesView, PortfolioOutcomeView
from baibai_web.readmodel.opportunities import OpportunityView


def test_materialized_route_keys_match_the_generated_root_contract():
    inventory = json.loads(Path("web/contracts/routes.json").read_text())
    routes = dict(inventory["routes"])
    independent = {route: routes.pop(route) for route in inventory["independent"]}
    assert independent == {
        "/api/opportunities/jp": "opportunities/jp.json",
        "/api/opportunities/us": "opportunities/us.json",
    }
    assert dict.fromkeys(independent.values(), OpportunityView) == INDEPENDENT_VIEWS
    # A key permutation preserves the set of outputs but delivers the wrong model to a client.
    assert {route: ROOT_VIEWS[key] for route, key in routes.items()} == {
        "/api/dashboard": DashboardView,
        "/api/outcomes": OutcomesView,
    }
    assert set(routes.values()) == set(ROOT_VIEWS)


def test_serialization_contract_follows_each_writer_without_changing_input_defaults():
    row = PortfolioOutcomeView.model_validate(
        {
            "outcome_id": "example",
            "horizon": "monthly",
            "period_start_date": "2026-11-01",
            "period_end_date": "2026-11-30",
            "status": "unavailable",
        }
    )
    written = set(json.loads(row.model_dump_json()))
    assert "reason" in written
    assert row.reason is None
    schema = build_schema()["$defs"]
    assert set(PortfolioOutcomeView.model_json_schema(mode="serialization")["required"]) == written
    assert set(schema["PortfolioOutcomeView"]["required"]) == written
    # Jobs may omit an unassessed model chart; this is not a zero or neutral assessment.
    assert "model_assessments" not in schema["OpportunityItem"]["required"]

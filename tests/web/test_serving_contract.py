"""Public routes bind each view to its actual producer and schema."""

import json
from pathlib import Path

from baibai_web.contracts_export import INDEPENDENT_VIEWS, ROOT_VIEWS
from baibai_web.readmodel.models import DashboardView, OutcomesView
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

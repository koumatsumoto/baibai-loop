"""Public routes bind each view to its actual producer and schema."""

import json
from pathlib import Path

from baibai_engine.opportunities.funds import FundView
from baibai_engine.opportunities.public_view import OpportunityReportContext, OpportunityView
from baibai_engine.strategy_lab.artifact import StrategyView
from baibai_engine.world_economy.view import WorldView
from baibai_web.contracts_export import INDEPENDENT_VIEWS, ROOT_VIEWS, build_schema
from baibai_web.readmodel.models import DashboardView


def test_materialized_route_keys_match_the_generated_root_contract():
    inventory = json.loads(Path("web/contracts/routes.json").read_text())
    routes = dict(inventory["routes"])
    independent = {route: routes.pop(route) for route in inventory["independent"]}
    assert independent == {
        "/api/opportunities/jp": "opportunities/jp.json",
        "/api/opportunities/us": "opportunities/us.json",
        "/api/opportunities/etf": "opportunities/etf.json",
        "/api/strategy": "views/strategy.json",
        "/api/world": "views/world.json",
    }
    assert {
        "opportunities/jp.json": OpportunityView,
        "opportunities/us.json": OpportunityView,
        "opportunities/etf.json": FundView,
        "views/strategy.json": StrategyView,
        "views/world.json": WorldView,
    } == INDEPENDENT_VIEWS
    # A key permutation preserves the set of outputs but delivers the wrong model to a client.
    assert {route: ROOT_VIEWS[key] for route, key in routes.items()} == {
        "/api/dashboard": DashboardView,
    }
    assert set(routes.values()) == set(ROOT_VIEWS)


def test_reservation_name_uses_the_same_nullable_display_contract_as_holdings():
    definitions = build_schema()["$defs"]
    for model in ("HoldingView", "ReservationView"):
        field = definitions[model]["properties"]["company_name"]
        assert "company_name" in definitions[model]["required"]
        assert field["anyOf"] == [{"type": "string"}, {"type": "null"}]


def test_only_known_holding_quantity_conflicts_extend_the_serving_contract():
    definition = build_schema()["$defs"]["HoldingView"]
    assert "quantity_unresolved" not in definition["required"]
    assert definition["properties"]["quantity_unresolved"]["type"] == "boolean"


def test_opportunity_serialization_does_not_require_unassessed_models():
    schema = build_schema()["$defs"]
    # Jobs may omit an unassessed model chart; this is not a zero or neutral assessment.
    assert "model_assessments" not in schema["OpportunityItem"]["required"]


def test_company_background_is_optional_and_omitted_for_older_reports():
    schema = build_schema()["$defs"]["OpportunityReportContext"]
    assert "company_background" not in schema["required"]
    existing = {"company_overview": "Products and customers.", "finance_and_growth": "Sales rose."}
    prior = OpportunityReportContext.model_validate(existing)
    assert prior.model_dump(mode="json") == existing
    expanded = existing | {"company_background": "Began in industrial components."}
    assert OpportunityReportContext.model_validate(expanded).model_dump(mode="json") == expanded


def test_strategy_schema_exposes_the_projection_not_private_binding_input():
    schema = build_schema()
    assert schema["schemaVersion"] == 49
    assert schema["roots"]["views/world.json"] == "#/$defs/WorldView"
    assert schema["roots"]["views/strategy.json"] == "#/$defs/StrategyView"
    definitions = schema["$defs"]
    assert "trade" not in definitions["WorldView"]["required"]
    assert definitions["WorldView"]["properties"]["trade"]["items"] == {
        "$ref": "#/$defs/WorldTradeObservation"
    }
    assert "trade_indices" not in definitions["WorldView"]["required"]
    assert definitions["WorldView"]["properties"]["trade_indices"]["items"] == {
        "$ref": "#/$defs/WorldTradeIndex"
    }
    assert "tic" not in definitions["WorldView"]["required"]
    assert definitions["WorldView"]["properties"]["tic"]["items"] == {
        "$ref": "#/$defs/WorldTicObservation"
    }
    assert set(definitions["StrategyView"]["properties"]) == {
        "schema_version",
        "map_revision",
        "objective",
        "map",
        "source_receipt",
        "input_seed_sha256",
        "experiment",
        "discovery_comparison",
        "price_observation",
        "historical_price_cash_comparison",
        "yen_cash_comparison",
        "reviews",
        "market_observation",
        "market_assessment",
        "generation",
        "published_at",
    }
    assert "StrategyArtifact" not in definitions
    assert "StrategyInput" not in definitions
    assert "DiscoveryMethodInput" not in definitions
    assert "HistoricalPriceInput" not in definitions
    assert "historical_price_cash_comparison" not in definitions["StrategyView"]["required"]
    assert "price_cash" not in definitions["StrategyReviews"]["required"]
    assert "YenCashInput" not in definitions
    assert "yen_cash_comparison" not in definitions["StrategyView"]["required"]
    assert "yen_cash" not in definitions["StrategyReviews"]["required"]
    row = definitions["ComparisonRow"]
    assert "proposal_entry_bound" in row["required"]
    assert row["properties"]["proposal_entry_bound"] == {"$ref": "#/$defs/ProposalEntryBound"}
    assert set(definitions["ProposalEntryBound"]["required"]) == {"status", "maximum_price"}
    assert "price_observation" in definitions["StrategyView"]["required"]
    assert "market_observation" in definitions["StrategyView"]["required"]
    assert "market_assessment" not in definitions["StrategyView"]["required"]
    assert {
        "residential_price",
        "new_long_term_loan_rate",
        "household_consumption",
        "existing_housing_volume",
    } <= set(definitions["MarketObservation"]["required"])
    assert set(definitions["HouseholdConsumptionComparison"]["required"]) == {
        "household",
        "common_base_month",
        "recent_change",
    }
    assert set(definitions["HousingStartsPeriod"]["required"]) == {"months", "total_dwellings"}
    assert definitions["HousingStartsPeriod"]["properties"]["months"]["minItems"] == 3
    assert definitions["HousingStartsPeriod"]["properties"]["months"]["maxItems"] == 3
    assert set(definitions["ExistingHousingVolumeComparison"]["required"]) == {
        "source_id",
        "unit",
        "published_on",
        "received_at",
        "source_url",
        "body_sha256",
        "landing_sha256",
        "latest_month",
        "series",
    }
    assert set(definitions["ExistingHousingVolumeSeries"]["required"]) == {
        "series_id",
        "latest",
        "previous_year",
        "year_on_year_pct",
    }
    assert "price_observation" in definitions["StrategyReviews"]["required"]
    assert "AssessmentRoleBinding" not in definitions


def test_fund_contract_exports_only_the_reviewed_public_projection():
    schema = build_schema()
    assert schema["roots"]["opportunities/etf.json"] == "#/$defs/FundView"
    definitions = schema["$defs"]
    assert "artifact_generation" in definitions["FundView"]["required"]
    assert "FundArtifact" not in definitions
    assert "ReviewedFund" not in definitions
    assert "FundAssessment" not in definitions
    assert "author" not in definitions["FundItem"]["properties"]
    assert "reference" not in definitions["FundSourcePublic"]["properties"]

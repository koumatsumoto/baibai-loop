from decimal import Decimal

from baibai_engine.strategy_lab.definition import current_strategy_map, initial_research_proposal


def test_map_describes_current_six_stages_without_claiming_automated_orders():
    current = current_strategy_map()
    assert current == current_strategy_map()
    assert current.revision == "baibai-strategy-map-v1"
    assert tuple(item.id for item in current.stages) == (
        "market",
        "discovery",
        "valuation",
        "entry",
        "hold",
        "exit",
    )
    assert all(stage.details for stage in current.stages)
    assert all(
        stage.status == "manual"
        for stage in current.stages
        if stage.id in {"entry", "hold", "exit"}
    )


def test_initial_comparison_is_one_condition_and_not_the_current_map():
    proposal = initial_research_proposal()
    assert (
        proposal.baseline.usual_minimum_return
        == proposal.proposal.usual_minimum_return
        == Decimal("0.10")
    )
    assert proposal.baseline.recession_minimum_return is None
    assert proposal.proposal.recession_minimum_return == Decimal("-0.10")
    assert proposal.cost.buy_fraction == proposal.cost.sell_fraction == Decimal("0.003")
    assert "proposal" not in current_strategy_map().model_dump()

from decimal import Decimal

from baibai_engine.strategy_lab.definition import current_strategy_map, initial_research_proposal


def test_map_describes_current_six_stages_without_claiming_automated_orders():
    current = current_strategy_map()
    assert current == current_strategy_map()
    assert current.revision == "baibai-strategy-map-v2"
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


def test_map_covers_decision_evidence_not_an_experiment_rule():
    stages = {stage.id: stage for stage in current_strategy_map().stages}
    overview = " ".join(text for stage in stages.values() for text in stage.details)
    assert all(
        axis in overview
        for axis in (
            "企業財務",
            "企業成長",
            "市場環境",
            "外部評価",
            "テクニカル分析",
            "業界動向",
            "社会動向",
        )
    )
    assert len(stages["discovery"].details) == 5
    valuation = " ".join((stages["valuation"].summary, *stages["valuation"].details))
    assert all(phrase in valuation for phrase in ("普通株主", "一株価値", "景気悪化"))
    assert "一律" in stages["entry"].details[-1]
    assert "10%" not in overview
    assert "−10%" not in overview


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


def test_map_rejects_duplicate_or_missing_stages_and_blank_description():
    import pytest
    from pydantic import ValidationError

    from baibai_engine.strategy_lab.definition import StrategyMap

    current = current_strategy_map()
    for stages in (
        current.stages[:-1],
        (current.stages[0], *current.stages[:-1]),
        tuple(reversed(current.stages)),
    ):
        with pytest.raises(ValidationError, match="six decision stages"):
            StrategyMap(revision=current.revision, objective=current.objective, stages=stages)
    with pytest.raises(ValidationError):
        StrategyMap(revision=current.revision, objective=" ", stages=current.stages)

from decimal import Decimal

from baibai_engine.strategy_lab.definition import current_strategy_map, initial_research_proposal


def test_map_describes_current_six_stages_without_claiming_automated_orders():
    current = current_strategy_map()
    assert current == current_strategy_map()
    assert current.revision == "baibai-strategy-map-v17"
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
    market = " ".join((stages["market"].summary, *stages["market"].details))
    assert "2027年の消費・不動産の大幅悪化" in stages["market"].summary
    assert all(
        phrase in market
        for phrase in (
            "本人の想定",
            "公式予測や確定条件ではない",
            "民間の住宅・開発需要",
            "既存インフラの維持・保守",
            "法定業務や生活必需品",
            "誰が支払い、需要を先送りできるか",
            "2027年の検証条件",
            "裁量的な消費の数量を−5%・−10%",
            "−10%・−20%（深い悪化−30%）",
            "米国は実質消費の1〜3%減・5〜10%減",
            "個社の減収率・利益率ではない",
            "一律の減額やスコアには使わない",
            "+0.5〜1.0ポイントを変動借入・満期借換分だけ",
            "円/ドルの10%低下（円高）を別に検証",
            "業種名だけで選ばない",
        )
    )
    assert len(stages["discovery"].details) == 8
    assert all(
        phrase in stages["discovery"].summary
        for phrase in (
            "成長条件",
            "財務の別の根拠",
            "資料不足",
            "非公開化関連・整理銘柄は別枠",
            "候補外も必要に応じて",
        )
    )
    assert all(
        phrase in stages["discovery"].details[4]
        for phrase in (
            "日本株は値動きだけでは通常の調査候補にしない",
            "米国株は財務が未収録でも値動きから候補に残ることがある",
            "調査候補、普通株・財務の確認、買付を支持する評価は別",
            "財務・成長の調査根拠",
            "不適合・欠測だけで外さない",
        )
    )
    assert "売買代金" in stages["discovery"].details[4]
    assert "出来高" not in stages["discovery"].details[4]
    assert all(
        phrase in stages["discovery"].details[5]
        for phrase in (
            "設備取得後の報告CF",
            "日本株の独立した候補探索",
            "米国株は保存済み財務の調査だけ",
            "株主に残る現金とは別",
        )
    )
    assert all(
        phrase in stages["discovery"].details[6]
        for phrase in (
            "分割・併合",
            "株式単位",
            "増資・買戻し",
            "一株の権利と資金",
            "非公開化・整理指定・株式移転",
            "最終売買日",
            "買付価格・交換比率",
            "成立・受取条件",
            "通常の事業価値と分けて",
        )
    )
    valuation = " ".join((stages["valuation"].summary, *stages["valuation"].details))
    assert all(
        phrase in valuation
        for phrase in (
            "普通株主",
            "一株価値",
            "景気悪化",
            "顧客が選ぶ理由",
            "競合との差",
            "継続売上",
            "受注",
            "価格転嫁",
            "特別注意銘柄の指定",
            "財務情報や内部管理の信頼性",
            "指定だけで通常の調査経路や売買判断を変えない",
            "運転資金",
            "一時要因",
            "必要投資",
            "連結現金の普通株主への帰属・移転制約",
            "借換・返済後の持続現金",
            "事業に必要な資金を除いた余剰資金",
            "一年に限られる場合と、その後も続く場合",
            "決算後",
            "余剰資金",
            "株数",
            "必要に応じ、見積もった価値が期末株価に反映されない場合",
            "条件付きの配当と費用",
        )
    )
    assert all(
        phrase in valuation
        for phrase in (
            "他の前提を固定して",
            "基準株価を支える",
            "自由に使える余剰資金の必要額を逆算",
            "複数の前提が同時に崩れる",
            "最も強い反証を独立に確かめる",
        )
    )
    exit_details = " ".join(stages["exit"].details)
    assert all(
        phrase in exit_details
        for phrase in (
            "保有を続ける",
            "現金で待つ",
            "別銘柄に替える",
            "同じ元手と期限",
            "口座ごとの税",
            "売買費用",
            "流動性",
        )
    )
    assert "一株当たりの簿価" in stages["discovery"].details[3]
    assert len(stages["entry"].details) == 4
    assert all(
        phrase in stages["entry"].details[0]
        for phrase in (
            "期間・リスク",
            "費用後の損益",
            "現金のまま",
            "円資金で米国株",
            "為替条件",
            "円現金に並ぶ買値上限",
        )
    )
    assert all(
        phrase in stages["entry"].details[1]
        for phrase in ("調整価格", "注文価格", "約定とは限らない")
    )
    assert "一律" in stages["entry"].details[-1]
    # Numeric market stress assumptions are not the trial's buy/sell return thresholds.
    decisions = " ".join(
        text for stage in stages.values() if stage.id != "market" for text in stage.details
    )
    assert "10%" not in decisions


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

"""Current investment approach, separate from a proposed comparison rule."""

from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from baibai_engine.opportunities.model import Text
from baibai_engine.strategy_lab.comparison import StrategyCost, StrategyPolicy, StrategyProposal

StageId = Literal["market", "discovery", "valuation", "entry", "hold", "exit"]
StageStatus = Literal["implemented", "manual", "planned"]


class StrategyStage(BaseModel):
    """An investment decision stage, not an automated order or workflow step."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: StageId
    label: Text
    summary: Text
    status: StageStatus
    details: Annotated[tuple[Text, ...], Field(min_length=1)]


class StrategyMap(BaseModel):
    """One versioned description of the current approach; not a calculation rule."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    revision: Text
    objective: Text
    stages: tuple[StrategyStage, ...]

    @model_validator(mode="after")
    def stage_order(self) -> Self:
        if tuple(stage.id for stage in self.stages) != (
            "market",
            "discovery",
            "valuation",
            "entry",
            "hold",
            "exit",
        ):
            raise ValueError("strategy map requires the six decision stages in order")
        return self


def current_strategy_map() -> StrategyMap:
    return StrategyMap(
        revision="baibai-strategy-map-v1",
        objective=(
            "景気悪化も想定し、長期の企業価値に対して安く買える銘柄を見つける。"
            "成長・持続する現金収入・下落時の耐久性を重視する。"
        ),
        stages=(
            StrategyStage(
                id="market",
                label="市場環境",
                summary="金利・景気・業界の見通しを個社の前提にする。",
                status="implemented",
                details=(
                    "保存された市場・経済指標と7モデルの観測を使う。",
                    "景気悪化、借換や資金調達への影響は企業ごとに調べる。",
                ),
            ),
            StrategyStage(
                id="discovery",
                label="銘柄発見",
                summary="財務・成長・価格の独立した根拠から調査先を探す。",
                status="implemented",
                details=(
                    "選抜索引は次に調べる候補であり、買い判定や割安順位ではない。",
                    "欠測は不支持と混ぜず、銘柄指定でも原本と同じ世代を確認する。",
                ),
            ),
            StrategyStage(
                id="valuation",
                label="企業価値",
                summary="事業の強みと株主に残る現金から、価格の妥当性を考える。",
                status="manual",
                details=(
                    "会社・競合・開示資料から通常と景気悪化の条件を作り、AIの評価を査読する。",
                    "配当抜き価格収益と条件付き配当収入を分け、将来の利益を保証しない。",
                ),
            ),
            StrategyStage(
                id="entry",
                label="買付判断",
                summary="価値の余裕と現実的に約定できる買値を比較する。",
                status="manual",
                details=(
                    "価格、数量、費用と流動性を確認し、指値への到達を約定とみなさない。",
                    "比較案を参考に、資金配分・注文は本人が判断する。",
                ),
            ),
            StrategyStage(
                id="hold",
                label="保有判断",
                summary="保有後も事業の仮説と財務耐久性を見直す。",
                status="manual",
                details=(
                    "新しい決算・資金回収・借入・配当・競争環境を確認する。",
                    "保有状況・約定履歴は実績として、将来の仮想成績とは分ける。",
                ),
            ),
            StrategyStage(
                id="exit",
                label="売却判断",
                summary="仮説の破綻、価値への到達、他の投資機会を再検討する。",
                status="manual",
                details=(
                    "評価に使った前提が何で覆るかを明確にし、新しい事実で判断する。",
                    "本人が売却を決める。自動売却や運用成績の推定は行わない。",
                ),
            ),
        ),
    )


def initial_research_proposal() -> StrategyProposal:
    """A desk-comparison hypothesis, not an adopted trading or ordering rule."""

    return StrategyProposal(
        baseline=StrategyPolicy(
            label="通常条件の比較元",
            usual_minimum_return=Decimal("0.10"),
            recession_minimum_return=None,
        ),
        proposal=StrategyPolicy(
            label="景気悪化への耐性を追加",
            usual_minimum_return=Decimal("0.10"),
            recession_minimum_return=Decimal("-0.10"),
        ),
        cost=StrategyCost(buy_fraction=Decimal("0.003"), sell_fraction=Decimal("0.003")),
        change_reason="通常条件に景気悪化時の収益率条件を一つ追加すると、対象と根拠がどう変わるかを比べる。",
    )

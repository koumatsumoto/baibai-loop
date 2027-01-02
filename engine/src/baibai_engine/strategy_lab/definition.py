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
        revision="baibai-strategy-map-v17",
        objective=(
            "年単位で企業価値の成長と持続する現金収入を得ることを目指す。"
            "景気悪化でも事業が利益を生み続けるかを考え、価値に対して安い価格で買う。"
            "値上がり益と配当を含む投資の見返りを、現金のままの場合とも比べる。"
            "国別ETFは企業価値とは別に、投資先の分散と費用後の円収益を比べる。"
        ),
        stages=(
            StrategyStage(
                id="market",
                label="市場環境",
                summary=(
                    "景気の実績と、2027年の消費・不動産の大幅悪化という本人の想定を分け、"
                    "個社の需要・現金回収・調達への影響を検証する。"
                ),
                status="implemented",
                details=(
                    (
                        "2027年の検証条件（公式予測や確定条件ではない）："
                        "日本の裁量的な消費の数量を−5%・−10%、民間の住宅・開発需要（新設）を"
                        "−10%・−20%（深い悪化−30%）と置く。"
                        "米国は実質消費の1〜3%減・5〜10%減を別に検証する。"
                    ),
                    (
                        "市場環境：上記は景気への感応を調べる仮定であり、個社の減収率・利益率ではない。"
                        "実績と売上の数量・単価・解約・価格転嫁を照合し、"
                        "一律の減額やスコアには使わない。"
                    ),
                    (
                        "業界動向：新設・開発と既存インフラの維持・保守を分ける。"
                        "法定業務や生活必需品でも、誰が支払い、需要を先送りできるかを確認し、業種名だけで選ばない。"
                        "社会動向：制度、人口、技術や競合の影響も見る。"
                    ),
                    (
                        "金利上昇は+0.5〜1.0ポイントを変動借入・満期借換分だけに置き、"
                        "利息・必要投資・税・元本支払後の普通株主現金を確かめる。"
                        "市場金利・信用スプレッドは個社金利ではない。"
                        "米国株の円換算は円/ドルの10%低下（円高）を別に検証し、企業の受払通貨・ヘッジと混同しない。"
                    ),
                    (
                        "国別ETF：世界の景気・資本循環・産業・貿易から投資対象を調べる入口を作る。"
                        "GDPの成長率を株式の収益率にせず、指数の業種構成・利益・評価倍率・通貨を確かめる。"
                    ),
                ),
            ),
            StrategyStage(
                id="discovery",
                label="銘柄発見",
                summary=(
                    "成長条件や財務の別の根拠から調査先を拾う。"
                    "資料不足は確認し、非公開化関連・整理銘柄は別枠で調べる。"
                    "候補外も必要に応じて調べる。"
                ),
                status="implemented",
                details=(
                    "企業財務：利益と株価の釣り合い、資本をどれだけ有効に使っているかを見る。",
                    "企業成長：増収・増益と、追加投資の利益へのつながりを確かめる。",
                    "営業回復：赤字縮小や利益率改善から、まだ回復途中にある企業も拾う。",
                    "資産価値：一株当たりの簿価と株価の差から、換金や株主還元の可能性を調べる。",
                    (
                        "テクニカル分析：相対値動き、移動平均、売買代金を併せて見る。"
                        "日本株は値動きだけでは通常の調査候補にしない。"
                        "米国株は財務が未収録でも値動きから候補に残ることがある。"
                        "調査候補、普通株・財務の確認、買付を支持する評価は別。"
                        "財務・成長の調査根拠があれば値動きの不適合・欠測だけで外さない。"
                    ),
                    (
                        "年次の現金創出：設備取得後の報告CFは日本株の独立した候補探索に使う。"
                        "米国株は保存済み財務の調査だけに使う。いずれも株主に残る現金とは別。"
                    ),
                    (
                        "資本の変化・企業再編：分割・併合は株式単位、増資・買戻しは一株の権利と資金への影響を確かめる。"
                        "非公開化・整理指定・株式移転は、最終売買日や買付価格・交換比率、成立・受取条件を通常の事業価値と分けて確かめる。"
                    ),
                    (
                        "国別ETF：日米上場のインド・インドネシア株式ETFを別枠で調べる。"
                        "指数・業種の集中、現物と先物、為替ヘッジ、費用、証券会社の実際の取扱を開示資料で比べ、"
                        "企業の7観点や普通株の調査候補には混ぜない。"
                    ),
                ),
            ),
            StrategyStage(
                id="valuation",
                label="企業価値",
                summary="競争力と普通株主の現金から一株価値を見積もり、景気悪化時の損益も比べる。",
                status="manual",
                details=(
                    (
                        "顧客が選ぶ理由や競合との差が継続売上・受注・価格転嫁に表れるか、会社の説明と実績を照合する。"
                        "外部評価も原典で確かめ、7観点の強弱と根拠の確かさは分ける。"
                        "特別注意銘柄の指定は財務情報や内部管理の信頼性を確かめる材料とし、指定だけで通常の調査経路や売買判断を変えない。"
                    ),
                    (
                        "利益と入出金を照合し、運転資金・一時要因・必要投資・税・利息を分ける。"
                        "連結現金の普通株主への帰属・移転制約を確認し、借換・返済後の持続現金と事業に必要な資金を除いた余剰資金を見積もる。"
                        "需要・現金創出の悪化が一年に限られる場合と、その後も続く場合を分けて比べる。"
                    ),
                    (
                        "決算後の新たな開示も区別し、余剰資金や株数・希薄化を見直す。"
                        "現在の一株価値と期末の価格収益率、配当の受取条件と持続性は分ける。"
                        "必要に応じ、見積もった価値が期末株価に反映されない場合も、条件付きの配当と費用を含めて保有の見返りを比べる。"
                    ),
                    (
                        "他の前提を固定して、基準株価を支える現金創出や自由に使える余剰資金の必要額を逆算する。"
                        "景気悪化で複数の前提が同時に崩れる場合も、最も強い反証を独立に確かめる。"
                    ),
                ),
            ),
            StrategyStage(
                id="entry",
                label="買付判断",
                summary="価値から求める買値上限と、現実的に約定できる価格・数量を比べる。",
                status="manual",
                details=(
                    (
                        "期間・リスクに合う買値と費用後の損益を、現金のままと比べる。"
                        "円資金で米国株を買う場合は、為替条件ごとに円現金に並ぶ買値上限も確かめる。"
                    ),
                    (
                        "調査に使う調整価格と実際の注文価格を区別し、最近の値幅・流動性を見て安値待ちと買い急ぎのリスクを比べる。"
                        "指値に届いても約定とは限らない。"
                    ),
                    (
                        "国別ETF：円上場でも原資産の為替リスクは残り得る。"
                        "価格と基準価額は立会日・口数を合わせ、差を直ちに割安とみなさない。"
                        "運用費用・売買費用・分配の重複を避け、同じ元手と期限で円現金と条件別の円収益を比べる。"
                    ),
                    "一つの利回りや勝率を一律の買付基準にしない。銘柄の価値評価と、本人の数量・資金配分の判断は分ける。",
                ),
            ),
            StrategyStage(
                id="hold",
                label="保有判断",
                summary="株価が下がっても現金回収・成長・配当が続く事業か、保有中に見直す。",
                status="manual",
                details=(
                    "新しい決算で、売上・利益と現金回収、設備投資、資金調達、配当の原資が想定どおりか確認する。",
                    "株価の下落だけで買い増さず、競争力・顧客・財務の仮説が崩れていないか、今の価格から判断する。",
                    (
                        "国別ETF：指数の構成・利益と株価の釣り合い、同条件での指数との追随差、費用、"
                        "流動性・償還・為替の変化を確認する。国の成長仮説だけで保有を続けず、円現金や代替ETFと比べる。"
                    ),
                ),
            ),
            StrategyStage(
                id="exit",
                label="売却判断",
                summary="価値への到達、事業の仮説の変化、より良い投資機会から保有を見直す。",
                status="manual",
                details=(
                    "価値に近づいた場合も、保有を続ける・現金で待つ・別銘柄に替える場合を、同じ元手と期限で比べる。",
                    "現金創出や競争力の前提が崩れたら、当初の買値や評価期限にとらわれずに見直す。",
                    "口座ごとの税や売買費用・流動性も考慮し、実際に得た損益と事前の条件別見積もりの違いを次の判断に生かす。",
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

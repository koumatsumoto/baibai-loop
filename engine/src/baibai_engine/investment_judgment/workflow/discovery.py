"""経済的な問いから同一時点の銘柄へ辿る。調査の入口であって割安判定ではない。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any

from baibai_engine.investment_judgment.workflow.book_prices import BookPriceComparison
from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.machine_analysis.screening.discovery_contract import REPORTED_CASH_GENERATION

if TYPE_CHECKING:
    from baibai_engine.machine_analysis.screening.discovery_contract import (
        DiscoveryIndexRead,
        DiscoveryRow,
    )


@dataclass(frozen=True, slots=True)
class _Question:
    question: str
    countercase: str


_CAPITAL_EVENT_SCOPE = (
    "資本異動・株式基準補正は保存分のみを数え、0件を未発生とせず、TOBや権利・期日も網羅しない。"
)

_NONPUBLIC_SCOPE = (
    "保存した非公開化関連の指定理由を通常探索と分ける。未観測は非該当を証明せず、"
    "公開買付けの開始・成立・決済は別の一次根拠で確認する。"
)

_LISTING_EXIT_SCOPE = (
    "整理銘柄は東証の保存一覧時点の上場廃止局面。未観測は非該当を示さず、一覧からの消滅も決済を示さない。"
    "廃止・最終売買日、受取額や承継条件は一次資料で確かめる。"
)
_SUCCESSOR_PLAN_SCOPE = (
    "後継上場株への株式移転は保存原本時点の予定条件。未観測の変更・中止を否定せず、成立・承認・旧株数変更を示さない。"
    "通常の事業観測は残し、評価期限を跨ぐ場合は後継株の取り分と不成立時の旧株を別に比較する。"
)

DISCOVERY_QUESTIONS = {
    "earning_power": _Question(
        "この価格に対し、報告利益のうち普通株に持続して残る額は大きいか。",
        "表示される利益利回りは報告利益ベースで、一時損益は未調整。"
        "投資や運転資金の負担と回収を見て、普通株主に残る稼ぎを確かめる。",
    ),
    REPORTED_CASH_GENERATION: _Question(
        "この価格に対し、設備取得後に報告された年次CFは持続し得るか。",
        "同じ年次書類の営業CFから設備取得額を引いた観測。運転資本の一時変動、"
        "税・利息・リース・元本・非支配持分と必要投資を確認し、普通株主に残る額とは断定しない。"
        "連結・単体の座標は別に読む。非継続事業の報告があり売上と報告CFの事業範囲が未確認なら、"
        "対売上比を比較せず、対時価総額比は元の報告CFのまま読む。",
    ),
    "operating_recovery": _Question(
        "回復した営業利益は一時的な反動を超え、普通株の現金を増やすか。",
        "前年の落ち込みの反動・季節性・一時益だけでは、回復が続く根拠にならない。",
    ),
    "reinvestment": _Question(
        "増えた売上は、追加投資や希薄化を差し引いても普通株一株の稼ぎを増やすか。",
        "買収で売上が増えても、買収代金や追加の運転資金まで回収できるとは限らない。",
    ),
    "reported_assets": _Question(
        "開示資料から求めた推計簿価のうち、必要資本などを除いて、いつ、いくら普通株主に還元できるか。",
        "推計簿価は普通株の持分実額でも換金額でもない。資金の拘束、負債、非支配持分と還元手段を確かめ、低いPBRだけで割安としない。",
    ),
    "capital_change": _Question(
        "記録された資本異動や株式基準の変更で、今取得する一株の取り分は変わったか。",
        "記録は上場状態・TOB・分配の確定ではない。新取得者が対象外の可能性もある。",
    ),
    "conditional_event": _Question(
        "非公開化関連・整理指定・後継上場株への予定移転について、取引できる期間と一株の取り分はどう変わるか。",
        "一覧・契約だけで受取額や決済を決めず、非公開化は現金等の受取条件を、"
        "株式移転は受け取る後継株の価値と比率を確かめる。通常の継続事業の割安評価とは分ける。",
    ),
    "input_gap": _Question(
        "入力・価格基準の未確定を一次資料で解けば、価値差を調べられるか。",
        "不足の解消自体に価値はない。経路がなければ調査を打ち切ってよい。",
    ),
    "technical_only": _Question(
        "値動きからだけ見つかった銘柄に、価格と事業の差を調べる根拠はあるか。",
        "財務・成長経路が未判定の場合も含む。反発だけで割安と判断しない。",
    ),
    "outside_display": _Question(
        "発行時の索引で経済仮説が立っていない会社に、割安と考える別の根拠はあるか。",
        "入力不足の会社も含み得る。仮説が立っていないだけでは、割安とも投資対象外とも判断できない。",
    ),
    "no_coordinate": _Question(
        "採用可能な財務・価格座標がない会社に、別の権利や資産から解ける問いはあるか。",
        "座標なしは会社の価値なしではない。資料の欠落・赤字・基準不一致の理由を区別する。",
    ),
    "universe": _Question(
        "記録されていない経路も含め、当時の対象会社から独立に照合できるか。",
        "母集団に含まれるだけでは、株価・権利・価値・執行可能性は確認できない。",
    ),
}


@dataclass(frozen=True, slots=True)
class PriceCoordinateMinimum:
    path: str
    variant: str
    group: str
    value: float

    def __post_init__(self) -> None:
        if not all((self.path, self.variant, self.group)) or not isfinite(self.value):
            raise ValueError(
                "a recorded price coordinate and a finite comparison value are required"
            )

    def compare(self, row: DiscoveryRow) -> str:
        matches = [
            c.get("price_value")
            for c in row["coordinates"]
            if (c.get("path_id"), c.get("variant"), c.get("price_group"))
            == (self.path, self.variant, self.group)
        ]
        if len(matches) != 1:
            return "not_comparable"
        value = matches[0]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
            return "not_comparable"
        return "at_or_above" if value >= self.value else "below"

    def args(self) -> list[str]:
        return ["--price-coordinate-min", self.path, self.variant, self.group, str(self.value)]


def discovery_context(
    data: DiscoveryIndexRead,
    *,
    request: ResearchRequest,
    as_of: date,
    known_at: datetime,
    path: Path,
    db_path: Path | None,
    question: str | None,
    page: int,
    comparisons: tuple[str, ...] | None,
    minimum: PriceCoordinateMinimum | None,
    book_prices: BookPriceComparison | None = None,
    comparison_tickers: tuple[str, ...] = (),
    all_rows: bool = False,
) -> dict[str, Any]:
    if question is not None and question not in DISCOVERY_QUESTIONS:
        raise ValueError("unknown discovery question")
    result: dict[str, Any] = {
        "schema_version": 4,
        "request": request.model_dump(mode="json"),
        "research_as_of": as_of.isoformat(),
        "input_known_at": known_at.isoformat(),
        "generation_id": data.generation_id,
        "screening_selection_id": data.selection_id,
    }
    if data.status == "no_publication":
        return {
            **result,
            "status": "inputs_required",
            "missing_inputs": [{"code": "no_model_publication"}],
        }
    assert data.selection_id is not None
    result["generation_as_of"] = data.as_of.isoformat() if data.as_of else None
    result["evaluated_at"] = data.evaluation_time.isoformat() if data.evaluation_time else None
    result["published_at"] = data.published_at.isoformat() if data.published_at else None
    if data.status == "noncurrent_index":
        return {
            **result,
            "status": "inputs_required",
            "missing_inputs": [{"code": "current_discovery_index_required"}],
            "meaning": "現行形式の索引がない。候補ゼロではなく、探索には現行索引の発行が必要。",
        }
    base = [
        "investment-judgment",
        "selection-context",
        "--scope",
        request.scope,
        "--request",
        request.text,
        "--screening-selection-id",
        data.selection_id,
        "--research-asof",
        as_of.isoformat(),
        "--known-at",
        known_at.isoformat(),
        "--runs-path",
        str(path),
    ]
    for ticker in request.requested_tickers:
        base.extend(["--ticker", ticker])
    for ticker in comparison_tickers:
        base.extend(["--compare-ticker", ticker])
    if db_path is not None:
        base.extend(["--db", str(db_path)])
    result["repeat_command_args"] = base
    if comparisons is not None:
        # 索引にない明示銘柄も、元の世代のモデルの有無とは分けて照合する。
        requested = set(comparisons)
        by_ticker = {row["ticker"]: row for row in data.rows if row["ticker"] in requested}
        rows = [by_ticker[t] for t in comparisons if t in by_ticker]
        basis = "発行時の索引行と同じ世代の個社モデル。旧カードを再構成しない。"
        if any(row["capital_action"] is not None for row in rows):
            basis += _CAPITAL_EVENT_SCOPE
        if any(row.get("nonpublic_event") is not None for row in rows):
            basis += _NONPUBLIC_SCOPE
        if any(row.get("listing_exit_designation") is not None for row in rows):
            basis += _LISTING_EXIT_SCOPE
        if any(row.get("listed_successor_plan") is not None for row in rows):
            basis += _SUCCESSOR_PLAN_SCOPE
        return {
            **result,
            "status": "ready",
            "discovery": {
                "view": "explicit_evidence",
                "basis": basis,
                "rows": rows,
                "outside_universe": sorted(requested.difference(data.universe_tickers)),
            },
        }
    return {
        **result,
        "status": "ready",
        "discovery": _explore(
            data.rows,
            data.universe_tickers,
            question=question,
            page=page,
            all_rows=all_rows,
            minimum=minimum,
            book_prices=book_prices,
        ),
    }


def _members(row: DiscoveryRow) -> set[str]:
    # Preserve the whole universe and explicit comparisons. A source-backed
    # nonpublic event or listing exit is a separate question, not a continuing-hold thesis.
    if row.get("nonpublic_event") is not None or row.get("listing_exit_designation") is not None:
        return {"universe", "conditional_event"}
    routes = row["matched_paths"]
    financial, growth = set(routes["financial"]), set(routes["growth"])
    result = {"universe"}
    # A planned listed successor changes a holding hypothesis, not the old issuer's facts.
    if row.get("listed_successor_plan") is not None:
        result.add("conditional_event")
    if financial & {"earning_power", "capital_productivity"} or "profit_growth" in growth:
        result.add("earning_power")
    if REPORTED_CASH_GENERATION in financial:
        result.add(REPORTED_CASH_GENERATION)
    if "operating_recovery" in financial or "operating_recovery" in growth:
        result.add("operating_recovery")
    if row["technical_state"] == "matched" and not (financial or growth):
        result.add("technical_only")
    if "business_expansion" in financial:
        result.add("reinvestment")
    book = row["book_equity"]
    amount = book.get("amount_yen") if book is not None else None
    if isinstance(amount, (int, float)) and not isinstance(amount, bool) and isfinite(amount):
        result.add("reported_assets")
    activity = row["capital_action"]
    if activity is not None and any(
        n is not None and n > 0
        for n in (activity["observations"], activity["share_basis_adjustments"])
    ):
        result.add("capital_change")
    price_observed = row["price_ready"] and row["price"] is not None
    if (
        row["missing"]
        or row["financial_state"] == "input_unresolved"
        or row["technical_state"] == "unavailable"
        or not price_observed
    ):
        result.add("input_gap")
    if not row["coordinates"]:
        result.add("no_coordinate")
    if row["screening_lane"] == "no_current_hypothesis":
        result.add("outside_display")
    return result


def _explore(
    rows: Sequence[DiscoveryRow],
    universe: Sequence[str],
    *,
    question: str | None,
    page: int,
    minimum: PriceCoordinateMinimum | None = None,
    book_prices: BookPriceComparison | None = None,
    all_rows: bool = False,
) -> dict[str, Any]:
    # 会社が複数の問いに関わる。重なる根拠を票・優先度や予算へ変換しない。
    counts: Counter[str] = Counter()
    eligible: list[DiscoveryRow] = []
    for row in rows:
        keys = _members(row)
        counts.update(keys)
        if question in keys:
            eligible.append(row)
    coverage = {
        "universe_count": len(universe),
        "indexed_rows": len(rows),
        "without_stock_models": sum(not row["models_recorded"] for row in rows),
        "outside_saved_lanes": counts["outside_display"],
        "capital_event_scope": _CAPITAL_EVENT_SCOPE,
        "nonpublic_event_scope": _NONPUBLIC_SCOPE,
        **(
            {"listing_exit_designation_scope": _LISTING_EXIT_SCOPE}
            if any(row.get("listing_exit_designation") is not None for row in rows)
            else {}
        ),
        **(
            {"listed_successor_plan_scope": _SUCCESSOR_PLAN_SCOPE}
            if any(row.get("listed_successor_plan") is not None for row in rows)
            else {}
        ),
        "account_scope": "保有と単元で除外しない。保有・資金・注文可否は未確認。",
    }
    if question is None:
        return {
            "view": "choose_economic_question",
            "coverage": coverage,
            "meaning": "複数の問いに同じ会社を含む。問いから比較へ。件数は割安認定でない。",
            "questions": [
                {
                    "key": key,
                    "question": content.question,
                    "countercase": content.countercase,
                    "company_count": counts[key],
                    "append_args": ["--discovery-question", key],
                    **(
                        {"optional_comparison": "--reported-pbr-max <倍率>"}
                        if key == "reported_assets"
                        else {}
                    ),
                }
                for key, content in DISCOVERY_QUESTIONS.items()
            ],
        }
    content = DISCOVERY_QUESTIONS[question]
    args = ["--discovery-question", question]
    comparison: dict[str, Any] = {}
    if minimum is not None:
        states: Counter[str] = Counter()
        matched = []
        for row in eligible:
            state = minimum.compare(row)
            states[state] += 1
            if state == "at_or_above":
                matched.append(row)
        args.extend(minimum.args())
        comparison["coordinate_comparison"] = {
            "within_question": len(eligible),
            "at_or_above": states["at_or_above"],
            "below": states["below"],
            "not_comparable": states["not_comparable"],
            "specified_args": minimum.args(),
            "meaning": "同じ価格座標だけを比べる資料照会。要求利回り・投資適格性ではない。",
        }
        eligible = matched
    if book_prices is not None:
        observed = [r for r in eligible if r["ticker"] in book_prices.prices]
        selected = [
            r for r in observed if book_prices.prices[r["ticker"]].value <= book_prices.maximum
        ]
        args.extend(["--reported-pbr-max", str(book_prices.maximum)])
        book_signs = Counter(
            book_prices.nonpositive_books[r["ticker"]]
            for r in eligible
            if r["ticker"] in book_prices.nonpositive_books
        )
        book_exclusions = (
            f"比較外のうち、推計簿価が負の会社は{book_signs['negative']}社、"
            f"ゼロの会社は{book_signs['zero']}社。"
            if book_signs
            else ""
        )
        comparison["reported_book_comparison"] = {
            "maximum": book_prices.maximum,
            "within_question": len(eligible),
            "outside_question": len(universe) - len(eligible),
            "at_or_below": len(selected),
            "above": len(observed) - len(selected),
            "unavailable": len(eligible) - len(observed),
            "meaning": (
                "保存した会社財務のPBR。分母は推計簿価で、算出法は各行のbook_methodに示す。"
                "比較先は上限で絞る前の全普通株または同一33業種から自己を除く。"
                "中央値は各社等重みで指数の加重PBRではない。同一株価日のうち、same_book_basisは"
                "簿価の期末・算出法・連単・会計基準まで一致する他社だけ。赤字を除かず、"
                "銘柄の事業や資産の回収率・原価・株主への配分、売買時期が等しいことは意味しない。"
                + book_exclusions
            ),
        }
        eligible = selected
    result_page = _page(eligible, args, page, all_rows=all_rows)
    if book_prices is not None:
        for item in result_page["rows"]:
            item["book_price_comparison"] = book_prices.detail(item["ticker"])
    return {
        "view": "companies_for_question",
        "coverage": coverage,
        "key": question,
        "question": content.question,
        "countercase": content.countercase,
        "order": "銘柄コード順の閲覧用。先頭・所属経路の数・相対騰落を魅力度にしない。",
        **comparison,
        **result_page,
    }


def _page(
    rows: list[DiscoveryRow], args: list[str], number: int, *, all_rows: bool = False
) -> dict[str, Any]:
    page_size = 24  # 転送単位。調査予算ではない。
    start = number * page_size
    ordered = sorted(rows, key=lambda row: row["ticker"])
    return {
        "total": len(ordered),
        "page": number,
        "next_args": [*args, "--screening-page", str(number + 1)]
        if not all_rows and start + page_size < len(ordered)
        else None,
        "rows": [
            {
                "ticker": row["ticker"],
                "observations": row,
                "detail_args": ["--compare-ticker", row["ticker"]],
            }
            for row in (ordered if all_rows else ordered[start : start + page_size])
        ],
    }

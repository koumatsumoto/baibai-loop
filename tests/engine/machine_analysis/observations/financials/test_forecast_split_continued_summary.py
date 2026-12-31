"""Observed Japanese split-EPS disclosures with a continued summary cover."""

from datetime import UTC, date, datetime

import pytest

from baibai_engine.machine_analysis.observations.financials.forecast_pdf import (
    ForecastPdfEvidence,
    extract_forecast_pages,
)

FISCAL_6 = "2027年6月期"
FISCAL_3 = "2027年3月期"
YEN_HEADER = (
    "売上高 営業利益 経常利益 {} 1株当たり当期純利益\n百万円 % 百万円 % 百万円 % 百万円 % 円 銭\n"
)
PARENT_PROFIT = "親会社株主に帰属する当期純利益"


def cover(ticker: str, published: str, basis: str) -> str:
    return f"決算短信〔日本基準〕({basis})\n{published}\nコード番号 {ticker}\n百万円未満切捨て\n"


def evidence(ticker: str, disclosure: str) -> ForecastPdfEvidence:
    return ForecastPdfEvidence(
        ticker=ticker,
        disclosure_number=disclosure,
        source_url=f"https://www2.jpx.co.jp/disc/{ticker}0/1401{disclosure}.pdf",
        source_sha256="1" * 64,
        bundle_id="fixture",
        resource_name=f"forecast:{disclosure}",
        received_at=datetime(2026, 12, 27, tzinfo=UTC),
    )


# 7500 2026-11-10 1Q: 非連結予想表は第1頁、配当とEPSの分割前比較は第2頁。
NISHIKAWA = [
    cover("7500", "2026年11月10日", "非連結")
    + "3.2027年6月期の業績予想(2026年7月1日～2027年6月30日)\n"
    + YEN_HEADER.format("当期純利益")
    + "通期 41,000 △9.3 4,000 △9.8 4,200 △10.9 2,900 △11.9 85.54\n"
    + "2027年6月期の通期の業績予想における1株当たり当期純利益につきましては、"
    "株式分割の影響を考慮しております。",
    (
        "(株式分割後の配当および業績予想について)\n"
        "2027年1月1日を効力発生日として、普通株式1株につき10株の割合で株式分割を実施する予定です。\n"
        "株式分割を考慮しない場合の2027年6月期の配当予想および業績予想は以下の通りであります。\n"
        "2027年6月期の配当予想 1株当たり配当金 期末 350円00銭\n"
        "2027年6月期の業績予想 1株当たり当期純利益 855円40銭\n"
    ),
]


def interim_summary(
    ticker: str, published: str, plan: str, row: str, shares: str, note: str
) -> list[str]:
    return [
        cover(ticker, published, "連結") + plan,
        "(%表示は、対前期増減率)\n"
        + YEN_HEADER.format(PARENT_PROFIT)
        + row
        + "\n"
        + shares
        + "3.2027年3月期の連結業績予想(2026年4月1日～2027年3月31日)\n"
        + note
        + "\n※ 注記事項\n",
    ]


WILLTEC_PLAN = (
    "2026年12月31日を基準日、2027年1月1日を効力発生日として、"
    "普通株式1株につき2株の割合で株式分割を行うことを決議いたしました。"
)
# 7087 2026-11-11: EPSの通期表と普通株数・同年度見出しが第2頁抽出順に連続。
WILLTEC = interim_summary(
    "7087",
    "2026年11月11日",
    WILLTEC_PLAN,
    "通期 47,740 3.9 1,350 1.5 1,420 △3.0 923 2.8 71.42",
    "① 期末発行済株式数(自己株式を含む) 2027年3月期中間期 6,489,500株 2026年3月期 6,477,200株\n"
    "② 期末自己株式数 2027年3月期中間期 137,873株 2026年3月期 153,773株\n"
    "③ 期中平均株式数(中間期) 2027年3月期中間期 6,336,585株 2026年3月期中間期 6,367,795株\n",
    WILLTEC_PLAN
    + "2027年3月期の1株当たり当期純利益については、当該株式分割を考慮した金額を記載しております。"
    "なお、当該株式分割を考慮しない場合の2027年3月期の1株当たり当期純利益は142円83銭となります。",
)

# 9104 2026-11-09: 第1頁の分割を第2頁の通期EPSが参照。前回の予想EPSではなく当該資料の明示額。
MOL_PLAN = "2027年1月1日を効力発生日として、普通株式1株につき3株の割合で株式分割を行う予定です。"
MOL = interim_summary(
    "9104",
    "2026年11月9日",
    MOL_PLAN,
    "通期 2,370,000 29.9 151,000 18.9 295,000 67.8 300,000 40.7 292.28",
    "① 期末発行済株式数(自己株式を含む) 2027年3月期中間期 363,052,227株 2026年3月期 363,001,827株\n"
    "② 期末自己株式数 2027年3月期中間期 19,175,013株 2026年3月期 19,406,531株\n"
    "③ 期中平均株式数(中間期) 2027年3月期中間期 343,673,685株 2026年3月期中間期 344,584,259株\n",
    "2027年3月期の連結業績予想における1株当たり当期純利益については、前述の株式分割が行われたと仮定し、"
    "算出しています。なお、当該株式分割を考慮しない場合の1株当たり当期純利益は、876.83円となります。",
)


# 6490 2026-11-12: 同じ連結通期表で、確定分割を「付で」「行います」と明示。
PILLAR_PLAN = "2027年1月1日付で普通株式1株につき3株の割合で株式分割を行います。"
PILLAR = interim_summary(
    "6490",
    "2026年11月12日",
    PILLAR_PLAN + "分割前の年間配当金は287円00銭となります。",
    "通期 90,000 51.3 23,500 94.1 23,500 81.5 16,400 83.4 239.05",
    "① 期末発行済株式数(自己株式を含む) 2027年3月期中間期 25,042,406株 2026年3月期 25,042,406株\n"
    "② 期末自己株式数 2027年3月期中間期 2,174,379株 2026年3月期 2,181,018株\n"
    "③ 期中平均株式数(中間期) 2027年3月期中間期 22,864,221株 2026年3月期中間期 23,175,298株\n",
    PILLAR_PLAN
    + "2027年3月期の連結業績予想における1株当たり当期純利益については、当該株式分割の影響を"
    "考慮しています。当該株式分割を考慮しない場合の1株当たり当期純利益は、717円16銭となります。",
)


@pytest.mark.parametrize(
    ("ticker", "disclosure", "pages", "end", "basis", "before", "after", "units", "profit"),
    [
        (
            "7500",
            "20261107568328",
            NISHIKAWA,
            date(2027, 6, 30),
            "nonconsolidated",
            855.40,
            85.54,
            10,
            2900,
        ),
        (
            "7087",
            "20261111573784",
            WILLTEC,
            date(2027, 3, 31),
            "consolidated",
            142.83,
            71.42,
            2,
            923,
        ),
        (
            "9104",
            "20261102562344",
            MOL,
            date(2027, 3, 31),
            "consolidated",
            876.83,
            292.28,
            3,
            300000,
        ),
        (
            "6490",
            "20261109569770",
            PILLAR,
            date(2027, 3, 31),
            "consolidated",
            717.16,
            239.05,
            3,
            16400,
        ),
    ],
)
def test_continued_summary_announced_eps_pair(
    ticker, disclosure, pages, end, basis, before, after, units, profit
):
    got = extract_forecast_pages(evidence(ticker, disclosure), pages)
    assert got.kind == "point"
    assert got.reason is None
    assert got.evidence_page == 2
    assert got.period_end == end
    assert got.statement_basis == basis
    assert got.bounds[-1].lower == after
    assert got.bounds[-2].lower == profit
    assert got.eps_split_basis is not None
    assert got.eps_split_basis.model_dump() == {
        "before_eps_yen": before,
        "after_eps_yen": after,
        "effective_on": date(2027, 1, 1),
        "before_units": 1,
        "after_units": units,
    }


@pytest.mark.parametrize(
    ("ticker", "disclosure", "pages"),
    [
        # 7500: 配当だけ残っても分割前EPSではない。
        (
            "7500",
            "20261107568328",
            [NISHIKAWA[0], NISHIKAWA[1].split("2027年6月期の業績予想 1株")[0]],
        ),
        ("7500", "20261107568328", [NISHIKAWA[0], NISHIKAWA[1].replace("855円40銭", "350円00銭")]),
        # 7087: 同一年度の見出し・表の結合と契約を守る。
        (
            "7087",
            "20261111573784",
            [WILLTEC[0], WILLTEC[1].replace("場合の2027年3月期", "場合の2026年3月期")],
        ),
        (
            "7087",
            "20261111573784",
            [WILLTEC[0], WILLTEC[1].replace("③ 期中平均株式数", "別表 期中平均株式数")],
        ),
        # 7087: 同じ効力日に異なる分割比率が明記された場合は単位を確定しない。
        ("7087", "20261111573784", [WILLTEC[0].replace("2株", "3株"), WILLTEC[1]]),
        # 9104: 直近の改定予想の旧額や別の分割で代用しない。
        ("9104", "20261102562344", [MOL[0], MOL[1].replace("876.83円", "872.68円")]),
        ("9104", "20261102562344", [MOL[0] + MOL_PLAN, MOL[1]]),
        ("9104", "20261102562344", [MOL[0]]),
        # 6490: 前EPSが配当額にすり替わる文面は予想利益の分母ではない。
        ("6490", "20261109569770", [PILLAR[0], PILLAR[1].replace("717円16銭", "287円00銭")]),
        # 2820: 分割後148.34円だけで、分割前額を暗黙補完しない。
        (
            "2820",
            "20261019553110",
            [
                cover("2820", "2026年11月11日", "非連結")
                + "3.2027年6月期の業績予想(2026年7月1日～2027年6月30日)\n"
                + YEN_HEADER.format("当期純利益")
                + "通期 26,500 14.0 3,180 20.0 3,180 19.0 2,067 7.5 148.34\n"
                + WILLTEC_PLAN
                + "2027年6月期の1株当たり当期純利益については、当該株式分割の影響を考慮した金額を記載しております。",
                "※ 注記事項\n",
            ],
        ),
    ],
)
def test_missing_or_unbound_split_pair_is_not_inferred(ticker, disclosure, pages):
    result = extract_forecast_pages(evidence(ticker, disclosure), pages)
    assert result.eps_split_basis is None
    assert result.kind is None


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (NISHIKAWA[0].replace("85.54", "8,5.54"), NISHIKAWA[1]),
        (NISHIKAWA[0], NISHIKAWA[1].replace("855円40銭", "8,55円40銭")),
        (NISHIKAWA[0].replace("△9.3", "△9,3"), NISHIKAWA[1]),
    ],
)
def test_continued_summary_invalid_grouping_cannot_prove_share_units(first, second):
    # Derived anomalies in the existing issuer-text excerpt; not an actual corrupted PDF.
    got = extract_forecast_pages(evidence("7500", "20261107568328"), [first, second])
    assert got.kind is None
    assert got.eps_split_basis is None

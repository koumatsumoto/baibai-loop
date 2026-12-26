"""Synthetic JGAAP Q1 display rows, not an actual disclosure or receipt."""

from datetime import UTC, date, datetime

from baibai_engine.machine_analysis.observations.financials.quarterly_balance_pdf import (
    QuarterlyBalanceEvidence,
)

URL = "https://www2.jpx.co.jp/disc/12340/140120260810512345.pdf"
RESOURCE = "pdf:20260810512345"
STAMP = datetime(2026, 8, 11, 0, 1, tzinfo=UTC)
CUTOFF = datetime(2026, 8, 11, 0, 2, tzinfo=UTC)
AS_OF = date(2026, 8, 11)


def quarterly_balance_base() -> QuarterlyBalanceEvidence:
    return QuarterlyBalanceEvidence(
        ticker="1234",
        disclosure_number="20260810512345",
        source_url=URL,
        source_sha256="a" * 64,
        bundle_id="synthetic",
        resource_name=RESOURCE,
        received_at=STAMP,
        known_at=CUTOFF,
        as_of=AS_OF,
    )


def quarterly_balance_pages(
    *, consolidated: bool = True, thousand: bool = False, single_page: bool = False
) -> list[str]:
    scope = "連結" if consolidated else "非連結"
    prefix = "連結" if consolidated else ""
    prior_role = "前連結会計年度" if consolidated else "前事業年度"
    issuer = "架空企業株式会社(1234) 2027年3月期 第1四半期決算短信"
    headline = (
        f"2027年3月期 第1四半期決算短信〔日本基準〕({scope})\n"
        "2026年8月10日\nコード番号 1234 URL https://example.test\n"
        "(百万円未満切捨て)\n"
        f"1.2027年3月期第1四半期の{prefix}業績(2026年4月1日～2026年6月30日)\n"
        "総資産 純資産 自己資本比率\n百万円 百万円 %\n"
        "2027年3月期第1四半期 1,200 700 58.3\n2026年3月期 1,300 800 61.5"
    )
    frame = (
        f"(単位:{'千円' if thousand else '百万円'})\n{prior_role}\n(2026年3月31日)\n"
        f"当第1四半期{prefix}会計期間\n(2026年6月30日)\n"
    )
    scale = 1000 if thousand else 1

    def row(label: str, prior: int, current: int) -> str:
        return f"{label} {prior * scale:,} {current * scale:,}\n"

    assets = (
        "資産の部\n流動資産\n"
        + row("現金及び預金", 620, 500)
        + row("現金及び現金同等物", 590, 480)
        + row("流動資産合計", 800, 700)
        + "固定資産\n有形固定資産\n"
        + row("リース資産（純額）", 80, 85)
        + "投資その他の資産\n"
        + row("投資有価証券", 50, 60)
        + row("固定資産合計", 500, 500)
        + row("資産合計", 1300, 1200)
    )
    debt = (
        "負債の部\n流動負債\n"
        + row("短期借入金", 30, 40)
        + row("1年内返済予定の長期借入金", 20, 25)
        + row("リース債務", 10, 12)
        + row("流動負債合計", 200, 210)
        + "固定負債\n"
        + row("長期借入金", 100, 90)
        + row("リース債務", 40, 36)
        + row("固定負債合計", 300, 290)
        + "純資産の部\n株主資本\n"
        + (row("非支配株主持分", 10, 8) if consolidated else "")
        + row("純資産合計", 800, 700)
        + row("負債純資産合計", 1300, 1200)
    )
    title = f"(1) 四半期{prefix}貸借対照表\n"
    if single_page:
        return [headline, frame + assets + debt + title + issuer]
    return [headline, frame + assets + title + issuer, frame + debt + issuer]

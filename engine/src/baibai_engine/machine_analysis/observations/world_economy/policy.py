"""Observed policy facts, separate from company exposures and investment judgment."""

from __future__ import annotations

import re
from datetime import date
from typing import Literal

from baibai_engine.data_collection.providers.world_policy_documents import (
    NIST_CHIPS,
    PIB_AUTO,
    POLICY_DOCUMENTS,
    USTR,
    read_policy_document,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    WorldPolicyEvent,
    WorldPolicyFact,
    WorldReceipt,
)

_NUMBER = r"([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)"


def _amount(text: str, pattern: str) -> float:
    values = re.findall(pattern, text)
    if len(values) != 1:
        raise ValueError(f"curated policy fact missing or ambiguous: {pattern}")
    return float(values[0].replace(",", ""))


def _section(text: str, start: str, end: str) -> str:
    if text.count(start) != 1 or text.count(end) != 1:
        raise ValueError("USTR country section missing or ambiguous")
    _, _, rest = text.partition(start)
    section, separator, _ = rest.partition(end)
    if not separator:
        raise ValueError("USTR country section order differs")
    return section


def _ustr(text: str, receipt: WorldReceipt) -> WorldPolicyEvent:
    # The transit exception ends July 28, not the Section 301 action itself.
    date_scope = (
        "on or after 12:01 a.m. eastern time on July 24, 2026",
        (
            "goods loaded onto a vessel at the port of loading and in transit on the final mode "
            "of transit before 12:01 a.m. eastern time on July 24, 2026, and entered for "
            "consumption or withdrawn from warehouse for consumption before 12:01 a.m. eastern "
            "time on July 28, 2026, shall not be subject to such additional duty"
        ),
        "each of 60 investigations",
        "products that are entered for consumption, or withdrawn from warehouse for consumption",
    )
    if not all(marker in text for marker in date_scope):
        raise ValueError("USTR effective date or transit exemption differs")
    india = _amount(
        _section(
            text, "24. India: Determination of Action", "25. Indonesia: Determination of Action"
        ),
        rf"determined to impose {_NUMBER} percent tariffs on products of India, except as "
        r"provided in Annex I and Annex II, Part A",
    )
    indonesia = _amount(
        _section(
            text, "25. Indonesia: Determination of Action", "26. Iraq: Determination of Action"
        ),
        rf"determined to impose {_NUMBER} percent tariffs on products of Indonesia, "
        r"except as provided in Annex I and Annex II, Parts A and L",
    )
    vietnam = _amount(
        _section(
            text,
            "60. Vietnam: Determination of Action",
            "III. USTR Responses to Significant Comments",
        ),
        rf"determined to impose {_NUMBER} percent tariffs on products of Vietnam, "
        r"except as provided in Annex I and Annex II, Part A, of this Notice",
    )
    china = _amount(
        _section(
            text,
            "12. China, People's Republic of: Determination of Action",
            "13. Colombia: Determination of Action",
        ),
        rf"determined to impose {_NUMBER} percent tariffs on products of China, "
        r"except as provided in Annex I and Annex II, Part A, of this Notice",
    )
    cambodia = _amount(
        _section(
            text, "9. Cambodia: Determination of Action", "10. Canada: Determination of Action"
        ),
        rf"determined to impose {_NUMBER} percent tariffs on products of Cambodia, "
        r"except as provided in Annex I and Annex II, Parts A and F, of this Notice",
    )
    japan_text = _section(
        text, "28. Japan: Determination of Action", "29. Jordan: Determination of Action"
    )
    japan = _amount(
        japan_text,
        rf"determined to impose {_NUMBER} percent tariffs net of MFN on products of Japan, "
        r"except as provided in Annex I and Annex II, Part A",
    )
    # Read the operative country's rule, not the summary/proposed rate.
    threshold = f"{japan:g} percent"
    if not all(
        marker in japan_text
        for marker in (
            f"MFN tariff is less than {threshold}",
            f"Section 301 tariff shall be {threshold}",
            f"MFN tariff is greater than or equal to {threshold}",
            "Section 301 tariff applied shall be zero",
        )
    ):
        raise ValueError("USTR Japan MFN interaction is not established")
    return WorldPolicyEvent(
        event_id=USTR,
        area_id="US",
        title="米国301条・強制労働輸入禁止に関する追加関税",
        status="effective",
        published_on=POLICY_DOCUMENTS[USTR].published_on,
        effective_from=date(2026, 7, 24),
        sector="貿易・製造業",
        scope=(
            "公示時の制度。60経済圏の該当原産品の米国消費向け通関に適用。"
            "インド・インドネシア・ベトナム・中国・カンボジアは追加従価税率、"
            "日本はMFNとの合算閾値であり、MFNが閾値以上なら301条分はゼロ。"
            "附属書I・IIの品目等は例外（インド・日本・ベトナム・中国はII A、"
            "インドネシアはII A・L、カンボジアはII A・F）。"
            "7月24日午前0時01分（米東部）前に積出港で船積みされ最終輸送中であり、"
            "7月28日同時刻前に消費向け通関した貨物は除外。"
            "7月28日はこの経過措置の期限で制度の失効日ではない。"
            "公示後の改定・個別HS・原産地・輸入時点・徴収額は別途確認。"
        ),
        facts=(
            WorldPolicyFact(
                label="インド原産品の追加制度税率（例外あり）",
                value=india,
                unit="%",
                meaning="statutory_rate",
            ),
            WorldPolicyFact(
                label="インドネシア原産品の追加制度税率（例外あり）",
                value=indonesia,
                unit="%",
                meaning="statutory_rate",
            ),
            WorldPolicyFact(
                label="日本原産品のMFN＋301条合算閾値（例外あり）",
                value=japan,
                unit="%",
                meaning="statutory_rate",
            ),
            WorldPolicyFact(
                label="ベトナム原産品の追加制度税率（例外あり）",
                value=vietnam,
                unit="%",
                meaning="statutory_rate",
            ),
            WorldPolicyFact(
                label="中国原産品の追加制度税率（例外あり）",
                value=china,
                unit="%",
                meaning="statutory_rate",
            ),
            WorldPolicyFact(
                label="カンボジア原産品の追加制度税率（例外あり）",
                value=cambodia,
                unit="%",
                meaning="statutory_rate",
            ),
        ),
        receipt=receipt,
        next_research=(
            "NIKEのFY2026 10-KとFY2027 2Q 10-Qで、製造国別数量と米国売上は"
            "異なる分母として扱い、関税と供給網施策の原価改善をどう切り分けるか。"
            "米国向け原産地・品目・関税支払・値引き・在庫回転後の普通株主現金を確認する。"
        ),
    )


def _pib(text: str, receipt: WorldReceipt) -> WorldPolicyEvent:
    # Preserve the publisher's units: crore is 10 million rupees. Applicant-
    # reported investment is neither government paid incentive nor its target.
    if not all(
        marker in text
        for marker in (
            "25th November 2026",
            "30th September 2026",
            "FY 2026–27",
            "FY 2019–20",
            (
                "minimum Domestic Value Addition (DVA) of 50% for eligible products "
                "to qualify for incentives"
            ),
        )
    ):
        raise ValueError("PLI-Auto reporting period or qualification differs")
    amounts: tuple[tuple[str, str, Literal["approved", "paid", "actual", "target"]], ...] = (
        ("認可予算総額", rf"approved budgetary outlay of ₹{_NUMBER} crore", "approved"),
        (
            "2026–27年度支払済（11月25日）",
            rf"disbursements under the scheme reached ₹{_NUMBER} crore",
            "paid",
        ),
        (
            "制度開始以降の累積支払済（11月25日）",
            rf"inception has reached ₹{_NUMBER} crore",
            "paid",
        ),
        (
            "認可事業者の報告累積投資（9月30日）",
            rf"reported cumulative investments of ₹{_NUMBER} crore",
            "actual",
        ),
        ("投資目標", rf"targeted investment of ₹{_NUMBER} crore", "target"),
        ("FY2019–20基準の追加売上実績", rf"incremental sales of ₹{_NUMBER} crore", "actual"),
    )
    # The literal tuple fixes meaning independently of the reported magnitudes.
    facts = tuple(
        WorldPolicyFact(
            label=label, value=_amount(text, pattern), unit="INR crore", meaning=meaning
        )
        for label, pattern, meaning in amounts
    )
    return WorldPolicyEvent(
        event_id=PIB_AUTO,
        area_id="IN",
        title="インド自動車・部品PLI制度の実施実績",
        status="implementation_reported",
        published_on=POLICY_DOCUMENTS[PIB_AUTO].published_on,
        sector="自動車・部品",
        scope=(
            "重工業省の11月25日付公表。先進自動車技術製品の適格要件は国内付加価値50%以上。"
            "予算・支払・認可事業者の報告投資・投資目標・追加売上の内訳は別の量。"
            "年度支払は累積支払に含まれ、合算しない。1 crore＝1,000万ルピー。"
            "企業への適格判定、実交付、受注、回収、維持設備投資後の現金は別途確認。"
        ),
        facts=facts,
        receipt=receipt,
    )


def _nist(text: str, receipt: WorldReceipt) -> WorldPolicyEvent:
    amount = _amount(
        text,
        r"announced the signing of a final R&D award under the CHIPS and Science Act of up to \$"
        + _NUMBER
        + r" million",
    )
    if "U.S. Photonics Technology Center" not in text:
        raise ValueError("NIST award purpose differs")
    return WorldPolicyEvent(
        event_id=NIST_CHIPS,
        area_id="US",
        title="CHIPS・GlobalFoundries光技術研究開発の最終交付契約",
        status="announced",
        published_on=POLICY_DOCUMENTS[NIST_CHIPS].published_on,
        sector="半導体・光技術",
        scope=(
            "米商務省が最終交付契約の締結を公表。米国内の光技術研究開発拠点に対する"
            "契約上限であり、実支払額、量産、企業の売上や設備投資実績ではない。"
        ),
        facts=(
            WorldPolicyFact(
                label="研究開発交付契約の上限",
                value=amount,
                unit="USD million",
                meaning="upper_limit",
            ),
        ),
        receipt=receipt,
    )


def parse_policy_document(document: SourceDocument) -> tuple[WorldPolicyEvent, ...]:
    """Project one explicitly retained original; no fallback to hand-filled facts."""
    definition = POLICY_DOCUMENTS.get(document.source_id)
    if (
        definition is None
        or document.source_url != definition.url
        or document.request_key != definition.published_on.isoformat()
        or document.content_type != "text/html"
        or document.metadata.get("edition") != definition.edition
        or document.fetched_at.utcoffset() is None
        or document.fetched_at.date() < definition.published_on
    ):
        raise ValueError("curated policy document receipt identity differs")
    publication = read_policy_document(definition, document.payload)
    receipt = WorldReceipt.from_document(
        document, released_at=publication.released_at, edition=definition.edition
    )
    # Dispatch only after exact source identity and native publication are checked.
    parser = {USTR: _ustr, PIB_AUTO: _pib, NIST_CHIPS: _nist}[document.source_id]
    return (parser(publication.text, receipt),)

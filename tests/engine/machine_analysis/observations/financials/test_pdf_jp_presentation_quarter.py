"""3166の固定原本で観測した構造と百万円表示額を、架空の発行者で再現する。

2026-08-05 Q1 SHA 0e8f5aff45e289bc518627dd108394d94e9afcb3a0aa988d8246f0f037b40cc1.
2026-11-05 H1 SHA aa8a7bb903a094937b7c0cb2c99dcbcfadcbbc5e6b3fcbc0245d2b406ea9f558.
これは取得証跡・実際の受領時刻ではなく比較ownerのテスト入力。
"""

from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from baibai_engine.machine_analysis.generation.financial_models import (
    generate_financial_and_price_models,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.models.company_growth.reading import CompanyGrowthReader
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.pdf_selection import (
    select_pdf_financials,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statements import (
    PdfStatement,
    extract_pages,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.screening.policies.financial_growth import read_growth_discovery

TICKER = "9127"
ASOF = date(2026, 12, 27)


def presentation_pages(*, interim):
    fiscal = "2027年3月期"
    prior = "2026年3月期"
    role = "中間期" if interim else "第1四半期"
    title = "第2四半期(中間期)" if interim else role
    period = "中間連結会計期間" if interim else "第1四半期連結累計期間"
    label = "中間" if interim else "四半期"
    growth = "中間期" if interim else "同四半期"
    note_number = 4 if interim else 3
    current = (
        "60,405 3.1 885 26.2 1,178 21.3 626 15.0"
        if interim
        else "30,498 3.8 639 42.7 825 41.1 471 42.5"
    )
    old = "58,568 ― 701 ― 971 2.2 545 6.6" if interim else "29,390 ― 448 ― 584 △20.1 330 △17.7"
    return [
        f"""{fiscal} {title}決算短信〔日本基準〕(連結)
2026年{11 if interim else 8}月5日
上場会社名 テスト コード番号 {TICKER}
(百万円未満切捨て)
1. {fiscal}{title}の連結業績（2026年4月1日～2026年{9 if interim else 6}月30日）
(1)連結経営成績(累計) (％表示は、対前年{growth}増減率)
売上高 営業利益 経常利益 親会社株主に帰属する{label}純利益
百万円 ％ 百万円 ％ 百万円 ％ 百万円 ％
{fiscal}{role} {current}
{prior}{role} {old}
※1 {fiscal}第1四半期連結累計期間より表示方法の変更を行なったため、{prior}{role}の売上高及び営業利益については、表示方法の変更を反映させた組替後の数値となっております。これにより、前{period}に係る売上高及び営業利益の対前年{growth}増減率は記載しておりません。詳細については、「2.{label}連結財務諸表及び主な注記({note_number}){label}連結財務諸表に関する注記事項(表示方法の変更)」をご参照ください。
(2)連結財政状態
""",
        f"""（表示方法の変更）
（不動産賃貸事業に関する表示方法の変更）
従来、一部の連結子会社において、賃貸用不動産の「不動産賃貸料」及び「不動産賃貸費用」を「営業外収益」及び「営業外費用」に計上しておりましたが、当{period}より「売上高」及び「売上原価」に計上する方法に変更しております。
前{period}の{label}連結損益計算書において、「営業外収益」の「不動産賃貸料」{39 if interim else 19}百万円を「売上高」に、「営業外費用」の「不動産賃貸費用」{13 if interim else 5}百万円を「売上原価」に組替えております。なお、当該組替えにより、売上総利益及び営業利益は{26 if interim else 13}百万円増加しますが、経常利益及び税金等調整前{label}純利益に与える影響はありません。
""",
    ]


def presentation(*, interim, pages=None):
    disclosure = "h1" if interim else "q1"
    return extract_pages(
        PdfStatement(
            ticker=TICKER,
            disclosure_number=disclosure,
            source_url="https://example.invalid/" + disclosure,
            source_sha256=("b" if interim else "a") * 64,
            received_at=datetime(2026, 12, 25, tzinfo=UTC),
            bundle_id="synthetic",
            resource_name="pdf:" + disclosure,
        ),
        presentation_pages(interim=interim) if pages is None else pages,
    )


def document(identifier, year, month, *, disclosed_month, sales, op, profit, period):
    return JQuantsFinancialSummary(
        ticker=TICKER,
        disclosure_number=identifier,
        disclosed_at=date(year, disclosed_month, 5) if period != "FY" else date(year, 5, 8),
        disclosed_time="15:30:00",
        document_type=f"{period}FinancialStatements_Consolidated_JP",
        period_start=date(year if period != "FY" else year - 1, 4, 1),
        period_end=date(year, month, 31 if period == "FY" else 30),
        fiscal_year_end=date(year + (period != "FY"), 3, 31),
        fiscal_period=period,
        sales=sales * 1_000_000,
        operating_profit=op * 1_000_000,
        profit=profit * 1_000_000,
        equity=25_123_000_000,
        total_assets=69_871_000_000,
        shares_outstanding=13_610_970,
        treasury_shares=566_509,
    )


def documents():
    return [
        document(
            "old-q1", 2025, 6, disclosed_month=8, sales=29371, op=434, profit=330, period="1Q"
        ),
        document(
            "old-h1", 2025, 9, disclosed_month=11, sales=58529, op=675, profit=545, period="2Q"
        ),
        document(
            "annual", 2026, 3, disclosed_month=5, sales=120432, op=1669, profit=1309, period="FY"
        ),
        document("q1", 2026, 6, disclosed_month=8, sales=30498, op=639, profit=471, period="1Q"),
        document("h1", 2026, 9, disclosed_month=11, sales=60405, op=885, profit=626, period="2Q"),
    ]


def models(statements, *, docs=None, as_of=ASOF):
    return generate_financial_and_price_models(
        ticker=TICKER,
        documents=documents() if docs is None else docs,
        adjusted_bars=[PriceBar(date(2026, 12, 25), 1424, None)],
        adjustment_events=[],
        trading_dates=[date(2026, 12, 25)],
        expected_price_date=date(2026, 12, 25),
        sector="卸売業",
        as_of=as_of,
        input_release=InputRelease(release_id="synthetic", manifest_sha256="c" * 64),
        ttm_rules=DEFAULT_TTM_RULES,
        pdf_statements=statements,
    )


def test_explicit_same_presentation_q1_h1_reverses_quarter_growth_only():
    q1, h1 = presentation(interim=False), presentation(interim=True)
    assert q1.reason is h1.reason is None
    assert q1.income_presentation
    assert h1.income_presentation
    assert q1.income_presentation.note_page == h1.income_presentation.note_page == 2
    financial_before, growth_before, *_ = models([])
    old_result, old_reader = read_growth_discovery(TICKER, growth_before.payload, as_of=ASOF)
    assert old_result.matched_paths == ("profit_growth",)
    old = old_reader.observation(old_reader.latest_period, "quarter")
    assert old is not None
    (old_profit,) = old_reader.year_over_year(old, "operating_profit")
    assert old_profit.from_value == 241_000_000
    assert old_profit.to_value == 246_000_000

    financial, growth, *_ = models([q1, h1])
    result, reader = read_growth_discovery(TICKER, growth.payload, as_of=ASOF)
    assert result.state == "not_selected"
    assert result.matched_paths == ()
    quarter = reader.observation(reader.latest_period, "quarter")
    assert quarter is not None
    assert quarter.metrics["parent_profit"] == old.metrics["parent_profit"]
    for metric, before, after in [
        ("sales", 29_178_000_000, 29_907_000_000),
        ("operating_profit", 253_000_000, 246_000_000),
        ("operating_margin", 253 / 29178, 246 / 29907),
    ]:
        (change,) = reader.year_over_year(quarter, metric)
        assert change.from_value == before
        assert change.to_value == after
        assert (change.from_start, change.from_end, change.to_start, change.to_end) == (
            date(2025, 7, 1),
            date(2025, 9, 30),
            date(2026, 7, 1),
            date(2026, 9, 30),
        )
        assert change.precision == "derived_from_truncated_display_amounts"
        assert change.source_sha256 == h1.source_sha256
        assert not change.native_prior_cohorts
        (prior,) = reader.comparison_prior(quarter, change)
        assert prior.metrics[metric].value == before
        assert [s.source_sha256 for s in prior.metrics[metric].documents] == [
            h1.source_sha256,
            q1.source_sha256,
        ]
        assert quarter.metrics[metric].documents == prior.metrics[metric].documents
    sel = financial.payload["financial"]["pdf_selection"]
    assert sel == growth.payload["pdf_selection"]
    assert sel["quarter_predecessor"]["source_sha256"] == q1.source_sha256
    assert sel["status"] == "unavailable"
    assert not sel["amounts_yen"]
    assert sel["native_parent_profit_unchanged"]
    assert financial.payload["earnings_price"] == financial_before.payload["earnings_price"]
    assert (
        financial.payload["earnings_composition_basis"]
        == financial_before.payload["earnings_composition_basis"]
    )
    assert (
        financial.payload["financial"]["per_trailing"]
        == financial_before.payload["financial"]["per_trailing"]
    )
    annual = reader.observation(reader.latest_period, "annual_ttm")
    before_annual = old_reader.observation(old_reader.latest_period, "annual_ttm")
    assert annual is not None
    assert before_annual is not None
    assert annual.metrics["parent_profit"] == before_annual.metrics["parent_profit"]
    assert annual.period_status == before_annual.period_status
    assert annual.period_start == before_annual.period_start
    assert annual.metrics["sales"].value is None
    assert annual.metrics["operating_profit"].value is None
    assert growth.payload["comparison_basis"] == "source_reported_economic_scope_unverified"
    # Previously published native rows remain from their own original vintages.
    assert growth.payload["periods"][:-1] == growth_before.payload["periods"][:-1]
    assert financial_before.payload["earnings_price"]["profit_ttm_yen"] is not None


@pytest.mark.parametrize(
    "mismatch",
    [
        "missing_q1",
        "unproved_note",
        "wrong_first_year",
        "later_revision",
        "native_conflict",
        "same_sha",
    ],
)
def test_h1_without_exact_same_presentation_predecessor_preserves_native_quarter(mismatch):
    h1, q1 = presentation(interim=True), presentation(interim=False)
    docs = documents()
    if mismatch == "missing_q1":
        supplied = [h1]
    elif mismatch == "unproved_note":
        supplied = [h1, q1.model_copy(update={"income_presentation": None})]
    elif mismatch == "wrong_first_year":
        p = presentation_pages(interim=False)
        p[0] = p[0].replace(
            "2027年3月期第1四半期連結累計期間より", "2026年3月期第1四半期連結累計期間より"
        )
        supplied = [h1, presentation(interim=False, pages=p)]
    elif mismatch == "later_revision":
        docs.append(replace(docs[-2], disclosure_number="later-q1", disclosed_at=date(2026, 12, 1)))
        supplied = [h1, q1]
    elif mismatch == "native_conflict":
        docs[-2] = replace(docs[-2], sales=30_499_000_000)
        supplied = [h1, q1]
    else:
        supplied = [h1, q1.model_copy(update={"source_sha256": h1.source_sha256})]
    selected = select_pdf_financials(docs, supplied, as_of=ASOF)
    assert selected is not None
    assert selected.quarter_predecessor is None
    _, growth, *_ = models(supplied, docs=docs)
    reader = CompanyGrowthReader(growth.payload)
    quarter = reader.observation(reader.latest_period, "quarter")
    assert quarter is not None
    (change,) = reader.year_over_year(quarter, "operating_profit")
    # A later actual revision may make native comparison unavailable; never
    # substitute the older PDF. In all other cases no new Q2 PDF operand exists.
    assert change.source_sha256 is None


def test_cover_note_without_specific_account_reclassification_is_not_proof():
    pages = presentation_pages(interim=True)
    for bad in [
        pages[:1],
        [pages[0], pages[1].replace("「売上原価」", "「販管費」")],
        [pages[0], pages[1], pages[1]],
    ]:
        item = presentation(interim=True, pages=bad)
        assert item.reason == "pdf_presentation_change_not_explicit"
        assert item.income_presentation is None
        assert not item.pairs


def test_unrelated_forecast_note_does_not_replace_existing_interim_basis():
    from tests.engine.machine_analysis.observations.financials.test_pdf_jp_interim import (
        H1,
        interim,
    )

    base = interim()
    item = interim(
        H1
        + "\n3. 連結業績予想\n※1 2027年3月期第1四半期連結累計期間より表示方法の変更を行なったため、表示方法の変更を反映させた組替後の数値を用いています。"
    )
    assert item == base


def test_parent_profit_ttm_preservation_requires_agreement_with_native_columns():
    q1, h1 = presentation(interim=False), presentation(interim=True)
    docs = documents()
    # This independent known parent-profit difference is not explained by the rent note.
    docs[1] = replace(docs[1], profit=546_000_000)
    baseline, _, *_ = models([], docs=docs)
    financial, growth, *_ = models([q1, h1], docs=docs)
    assert baseline.payload["earnings_price"]["profit_ttm_yen"] is not None
    assert financial.payload["earnings_price"]["profit_ttm_yen"] is None
    assert not growth.payload["pdf_selection"].get("native_parent_profit_unchanged", False)
    # The same proven sales/OP quarter is still usable.
    reader = CompanyGrowthReader(growth.payload)
    q = reader.observation(reader.latest_period, "quarter")
    assert q is not None
    (change,) = reader.year_over_year(q, "operating_profit")
    assert change.difference == -7_000_000


def test_unrounded_native_parent_profit_never_loses_precision_to_display():
    docs = documents()
    docs[1] = replace(docs[1], profit=545_123_456)
    docs[-2] = replace(docs[-2], profit=471_234_567)
    docs[-1] = replace(docs[-1], profit=626_345_678)
    ordinary, ordinary_growth, *_ = models([], docs=docs)
    selected, selected_growth, *_ = models(
        [presentation(interim=False), presentation(interim=True)], docs=docs
    )
    assert selected.payload["earnings_price"] == ordinary.payload["earnings_price"]
    assert selected.payload["earnings_price"]["profit_ttm_yen"] == 1_390_222_222
    old = CompanyGrowthReader(ordinary_growth.payload)
    new = CompanyGrowthReader(selected_growth.payload)
    for measurement in ("reported", "quarter", "annual_ttm"):
        before = old.observation(old.latest_period, measurement)
        after = new.observation(new.latest_period, measurement)
        assert before is not None
        assert after is not None
        assert after.metrics["parent_profit"] == before.metrics["parent_profit"]


def test_later_fy_not_replaced_by_older_interim_pair():
    docs = [
        *documents(),
        document(
            "later-fy", 2027, 3, disclosed_month=5, sales=125000, op=1850, profit=1310, period="FY"
        ),
    ]
    end = date(2027, 6, 1)
    _, baseline, *_ = models([], docs=docs, as_of=end)
    _, pair, *_ = models(
        [presentation(interim=False), presentation(interim=True)], docs=docs, as_of=end
    )
    assert pair.payload["periods"] == baseline.payload["periods"]
    assert pair.payload["changes"] == baseline.payload["changes"]

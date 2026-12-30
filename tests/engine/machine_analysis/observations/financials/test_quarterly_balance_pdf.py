"""Exact display-frame boundaries; actual original verification is a separate operation."""

from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.quarterly_balance_pdf import (
    AS_OF,
    CUTOFF,
    RESOURCE,
    STAMP,
    URL,
    quarterly_balance_base,
    quarterly_balance_pages,
)

from baibai_engine.machine_analysis.observations.financials.quarterly_balance_pdf import (
    extract_quarterly_balance_pages,
    extract_quarterly_balance_sheet,
)


def test_explicit_balance_display_values_and_distinct_concepts():
    result = extract_quarterly_balance_pages(quarterly_balance_base(), quarterly_balance_pages())
    assert result.reason is None
    assert result.accounting_standard == "JP"
    assert result.statement_basis == "consolidated"
    assert result.prior_period_end == date(2026, 3, 31)
    assert result.current_period_end == date(2026, 6, 30)
    assert result.published_on == date(2026, 8, 10)
    assert result.unit == "JPY_million"
    assert result.rounding == "truncate_below_unit"
    rows = {row.metric: row for row in result.rows}
    assert rows["cash_and_deposits"].current_display == 500
    assert rows["cash_and_cash_equivalents"].current_display == 480
    assert rows["investment_securities"].current_display == 60
    assert rows["current_lease_liabilities"].current_display == 12
    assert rows["long_term_lease_liabilities"].current_display == 36
    assert rows["current_lease_liabilities"].pdf_page == 3
    assert rows["noncontrolling_interests"].current_display == 8
    assert len(rows) == 9
    assert result.prior_debt_components_display_sum == 200
    assert result.current_debt_components_display_sum == 203
    assert result.debt_coverage == "display_lower_bound_only_not_total"
    assert not {"net_cash", "debt", "total_debt"}.intersection(result.model_dump())


def _with_bps_headline():
    pages = quarterly_balance_pages()
    pages[0] = (
        pages[0]
        .replace("総資産 純資産 自己資本比率", "総資産 純資産 自己資本比率 １株当たり純資産")
        .replace("百万円 百万円 %", "百万円 百万円 % 円 銭")
        .replace("1,200 700 58.3", "1,200 700 58.3 1,911.01")
        .replace("1,300 800 61.5", "1,300 800 61.5 1,885.89")
    )
    return pages


def test_explicit_per_share_net_assets_cover_keeps_the_same_balance_facts():
    base = quarterly_balance_base()
    result = extract_quarterly_balance_pages(base, _with_bps_headline())
    assert result.reason is None
    assert result == extract_quarterly_balance_pages(base, quarterly_balance_pages())


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("１株当たり純資産", "１株当たり株価", "balance_headline_unknown"),
        ("円 銭", "百万円", "balance_headline_unit_unknown"),
        ("58.3 1,911.01", "58.3", "balance_headline_columns_unknown"),
        ("58.3 1,911.01", "58.3 1,911.01 8", "balance_headline_columns_unknown"),
        ("58.3 1,911.01", "58.3 1,911.013", "balance_headline_columns_unknown"),
        ("1,200 700 58.3", "1,201 700 58.3", "balance_headline_total_conflict"),
        ("1,200 700 58.3", "1,200 701 58.3", "balance_headline_total_conflict"),
    ],
)
def test_per_share_column_does_not_weaken_headline_identity(old, new, reason):
    pages = _with_bps_headline()
    assert old in pages[0]
    pages[0] = pages[0].replace(old, new)
    result = extract_quarterly_balance_pages(quarterly_balance_base(), pages)
    assert result.reason == reason
    assert not result.rows


def test_standalone_single_page_thousand_unit_no_nci_or_rounding_inference():
    result = extract_quarterly_balance_pages(
        quarterly_balance_base(),
        quarterly_balance_pages(consolidated=False, thousand=True, single_page=True),
    )
    assert result.reason is None
    assert result.statement_basis == "nonconsolidated"
    assert result.unit == "JPY_thousand"
    assert result.rounding == "unspecified"
    assert all(row.pdf_page == 2 for row in result.rows)
    assert all(row.metric != "noncontrolling_interests" for row in result.rows)
    assert result.current_debt_components_display_sum == 203_000


def test_dash_zero_and_absent_debt_are_distinct():
    source = quarterly_balance_pages()
    source[2] = (
        source[2]
        .replace("短期借入金 30 40", "短期借入金 0 －")
        .replace("1年内返済予定の長期借入金 20 25\n", "")
        .replace("リース債務 10 12\n", "")
        .replace("長期借入金 100 90\n", "")
        .replace("リース債務 40 36\n", "")
    )
    result = extract_quarterly_balance_pages(quarterly_balance_base(), source)
    assert result.reason is None
    row = next(row for row in result.rows if row.metric == "short_term_borrowings")
    assert row.prior_display == 0
    assert row.current_display is None
    assert row.prior_text == "0"
    assert row.current_text == "-"
    assert result.prior_debt_components_display_sum == 0
    assert result.current_debt_components_display_sum is None
    assert result.debt_coverage == "display_lower_bound_only_not_total"
    source[2] = source[2].replace("短期借入金 0 －\n", "")
    result = extract_quarterly_balance_pages(quarterly_balance_base(), source)
    assert result.reason is None
    assert result.current_debt_components_display_sum is None
    assert result.prior_debt_components_display_sum is None
    assert result.debt_coverage == "not_observed"


def test_notes_outside_table_and_lease_assets_do_not_become_debt():
    source = quarterly_balance_pages()
    source[2] += "\n短期借入金 600 700\n非支配株主持分 10 30\n"
    source[1] = source[1].replace(
        "固定資産合計 500 500", "固定資産合計 500 500\n投資有価証券 600 700"
    )
    result = extract_quarterly_balance_pages(quarterly_balance_base(), source)
    assert result.reason is None
    assert result.current_debt_components_display_sum == 203
    assert len(result.rows) == 9


@pytest.mark.parametrize(
    ("index", "old", "new", "reason"),
    [
        (0, "日本基準", "IFRS", "balance_accounting_scope_unsupported"),
        (0, "コード番号 1234", "コード番号 12345", "balance_issuer_mismatch"),
        (0, "コード番号 1234", "コード番号 2345", "balance_issuer_mismatch"),
        (0, "連結業績", "個別業績", "balance_cover_period_unknown"),
        (0, "2026年8月10日", "2026年8月12日", "balance_publication_after_cutoff"),
        (0, "2026年6月30日", "2026年6月29日", "balance_period_mismatch"),
        (0, "1,200 700 58.3", "1,201 700 58.3", "balance_headline_total_conflict"),
        (1, "(1234)", "(2345)", "balance_statement_issuer_mismatch"),
        (1, "前連結会計年度", "前事業年度", "balance_statement_columns_unknown"),
        (1, "2026年3月31日", "2026年3月30日", "balance_period_mismatch"),
        (
            1,
            "現金及び預金 620 500",
            "現金及び預金 620 500 500",
            "balance_display_row_unknown:現金及び預金",
        ),
        (
            1,
            "現金及び預金 620 500",
            "現金及び預金 620 -500",
            "balance_negative_component:cash_and_deposits",
        ),
        (
            1,
            "現金及び預金 620 500",
            "現金及び預金 620 500\n現金及び預金 600 450",
            "balance_duplicate_metric:cash_and_deposits",
        ),
        (1, "資産合計 1,300 1,200", "資産合計 1,300 1,201", "balance_total_conflict"),
        (2, "(1234)", "(2345)", "balance_statement_issuer_mismatch"),
        (2, "単位:百万円", "単位:千円", "balance_liabilities_frame_mismatch"),
        (2, "2026年6月30日", "2026年6月29日", "balance_liabilities_frame_mismatch"),
        (
            2,
            "リース債務 40 36",
            "リース債務 40 36\nリース負債 40 36",
            "balance_duplicate_metric:long_term_lease_liabilities",
        ),
    ],
)
def test_inconsistent_issuer_frame_section_or_columns_do_not_create_economic_facts(
    index, old, new, reason
):
    pages = quarterly_balance_pages()
    assert old in pages[index]
    pages[index] = pages[index].replace(old, new)
    result = extract_quarterly_balance_pages(quarterly_balance_base(), pages)
    assert result.reason == reason
    assert not result.rows
    assert result.current_debt_components_display_sum is None


def test_receipt_after_cutoff_and_bad_identity_rejected_before_pdf_parse():
    kwargs = dict(
        content=b"%PDF-synthetic",
        source_url=URL,
        received_at=STAMP,
        bundle_id="synthetic",
        resource_name=RESOURCE,
        as_of=AS_OF,
        known_at=CUTOFF,
    )
    result = extract_quarterly_balance_sheet(**{**kwargs, "known_at": STAMP - timedelta(seconds=1)})
    assert result.reason == "balance_receipt_after_cutoff"
    assert not result.rows
    with pytest.raises(ValueError, match="identity_mismatch"):
        extract_quarterly_balance_sheet(**{**kwargs, "resource_name": "forecast:20260810512345"})


def test_known_debt_survives_unknown_cash_and_no_net_cash_is_calculated():
    pages = quarterly_balance_pages()
    pages[1] = (
        pages[1].replace("現金及び預金 620 500\n", "").replace("現金及び現金同等物 590 480\n", "")
    )
    result = extract_quarterly_balance_pages(quarterly_balance_base(), pages)
    assert result.reason is None
    assert all(
        row.metric not in {"cash_and_deposits", "cash_and_cash_equivalents"} for row in result.rows
    )
    assert result.current_debt_components_display_sum == 203
    assert "net_cash" not in result.model_dump()


def test_nonconsolidated_statement_cannot_report_consolidated_nci():
    pages = quarterly_balance_pages(consolidated=False)
    pages[2] = pages[2].replace("純資産合計 800 700", "非支配株主持分 10 8\n純資産合計 800 700")
    result = extract_quarterly_balance_pages(quarterly_balance_base(), pages)
    assert result.reason == "balance_nonconsolidated_nci_conflict"
    assert not result.rows


def _morozoff_q3():
    # Reduced table based on publicly reported 2217 Q3 figures (2026-12-09,
    # pages 1, 6 and 7). Identity/receipt for this fixture is synthetic.
    base = quarterly_balance_base().model_copy(
        update={
            "ticker": "2217",
            "disclosure_number": "20261208593398",
            "resource_name": "pdf:20261208593398",
            "source_url": "https://www2.jpx.co.jp/disc/22170/140120261208593398.pdf",
            "received_at": datetime(2026, 12, 10, tzinfo=UTC),
            "known_at": datetime(2026, 12, 10, 0, 1, tzinfo=UTC),
            "as_of": date(2026, 12, 10),
        }
    )
    headline = (
        "2027年１月期 第３四半期決算短信〔日本基準〕（連結）\n"
        "2026年12月９日\nコード番号 2217 URL https://www.morozoff.co.jp\n"
        "（百万円未満切捨て）\n"
        "１．2027年１月期第３四半期の連結業績（2026年２月１日～2026年10月31日）\n"
        "総資産 純資産 自己資本比率\n百万円 百万円 ％\n"
        "2027年１月期第３四半期 29,048 19,116 65.8\n"
        "2026年１月期 28,163 19,873 70.6\n"
    )
    issuer = "モロゾフ㈱（2217）2027年１月期 第３四半期決算短信\n"
    frame = (
        "（単位：千円）\n前連結会計年度\n（2026年１月31日）\n"
        "当第３四半期連結会計期間\n（2026年10月31日）\n"
    )
    assets = (
        issuer + "（１）四半期連結貸借対照表\n" + frame + "資産の部\n流動資産\n"
        "現金及び預金 2,109,585 2,554,217\n"
        "流動資産合計 13,426,709 12,231,331\n"
        "固定資産\n投資その他の資産\n"
        "投資有価証券 1,514,868 1,651,030\n"
        "固定資産合計 14,736,524 16,817,520\n"
        "資産合計 28,163,234 29,048,851\n"
    )
    debt = (
        issuer + frame + "負債の部\n流動負債\n"
        "短期借入金 2,145,000 1,685,000\n"
        "流動負債合計 6,954,247 6,502,772\n"
        "固定負債\n長期借入金 380,000 2,635,000\n"
        "固定負債合計 1,335,601 3,429,416\n"
        "負債合計 8,289,848 9,932,189\n"
        "純資産の部\n純資産合計 19,873,385 19,116,662\n"
        "負債純資産合計 28,163,234 29,048,851\n"
    )
    return base, [headline, "", "", "", "", assets, debt]


def test_q3_public_form_observes_current_rows_not_h1_or_total_debt():
    base, pages = _morozoff_q3()
    result = extract_quarterly_balance_pages(base, pages)
    assert result.reason is None
    assert result.published_on == date(2026, 12, 9)
    assert result.prior_period_end == date(2026, 1, 31)
    assert result.current_period_end == date(2026, 10, 31)
    assert result.statement_basis == "consolidated"
    assert result.accounting_standard == "JP"
    assert result.unit == "JPY_thousand"
    assert result.rounding == "unspecified"
    rows = {
        row.metric: (row.pdf_page, row.prior_display, row.current_display) for row in result.rows
    }
    assert rows == {
        "cash_and_deposits": (6, 2_109_585, 2_554_217),
        "investment_securities": (6, 1_514_868, 1_651_030),
        "short_term_borrowings": (7, 2_145_000, 1_685_000),
        "long_term_borrowings": (7, 380_000, 2_635_000),
    }
    assert result.prior_debt_components_display_sum == 2_525_000
    assert result.current_debt_components_display_sum == 4_320_000
    assert result.debt_coverage == "display_lower_bound_only_not_total"
    assert not {"net_cash", "debt", "total_debt", "operating_cash_flow"}.intersection(
        result.model_dump()
    )


@pytest.mark.parametrize(
    ("index", "old", "new", "reason"),
    [
        (0, "第３四半期決算短信", "第２四半期決算短信", "balance_accounting_scope_unsupported"),
        (0, "第３四半期決算短信", "決算短信", "balance_accounting_scope_unsupported"),
        (0, "日本基準", "IFRS", "balance_accounting_scope_unsupported"),
        (0, "第３四半期の連結業績", "第１四半期の連結業績", "balance_cover_period_unknown"),
        (0, "第３四半期 29,048", "第１四半期 29,048", "balance_headline_columns_unknown"),
        (
            5,
            "当第３四半期連結会計期間",
            "当第１四半期連結会計期間",
            "balance_statement_columns_unknown",
        ),
        (
            6,
            "当第３四半期連結会計期間",
            "当第１四半期連結会計期間",
            "balance_statement_columns_unknown",
        ),
        (5, "第３四半期決算短信", "第１四半期決算短信", "balance_statement_issuer_mismatch"),
        (6, "第３四半期決算短信", "第１四半期決算短信", "balance_statement_issuer_mismatch"),
        (6, "2026年10月31日", "2026年７月31日", "balance_liabilities_frame_mismatch"),
    ],
)
def test_q3_does_not_accept_other_quarters_or_scopes(index, old, new, reason):
    base, pages = _morozoff_q3()
    assert old in pages[index]
    pages[index] = pages[index].replace(old, new)
    result = extract_quarterly_balance_pages(base, pages)
    assert result.reason == reason
    assert not result.rows
    assert result.current_debt_components_display_sum is None

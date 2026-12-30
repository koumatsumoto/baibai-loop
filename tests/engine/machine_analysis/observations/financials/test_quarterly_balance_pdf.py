"""Exact display-frame boundaries; actual original verification is a separate operation."""

from datetime import date, timedelta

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

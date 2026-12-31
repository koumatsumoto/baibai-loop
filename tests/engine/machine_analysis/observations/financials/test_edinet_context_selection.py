"""Only current company-wide statements supply valuation facts."""

import zipfile
from datetime import date
from io import BytesIO

import pytest
from tests.helpers.financial_metrics import (
    _summary,
)

from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
    build_financial_snapshot,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    has_hard_metric_failure,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    CASH_MARGIN_SCOPE_UNCONFIRMED,
)
from baibai_engine.machine_analysis.observations.financials.metric_quality import TTMQuality

_CONSOLIDATION_DEI = "jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI"


def _parse(
    kind,
    rows,
    *,
    start=None,
    end=None,
    submitted=None,
    dei_rows=(),
    ticker="0000",
    doc_id="S100TEST",
):
    header = "要素ID\tコンテキストID\t連結・個別\tユニットID\t値\n"
    facts = [
        f"{element}\t{context}\t{basis}\tJPY\t{value}" for element, context, basis, value in rows
    ]
    facts.extend(
        f"{element}\t{context}\tその他\t{unit}\t{value}"
        for element, context, unit, value in dei_rows
    )
    text = header + "\n".join(facts)
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("XBRL_TO_CSV/facts.csv", text.encode("utf-16-le"))
    return parse_csv_zip_metric_record(
        ticker=ticker,
        doc_id=doc_id,
        doc_type_code=kind,
        content=buffer.getvalue(),
        period_start=start,
        period_end=end,
        submit_datetime=submitted,
    )


@pytest.mark.parametrize(
    ("kind", "instant", "duration"),
    [
        ("120", "CurrentYearInstant", "CurrentYearDuration"),
        ("130", "CurrentYearInstant", "CurrentYearDuration"),
        ("160", "InterimInstant", "InterimDuration"),
        ("170", "InterimInstant", "InterimDuration"),
        ("140", "CurrentQuarterInstant", "CurrentYTDDuration"),
        ("150", "CurrentQuarterInstant", "CurrentYTDDuration"),
    ],
)
def test_document_period_not_context_lexical_order(kind, instant, duration):
    record = _parse(
        kind,
        [
            ("jppfs_cor:CashAndDeposits", instant, "連結", "100"),
            ("jppfs_cor:NetSales", duration, "連結", "200"),
            ("jppfs_cor:NetSales", "CurrentQuarterDuration", "連結", "999"),
            ("jppfs_cor:NetSales", "Prior1YearDuration", "連結", "888"),
            ("jppfs_cor:NetSales", f"{duration}_SegmentMember", "連結", "777"),
        ],
    )
    assert record.cash == 100
    assert record.sales_ttm == 200


@pytest.mark.parametrize(
    "context",
    [
        "Prior1YearInstant",
        "NextYearInstant",
        "CurrentYearInstant_SegmentMember",
    ],
)
def test_absent_current_balance_is_not_replaced_by_other_scope(context):
    record = _parse("120", [("jppfs_cor:CashAndDeposits", context, "連結", "900")])
    assert record.cash is None
    assert record.consolidation_basis is None


def test_other_csv_basis_label_does_not_hide_financial_statement_context():
    record = _parse(
        "120",
        [
            ("jppfs_cor:CashAndCashEquivalents", "CurrentYearInstant", "その他", "100"),
            (
                "jppfs_cor:CashAndCashEquivalents",
                "CurrentYearInstant_NonConsolidatedMember",
                "その他",
                "900",
            ),
        ],
    )
    assert record.cash == 100
    assert record.consolidation_basis == "consolidated"


@pytest.mark.parametrize(
    ("element", "context", "field"),
    [
        ("issuer:CashAndDeposits", "CurrentYearInstant", "cash"),
        ("issuer:CashAndCashEquivalents", "CurrentYearInstant", "cash"),
        ("jpcrp_cor:CashAndDeposits", "CurrentYearInstant", "cash"),
        ("jppfs_cor:Cash-AndDeposits", "CurrentYearInstant", "cash"),
        ("jppfs_cor:cashanddeposits", "CurrentYearInstant", "cash"),
        ("CashAndDeposits", "CurrentYearInstant", "cash"),
        ("issuer:NetSales", "CurrentYearDuration", "sales_ttm"),
        ("issuer:ShortTermLoansPayable", "CurrentYearInstant", "debt"),
        ("issuer:InvestmentSecurities", "CurrentYearInstant", "investment_securities"),
        (
            "issuer:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsInvCF",
            "CurrentYearDuration",
            "capex_ttm",
        ),
    ],
)
def test_only_exact_qualified_standard_concepts_supply_metrics(element, context, field):
    record = _parse(
        "120",
        [
            ("jppfs_cor:NetAssets", "CurrentYearInstant", "連結", "50"),
            (element, context, "連結", "999"),
        ],
    )
    assert getattr(record, field) is None
    assert record.equity == 50
    assert record.consolidation_basis == "consolidated"


def test_issuer_homonyms_do_not_conflict_with_standard_statement_amounts():
    record = _parse(
        "120",
        [
            ("jppfs_cor:CashAndDeposits", "CurrentYearInstant", "連結", "100"),
            ("issuer:CashAndDeposits", "CurrentYearInstant", "連結", "999"),
            ("jppfs_cor:ShortTermLoansPayable", "CurrentYearInstant", "連結", "30"),
            ("issuer:ShortTermLoansPayable", "CurrentYearInstant", "連結", "888"),
        ],
    )
    assert record.cash == 100
    assert record.debt == 30
    assert record.net_cash == 70


def test_prior_consolidated_fact_does_not_hide_current_individual_statement():
    record = _parse(
        "120",
        [
            ("jppfs_cor:CashAndDeposits", "Prior1YearInstant", "連結", "900"),
            (
                "jppfs_cor:CashAndDeposits",
                "CurrentYearInstant_NonConsolidatedMember",
                "個別",
                "100",
            ),
        ],
    )
    assert record.cash == 100
    assert record.consolidation_basis == "non_consolidated"


def test_supported_ifrs_assets_do_not_allow_individual_revenue_fallback():
    record = _parse(
        "120",
        [
            ("jpigp_cor:Revenue2IFRS", "CurrentYearDuration", "連結", "53449000000"),
            ("jpigp_cor:AssetsIFRS", "CurrentYearInstant", "連結", "37686000000"),
            (
                "jppfs_cor:NetSales",
                "CurrentYearDuration_NonConsolidatedMember",
                "個別",
                "35372000000",
            ),
            (
                "jppfs_cor:Assets",
                "CurrentYearInstant_NonConsolidatedMember",
                "個別",
                "46872000000",
            ),
        ],
        dei_rows=[(_CONSOLIDATION_DEI, "FilingDateInstant", "－", "true")],
    )
    assert record.consolidation_basis == "consolidated"
    assert record.sales_ttm is None
    assert record.total_assets == 37_686_000_000
    assert "consolidated_dei_no_supported_current_facts" not in record.failure_reasons
    assert "metric_unavailable:sales" in record.failure_reasons
    assert "non_consolidated_fallback" not in record.failure_reasons


@pytest.mark.parametrize(
    ("standards", "expected", "reason"),
    [
        (["IFRS"], 200, None),
        (["Japan GAAP"], 100, None),
        (["IFRS", "IFRS"], 200, None),
        (["IFRS", "Japan GAAP"], None, "accounting_standard_dei_conflict"),
        ([""], None, "accounting_standard_dei_invalid"),
        (["unsupported"], None, "accounting_standard_dei_unsupported"),
        ([], None, "accounting_standard_dei_missing_for_mixed_facts"),
    ],
)
def test_accounting_standard_is_selected_before_aliases_or_amounts_are_combined(
    standards, expected, reason
):
    record = _parse(
        "120",
        [
            ("jppfs_cor:Assets", "CurrentYearInstant", "連結", "100"),
            ("jpigp_cor:AssetsIFRS", "CurrentYearInstant", "連結", "200"),
        ],
        dei_rows=[
            ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－", value)
            for value in standards
        ],
    )
    assert record.total_assets == expected
    if reason is not None:
        assert reason in record.failure_reasons


def test_consolidated_dei_uses_supported_consolidated_facts():
    record = _parse(
        "120",
        [
            ("jppfs_cor:NetSales", "CurrentYearDuration", "連結", "200"),
            (
                "jppfs_cor:NetSales",
                "CurrentYearDuration_NonConsolidatedMember",
                "個別",
                "900",
            ),
            ("jppfs_cor:Assets", "CurrentYearInstant_NonConsolidatedMember", "個別", "900"),
        ],
        dei_rows=[(_CONSOLIDATION_DEI, "FilingDateInstant", "－", "true")],
    )
    assert record.consolidation_basis == "consolidated"
    assert record.sales_ttm == 200
    assert record.total_assets is None
    assert "consolidated_dei_no_supported_current_facts" not in record.failure_reasons


@pytest.mark.parametrize(
    ("declarations", "failure"),
    [
        (("false",), None),
        (("TRUE",), "consolidation_dei_invalid"),
        (("true", "false"), "consolidation_dei_conflict"),
    ],
)
@pytest.mark.parametrize("has_individual", [True, False])
def test_unqualified_facts_require_consistent_consolidated_scope(
    declarations, failure, has_individual
):
    rows = [
        ("jppfs_cor:NetSales", "CurrentYearDuration", "その他", "900"),
        ("jppfs_cor:CashAndDeposits", "CurrentYearInstant", "その他", "1000"),
    ]
    if has_individual:
        rows.extend(
            [
                ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "個別", "100"),
                (
                    "jppfs_cor:CashAndDeposits",
                    "CurrentYearInstant_NonConsolidatedMember",
                    "個別",
                    "150",
                ),
            ]
        )
    record = _parse(
        "120",
        rows,
        dei_rows=[(_CONSOLIDATION_DEI, "FilingDateInstant", "－", value) for value in declarations],
    )
    use_individual = failure is None and has_individual
    assert record.sales_ttm == (100 if use_individual else None)
    assert record.cash == (150 if use_individual else None)
    assert record.consolidation_basis == ("non_consolidated" if use_individual else None)
    if failure is not None:
        assert failure in record.failure_reasons


def test_1375_supported_assets_do_not_adopt_individual_cash_or_debt():
    # S100YK0W の原本にある科目・値。単体総資産はこの J-Quants fixture と2倍以内なので、
    # 旧 parser の単体 fallback は既存の規模 gate を通ってしまった。
    individual = "CurrentYearInstant_NonConsolidatedMember"
    record = _parse(
        "120",
        [
            ("jpigp_cor:AssetsIFRS", "CurrentYearInstant", "連結", "37686000000"),
            ("jpigp_cor:Revenue2IFRS", "CurrentYearDuration", "連結", "53449000000"),
            ("jppfs_cor:CashAndDeposits", individual, "個別", "3778000000"),
            ("jppfs_cor:Assets", individual, "個別", "46872000000"),
            ("jppfs_cor:CurrentPortionOfLongTermLoansPayable", individual, "個別", "4431000000"),
            ("jppfs_cor:LeaseObligationsCL", individual, "個別", "4000000"),
            ("jppfs_cor:LongTermLoansPayable", individual, "個別", "11029000000"),
            ("jppfs_cor:LeaseObligationsNCL", individual, "個別", "14000000"),
        ],
        start=date(2025, 4, 1),
        end=date(2026, 3, 31),
        submitted="2026-06-25 15:30",
        dei_rows=[(_CONSOLIDATION_DEI, "FilingDateInstant", "－", "true")],
        ticker="1375",
        doc_id="S100YK0W",
    )
    financial = build_financial_snapshot(
        latest_price=120.0,
        summaries=[
            _summary(
                "1375",
                date(2026, 5, 15),
                fiscal_period="FY",
                period_start=date(2025, 4, 1),
                period_end=date(2026, 3, 31),
                shares_outstanding=100_000_000.0,
                total_assets=37_686_000_000.0,
                sales=53_449_000_000.0,
                cumulative_eps=20.0,
                forecast_eps=25.0,
            )
        ],
        edinet=record,
        ttm_rules=DEFAULT_TTM_RULES,
        adjustment_events=(),
        asof_date=date(2026, 7, 1),
    )
    assert record.consolidation_basis == "consolidated"
    assert record.net_cash is None
    assert financial.edinet_source_doc_id == "S100YK0W"
    assert financial.consolidation_basis == "consolidated"
    assert financial.cash is None
    assert financial.debt is None
    assert financial.net_cash is None
    assert financial.net_cash_to_market_cap is None
    assert financial.ev_ebitda is None
    assert financial.per_trailing is not None
    assert financial.per_forward is not None
    assert financial.p_s is not None
    assert financial.edinet_failure_reasons is not None
    assert "metric_unavailable:cash" in financial.edinet_failure_reasons


@pytest.mark.parametrize(
    ("dei_rows", "basis", "sales", "reason"),
    [
        (
            [(_CONSOLIDATION_DEI, "FilingDateInstant", "－", "true")],
            None,
            None,
            "consolidated_dei_no_supported_current_facts",
        ),
        (
            [(_CONSOLIDATION_DEI, "FilingDateInstant", "－", "true")] * 2,
            None,
            None,
            "consolidated_dei_no_supported_current_facts",
        ),
        ([(_CONSOLIDATION_DEI, "FilingDateInstant", "－", "false")], "non_consolidated", 100, None),
        (
            [(_CONSOLIDATION_DEI, "FilingDateInstant", "－", "false")] * 2,
            "non_consolidated",
            100,
            None,
        ),
        (
            [
                (_CONSOLIDATION_DEI, "FilingDateInstant", "－", "true"),
                (_CONSOLIDATION_DEI, "FilingDateInstant", "－", "false"),
            ],
            None,
            None,
            "consolidation_dei_conflict",
        ),
        (
            [(_CONSOLIDATION_DEI, "FilingDateInstant", "－", "TRUE")],
            None,
            None,
            "consolidation_dei_invalid",
        ),
        (
            [(_CONSOLIDATION_DEI, "FilingDateInstant", "JPY", "true")],
            None,
            None,
            "consolidation_dei_invalid",
        ),
        ([], "non_consolidated", 100, "consolidation_dei_missing"),
        (
            [(_CONSOLIDATION_DEI, "CurrentYearInstant", "－", "true")],
            "non_consolidated",
            100,
            "consolidation_dei_missing",
        ),
        (
            [(_CONSOLIDATION_DEI + "Extra", "FilingDateInstant", "－", "true")],
            "non_consolidated",
            100,
            "consolidation_dei_missing",
        ),
    ],
)
def test_dei_values_are_exact_and_missing_or_duplicate_status_is_visible(
    dei_rows, basis, sales, reason
):
    record = _parse(
        "120",
        [("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "個別", "100")],
        dei_rows=dei_rows,
    )
    assert record.consolidation_basis == basis
    assert record.sales_ttm == sales
    if reason is not None:
        assert reason in record.failure_reasons
    else:
        assert not any(item.startswith("consolidation_dei_") for item in record.failure_reasons)


@pytest.mark.parametrize("reverse", [False, True])
def test_cash_concept_preference_is_not_csv_row_order(reverse):
    rows = [
        ("jppfs_cor:CashAndCashEquivalents", "CurrentYearInstant", "連結", "200"),
        ("jppfs_cor:CashAndDeposits", "CurrentYearInstant", "連結", "100"),
    ]
    assert _parse("120", list(reversed(rows)) if reverse else rows).cash == 100


@pytest.mark.parametrize("reverse", [False, True])
def test_standard_depreciation_and_goodwill_are_distinct_addends(reverse):
    rows = [
        ("jppfs_cor:OperatingIncome", "CurrentYearDuration", "連結", "100"),
        ("jppfs_cor:DepreciationAndAmortizationOpeCF", "CurrentYearDuration", "連結", "30"),
        ("jppfs_cor:AmortizationOfGoodwillOpeCF", "CurrentYearDuration", "連結", "5"),
        ("issuer:DepreciationAndAmortization", "CurrentYearDuration", "その他", "900"),
        ("issuer:Depreciation", "CurrentYearDuration", "その他", "800"),
        ("issuer:AmortizationOfGoodwill", "CurrentYearDuration", "その他", "700"),
    ]
    record = _parse("120", list(reversed(rows)) if reverse else rows)
    assert record.depreciation_and_amortization_ttm == 35
    assert record.ebitda_ttm == 135


def test_unknown_lease_total_is_not_added_to_current_and_noncurrent_parts():
    record = _parse(
        "120",
        [
            ("jppfs_cor:LeaseObligationsCL", "CurrentYearInstant", "連結", "10"),
            ("jppfs_cor:LeaseObligationsNCL", "CurrentYearInstant", "連結", "20"),
            ("issuer:LeaseObligations", "CurrentYearInstant", "その他", "999"),
        ],
    )
    assert record.debt == 30


def test_goodwill_amortization_alone_does_not_establish_ebitda():
    record = _parse(
        "120",
        [
            ("jppfs_cor:OperatingIncome", "CurrentYearDuration", "連結", "100"),
            ("jppfs_cor:AmortizationOfGoodwillOpeCF", "CurrentYearDuration", "連結", "5"),
        ],
    )
    assert record.depreciation_and_amortization_ttm is None
    assert record.ebitda_ttm is None


@pytest.mark.parametrize(
    ("kind", "context", "start", "end", "quality"),
    [
        ("120", "CurrentYearDuration", date(2025, 4, 1), date(2026, 3, 31), "exact"),
        ("130", "CurrentYearDuration", date(2023, 4, 1), date(2024, 3, 31), "exact"),
        ("120", "CurrentYearDuration", date(2025, 7, 1), date(2026, 3, 31), "approximated"),
        ("120", "CurrentYearDuration", None, None, "approximated"),
        ("120", "CurrentYearDuration", date(2026, 4, 1), date(2026, 3, 31), "approximated"),
        ("160", "InterimDuration", date(2025, 4, 1), date(2026, 3, 31), "approximated"),
    ],
)
def test_flow_quality_requires_a_twelve_month_annual_period(kind, context, start, end, quality):
    record = _parse(
        kind,
        [
            ("jppfs_cor:NetSales", context, "連結", "200"),
            ("jppfs_cor:OperatingIncome", context, "連結", "100"),
            ("jppfs_cor:DepreciationAndAmortizationOpeCF", context, "連結", "30"),
        ],
        start=start,
        end=end,
    )
    assert record.sales_ttm == 200
    assert record.ebitda_ttm == 130
    assert record.ttm_quality_p_s == quality
    assert record.ttm_quality_ev_ebitda == quality


@pytest.mark.parametrize(
    ("submitted", "quality"),
    [
        ("2026-03-30 15:00", "approximated"),
        ("2026-03-31 15:00", "exact"),
        ("2026-03-30T16:00:00Z", "exact"),
        ("not-a-date", "approximated"),
    ],
)
def test_annual_metadata_cannot_end_after_known_submission(submitted, quality):
    record = _parse(
        "120",
        [
            ("jppfs_cor:NetSales", "CurrentYearDuration", "連結", "200"),
        ],
        start=date(2025, 4, 1),
        end=date(2026, 3, 31),
        submitted=submitted,
    )
    assert record.sales_ttm == 200
    assert record.source_submit_datetime == submitted
    assert record.ttm_quality_p_s == quality


_DISCONTINUED_BEFORE_TAX = "jpigp_cor:ProfitLossBeforeTaxFromDiscontinuedOperationsIFRS"


@pytest.mark.parametrize(
    ("marker_rows", "flagged"),
    [
        ([("CurrentYearDuration", "JPY", "1160000000")], True),
        ([("CurrentYearDuration", "JPY", "-145567000")], True),
        (
            [
                ("CurrentYearDuration", "JPY", "1160000000"),
                ("CurrentYearDuration", "JPY", "1160000000"),
            ],
            True,
        ),
        ([], False),
        ([("CurrentYearDuration", "JPY", "0")], False),
        ([("CurrentYearDuration", "JPY", "")], False),
        ([("CurrentYearDuration", "USD", "1160000000")], False),
        ([("Prior1YearDuration", "JPY", "1025000000")], False),
        ([("CurrentYearDuration_SegmentMember", "JPY", "1160000000")], False),
        ([("CurrentYearDuration_NonConsolidatedMember", "JPY", "1160000000")], False),
        (
            [
                ("CurrentYearDuration", "JPY", "1160000000"),
                ("CurrentYearDuration", "JPY", "1025000000"),
            ],
            False,
        ),
        (
            [
                ("CurrentYearDuration", "JPY", "1160000000"),
                ("CurrentYearDuration", "USD", "1160000000"),
            ],
            False,
        ),
    ],
)
def test_reported_discontinued_before_tax_marks_scope_not_cash_amount(marker_rows, flagged):
    # Detached actual S100ZP7S annual consolidated amounts and one standard
    # current pre-tax fact. Alternative contexts/values are synthetic.
    record = _parse(
        "120",
        [
            ("jpigp_cor:RevenueIFRS", "CurrentYearDuration", "連結", "515334000000"),
            (
                "jpigp_cor:NetCashProvidedByUsedInOperatingActivitiesIFRS",
                "CurrentYearDuration",
                "連結",
                "87474000000",
            ),
            (
                "jpigp_cor:PurchaseOfPropertyPlantAndEquipmentInvCFIFRS",
                "CurrentYearDuration",
                "連結",
                "-33408000000",
            ),
            (
                "jpigp_cor:PurchaseOfIntangibleAssetsInvCFIFRS",
                "CurrentYearDuration",
                "連結",
                "-1345000000",
            ),
        ],
        dei_rows=[
            (_CONSOLIDATION_DEI, "FilingDateInstant", "－", "true"),
            ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－", "IFRS"),
            (
                "issuer:ProfitLossBeforeTaxFromDiscontinuedOperationsIFRS",
                "CurrentYearDuration",
                "JPY",
                "999",
            ),
            *[
                (_DISCONTINUED_BEFORE_TAX, context, unit, value)
                for context, unit, value in marker_rows
            ],
        ],
        start=date(2025, 10, 1),
        end=date(2026, 9, 30),
        submitted="2026-12-21 15:30",
    )
    assert (CASH_MARGIN_SCOPE_UNCONFIRMED in record.failure_reasons) is flagged
    assert not has_hard_metric_failure(record.failure_reasons)
    assert record.sales_ttm == 515_334_000_000
    assert record.ocf_ttm == 87_474_000_000
    assert record.capex_ttm == 34_753_000_000
    assert record.fcf_ttm == 52_721_000_000
    assert record.ttm_quality_fcf == "exact"


@pytest.mark.parametrize(
    ("kind", "standard", "declared", "context"),
    [
        ("160", "IFRS", "true", "InterimDuration"),
        ("120", "Japan GAAP", "true", "CurrentYearDuration"),
        ("120", "IFRS", "false", "CurrentYearDuration_NonConsolidatedMember"),
    ],
)
def test_discontinued_marker_does_not_change_other_report_scopes(kind, standard, declared, context):
    prefix = "jpigp_cor:" if standard == "IFRS" else "jppfs_cor:"
    sales = "RevenueIFRS" if standard == "IFRS" else "NetSales"
    cfo = (
        "NetCashProvidedByUsedInOperatingActivitiesIFRS"
        if standard == "IFRS"
        else "NetCashProvidedByUsedInOperatingActivities"
    )
    record = _parse(
        kind,
        [
            (prefix + sales, context, "その他", "200"),
            (prefix + cfo, context, "その他", "100"),
            (_DISCONTINUED_BEFORE_TAX, context, "その他", "90"),
        ],
        dei_rows=[
            (_CONSOLIDATION_DEI, "FilingDateInstant", "－", declared),
            ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－", standard),
        ],
    )
    assert record.sales_ttm == 200
    assert record.ocf_ttm == 100
    assert CASH_MARGIN_SCOPE_UNCONFIRMED not in record.failure_reasons


# Detached actual S100YYLT annual values. The completed-service line is not
# itself proof of company-wide sales; the same-period statutory total is.
_COMPLETED_SERVICE = (
    "jppfs_cor:ContractsCompletedRevOA",
    "CurrentYearDuration",
    "連結",
    "46586000000",
)
_SUMMARY_SALES = (
    "jpcrp_cor:NetSalesSummaryOfBusinessResults",
    "CurrentYearDuration",
    "その他",
    "46586000000",
)
_SERVICE_CASH = (
    (
        "jppfs_cor:NetCashProvidedByUsedInOperatingActivities",
        "CurrentYearDuration",
        "連結",
        "3054000000",
    ),
    (
        "jppfs_cor:PurchaseOfPropertyPlantAndEquipmentInvCF",
        "CurrentYearDuration",
        "連結",
        "-821000000",
    ),
    ("jppfs_cor:PurchaseOfIntangibleAssetsInvCF", "CurrentYearDuration", "連結", "-380000000"),
)
_SERVICE_DEI = (
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－", "Japan GAAP"),
    (_CONSOLIDATION_DEI, "FilingDateInstant", "－", "true"),
    ("jpdei_cor:CurrentFiscalYearStartDateDEI", "FilingDateInstant", "－", "2025-06-01"),
    ("jpdei_cor:CurrentFiscalYearEndDateDEI", "FilingDateInstant", "－", "2026-05-31"),
    ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "－", "2026-05-31"),
)


def _completed_service_case(
    sales_rows=(_COMPLETED_SERVICE, _SUMMARY_SALES),
    *,
    dei_rows=_SERVICE_DEI,
    kind="120",
    start=date(2025, 6, 1),
    end=date(2026, 5, 31),
):
    return _parse(
        kind,
        [*_SERVICE_CASH, *sales_rows],
        start=start,
        end=end,
        submitted="2026-08-25 15:00",
        dei_rows=dei_rows,
        ticker="2153",
        doc_id="S100YYLT",
    )


def test_completed_service_sales_require_matching_statutory_total():
    before = _completed_service_case(())
    after = _completed_service_case()
    assert before.sales_ttm is None
    assert before.fcf_ttm == after.fcf_ttm == 1853000000
    assert after.ocf_ttm == 3054000000
    assert after.capex_ttm == 1201000000
    assert after.sales_ttm == 46586000000
    assert after.ttm_quality_p_s is TTMQuality.EXACT
    assert "metric_unavailable:sales" not in after.failure_reasons


@pytest.mark.parametrize(
    "sales_rows",
    [
        (_COMPLETED_SERVICE,),
        (_SUMMARY_SALES,),
        (_COMPLETED_SERVICE, (*_SUMMARY_SALES[:3], "46586000001")),
        (_COMPLETED_SERVICE, (*_SUMMARY_SALES[:3], "46585000000")),
        (_COMPLETED_SERVICE, (*_SUMMARY_SALES[:3], "－")),
        ((*_COMPLETED_SERVICE[:3], "0"), (*_SUMMARY_SALES[:3], "0")),
        ((*_COMPLETED_SERVICE[:3], "46586000000.1"), (*_SUMMARY_SALES[:3], "46586000000.1")),
        ((*_COMPLETED_SERVICE[:3], "9007199254740992"), (*_SUMMARY_SALES[:3], "9007199254740993")),
        (_COMPLETED_SERVICE, (_SUMMARY_SALES[0], "Prior1YearDuration", *_SUMMARY_SALES[2:])),
        (
            _COMPLETED_SERVICE,
            (_SUMMARY_SALES[0], "CurrentYearDuration_NonConsolidatedMember", *_SUMMARY_SALES[2:]),
        ),
        (
            _COMPLETED_SERVICE,
            (_SUMMARY_SALES[0], "CurrentYearDuration_SegmentMember", *_SUMMARY_SALES[2:]),
        ),
        (("issuer:ContractsCompletedRevOA", *_COMPLETED_SERVICE[1:]), _SUMMARY_SALES),
        (_COMPLETED_SERVICE, _SUMMARY_SALES, (*_COMPLETED_SERVICE[:3], "46586000001")),
        (
            _COMPLETED_SERVICE,
            _SUMMARY_SALES,
            ("jppfs_cor:NetSales", "CurrentYearDuration", "連結", "－"),
        ),
    ],
)
def test_completed_service_sales_never_repair_partial_or_unresolved_sales(sales_rows):
    record = _completed_service_case(sales_rows)
    assert record.sales_ttm is None
    assert record.fcf_ttm == 1853000000
    assert "metric_unavailable:sales" in record.failure_reasons


def test_completed_service_sales_never_repairs_conflicting_preferred_concept():
    record = _completed_service_case(
        (
            _COMPLETED_SERVICE,
            _SUMMARY_SALES,
            ("jppfs_cor:NetSales", "CurrentYearDuration", "連結", "100"),
            ("jppfs_cor:NetSales", "CurrentYearDuration", "連結", "101"),
        )
    )
    assert record.sales_ttm is None
    assert record.fcf_ttm == 1853000000
    assert "metric_conflict:sales" in record.failure_reasons
    assert "metric_unavailable:sales" not in record.failure_reasons


@pytest.mark.parametrize(
    ("element", "value"),
    [
        ("jppfs_cor:NetSales", "0"),
        ("jppfs_cor:NetSales", "50000000000"),
        ("jpcrp_cor:RevenuesFromExternalCustomers", "40000000000"),
    ],
)
def test_primary_sales_remain_authoritative(element, value):
    record = _completed_service_case(
        (_COMPLETED_SERVICE, _SUMMARY_SALES, (element, "CurrentYearDuration", "連結", value))
    )
    assert record.sales_ttm == float(value)


def test_completed_service_sales_require_exact_jpy_and_annual_dei():
    for dei in (
        _SERVICE_DEI[:-1],
        (
            *_SERVICE_DEI,
            ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "－", "2026-05-30"),
        ),
        (*_SERVICE_DEI, (_SUMMARY_SALES[0], "CurrentYearDuration", "USD", "46586000000")),
        (*_SERVICE_DEI, ("jppfs_cor:NetSales", "CurrentYearDuration", "USD", "100")),
        _SERVICE_DEI[1:],
        (_SERVICE_DEI[0], *_SERVICE_DEI[2:]),
        (
            *_SERVICE_DEI,
            ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－", "IFRS"),
        ),
        (
            ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－", "IFRS"),
            *_SERVICE_DEI[1:],
        ),
    ):
        assert _completed_service_case(dei_rows=dei).sales_ttm is None
    assert _completed_service_case(kind="160").sales_ttm is None
    shortened = (
        *_SERVICE_DEI[:2],
        ("jpdei_cor:CurrentFiscalYearStartDateDEI", "FilingDateInstant", "－", "2026-01-01"),
        *_SERVICE_DEI[3:],
    )
    assert _completed_service_case(start=date(2026, 1, 1), dei_rows=shortened).sales_ttm is None


def test_completed_service_sales_do_not_establish_a_statement_scope():
    record = _parse(
        "120",
        [_COMPLETED_SERVICE, _SUMMARY_SALES],
        start=date(2025, 6, 1),
        end=date(2026, 5, 31),
        submitted="2026-08-25 15:00",
        dei_rows=_SERVICE_DEI,
    )
    assert record.consolidation_basis is None
    assert record.sales_ttm is None


def test_completed_service_sales_can_use_the_same_standalone_scope():
    context = "CurrentYearDuration_NonConsolidatedMember"
    declared_individual = (
        _SERVICE_DEI[0],
        (_CONSOLIDATION_DEI, "FilingDateInstant", "－", "false"),
        *_SERVICE_DEI[2:],
    )
    record = _parse(
        "120",
        [
            (element, context, "個別", value)
            for element, _, _, value in (*_SERVICE_CASH, _COMPLETED_SERVICE, _SUMMARY_SALES)
        ],
        start=date(2025, 6, 1),
        end=date(2026, 5, 31),
        submitted="2026-08-25 15:00",
        dei_rows=declared_individual,
    )
    assert record.consolidation_basis == "non_consolidated"
    assert record.sales_ttm == 46586000000


def test_completed_service_sales_do_not_use_rounded_construction_subtotal():
    # S100ZOX8 reports a different standard construction line, and its summary
    # differs by 518,000 JPY. A reported summary never rounds our extracted amount.
    context = "CurrentYearDuration_NonConsolidatedMember"
    record = _parse(
        "120",
        [
            (
                "jppfs_cor:NetSalesOfCompletedConstructionContractsCNS",
                context,
                "個別",
                "26213518000",
            ),
            (_SUMMARY_SALES[0], context, "その他", "26213000000"),
            ("jppfs_cor:NetCashProvidedByUsedInOperatingActivities", context, "個別", "3738959000"),
            ("jppfs_cor:PurchaseOfPropertyPlantAndEquipmentInvCF", context, "個別", "-576137000"),
            ("jppfs_cor:PurchaseOfIntangibleAssetsInvCF", context, "個別", "-15053000"),
        ],
        start=date(2025, 10, 1),
        end=date(2026, 9, 30),
        submitted="2026-12-23 15:00",
        dei_rows=[
            _SERVICE_DEI[0],
            (_CONSOLIDATION_DEI, "FilingDateInstant", "－", "false"),
            ("jpdei_cor:CurrentFiscalYearStartDateDEI", "FilingDateInstant", "－", "2025-10-01"),
            ("jpdei_cor:CurrentFiscalYearEndDateDEI", "FilingDateInstant", "－", "2026-09-30"),
            ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "－", "2026-09-30"),
        ],
        ticker="5921",
        doc_id="S100ZOX8",
    )
    assert record.sales_ttm is None
    assert record.fcf_ttm == 3147769000
    assert "metric_unavailable:sales" in record.failure_reasons


_OPERATING_REVENUE_DEI = (
    *_SERVICE_DEI,
    ("jpdei_cor:SecurityCodeDEI", "FilingDateInstant", "－", "21530"),
    ("jpdei_cor:TypeOfCurrentPeriodDEI", "FilingDateInstant", "－", "FY"),
)
_REVENUE_NET = ("jppfs_cor:NetSales", "CurrentYearDuration", "連結", "1200")
_REVENUE_TOTAL = ("jppfs_cor:OperatingRevenue1", "CurrentYearDuration", "連結", "1250")
_REVENUE_SUMMARY = (
    "jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults",
    "CurrentYearDuration",
    "その他",
    "1250",
)
_REVENUE_OTHER = (
    "jppfs_cor:OtherOperatingRevenue1RevOA",
    "CurrentYearDuration",
    "連結",
    "49",
)
_REVENUE_SECOND = ("jppfs_cor:OperatingRevenue2", "CurrentYearDuration", "連結", "49")
_REVENUE_EXTERNAL = (
    "jpcrp_cor:RevenuesFromExternalCustomers",
    "CurrentYearDuration",
    "その他",
    "1250",
)


def _operating_revenue_case(
    sales_rows=(_REVENUE_NET, _REVENUE_TOTAL, _REVENUE_SUMMARY, _REVENUE_OTHER),
    *,
    dei_rows=_OPERATING_REVENUE_DEI,
    context="CurrentYearDuration",
    kind="120",
):
    return _parse(
        kind,
        [(element, context, label, value) for element, _, label, value in _SERVICE_CASH]
        + list(sales_rows),
        start=date(2025, 6, 1),
        end=date(2026, 5, 31),
        submitted="2026-08-25 15:00",
        dei_rows=dei_rows,
        ticker="2153",
    )


@pytest.mark.parametrize(
    ("secondary", "external"),
    [(_REVENUE_OTHER, (_REVENUE_EXTERNAL,)), (_REVENUE_SECOND, ())],
)
@pytest.mark.parametrize("kind", ["120", "130"])
def test_annual_direct_operating_revenue_with_same_summary_is_not_a_sum(secondary, external, kind):
    record = _operating_revenue_case(
        (_REVENUE_NET, _REVENUE_TOTAL, _REVENUE_TOTAL, _REVENUE_SUMMARY, secondary, *external),
        kind=kind,
    )
    # The independently reported total need not equal the separately rounded components.
    assert record.sales_ttm == 1250
    assert record.ttm_quality_p_s is TTMQuality.EXACT
    assert record.ocf_ttm == 3_054_000_000
    assert record.capex_ttm == 1_201_000_000
    assert record.fcf_ttm == 1_853_000_000


@pytest.mark.parametrize(
    "sales_rows",
    [
        (_REVENUE_NET, _REVENUE_SUMMARY, _REVENUE_OTHER),
        (_REVENUE_NET, _REVENUE_TOTAL, _REVENUE_OTHER),
        (_REVENUE_NET, _REVENUE_TOTAL, _REVENUE_SUMMARY),
        (_REVENUE_NET, _REVENUE_TOTAL, _REVENUE_SUMMARY, _REVENUE_OTHER, _REVENUE_SECOND),
        (_REVENUE_NET, _REVENUE_TOTAL, _REVENUE_SUMMARY, (*_REVENUE_OTHER[:3], "0")),
        (_REVENUE_NET, _REVENUE_TOTAL, _REVENUE_SUMMARY, (*_REVENUE_OTHER[:3], "－")),
        (
            _REVENUE_NET,
            _REVENUE_TOTAL,
            _REVENUE_SUMMARY,
            _REVENUE_OTHER,
            (*_REVENUE_OTHER[:3], "51"),
        ),
        (_REVENUE_NET, _REVENUE_TOTAL, (*_REVENUE_SUMMARY[:3], "1251"), _REVENUE_OTHER),
        (
            _REVENUE_NET,
            _REVENUE_TOTAL,
            _REVENUE_SUMMARY,
            _REVENUE_OTHER,
            (*_REVENUE_TOTAL[:3], "1251"),
        ),
        (
            _REVENUE_NET,
            _REVENUE_TOTAL,
            _REVENUE_OTHER,
            (_REVENUE_SUMMARY[0], "Prior1YearDuration", *_REVENUE_SUMMARY[2:]),
        ),
        (
            _REVENUE_NET,
            _REVENUE_TOTAL,
            _REVENUE_OTHER,
            (
                _REVENUE_SUMMARY[0],
                "CurrentYearDuration_NonConsolidatedMember",
                *_REVENUE_SUMMARY[2:],
            ),
        ),
        (
            _REVENUE_NET,
            _REVENUE_TOTAL,
            _REVENUE_OTHER,
            (_REVENUE_SUMMARY[0], "CurrentYearDuration_SegmentMember", *_REVENUE_SUMMARY[2:]),
        ),
        (
            _REVENUE_NET,
            _REVENUE_TOTAL,
            _REVENUE_SUMMARY,
            ("issuer:OtherOperatingRevenue1RevOA", *_REVENUE_OTHER[1:]),
        ),
        (
            _REVENUE_NET,
            _REVENUE_TOTAL,
            _REVENUE_SUMMARY,
            (*_REVENUE_OTHER[:3], "-49"),
        ),
    ],
)
def test_operating_revenue_never_replaces_sales_without_direct_current_proof(sales_rows):
    record = _operating_revenue_case(sales_rows)
    assert record.sales_ttm == 1200
    assert record.fcf_ttm == 1_853_000_000


@pytest.mark.parametrize(("value", "expected"), [("－", None), ("0", 0), ("-1", -1)])
def test_operating_revenue_keeps_existing_unresolved_zero_or_negative_net_sales(value, expected):
    record = _operating_revenue_case(
        ((*_REVENUE_NET[:3], value), _REVENUE_TOTAL, _REVENUE_SUMMARY, _REVENUE_OTHER)
    )
    assert record.sales_ttm == expected
    assert record.fcf_ttm == 1_853_000_000


def test_operating_revenue_does_not_invent_sales_or_repair_conflicts():
    assert (
        _operating_revenue_case((_REVENUE_TOTAL, _REVENUE_SUMMARY, _REVENUE_OTHER)).sales_ttm
        is None
    )
    assert (
        _operating_revenue_case(
            (
                _REVENUE_NET,
                (*_REVENUE_NET[:3], "1201"),
                _REVENUE_TOTAL,
                _REVENUE_SUMMARY,
                _REVENUE_OTHER,
            )
        ).sales_ttm
        is None
    )
    for extra in (
        ("jpdei_cor:SecurityCodeDEI", "FilingDateInstant", "－", "99990"),
        ("jpdei_cor:TypeOfCurrentPeriodDEI", "FilingDateInstant", "－", "HY"),
        ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "－", "2026-05-30"),
        (_REVENUE_SUMMARY[0], "CurrentYearDuration", "USD", "1250"),
        (_REVENUE_TOTAL[0], "CurrentYearDuration", "USD", "1250"),
        (_REVENUE_OTHER[0], "CurrentYearDuration", "USD", "49"),
    ):
        assert _operating_revenue_case(dei_rows=(*_OPERATING_REVENUE_DEI, extra)).sales_ttm == 1200


def test_operating_revenue_preserves_explicit_standalone_scope():
    context = "CurrentYearDuration_NonConsolidatedMember"
    dei = tuple(
        (element, row_context, unit, "false" if element == _CONSOLIDATION_DEI else value)
        for element, row_context, unit, value in _OPERATING_REVENUE_DEI
    )
    record = _operating_revenue_case(
        tuple(
            (e, context, "個別", value)
            for e, _, _, value in (_REVENUE_NET, _REVENUE_TOTAL, _REVENUE_SUMMARY, _REVENUE_SECOND)
        ),
        context=context,
        dei_rows=dei,
    )
    assert record.consolidation_basis == "non_consolidated"
    assert record.sales_ttm == 1250
    assert record.fcf_ttm == 1_853_000_000


def test_annual_operating_revenue_does_not_confuse_distinct_external_sales():
    record = _operating_revenue_case(
        (
            _REVENUE_NET,
            _REVENUE_TOTAL,
            _REVENUE_SUMMARY,
            _REVENUE_OTHER,
            (*_REVENUE_EXTERNAL[:3], "1251"),
        )
    )
    assert record.sales_ttm == 1250
    assert record.fcf_ttm == 1_853_000_000


@pytest.mark.parametrize(
    ("case", "sales", "failure"),
    [
        ("original", 11524362000, None),
        ("same", 11524362000, None),
        ("missing", None, "metric_unavailable:sales"),
        ("conflict", None, "metric_conflict:sales"),
        ("reverse", None, "metric_conflict:sales"),
        ("zero_conflict", None, "metric_conflict:sales"),
        ("zero", 0, None),
        ("negative", -1, None),
        ("other_context", 11524362000, None),
        ("lower_preference_conflict", 11524362000, None),
        ("preferred_conflict", None, "metric_conflict:sales"),
        ("non_numeric", None, "metric_unavailable:sales"),
        ("nonfinite", None, "metric_unavailable:sales"),
    ],
)
def test_conflicting_current_sales_distinguished_from_unavailable(case, sales, failure):
    from csv import DictReader
    from pathlib import Path

    # Actual retained S100ZPXW excerpt values; all deliberate changes are
    # adversarial synthetic cells, not errors asserted of the actual filing.
    source = Path(__file__).resolve().parents[4] / "fixtures" / "edinet" / "S100ZPXW.tsv"
    with source.open(encoding="utf-8-sig") as body:
        rows = [
            (row["要素ID"], row["コンテキストID"], row["連結・個別"], row["値"])
            for row in DictReader(body, delimiter="\t")
            if row["ユニットID"] == "JPY"
        ]
    net = ("jppfs_cor:NetSales", "CurrentYearDuration", "連結", "11524362000")
    assert rows.count(net) == 1
    replacement = {
        "original": [net],
        "same": [net, net],
        "missing": [],
        "conflict": [net, (*net[:3], "11524362001")],
        "reverse": [(*net[:3], "11524362001"), net],
        "zero_conflict": [net, (*net[:3], "0")],
        "zero": [(*net[:3], "0")],
        "negative": [(*net[:3], "-1")],
        "other_context": [
            net,
            (net[0], "Prior1YearDuration", "連結", "-1"),
            (net[0], "CurrentYearDuration_SegmentMember", "連結", "-1"),
            (net[0], "CurrentYearDuration_NonConsolidatedMember", "個別", "-1"),
        ],
        "lower_preference_conflict": [
            net,
            ("jpcrp_cor:RevenuesFromExternalCustomers", *net[1:3], "123"),
            ("jpcrp_cor:RevenuesFromExternalCustomers", *net[1:3], "124"),
        ],
        "preferred_conflict": [
            net,
            (*net[:3], "11524362001"),
            ("jpcrp_cor:RevenuesFromExternalCustomers", *net[1:3], "123"),
        ],
        "non_numeric": [net, (*net[:3], "－")],
        "nonfinite": [net, (*net[:3], "NaN")],
    }[case]
    record = _parse(
        "120",
        [r for r in rows if r != net] + replacement,
        start=date(2025, 10, 1),
        end=date(2026, 9, 30),
        submitted="2026-12-22 16:13",
        ticker="6466",
        doc_id="S100ZPXW",
        dei_rows=[
            ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－", "Japan GAAP"),
            (_CONSOLIDATION_DEI, "FilingDateInstant", "－", "true"),
        ],
    )
    assert record.sales_ttm == sales
    assert [r for r in record.failure_reasons if r.endswith(":sales")] == (
        [] if failure is None else [failure]
    )
    assert record.ocf_ttm == 2042812000
    assert record.capex_ttm == 780901000
    assert record.fcf_ttm == 1261911000
    assert not has_hard_metric_failure(record.failure_reasons)

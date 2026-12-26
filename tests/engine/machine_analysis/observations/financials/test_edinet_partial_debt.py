"""Unsupported current debt is not silently omitted from exact net cash (#2196)."""

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from tests.helpers.edinet_csv_zip import csv_archive

from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
    build_financial_snapshot,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_financials.reported_flows import (
    financial_observation_payload,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.metric_quality import TTMQuality

UNSUPPORTED = ("BorrowedMoneyLiabilitiesBNK", "ShortTermBondsPayable")


def parse(
    rows, *, kind="120", instant="CurrentYearInstant", consolidated=True, standard="Japan GAAP"
):
    suffix = "" if consolidated else "_NonConsolidatedMember"
    rows = [
        ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－", standard),
        (
            "jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI",
            "FilingDateInstant",
            "－",
            "true" if consolidated else "false",
        ),
        ("jppfs_cor:CashAndCashEquivalents", f"{instant}{suffix}", "JPY", "90045500000000"),
        ("jppfs_cor:CommercialPapersLiabilities", f"{instant}{suffix}", "JPY", "3421893000000"),
        ("jppfs_cor:BondsPayable", f"{instant}{suffix}", "JPY", "15790570000000"),
        *rows,
    ]
    text = "要素ID\tコンテキストID\tユニットID\t値\n" + "\n".join("\t".join(r) for r in rows)
    return parse_csv_zip_metric_record(
        ticker="8306",
        doc_id="S100TEST",
        doc_type_code=kind,
        content=csv_archive(text, encoding="utf-16-le"),
        submit_datetime="2026-06-24 15:39",
        period_start=date(2025, 4, 1),
        period_end=date(2026, 3, 31),
    )


def test_public_bank_balances_do_not_become_a_complete_debt_subtotal():
    # MUFG FY2026 company iXBRL, CurrentYearInstant = 2026-03-31, scale=6.
    # https://www.mufg.jp/dam/ir/report/security_report/zip/mufg_202603_xbrl.zip
    # Public balances projected to native CSV columns, not a retained type=5 ZIP.
    record = parse(
        [
            ("jppfs_cor:BorrowedMoneyLiabilitiesBNK", "CurrentYearInstant", "JPY", "9359997000000"),
            ("jppfs_cor:ShortTermBondsPayable", "CurrentYearInstant", "JPY", "1217464000000"),
        ]
    )
    assert record.cash == 90_045_500_000_000
    assert record.debt is None
    assert record.net_cash is None
    assert record.ttm_quality_net_cash == "unavailable"
    for tag in UNSUPPORTED:
        assert f"unsupported_debt_component:jppfs_cor:{tag}" in record.failure_reasons
    assert "metric_unavailable:debt" in record.failure_reasons
    # Synthetic, nonmissing ratio denominators prove propagation rather than a
    # ratio that was null already. They are not MUFG EBITDA or market value.
    record = replace(record, ebitda_ttm=100.0, ttm_quality_ev_ebitda=TTMQuality.EXACT)
    summary = JQuantsFinancialSummary(
        ticker="8306",
        disclosed_at=date(2026, 5, 15),
        fiscal_period="FY",
        fiscal_year_end=date(2026, 3, 31),
        period_start=date(2025, 4, 1),
        period_end=date(2026, 3, 31),
        document_type="FYFinancialStatements_Consolidated_JP",
        shares_outstanding=100.0,
        treasury_shares=0.0,
    )
    snapshot = build_financial_snapshot(
        1e12,
        [summary],
        record,
        DEFAULT_TTM_RULES,
        adjustment_events=(),
        asof_date=date(2026, 11, 13),
    )
    payload = financial_observation_payload(snapshot, record)
    assert payload["market_cap"] == 1e14
    assert payload["edinet_reported_flows"]["amounts"]["ebitda"] == 100.0
    assert payload["debt"] is None
    assert payload["net_cash"] is None
    assert payload["net_cash_to_market_cap"] is None
    assert payload["ev_ebitda"] is None
    balances = payload["edinet_reported_balances"]
    assert balances["amounts"]["cash"] == record.cash
    assert balances["amounts"]["debt"] is None
    assert balances["amounts"]["net_cash"] is None
    assert (
        "unsupported_debt_component:jppfs_cor:BorrowedMoneyLiabilitiesBNK"
        in balances["failure_reasons"]
    )


@pytest.mark.parametrize("tag", UNSUPPORTED)
@pytest.mark.parametrize(
    ("values", "unit"),
    [(["10"], "JPY"), (["-10"], "JPY"), (["－"], "JPY"), (["10", "20"], "JPY"), (["0"], "USD")],
)
@pytest.mark.parametrize(
    ("kind", "instant"),
    [("120", "CurrentYearInstant"), ("160", "InterimInstant"), ("140", "CurrentQuarterInstant")],
)
def test_nonzero_or_unresolved_selected_balance_blocks_partial_debt(
    tag, values, unit, kind, instant
):
    record = parse(
        [(f"jppfs_cor:{tag}", instant, unit, value) for value in values], kind=kind, instant=instant
    )
    assert record.debt is None
    assert record.net_cash is None
    assert record.ttm_quality_net_cash == "unavailable"
    assert f"unsupported_debt_component:jppfs_cor:{tag}" in record.failure_reasons


@pytest.mark.parametrize("tag", UNSUPPORTED)
@pytest.mark.parametrize("value", ["0", "-"])
def test_explicit_zero_is_not_an_unobserved_additional_balance(tag, value):
    record = parse([(f"jppfs_cor:{tag}", "CurrentYearInstant", "JPY", value)])
    assert record.debt == 19_212_463_000_000
    assert record.net_cash == 70_833_037_000_000
    assert not any(
        reason.startswith("unsupported_debt_component:") for reason in record.failure_reasons
    )


@pytest.mark.parametrize("tag", UNSUPPORTED)
@pytest.mark.parametrize(
    "context",
    [
        "Prior1YearInstant",
        "CurrentYearInstant_NonConsolidatedMember",
        "CurrentYearInstant_SegmentMember",
        "CurrentYearDuration",
    ],
)
def test_nonselected_scope_or_duration_cannot_block_selected_balance(tag, context):
    record = parse([(f"jppfs_cor:{tag}", context, "JPY", "10")])
    assert record.debt == 19_212_463_000_000
    assert not any(
        reason.startswith("unsupported_debt_component:") for reason in record.failure_reasons
    )


@pytest.mark.parametrize("tag", UNSUPPORTED)
def test_nonconsolidated_selected_balance_also_blocks_partial_debt(tag):
    record = parse(
        [(f"jppfs_cor:{tag}", "CurrentYearInstant_NonConsolidatedMember", "JPY", "10")],
        consolidated=False,
    )
    assert record.consolidation_basis == "non_consolidated"
    assert record.debt is None
    assert record.net_cash is None


def test_issuer_homonyms_and_cash_flow_changes_are_not_balance_components():
    record = parse(
        [(f"issuer:{tag}", "CurrentYearInstant", "JPY", "10") for tag in UNSUPPORTED]
        + [
            (
                "jppfs_cor:NetIncreaseDecreaseInBorrowedMoneyOpeCF",
                "CurrentYearDuration",
                "JPY",
                "10",
            )
        ]
    )
    assert record.debt == 19_212_463_000_000


def test_declared_ifrs_ignores_japanese_gaap_reference_balances():
    rows = [(f"jppfs_cor:{tag}", "CurrentYearInstant", "JPY", "10") for tag in UNSUPPORTED]
    rows += [
        (f"jpigp_cor:{tag}", "CurrentYearInstant", "JPY", "20")
        for tag in [
            "BondsAndBorrowingsCLIFRS",
            "BondsAndBorrowingsNCLIFRS",
            "LeaseLiabilitiesCLIFRS",
            "LeaseLiabilitiesNCLIFRS",
        ]
    ]
    rows.append(("jpigp_cor:CashAndCashEquivalentsIFRS", "CurrentYearInstant", "JPY", "100"))
    record = parse(rows, standard="IFRS")
    assert record.debt == 80
    assert record.net_cash == 20
    assert record.ttm_quality_net_cash == "exact"


def parse_reported_bank_debt(
    bank_rows,
    *,
    kind="160",
    instant="InterimInstant",
    consolidated=True,
    standard="Japan GAAP",
):
    suffix = "" if consolidated else "_NonConsolidatedMember"
    ctx = instant + suffix
    duration = ("CurrentYearDuration" if kind == "120" else "InterimDuration") + suffix
    rows = [
        ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－", standard),
        (
            "jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI",
            "FilingDateInstant",
            "－",
            "true" if consolidated else "false",
        ),
        ("jppfs_cor:CashAndDeposits", ctx, "JPY", "2000000000"),
        ("jppfs_cor:Assets", ctx, "JPY", "20000000000"),
        ("jppfs_cor:NetSales", duration, "JPY", "340000000"),
        (
            "jppfs_cor:ShortTermLoansPayable",
            "Prior1YearInstant",
            "JPY",
            "987654321000",
        ),
        ("jppfs_cor:CurrentPortionOfBonds", "Prior1YearInstant", "JPY", "987654321000"),
        *(("jppfs_cor:" + tag, ctx, unit, value) for tag, unit, value in bank_rows),
    ]
    return parse_csv_zip_metric_record(
        ticker="1234",
        doc_id="S100TEST",
        doc_type_code=kind,
        content=csv_archive(
            "要素ID\tコンテキストID\tユニットID\t値\n" + "\n".join("\t".join(r) for r in rows)
        ),
        submit_datetime="2026-12-10 15:39",
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 8) if kind == "120" else date(2026, 10, 31),
    )


SHORT = "ShortTermLoansPayable"
DUE = "CurrentPortionOfLongTermLoansPayable"
LONG = "LongTermLoansPayable"
BOND = "BondsPayable"
BOND_DUE = "CurrentPortionOfBonds"


@pytest.mark.parametrize(
    ("kind", "instant", "consolidated", "bank_rows", "expected"),
    [
        pytest.param(
            "120",
            "CurrentYearInstant",
            True,
            [
                (SHORT, "JPY", "13644617000"),
                (DUE, "JPY", "－"),
                (LONG, "JPY", "－"),
                ("LeaseObligationsCL", "JPY", "155862000"),
                ("LeaseObligationsNCL", "JPY", "407521000"),
            ],
            14_208_000_000,
            id="9444-stub-year-consolidated",
        ),
        pytest.param(
            "120",
            "CurrentYearInstant",
            True,
            [
                (SHORT, "JPY", "780000000"),
                (DUE, "JPY", "145098000"),
                (LONG, "JPY", "538868000"),
                (BOND_DUE, "JPY", "36000000"),
                (BOND, "JPY", "－"),
                ("LeaseObligationsCL", "JPY", "25200000"),
                ("LeaseObligationsNCL", "JPY", "49421000"),
            ],
            1_574_587_000,
            id="4657-current-bond-only-consolidated",
        ),
        pytest.param(
            "120",
            "CurrentYearInstant",
            True,
            [
                (SHORT, "JPY", "1300000000"),
                (DUE, "JPY", "330774000"),
                (LONG, "JPY", "925353000"),
                (BOND_DUE, "JPY", "－"),
                ("LeaseObligationsCL", "JPY", "27249000"),
                ("LeaseObligationsNCL", "JPY", "67706000"),
            ],
            2_651_082_000,
            id="3439-current-bond-nil-consolidated",
        ),
        pytest.param(
            "160",
            "InterimInstant",
            False,
            [(SHORT, "JPY", "400000000"), (DUE, "JPY", "－")],
            400_000_000,
            id="5367-interim-standalone",
        ),
        pytest.param(
            "160",
            "InterimInstant",
            True,
            [
                (SHORT, "JPY", "－"),
                (DUE, "JPY", "6160031000"),
                (LONG, "JPY", "8093126000"),
                ("LeaseObligationsNCL", "JPY", "254139000"),
            ],
            14_507_296_000,
            id="3843-interim-consolidated",
        ),
    ],
)
def test_reported_native_bank_debt_remains_visible_but_does_not_feed_ratios(
    kind, instant, consolidated, bank_rows, expected
):
    record = parse_reported_bank_debt(
        bank_rows, kind=kind, instant=instant, consolidated=consolidated
    )
    assert record.debt == expected
    assert record.reported_debt_lower_bound == expected
    assert record.debt_is_lower_bound
    assert "metric_unavailable:debt" not in record.failure_reasons
    assert record.net_cash is None
    assert record.ttm_quality_net_cash == TTMQuality.UNAVAILABLE
    if kind == "120":
        assert record.ttm_quality_p_s == TTMQuality.APPROXIMATED

    # The model has market capitalization, cash and explicit annual EBITDA.
    # These must not accidentally re-enable the ordinary EV or net cash formula.
    record = replace(record, ebitda_ttm=1e9, ttm_quality_ev_ebitda=TTMQuality.EXACT)
    statement = JQuantsFinancialSummary(
        ticker="1234",
        disclosed_at=date(2026, 11, 12),
        fiscal_period="FY",
        fiscal_year_end=date(2026, 10, 31),
        period_start=date(2025, 11, 1),
        period_end=date(2026, 10, 31),
        document_type=(
            "FYFinancialStatements_Consolidated_JP"
            if consolidated
            else "FYFinancialStatements_NonConsolidated_JP"
        ),
        total_assets=20e9,
        shares_outstanding=10_000_000.0,
        treasury_shares=0.0,
    )
    snapshot = build_financial_snapshot(
        1000,
        [statement],
        record,
        DEFAULT_TTM_RULES,
        adjustment_events=(),
        asof_date=date(2026, 12, 22),
    )
    assert snapshot.market_cap == 10e9
    payload = financial_observation_payload(snapshot, record)
    assert payload["debt"] is None
    amounts = payload["edinet_reported_balances"]["amounts"]
    assert amounts["debt"] is amounts["net_cash"] is None
    assert amounts["reported_debt_lower_bound"] == expected
    assert payload["edinet_reported_balances"]["interpretation"] == (
        "reported_debt_components_lower_bound_not_total_debt"
    )
    assert payload["net_cash"] is payload["net_cash_to_market_cap"] is payload["ev_ebitda"] is None

    rejected = build_financial_snapshot(
        1000,
        [replace(statement, total_assets=2e9)],
        record,
        DEFAULT_TTM_RULES,
        adjustment_events=(),
        asof_date=date(2026, 12, 22),
    )
    rejected_payload = financial_observation_payload(rejected, record)
    assert "entity_scale_mismatch" in rejected_payload["edinet_failure_reasons"]
    assert (
        "reported_debt_lower_bound" not in rejected_payload["edinet_reported_balances"]["amounts"]
    )


@pytest.mark.parametrize(
    ("bank_rows", "standard"),
    [
        ([(SHORT, "JPY", "－"), (LONG, "JPY", "－")], "Japan GAAP"),
        ([(SHORT, "JPY", "10"), (LONG, "JPY", "")], "Japan GAAP"),
        ([(SHORT, "JPY", "10"), (LONG, "USD", "－")], "Japan GAAP"),
        ([(SHORT, "JPY", "10"), (LONG, "JPY", "－"), (LONG, "JPY", "11")], "Japan GAAP"),
        ([(SHORT, "JPY", "10"), (LONG, "JPY", "－"), (DUE, "JPY", "-11")], "Japan GAAP"),
        ([(SHORT, "JPY", "10"), ("LeaseObligationsCL", "JPY", "－")], "Japan GAAP"),
        (
            [(SHORT, "JPY", "10"), (LONG, "JPY", "－"), ("ShortTermBondsPayable", "JPY", "5")],
            "Japan GAAP",
        ),
        ([(SHORT, "JPY", "10"), (LONG, "JPY", "－")], "IFRS"),
    ],
)
def test_unverified_debt_does_not_become_a_lower_bound(bank_rows, standard):
    record = parse_reported_bank_debt(bank_rows, standard=standard)
    assert record.debt is None
    assert not record.debt_is_lower_bound
    assert record.net_cash is None


@pytest.mark.parametrize(
    "rows",
    [
        [(SHORT, "JPY", "10")],
        [(SHORT, "JPY", "10"), (BOND_DUE, "JPY", "0")],
        [(BOND_DUE, "JPY", "1")],
        [(SHORT, "JPY", "10"), (BOND_DUE, "JPY", "1"), (LONG, "JPY", "－")],
    ],
)
def test_nonexclusive_or_unconfirmed_current_bond_keeps_debt_unavailable(rows):
    record = parse_reported_bank_debt([(BOND, "JPY", "－"), *rows])
    assert record.reported_debt_lower_bound is None
    assert record.debt is record.net_cash is None


@pytest.mark.parametrize(
    "bond_rows",
    [
        [(BOND, "JPY", "")],
        [(BOND, "USD", "－")],
        [(BOND, "JPY", "－"), (BOND, "JPY", "5")],
        [(BOND, "JPY", "－"), ("ShortTermBondsPayable", "JPY", "5")],
    ],
)
def test_unusable_or_unsupported_bond_is_not_a_lower_bound(bond_rows):
    record = parse_reported_bank_debt([(SHORT, "JPY", "10"), (BOND_DUE, "JPY", "1"), *bond_rows])
    assert record.reported_debt_lower_bound is None
    assert record.debt is record.net_cash is None


def test_3439_native_current_bond_nil_preserves_confirmed_debt_lower_bound():
    fixture = Path(__file__).parents[4] / "fixtures" / "edinet" / "S100Z3JA.tsv"
    record = parse_csv_zip_metric_record(
        ticker="3439",
        doc_id="S100Z3JA",
        doc_type_code="120",
        content=csv_archive(fixture.read_text(encoding="utf-8"), encoding="utf-16-le"),
        submit_datetime="2026-09-24 09:45",
        period_start=date(2025, 7, 1),
        period_end=date(2026, 6, 30),
    )
    assert record.consolidation_basis == "consolidated"
    assert record.cash == 4_704_521_000
    assert record.debt == record.reported_debt_lower_bound == 2_651_082_000
    assert record.net_cash is None
    assert record.ttm_quality_net_cash == TTMQuality.UNAVAILABLE
    assert record.fcf_ttm == 282_023_000
    assert record.financing_lease_repayments_cash_effect == -35_976_000


@pytest.mark.parametrize(
    "bond_rows",
    [
        [(BOND_DUE, "JPY", "")],
        [(BOND_DUE, "USD", "－")],
        [(BOND_DUE, "JPY", "－"), (BOND_DUE, "JPY", "5")],
        [(BOND_DUE, "JPY", "－"), (BOND, "JPY", "－")],
        [(BOND_DUE, "JPY", "－"), ("LeaseObligationsCL", "JPY", "－")],
        [(BOND_DUE, "JPY", "－"), ("ShortTermBondsPayable", "JPY", "5")],
        [(BOND_DUE, "JPY", "－"), ("LeaseObligationsCL", "JPY", "-5")],
    ],
)
def test_unverified_current_bond_or_other_debt_blocks_new_lower_bound(bond_rows):
    record = parse_reported_bank_debt(
        [(SHORT, "JPY", "10"), (DUE, "JPY", "20"), (LONG, "JPY", "30"), *bond_rows]
    )
    assert record.reported_debt_lower_bound is None
    assert record.debt is record.net_cash is None


def test_current_bond_nil_does_not_relax_bank_scope_requirement():
    record = parse_reported_bank_debt([(SHORT, "JPY", "10"), (BOND_DUE, "JPY", "－")])
    assert record.reported_debt_lower_bound is None
    assert record.debt is record.net_cash is None


@pytest.mark.parametrize(("short", "due"), [("10", "NaN"), ("10", "Infinity"), ("1e308", "1e308")])
def test_invalid_or_overflowing_bank_debt_keeps_the_observation(short, due):
    record = parse_reported_bank_debt(
        [(SHORT, "JPY", short), (DUE, "JPY", due), (LONG, "JPY", "－")]
    )
    assert record.debt is None
    assert record.reported_debt_lower_bound is None
    assert record.net_cash is None
    assert "metric_unavailable:debt" in record.failure_reasons


def test_numeric_and_explicit_zero_bank_debt_keep_the_existing_calculation():
    record = parse_reported_bank_debt(
        [(SHORT, "JPY", "10000000"), (DUE, "JPY", "-"), (LONG, "JPY", "20000000")]
    )
    assert record.debt == 30_000_000
    assert not record.debt_is_lower_bound
    assert record.net_cash == 1_970_000_000
    assert record.ttm_quality_net_cash == TTMQuality.EXACT


GAS_MIXED = "CurrentPortionOfNoncurrentLiabilitiesCLGAS"
GAS_REASON = f"mixed_debt_component:jppfs_cor:{GAS_MIXED}"


@pytest.mark.parametrize(
    ("ticker", "doc_id", "cash", "debt_floor", "sales", "ocf"),
    [
        ("9534", "S100ZEYP", 2_093_000_000, 41_951_000_000, 71_690_000_000, 10_926_000_000),
        ("9535", "S100ZCO5", 14_874_000_000, 35_452_000_000, 42_662_000_000, 1_389_000_000),
        ("9537", "S100ZEJJ", 7_171_877_000, 45_062_000, 27_760_525_000, 2_752_729_000),
    ],
)
def test_gas_native_selected_balance_is_only_the_known_debt_floor(
    ticker, doc_id, cash, debt_floor, sales, ocf
):
    # Fixed 12/25 native type=5 ZIP excerpts. Raw archive hashes are in the fixture README.
    fixture = Path(__file__).parents[4] / "fixtures" / "edinet" / f"{doc_id}.tsv"
    record = parse_csv_zip_metric_record(
        ticker=ticker,
        doc_id=doc_id,
        doc_type_code="160",
        content=csv_archive(fixture.read_text(encoding="utf-8"), encoding="utf-16-le"),
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
    )
    assert record.consolidation_basis == "consolidated"
    assert record.source_doc_id == doc_id
    assert record.cash == cash
    assert record.debt == record.reported_debt_lower_bound == debt_floor
    assert GAS_REASON in record.failure_reasons
    assert "metric_unavailable:debt" not in record.failure_reasons
    assert record.net_cash is None
    assert record.ttm_quality_net_cash == TTMQuality.UNAVAILABLE
    assert record.sales_ttm == sales
    assert record.ocf_ttm == ocf

    # Nonmissing synthetic denominators prove this flag blocks the exact ratios,
    # while the existing observation remains available to research. They are not
    # the issuer's 12-month values or market capitalization.
    statement = JQuantsFinancialSummary(
        ticker=ticker,
        disclosed_at=date(2026, 11, 12),
        fiscal_period="FY",
        fiscal_year_end=date(2026, 9, 30),
        period_start=date(2025, 10, 1),
        period_end=date(2026, 9, 30),
        document_type="FYFinancialStatements_Consolidated_JP",
        total_assets=record.total_assets,
        shares_outstanding=10_000_000.0,
        treasury_shares=0.0,
    )
    annualized = replace(record, ebitda_ttm=1e9, ttm_quality_ev_ebitda=TTMQuality.EXACT)
    snapshot = build_financial_snapshot(
        1000,
        [statement],
        annualized,
        DEFAULT_TTM_RULES,
        adjustment_events=(),
        asof_date=date(2026, 12, 25),
    )
    payload = financial_observation_payload(snapshot, annualized)
    assert snapshot.market_cap == 10e9
    assert payload["debt"] is payload["net_cash"] is payload["net_cash_to_market_cap"] is None
    assert payload["ev_ebitda"] is None
    balances = payload["edinet_reported_balances"]
    assert balances["amounts"]["reported_debt_lower_bound"] == debt_floor
    assert balances["amounts"]["debt"] is balances["amounts"]["net_cash"] is None
    assert balances["source_doc_id"] == doc_id
    assert balances["interpretation"] == "reported_debt_components_lower_bound_not_total_debt"


@pytest.mark.parametrize(
    "mixed_rows",
    [
        [(GAS_MIXED, "JPY", "100")],
        [(GAS_MIXED, "JPY", "－")],
        [(GAS_MIXED, "JPY", "0"), (GAS_MIXED, "JPY", "100")],
        [(GAS_MIXED, "USD", "0")],
        [(GAS_MIXED, "JPY", "0"), (GAS_MIXED, "USD", "0")],
        [(GAS_MIXED, "JPY", "-100")],
    ],
)
@pytest.mark.parametrize(
    ("kind", "instant", "consolidated"),
    [
        ("120", "CurrentYearInstant", True),
        ("160", "InterimInstant", True),
        ("160", "InterimInstant", False),
        ("140", "CurrentQuarterInstant", True),
    ],
)
def test_selected_unresolved_mixed_gas_balance_never_augments_known_debt(
    mixed_rows, kind, instant, consolidated
):
    record = parse_reported_bank_debt(
        [(SHORT, "JPY", "10"), (LONG, "JPY", "20"), *mixed_rows],
        kind=kind,
        instant=instant,
        consolidated=consolidated,
    )
    assert record.debt == record.reported_debt_lower_bound == 30
    assert record.net_cash is None
    assert GAS_REASON in record.failure_reasons


@pytest.mark.parametrize("explicit_zero", ["0", "-"])
def test_explicit_zero_mixed_gas_balance_does_not_degrade_exact_subtotal(explicit_zero):
    record = parse_reported_bank_debt([(LONG, "JPY", "20"), (GAS_MIXED, "JPY", explicit_zero)])
    assert record.debt == 20
    assert record.net_cash == 1_999_999_980
    assert not record.debt_is_lower_bound
    assert GAS_REASON not in record.failure_reasons


@pytest.mark.parametrize(
    ("tag", "context"),
    [
        (f"jppfs_cor:{GAS_MIXED}", "Prior1YearInstant"),
        (f"jppfs_cor:{GAS_MIXED}", "CurrentYearInstant_NonConsolidatedMember"),
        (f"jppfs_cor:{GAS_MIXED}", "CurrentYearInstant_SegmentMember"),
        (f"jppfs_cor:{GAS_MIXED}", "CurrentYearDuration"),
        (f"issuer:{GAS_MIXED}", "CurrentYearInstant"),
    ],
)
def test_old_other_scope_duration_or_homonym_is_not_a_selected_mixed_gas_balance(tag, context):
    record = parse([(tag, context, "JPY", "100")])
    assert record.debt == 19_212_463_000_000
    assert not record.debt_is_lower_bound
    assert GAS_REASON not in record.failure_reasons


@pytest.mark.parametrize(
    "known_rows",
    [
        [],
        [(SHORT, "JPY", "0")],
        [(SHORT, "JPY", "10"), (LONG, "JPY", "-5")],
        [(SHORT, "JPY", "10"), (LONG, "USD", "5")],
        [(SHORT, "JPY", "10"), (LONG, "JPY", "")],
        [(SHORT, "JPY", "10"), (LONG, "JPY", "－"), (LONG, "JPY", "5")],
        [(SHORT, "JPY", "10"), (LONG, "JPY", "5"), (LONG, "JPY", "7")],
        [(SHORT, "JPY", "NaN")],
        [(SHORT, "JPY", "1e308"), (LONG, "JPY", "1e308")],
    ],
)
def test_mixed_gas_balance_cannot_create_debt_floor_from_unverified_components(known_rows):
    record = parse_reported_bank_debt([*known_rows, (GAS_MIXED, "JPY", "100")])
    assert record.debt is record.reported_debt_lower_bound is record.net_cash is None
    assert not record.debt_is_lower_bound
    assert GAS_REASON in record.failure_reasons


def test_explicit_nil_debt_component_does_not_erase_confirmed_mixed_gas_lower_bound():
    record = parse_reported_bank_debt(
        [(SHORT, "JPY", "10"), (LONG, "JPY", "－"), (GAS_MIXED, "JPY", "100")]
    )
    assert record.debt == record.reported_debt_lower_bound == 10
    assert record.net_cash is None
    assert GAS_REASON in record.failure_reasons


def test_mixed_gas_balance_does_not_relax_unsupported_bank_debt_handling():
    record = parse_reported_bank_debt(
        [(SHORT, "JPY", "10"), (GAS_MIXED, "JPY", "100"), (UNSUPPORTED[0], "JPY", "1")]
    )
    assert record.debt is record.net_cash is None
    assert not record.debt_is_lower_bound
    assert f"unsupported_debt_component:jppfs_cor:{UNSUPPORTED[0]}" in record.failure_reasons


def test_gas_reference_balance_does_not_contaminate_declared_ifrs():
    rows = [(f"jppfs_cor:{GAS_MIXED}", "CurrentYearInstant", "JPY", "100")]
    rows += [
        (f"jpigp_cor:{tag}", "CurrentYearInstant", "JPY", "20")
        for tag in (
            "BondsAndBorrowingsCLIFRS",
            "BondsAndBorrowingsNCLIFRS",
            "LeaseLiabilitiesCLIFRS",
            "LeaseLiabilitiesNCLIFRS",
        )
    ]
    rows.append(("jpigp_cor:CashAndCashEquivalentsIFRS", "CurrentYearInstant", "JPY", "100"))
    record = parse(rows, standard="IFRS")
    assert record.debt == 80
    assert record.net_cash == 20
    assert not record.debt_is_lower_bound
    assert GAS_REASON not in record.failure_reasons


@pytest.mark.parametrize("same_scope", [False, True])
def test_mixed_gas_marker_cannot_select_statement_scope_without_dei(same_scope):
    solo = "CurrentYearInstant_NonConsolidatedMember"
    mixed_context = solo if same_scope else "CurrentYearInstant"
    rows = [
        ("jppfs_cor:CashAndDeposits", solo, "JPY", "100"),
        ("jppfs_cor:LongTermLoansPayable", solo, "JPY", "20"),
        (f"jppfs_cor:{GAS_MIXED}", mixed_context, "JPY", "40"),
        (
            "jppfs_cor:NetCashProvidedByUsedInOperatingActivities",
            "CurrentYearDuration_NonConsolidatedMember",
            "JPY",
            "50",
        ),
    ]
    record = parse_csv_zip_metric_record(
        ticker="1234",
        doc_id="S100TEST",
        doc_type_code="120",
        content=csv_archive(
            "要素ID\tコンテキストID\tユニットID\t値\n" + "\n".join("\t".join(r) for r in rows)
        ),
    )
    assert record.consolidation_basis == "non_consolidated"
    assert record.cash == 100
    assert record.ocf_ttm == 50
    assert record.debt == 20
    assert record.debt_is_lower_bound is same_scope
    assert record.net_cash == (None if same_scope else 80)
    assert (GAS_REASON in record.failure_reasons) is same_scope


def test_mixed_gas_marker_alone_does_not_establish_declared_consolidated_scope():
    rows = [
        ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－", "Japan GAAP"),
        (
            "jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI",
            "FilingDateInstant",
            "－",
            "true",
        ),
        (f"jppfs_cor:{GAS_MIXED}", "CurrentYearInstant", "JPY", "40"),
        ("jppfs_cor:CashAndDeposits", "CurrentYearInstant_NonConsolidatedMember", "JPY", "100"),
    ]
    record = parse_csv_zip_metric_record(
        ticker="1234",
        doc_id="S100TEST",
        doc_type_code="120",
        content=csv_archive(
            "要素ID\tコンテキストID\tユニットID\t値\n" + "\n".join("\t".join(r) for r in rows)
        ),
    )
    assert record.consolidation_basis is None
    assert record.cash is record.debt is record.net_cash is None
    assert "consolidated_dei_no_supported_current_facts" in record.failure_reasons

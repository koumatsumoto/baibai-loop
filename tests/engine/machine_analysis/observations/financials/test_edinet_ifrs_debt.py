"""IFRS aggregate debt includes explicit leases, without inferred missing balances."""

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

_COMPONENTS = (
    "BondsAndBorrowingsCLIFRS",
    "BondsAndBorrowingsNCLIFRS",
    "LeaseLiabilitiesCLIFRS",
    "LeaseLiabilitiesNCLIFRS",
)


@pytest.mark.parametrize(
    ("doc_id", "ticker", "kind", "period_start", "period_end", "debt", "net_cash"),
    [
        ("S100YG7Z", "6803", "120", date(2025, 4, 1), date(2026, 3, 31), 3575000000, -1402000000),
        ("S100Z3FV", "6030", "120", date(2025, 7, 1), date(2026, 6, 30), 10424656000, 2839036000),
        (
            "S100ZCHE",
            "285A",
            "160",
            date(2026, 4, 1),
            date(2027, 3, 31),
            802729000000,
            594604000000,
        ),
    ],
)
def test_native_ifrs_debt_includes_current_and_noncurrent_leases(
    doc_id, ticker, kind, period_start, period_end, debt, net_cash
):
    fixture = Path(__file__).parents[4] / "fixtures" / "edinet" / f"{doc_id}.tsv"
    record = parse_csv_zip_metric_record(
        ticker=ticker,
        doc_id=doc_id,
        doc_type_code=kind,
        content=csv_archive(fixture.read_text(), encoding="utf-16-le"),
        period_start=period_start,
        period_end=period_end,
    )
    assert record.consolidation_basis == "consolidated"
    assert record.debt == debt
    assert record.net_cash == net_cash
    assert record.ttm_quality_net_cash == "exact"
    assert record.ttm_quality_pcfr == ("exact" if kind == "120" else "approximated")
    assert record.source_doc_id == doc_id
    # Fiscal-year metadata is retained, not relabelled as the interim BS date.
    assert record.source_period_end == period_end
    assert "metric_unavailable:debt" not in record.failure_reasons


def _parse(rows: list[tuple[str, str, str, str]]):
    text = "要素ID\tコンテキストID\tユニットID\t値\n"
    text += "jpdei_cor:AccountingStandardsDEI\tFilingDateInstant\t－\tIFRS\n"
    text += "jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI\tFilingDateInstant\t－\ttrue\n"
    text += "jpigp_cor:CashAndCashEquivalentsIFRS\tCurrentYearInstant\tJPY\t1000\n"
    text += "\n".join("\t".join(row) for row in rows)
    return parse_csv_zip_metric_record(
        ticker="0000",
        doc_id="S100TEST",
        doc_type_code="120",
        content=csv_archive(text, encoding="utf-16-le"),
    )


def _components(value: str = "10") -> list[tuple[str, str, str, str]]:
    return [(f"jpigp_cor:{name}", "CurrentYearInstant", "JPY", value) for name in _COMPONENTS]


@pytest.mark.parametrize("component", range(4))
@pytest.mark.parametrize(
    "unusable",
    ["absent", "nil", "currency", "conflict", "prior", "individual", "segment", "issuer"],
)
def test_ifrs_exact_debt_requires_all_four_usable_same_scope_components(component, unusable):
    rows = _components()
    tag, context, unit, value = rows.pop(component)
    replacements = {
        "nil": (tag, context, unit, "－"),
        "currency": (tag, context, "USD", value),
        "prior": (tag, "Prior1YearInstant", unit, value),
        "individual": (tag, f"{context}_NonConsolidatedMember", unit, value),
        "segment": (tag, f"{context}_SegmentMember", unit, value),
        "issuer": (tag.replace("jpigp_cor:", "issuer:"), context, unit, value),
    }
    if unusable == "conflict":
        rows.extend([(tag, context, unit, value), (tag, context, unit, "20")])
    elif unusable != "absent":
        rows.append(replacements[unusable])
    # 狭義借入金はaggregate不在時だけ下限の根拠。別金融負債や旧期で完全債務にしない。
    rows.extend(
        [
            ("jpigp_cor:BorrowingsCLIFRS", "CurrentYearInstant", "JPY", "10"),
            ("jpigp_cor:BorrowingsNCLIFRS", "CurrentYearInstant", "JPY", "10"),
            ("jpigp_cor:OtherFinancialLiabilitiesCLIFRS", "CurrentYearInstant", "JPY", "10"),
            ("jpigp_cor:OtherFinancialLiabilitiesNCLIFRS", "CurrentYearInstant", "JPY", "10"),
            ("jppfs_cor:ShortTermLoansPayable", "CurrentYearInstant", "JPY", "100"),
            ("jppfs_cor:CommercialPapersLiabilities", "CurrentYearInstant", "JPY", "100"),
            ("jppfs_cor:LeaseObligationsCL", "CurrentYearInstant", "JPY", "100"),
        ]
    )
    record = _parse(rows)
    if component >= 2:
        assert record.reported_debt_lower_bound == 30
    elif unusable in {"absent", "prior", "individual", "segment", "issuer"}:
        assert record.reported_debt_lower_bound == 40
    else:
        assert record.debt is None
        assert "metric_unavailable:debt" in record.failure_reasons
    assert record.net_cash is None
    assert record.ttm_quality_net_cash == "unavailable"


@pytest.mark.parametrize("value", ["0", "-"])
def test_ifrs_debt_accepts_reported_zero_but_does_not_infer_it(value):
    record = _parse(_components(value))
    assert record.debt == 0
    assert record.net_cash == 1000


def test_ifrs_aggregate_is_not_added_to_duplicates_components_or_japanese_gaap():
    rows = _components() * 2
    rows.extend(
        [
            ("jpigp_cor:BorrowingsCLIFRS", "CurrentYearInstant", "JPY", "7"),
            ("jpigp_cor:BorrowingsNCLIFRS", "CurrentYearInstant", "JPY", "8"),
            ("jpigp_cor:BondsCLIFRS", "CurrentYearInstant", "JPY", "3"),
            ("jpigp_cor:BondsNCLIFRS", "CurrentYearInstant", "JPY", "2"),
            ("jppfs_cor:ShortTermLoansPayable", "CurrentYearInstant", "JPY", "500"),
            ("jppfs_cor:CommercialPapersLiabilities", "CurrentYearInstant", "JPY", "500"),
            ("jppfs_cor:LeaseObligationsNCL", "CurrentYearInstant", "JPY", "600"),
        ]
    )
    record = _parse(rows)
    assert record.debt == 40
    assert record.net_cash == 960


@pytest.mark.parametrize(
    ("doc_id", "ticker", "kind", "period_start", "period_end", "cash", "lower_bound"),
    [
        (
            "S100ZEPE",
            "7366",
            "160",
            date(2026, 4, 1),
            date(2027, 3, 31),
            4_887_000_000,
            24_004_000_000,
        ),
        (
            "S100ZP2E",
            "7372",
            "120",
            date(2025, 10, 1),
            date(2026, 9, 30),
            935_662_000,
            5_894_704_000,
        ),
        (
            "S100ZFMI",
            "5989",
            "160",
            date(2026, 4, 1),
            date(2027, 3, 31),
            19_410_000_000,
            77_822_000_000,
        ),
        (
            "S100ZEJF",
            "6632",
            "160",
            date(2026, 4, 1),
            date(2027, 3, 31),
            64_340_000_000,
            63_582_000_000,
        ),
        (
            "S100ZHFW",
            "4183",
            "160",
            date(2026, 4, 1),
            date(2027, 3, 31),
            205_131_000_000,
            904_519_000_000,
        ),
        ("S100YUKF", "2193", "160", date(2026, 1, 1), date(2026, 12, 31), 6_245_262_000, None),
    ],
)
def test_native_ifrs_reported_borrowings_lower_bound_without_exact_debt(
    doc_id, ticker, kind, period_start, period_end, cash, lower_bound
):
    fixture = Path(__file__).parents[4] / "fixtures" / "edinet" / f"{doc_id}.tsv"
    record = parse_csv_zip_metric_record(
        ticker=ticker,
        doc_id=doc_id,
        doc_type_code=kind,
        content=csv_archive(fixture.read_text(), encoding="utf-16-le"),
        period_start=period_start,
        period_end=period_end,
    )
    assert record.consolidation_basis == "consolidated"
    assert record.cash == cash
    assert record.reported_debt_lower_bound == lower_bound
    assert record.debt_is_lower_bound is (lower_bound is not None)
    assert record.net_cash is None
    assert record.ttm_quality_net_cash == TTMQuality.UNAVAILABLE

    if lower_bound is not None:
        # Explicit same-scale balance and EBITDA still cannot re-enable exact EV/net cash.
        record = replace(record, ebitda_ttm=1e9, ttm_quality_ev_ebitda=TTMQuality.EXACT)
        statement = JQuantsFinancialSummary(
            ticker=ticker,
            disclosed_at=date(2026, 12, 23),
            fiscal_period="FY" if kind == "120" else "2Q",
            fiscal_year_end=period_end,
            period_start=period_start,
            period_end=date(2026, 9, 30),
            document_type=(
                "FYFinancialStatements_Consolidated_IFRS"
                if kind == "120"
                else "2QFinancialStatements_Consolidated_IFRS"
            ),
            total_assets=record.total_assets,
            shares_outstanding=10_000_000.0,
            treasury_shares=0.0,
        )
        snapshot = build_financial_snapshot(
            1000,
            [statement],
            record,
            DEFAULT_TTM_RULES,
            adjustment_events=(),
            asof_date=date(2026, 12, 25),
        )
        payload = financial_observation_payload(snapshot, record)
        amounts = payload["edinet_reported_balances"]["amounts"]
        assert amounts["debt"] is amounts["net_cash"] is None
        assert amounts["reported_debt_lower_bound"] == lower_bound
        assert payload["debt"] is payload["net_cash"] is payload["ev_ebitda"] is None


@pytest.mark.parametrize(
    "bad_current",
    [
        [("jpigp_cor:BorrowingsCLIFRS", "CurrentYearDuration", "JPY", "10")],
        [("jpigp_cor:BorrowingsCLIFRS", "Prior1YearInstant", "JPY", "10")],
        [("jpigp_cor:BorrowingsCLIFRS", "CurrentYearInstant_NonConsolidatedMember", "JPY", "10")],
        [("jpigp_cor:BorrowingsCLIFRS", "CurrentYearInstant", "USD", "10")],
        [("jpigp_cor:BorrowingsCLIFRS", "CurrentYearInstant", "JPY", "－")],
        [("jpigp_cor:BorrowingsCLIFRS", "CurrentYearInstant", "JPY", "-10")],
        [
            ("jpigp_cor:BorrowingsCLIFRS", "CurrentYearInstant", "JPY", "10"),
            ("jpigp_cor:BorrowingsCLIFRS", "CurrentYearInstant", "JPY", "20"),
        ],
        [
            ("jpigp_cor:BorrowingsCLIFRS", "CurrentYearInstant", "JPY", "10"),
            ("jpigp_cor:BondsAndBorrowingsCLIFRS", "CurrentYearInstant", "JPY", "－"),
        ],
    ],
)
def test_ifrs_lower_bound_requires_verified_two_maturity_sources(bad_current):
    record = _parse(
        [
            *bad_current,
            ("jpigp_cor:BorrowingsNCLIFRS", "CurrentYearInstant", "JPY", "20"),
            ("jpigp_cor:LeaseLiabilitiesCLIFRS", "CurrentYearInstant", "JPY", "5"),
        ]
    )
    assert record.reported_debt_lower_bound is None
    assert record.debt is record.net_cash is None


def test_ifrs_lower_bound_does_not_add_inner_borrowing_to_aggregate_or_other_financial_debt():
    record = _parse(
        [
            ("jpigp_cor:BondsAndBorrowingsCLIFRS", "CurrentYearInstant", "JPY", "15"),
            ("jpigp_cor:BorrowingsCLIFRS", "CurrentYearInstant", "JPY", "10"),
            ("jpigp_cor:BorrowingsNCLIFRS", "CurrentYearInstant", "JPY", "20"),
            ("jpigp_cor:LeaseLiabilitiesCLIFRS", "CurrentYearInstant", "JPY", "5"),
            ("jpigp_cor:OtherFinancialLiabilitiesNCLIFRS", "CurrentYearInstant", "JPY", "1000"),
        ]
    )
    assert record.reported_debt_lower_bound == 40
    assert record.net_cash is None

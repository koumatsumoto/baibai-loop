"""Keep the issuer's standard combined receivables cash-flow detail, not a new total."""

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from tests.helpers.edinet_csv_zip import csv_archive

from baibai_engine.machine_analysis.models.company_financials.reported_flows import _reported_flows
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
)

PRIMARY = "jppfs_cor:DecreaseIncreaseInNotesAndAccountsReceivableTradeOpeCF"
COMBINED = "jppfs_cor:DecreaseIncreaseInAccountsReceivableTradeAndContractAssetsOpeCF"
OCF = "jppfs_cor:NetCashProvidedByUsedInOperatingActivities"
STANDARD = "jpdei_cor:AccountingStandardsDEI"
CONSOLIDATED = "jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI"
CURRENT = "CurrentYearDuration"


@pytest.mark.parametrize(
    (
        "doc",
        "ticker",
        "kind",
        "start",
        "end",
        "submit",
        "receivables",
        "ocf",
        "capex",
        "fcf",
        "basis",
    ),
    [
        (
            "S100ZPXW",
            "6466",
            "120",
            date(2025, 10, 1),
            date(2026, 9, 30),
            "2026-12-22 16:13",
            704_748_000,
            2_042_812_000,
            780_901_000,
            1_261_911_000,
            "consolidated",
        ),
        (
            "S100ZHOQ",
            "5870",
            "160",
            date(2026, 4, 1),
            date(2027, 3, 31),
            "2026-11-13 15:35",
            81_105_000,
            539_586_000,
            None,
            None,
            "non_consolidated",
        ),
    ],
)
def test_native_combined_receivables_preserve_reported_cash_totals(
    doc, ticker, kind, start, end, submit, receivables, ocf, capex, fcf, basis
):
    original = (Path(__file__).parents[4] / "fixtures" / "edinet" / f"{doc}.tsv").read_text()

    def parse(text):
        return parse_csv_zip_metric_record(
            ticker=ticker,
            doc_id=doc,
            doc_type_code=kind,
            content=csv_archive(text),
            period_start=start,
            period_end=end,
            submit_datetime=submit,
        )

    record = parse(original)
    before = parse("\n".join(line for line in original.splitlines() if COMBINED not in line))
    assert before.ocf_receivables_cash_effect is None
    assert record.ocf_receivables_cash_effect == receivables
    # All other metrics, quality and provenance remain the same.
    assert replace(record, ocf_receivables_cash_effect=None) == before
    assert (record.ocf_ttm, record.capex_ttm, record.fcf_ttm) == (ocf, capex, fcf)
    assert record.consolidation_basis == basis
    flows = _reported_flows(record)
    assert flows["amounts"]["ocf_receivables_cash_effect"] == receivables
    assert flows["amounts"]["free_cash_flow"] == fcf
    assert flows["period_kind"] == ("annual" if kind == "120" else "interim")


def parse(rows, *, kind="120", consolidated="true", standard="Japan GAAP", core=True):
    context = (
        CURRENT
        if kind in {"120", "130"}
        else "InterimDuration"
        if kind in {"160", "170"}
        else "CurrentYTDDuration"
    )
    if consolidated == "false":
        context += "_NonConsolidatedMember"
    core_tag = (
        "jpigp_cor:NetCashProvidedByUsedInOperatingActivitiesIFRS" if standard == "IFRS" else OCF
    )
    source = [(CONSOLIDATED, "FilingDateInstant", "－", consolidated)]
    if standard is not None:
        source.append((STANDARD, "FilingDateInstant", "－", standard))
    if core:
        source.append((core_tag, context, "JPY", "100"))
    source.extend(rows)
    text = "要素ID\tコンテキストID\tユニットID\t値\n" + "\n".join("\t".join(row) for row in source)
    return parse_csv_zip_metric_record(
        ticker="0000", doc_id="S100TEST", doc_type_code=kind, content=csv_archive(text)
    )


@pytest.mark.parametrize(
    ("kind", "consolidated", "context"),
    [
        ("120", "true", CURRENT),
        ("130", "false", CURRENT + "_NonConsolidatedMember"),
        ("160", "true", "InterimDuration"),
        ("170", "false", "InterimDuration_NonConsolidatedMember"),
    ],
)
def test_combined_signed_current_jpy_in_selected_scope(kind, consolidated, context):
    record = parse([(COMBINED, context, "JPY", "-20")], kind=kind, consolidated=consolidated)
    assert record.ocf_receivables_cash_effect == -20
    assert record.ocf_ttm == 100
    assert record.fcf_ttm is None


@pytest.mark.parametrize(
    ("primary", "expected"),
    [
        ([(PRIMARY, CURRENT, "JPY", "-12")], -12),
        ([(PRIMARY, CURRENT, "JPY", "－")], None),
        ([(PRIMARY, CURRENT, "JPY", "")], None),
        ([(PRIMARY, CURRENT, "USD", "12")], None),
        ([(PRIMARY, CURRENT, "JPY", "12"), (PRIMARY, CURRENT, "JPY", "13")], None),
    ],
)
def test_present_primary_remains_the_only_preferred_detail(primary, expected):
    record = parse([*primary, (COMBINED, CURRENT, "JPY", "20")])
    assert record.ocf_receivables_cash_effect == expected
    assert record.ocf_ttm == 100


def test_prior_primary_does_not_hide_current_combined():
    record = parse([(PRIMARY, "Prior1YearDuration", "JPY", "12"), (COMBINED, CURRENT, "JPY", "20")])
    assert record.ocf_receivables_cash_effect == 20


@pytest.mark.parametrize(
    "rows",
    [
        [(COMBINED, "Prior1YearDuration", "JPY", "20")],
        [(COMBINED, "CurrentYearInstant", "JPY", "20")],
        [(COMBINED, CURRENT + "_NonConsolidatedMember", "JPY", "20")],
        [(COMBINED, CURRENT + "_SegmentMember", "JPY", "20")],
        [(COMBINED, CURRENT, "USD", "20")],
        [(COMBINED, CURRENT, "JPY", "－")],
        [(COMBINED, CURRENT, "JPY", "")],
        [(COMBINED, CURRENT, "JPY", "NaN")],
        [(COMBINED, CURRENT, "JPY", "20"), (COMBINED, CURRENT, "JPY", "21")],
        [(COMBINED.replace("jppfs_cor:", "issuer:"), CURRENT, "JPY", "20")],
    ],
)
def test_unresolved_or_different_receivables_do_not_supply_current_detail(rows):
    assert parse(rows).ocf_receivables_cash_effect is None


def test_combined_is_not_a_scope_anchor_or_new_period_contract():
    no_core = parse([(COMBINED, CURRENT, "JPY", "20")], core=False)
    assert no_core.consolidation_basis is None
    assert no_core.ocf_receivables_cash_effect is None
    wrong_basis = parse([(COMBINED, CURRENT, "JPY", "20")], consolidated="false")
    assert wrong_basis.consolidation_basis == "non_consolidated"
    assert wrong_basis.ocf_receivables_cash_effect is None
    quarter = parse([(COMBINED, "CurrentYTDDuration", "JPY", "20")], kind="140")
    assert quarter.ocf_receivables_cash_effect is None
    interim = parse(
        [
            ("jppfs_cor:NetSales", "InterimDuration", "JPY", "30"),
            (COMBINED, "InterimDuration", "JPY", "20"),
        ],
        kind="160",
        core=False,
    )
    assert interim.ocf_receivables_cash_effect is None
    assert (
        parse([(COMBINED, CURRENT, "JPY", "20")], standard="IFRS").ocf_receivables_cash_effect
        is None
    )
    assert (
        parse([(COMBINED, CURRENT, "JPY", "20")], standard=None).ocf_receivables_cash_effect is None
    )

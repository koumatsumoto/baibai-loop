"""Read the unearned-revenue report line, not a new total or normalized amount."""

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from tests.helpers.edinet_csv_zip import csv_archive

from baibai_engine.machine_analysis.models.company_financials.reported_flows import _reported_flows
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
    read_csv_zip_rows,
)

TAG = "jppfs_cor:IncreaseDecreaseInUnearnedRevenueOpeCF"
ADVANCES = "jppfs_cor:IncreaseDecreaseInAdvancesReceivedOpeCF"
CONTRACT = "jppfs_cor:IncreaseDecreaseInContractLiabilitiesOpeCF"
OCF = "jppfs_cor:NetCashProvidedByUsedInOperatingActivities"
STANDARD = "jpdei_cor:AccountingStandardsDEI"
CONSOLIDATED = "jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI"
CURRENT = "CurrentYearDuration"
FIXTURES = Path(__file__).parents[4] / "fixtures" / "edinet"


def test_same_issuer_annual_interim_reported_lines_and_seasonality():
    def parse(doc, kind, start, end):
        text = (FIXTURES / f"{doc}.tsv").read_text()

        def read(value):
            return parse_csv_zip_metric_record(
                ticker="8769",
                doc_id=doc,
                doc_type_code=kind,
                period_start=start,
                period_end=end,
                content=csv_archive(value),
            )

        record = read(text)
        before = read("\n".join(line for line in text.splitlines() if TAG not in line))
        assert replace(record, ocf_unearned_revenue_cash_effect=None) == before
        assert record.ocf_contract_liabilities_cash_effect is None
        assert record.ocf_advances_received_cash_effect is None
        flows = _reported_flows(record)
        assert flows["source_doc_id"] == doc
        assert flows["consolidation_basis"] == "consolidated"
        assert flows["measurement_period"]["end"] is None
        assert (
            flows["amounts"]["ocf_unearned_revenue_cash_effect"]
            == record.ocf_unearned_revenue_cash_effect
        )
        assert flows["amounts"]["free_cash_flow"] == record.fcf_ttm
        return record, flows, read_csv_zip_rows(csv_archive(text))

    half, half_flows, half_rows = parse("S100ZHCM", "160", date(2026, 4, 1), date(2027, 3, 31))
    annual, annual_flows, _ = parse("S100YKPM", "120", date(2025, 4, 1), date(2026, 3, 31))
    assert half_flows["period_kind"] == "interim"
    assert annual_flows["period_kind"] == "annual"
    assert (half.ocf_ttm, half.capex_ttm, half.fcf_ttm) == (
        1_449_466_000,
        437_488_000,
        1_011_978_000,
    )
    assert (annual.ocf_ttm, annual.capex_ttm, annual.fcf_ttm) == (
        1_926_622_000,
        723_287_000,
        1_203_335_000,
    )
    assert half.ocf_unearned_revenue_cash_effect == 832_034_000
    assert annual.ocf_unearned_revenue_cash_effect == 28_458_000
    prior_half = next(
        int(row["値"])
        for row in half_rows
        if row["要素ID"] == TAG and row["コンテキストID"] == "Prior1InterimDuration"
    )
    assert prior_half == 826_523_000
    # These are explicitly compared periods from 8769's original statements,
    # not another production flow or an H1 amount subtracted from trailing cash.
    second_half = annual.ocf_unearned_revenue_cash_effect - prior_half
    assert second_half == -798_065_000
    assert second_half + half.ocf_unearned_revenue_cash_effect == 33_969_000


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
def test_reported_signed_detail_independent_of_other_obligations(kind, consolidated, context):
    record = parse(
        [
            (TAG, context, "JPY", "-20"),
            (ADVANCES, context, "JPY", "7"),
            (CONTRACT, context, "JPY", "-20"),
        ],
        kind=kind,
        consolidated=consolidated,
    )
    assert record.ocf_unearned_revenue_cash_effect == -20
    assert record.ocf_advances_received_cash_effect == 7
    # The issuer can call the same economic obligation contract liabilities.
    # Preserve both reported lines without an aggregate or a second deduction.
    assert record.ocf_contract_liabilities_cash_effect == -20
    assert record.ocf_ttm == 100
    assert record.fcf_ttm is None


@pytest.mark.parametrize(
    "rows",
    [
        [(TAG, "Prior1YearDuration", "JPY", "20")],
        [(TAG, "CurrentYearInstant", "JPY", "20")],
        [(TAG, CURRENT + "_NonConsolidatedMember", "JPY", "20")],
        [(TAG, CURRENT + "_SegmentMember", "JPY", "20")],
        [(TAG, CURRENT, "USD", "20")],
        [(TAG, CURRENT, "JPY", "－")],
        [(TAG, CURRENT, "JPY", "NaN")],
        [(TAG, CURRENT, "JPY", "20"), (TAG, CURRENT, "JPY", "21")],
        [(TAG.replace("jppfs_cor:", "issuer:"), CURRENT, "JPY", "20")],
    ],
)
def test_unresolved_or_different_concept_does_not_supply_current_amount(rows):
    assert parse(rows).ocf_unearned_revenue_cash_effect is None


def test_no_scope_anchor_unsupported_period_and_no_alias():
    no_core = parse([(TAG, CURRENT, "JPY", "20")], core=False)
    assert no_core.consolidation_basis is None
    assert no_core.ocf_unearned_revenue_cash_effect is None
    assert parse([(ADVANCES, CURRENT, "JPY", "20")]).ocf_unearned_revenue_cash_effect is None
    assert parse([(CONTRACT, CURRENT, "JPY", "20")]).ocf_unearned_revenue_cash_effect is None
    assert (
        parse([(TAG, CURRENT, "JPY", "20")], standard="IFRS").ocf_unearned_revenue_cash_effect
        is None
    )
    assert (
        parse([(TAG, CURRENT, "JPY", "20")], standard=None).ocf_unearned_revenue_cash_effect is None
    )
    assert (
        parse(
            [(TAG, "CurrentYTDDuration", "JPY", "20")], kind="140"
        ).ocf_unearned_revenue_cash_effect
        is None
    )
    assert (
        parse(
            [
                ("jppfs_cor:NetSales", "InterimDuration", "JPY", "30"),
                (TAG, "InterimDuration", "JPY", "20"),
            ],
            kind="160",
            core=False,
        ).ocf_unearned_revenue_cash_effect
        is None
    )

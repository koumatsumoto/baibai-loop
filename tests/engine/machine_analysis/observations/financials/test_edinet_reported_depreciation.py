"""Use the issuer's reported CF depreciation line without inventing addends."""

from datetime import date
from pathlib import Path

import pytest
from tests.helpers.edinet_csv_zip import csv_archive

from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
)

_PRIMARY = "jppfs_cor:DepreciationAndAmortizationOpeCF"
_ALTERNATIVE = "jppfs_cor:DepreciationAndOtherAmortizationOpeCF"
_GOODWILL = "jppfs_cor:AmortizationOfGoodwillOpeCF"
_CURRENT = "CurrentYearDuration"


@pytest.mark.parametrize(
    ("doc_id", "ticker", "kind", "start", "end", "da", "ebitda", "quality"),
    [
        (
            "S100Z5EY",
            "1414",
            "130",
            date(2025, 7, 1),
            date(2026, 6, 30),
            728000000,
            21559000000,
            "exact",
        ),
        (
            "S100ZAUK",
            "2411",
            "160",
            date(2026, 4, 1),
            date(2027, 3, 31),
            90000000,
            356000000,
            "approximated",
        ),
        (
            "S100YUEA",
            "4372",
            "160",
            date(2026, 1, 1),
            date(2026, 12, 31),
            52009000,
            373604000,
            "approximated",
        ),
        (
            "S100ZF3H",
            "6286",
            "160",
            date(2026, 4, 1),
            date(2027, 3, 31),
            551212000,
            1337975000,
            "approximated",
        ),
        (
            "S100Z40G",
            "151A",
            "120",
            date(2025, 7, 1),
            date(2026, 6, 30),
            134888000,
            954035000,
            "exact",
        ),
    ],
)
def test_native_reported_depreciation_and_ebitda(
    doc_id, ticker, kind, start, end, da, ebitda, quality
):
    fixture = Path(__file__).parents[4] / "fixtures" / "edinet" / f"{doc_id}.tsv"
    record = parse_csv_zip_metric_record(
        ticker=ticker,
        doc_id=doc_id,
        doc_type_code=kind,
        content=csv_archive(fixture.read_text(), encoding="utf-16-le"),
        period_start=start,
        period_end=end,
    )
    assert record.depreciation_and_amortization_ttm == da
    assert record.ebitda_ttm == ebitda
    assert record.ttm_quality_ev_ebitda == quality


def _parse(rows):
    text = "要素ID\tコンテキストID\tユニットID\t値\n"
    text += "jpdei_cor:AccountingStandardsDEI\tFilingDateInstant\t－\tJapan GAAP\n"
    text += "jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI\tFilingDateInstant\t－\ttrue\n"
    text += "jppfs_cor:OperatingIncome\tCurrentYearDuration\tJPY\t100\n"
    text += "\n".join("\t".join(row) for row in rows)
    return parse_csv_zip_metric_record(
        ticker="0000",
        doc_id="S100TEST",
        doc_type_code="120",
        content=csv_archive(text, encoding="utf-16-le"),
    )


def _row(tag, value, *, unit="JPY", context=_CURRENT):
    return (tag, context, unit, value)


@pytest.mark.parametrize(
    ("goodwill", "expected"),
    [
        ([], 30),
        ([_row(_GOODWILL, "－")], 30),
        ([_row(_GOODWILL, "－"), _row(_GOODWILL, "－")], 30),
        ([_row(_GOODWILL, "0")], 30),
        ([_row(_GOODWILL, "5")], 35),
        ([_row(_GOODWILL, "5"), _row(_GOODWILL, "－")], None),
        ([_row(_GOODWILL, "")], None),
        ([_row(_GOODWILL, "-")], 30),
        ([_row(_GOODWILL, "－", unit="USD")], None),
        ([_row(_GOODWILL, "－", context="CurrentYearInstant")], None),
        ([_row(_GOODWILL, "5", context="Prior1YearDuration"), _row(_GOODWILL, "－")], 30),
    ],
)
def test_optional_goodwill_dash_does_not_discard_supported_depreciation(goodwill, expected):
    record = _parse([_row(_PRIMARY, "30"), *goodwill])
    assert record.depreciation_and_amortization_ttm == expected
    assert record.ebitda_ttm == (100 + expected if expected is not None else None)


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([_row(_ALTERNATIVE, "30")], 30),
        ([_row(_PRIMARY, "30"), _row(_ALTERNATIVE, "35")], 30),
        ([_row(_PRIMARY, "－"), _row(_ALTERNATIVE, "30")], None),
        ([_row(_PRIMARY, "30", unit="USD"), _row(_ALTERNATIVE, "30")], None),
        ([_row(_ALTERNATIVE, "30"), _row(_ALTERNATIVE, "31")], None),
        ([_row(_ALTERNATIVE, "30", unit="USD")], None),
        ([_row(_ALTERNATIVE, "30", context="CurrentYearInstant")], None),
        ([_row(_ALTERNATIVE, "30", context="Prior1YearDuration")], None),
        ([_row(_ALTERNATIVE, "30"), _row(_GOODWILL, "－")], 30),
        ([_row(_ALTERNATIVE, "30"), _row(_GOODWILL, "5")], None),
        ([_row(_GOODWILL, "5")], None),
    ],
)
def test_standard_alternative_is_not_an_extra_amortization_addend(rows, expected):
    record = _parse(rows)
    assert record.depreciation_and_amortization_ttm == expected
    assert record.ebitda_ttm == (100 + expected if expected is not None else None)

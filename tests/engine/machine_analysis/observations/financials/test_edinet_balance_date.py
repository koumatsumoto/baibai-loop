"""Preserve a proven current balance date without changing selected amounts."""

from datetime import date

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
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    EDINET_METRIC_REVISION,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
    _metric_record_payload,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    read_edinet_metric_baseline,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.write import (
    store_edinet_metrics,
)

START = date(2026, 4, 1)
END = date(2027, 3, 31)
ASOF = date(2026, 12, 27)
MEASURED = date(2026, 9, 30)
DEI = {
    "AccountingStandards": "Japan GAAP",
    "WhetherConsolidatedFinancialStatementsArePrepared": "true",
    "CurrentFiscalYearStartDate": START.isoformat(),
    "CurrentFiscalYearEndDate": END.isoformat(),
    "CurrentPeriodEndDate": MEASURED.isoformat(),
}
# Synthetic restricted rows use proved source concepts, not complete original filings.
AMOUNTS = {
    "CashAndDeposits": "721760000",
    "CashAndCashEquivalents": "653960000",
    "ShortTermLoansPayable": "50000000",
    "CurrentPortionOfLongTermLoansPayable": "69196000",
    "LongTermLoansPayable": "244550000",
    "InvestmentSecurities": "37949000",
}


def _parse(*, dei=None, amounts=None, context="InterimInstant", overrides=None, extra=(), **kwargs):
    dei = DEI if dei is None else dei
    amounts = AMOUNTS if amounts is None else amounts
    overrides = overrides or {}
    rows = [
        (f"jpdei_cor:{name}DEI", "FilingDateInstant", "－", value) for name, value in dei.items()
    ]
    rows += [
        (f"jppfs_cor:{name}", overrides.get(name, context), "JPY", value)
        for name, value in amounts.items()
    ]
    content = csv_archive(
        "要素ID\tコンテキストID\tユニットID\t値\n"
        + "\n".join("\t".join(row) for row in [*rows, *extra])
    )
    arguments = {
        "ticker": "5252",
        "doc_id": "S100TEST",
        "doc_type_code": "160",
        "submit_datetime": "2026-11-16 15:53",
        "period_start": START,
        "period_end": END,
    }
    return parse_csv_zip_metric_record(content=content, **(arguments | kwargs))


def test_reported_balance_date_survives_metric_store_and_observation(tmp_path):
    record = _parse()
    assert record.balance_sheet_date == MEASURED
    assert (record.cash, record.debt, record.investment_securities) == (
        721_760_000,
        363_746_000,
        37_949_000,
    )
    assert record.source_period_end == END
    path = tmp_path / "market.sqlite"
    payload = _metric_record_payload(
        record, extractor_revision=EDINET_METRIC_REVISION, source_document_revision="a" * 64
    )
    assert store_edinet_metrics(path, ASOF, [payload]) == 1
    baseline = read_edinet_metric_baseline(path, ASOF)
    assert baseline is not None
    restored = baseline.rows["5252"].record
    assert restored == record
    snapshot = build_financial_snapshot(
        None, [], restored, DEFAULT_TTM_RULES, adjustment_events=(), asof_date=ASOF
    )
    shown = financial_observation_payload(snapshot, restored)["edinet_reported_balances"]
    assert shown["measurement_date"] == {"date": MEASURED.isoformat(), "reason": None}
    assert shown["amounts"]["debt"] == 363_746_000


@pytest.mark.parametrize(
    "invalid",
    [
        {"balance_sheet_date": "2026-12-31"},
        {"document_type": "120"},
        {"document_type": "999"},
        {"source_submit_datetime": "invalid"},
    ],
)
def test_typed_store_rejects_known_date_outside_actual_filing(tmp_path, invalid):
    record = _parse()
    path = tmp_path / "market.sqlite"
    payload = _metric_record_payload(
        record, extractor_revision=EDINET_METRIC_REVISION, source_document_revision="a" * 64
    )
    assert store_edinet_metrics(path, ASOF, [payload]) == 1
    with pytest.raises(ValueError, match="balance date is outside the selected statement"):
        store_edinet_metrics(path, ASOF, [payload | invalid])
    baseline = read_edinet_metric_baseline(path, ASOF)
    assert baseline is not None
    assert baseline.rows["5252"].record == record


@pytest.mark.parametrize(
    "name", ["CashAndDeposits", "ShortTermLoansPayable", "InvestmentSecurities"]
)
def test_selected_duration_does_not_change_amount_or_prove_balance_date(name):
    expected = _parse()
    ambiguous = _parse(overrides={name: "InterimDuration"})
    assert ambiguous.balance_sheet_date is None
    assert (
        ambiguous.cash,
        ambiguous.debt,
        ambiguous.investment_securities,
        ambiguous.net_cash,
    ) == (
        expected.cash,
        expected.debt,
        expected.investment_securities,
        expected.net_cash,
    )


def test_cash_only_or_explicit_zero_has_date_but_unknown_debt_is_not_zero():
    record = _parse(
        dei=DEI | {"WhetherConsolidatedFinancialStatementsArePrepared": "false"},
        amounts={"CashAndDeposits": "0"},
        context="InterimInstant_NonConsolidatedMember",
    )
    assert (record.balance_sheet_date, record.cash, record.debt) == (MEASURED, 0, None)
    assert _parse(amounts={"CashAndDeposits": "－"}).balance_sheet_date is None


@pytest.mark.parametrize(
    "dei",
    [
        {k: v for k, v in DEI.items() if k != "CurrentPeriodEndDate"},
        DEI | {"CurrentPeriodEndDate": "2026-11-17"},
        DEI | {"CurrentPeriodEndDate": END.isoformat()},
        DEI | {"CurrentFiscalYearEndDate": "2027-02-28"},
    ],
)
def test_missing_conflicting_or_future_current_end_is_not_inferred(dei):
    record = _parse(dei=dei)
    assert record.balance_sheet_date is None
    assert (record.cash, record.debt) == (721_760_000, 363_746_000)


def test_conflicting_dei_and_identical_duration_duplicate_do_not_prove_date():
    assert (
        _parse(
            extra=(("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "－", "2026-09-29"),)
        ).balance_sheet_date
        is None
    )
    record = _parse(
        extra=(("jppfs_cor:ShortTermLoansPayable", "InterimDuration", "JPY", "50000000"),)
    )
    assert (record.debt, record.balance_sheet_date) == (363_746_000, None)


def test_annual_current_date_not_filing_date_or_inferred_fiscal_end():
    annual_end = date(2026, 3, 31)
    annual_start = date(2025, 4, 1)
    dei = DEI | {
        "CurrentFiscalYearStartDate": annual_start.isoformat(),
        "CurrentFiscalYearEndDate": annual_end.isoformat(),
        "CurrentPeriodEndDate": annual_end.isoformat(),
    }
    record = _parse(
        dei=dei,
        context="CurrentYearInstant",
        doc_type_code="120",
        period_start=annual_start,
        period_end=annual_end,
        submit_datetime="2026-06-25 12:00",
    )
    assert record.balance_sheet_date == annual_end


def test_quarterly_date_uses_current_instant_not_year_to_date_duration():
    assert (
        _parse(context="CurrentQuarterInstant", doc_type_code="140").balance_sheet_date == MEASURED
    )
    assert (
        _parse(
            context="CurrentQuarterInstant",
            doc_type_code="140",
            overrides={"CashAndDeposits": "CurrentYTDDuration"},
        ).balance_sheet_date
        is None
    )

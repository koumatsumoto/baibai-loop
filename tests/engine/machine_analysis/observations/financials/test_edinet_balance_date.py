"""Preserve a proven current balance date without changing selected amounts."""

from datetime import date

import pytest
from tests.helpers.edinet_csv_zip import csv_archive
from tests.helpers.edinet_metrics import _edinet_document

from baibai_engine.data_collection.providers.edinet.selection import select_document_candidates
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
# Some original Type160 list periods end at the HY date, not the fiscal-year end.
# These explicit DEI cells bind the independently selected statement to that period.
HY_ENDPOINT_DEI = DEI | {
    "SecurityCode": "52520",
    "EDINETCode": "E00000",
    "TypeOfCurrentPeriod": "HY",
    "AmendmentFlag": "false",
    "ReportAmendmentFlag": "false",
    "XBRLAmendmentFlag": "false",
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


@pytest.mark.parametrize("consolidated", [True, False])
def test_original_hy_selected_current_endpoint_retains_balance_date(tmp_path, consolidated):
    dei = HY_ENDPOINT_DEI | {
        "WhetherConsolidatedFinancialStatementsArePrepared": str(consolidated).lower()
    }
    context = "InterimInstant" + ("" if consolidated else "_NonConsolidatedMember")
    expected = _parse(dei=dei, context=context)
    record = _parse(dei=dei, context=context, period_end=MEASURED)
    assert (record.balance_sheet_date, record.source_period_end) == (MEASURED, MEASURED)
    assert (record.cash, record.debt, record.investment_securities, record.net_cash) == (
        expected.cash,
        expected.debt,
        expected.investment_securities,
        expected.net_cash,
    )
    path = tmp_path / "market.sqlite"
    payload = _metric_record_payload(
        record, extractor_revision=EDINET_METRIC_REVISION, source_document_revision="a" * 64
    )
    assert store_edinet_metrics(path, ASOF, [payload]) == 1
    baseline = read_edinet_metric_baseline(path, ASOF)
    assert baseline is not None
    assert baseline.rows["5252"].record == record


@pytest.mark.parametrize(
    "dei_change",
    [
        {"CurrentFiscalYearEndDate": MEASURED.isoformat()},
        {"CurrentFiscalYearEndDate": "2026-09-29"},
        {"CurrentFiscalYearEndDate": "20270331"},
        {"CurrentFiscalYearEndDate": ""},
        {"CurrentFiscalYearStartDate": "2026-04-02"},
        {"CurrentPeriodEndDate": "2026-09-29"},
        {"TypeOfCurrentPeriod": "Q2"},
        {"SecurityCode": "99990"},
        {"EDINETCode": ""},
        {"AccountingStandards": ""},
        {"WhetherConsolidatedFinancialStatementsArePrepared": ""},
        {"AmendmentFlag": "true"},
        {"ReportAmendmentFlag": "true"},
        {"XBRLAmendmentFlag": "true"},
    ],
)
def test_current_endpoint_requires_matching_original_hy_dei(dei_change):
    # Empty additions represent an absent DEI field, not an alternate truth value.
    dei = {k: v for k, v in (HY_ENDPOINT_DEI | dei_change).items() if v}
    record = _parse(dei=dei, period_end=MEASURED)
    assert record.balance_sheet_date is None
    assert (record.cash, record.debt) == (721_760_000, 363_746_000)


def test_alternate_hy_endpoint_preserves_context_and_filing_clock_requirements():
    assert (
        _parse(
            dei=HY_ENDPOINT_DEI,
            period_end=MEASURED,
            overrides={"CashAndDeposits": "InterimDuration"},
        ).balance_sheet_date
        is None
    )
    assert (
        _parse(
            dei=HY_ENDPOINT_DEI,
            period_end=MEASURED,
            submit_datetime="2026-09-29 15:53",
        ).balance_sheet_date
        is None
    )
    assert (
        _parse(
            dei=HY_ENDPOINT_DEI,
            period_end=MEASURED,
            extra=(
                ("jpdei_cor:CurrentFiscalYearEndDateDEI", "FilingDateInstant", "－", "2027-02-28"),
            ),
        ).balance_sheet_date
        is None
    )
    # The new endpoint cannot admit an individual statement as consolidated.
    mismatched = _parse(
        dei=HY_ENDPOINT_DEI, period_end=MEASURED, context="InterimInstant_NonConsolidatedMember"
    )
    assert mismatched.balance_sheet_date is None


@pytest.mark.parametrize(
    ("doc_type", "context"),
    [
        ("120", "CurrentYearInstant"),
        ("130", "CurrentYearInstant"),
        ("140", "CurrentQuarterInstant"),
        ("150", "CurrentQuarterInstant"),
        ("170", "InterimInstant"),
    ],
)
def test_hy_endpoint_does_not_relax_other_filing_types(doc_type, context):
    record = _parse(
        dei=HY_ENDPOINT_DEI,
        period_end=MEASURED,
        doc_type_code=doc_type,
        context=context,
    )
    assert (record.cash, record.debt) == (721_760_000, 363_746_000)
    assert record.balance_sheet_date is None


CORRECTED_HY_ENDPOINT_DEI = HY_ENDPOINT_DEI | {
    "AmendmentFlag": "true",
    "ReportAmendmentFlag": "true",
    "IdentificationOfDocumentSubjectToAmendment": "S100ORIGINAL",
}


def _hy_correction_selection(*, parent_changes=None, correction_changes=None, omit_parent=False):
    original = _edinet_document(ticker="52520", doc_id="S100ORIGINAL", doc_type="160") | {
        "periodStart": START.isoformat(),
        "periodEnd": MEASURED.isoformat(),
        "submitDateTime": "2026-11-13 16:06",
        "edinetCode": "E00000",
    }
    correction = _edinet_document(ticker="52520", doc_id="S100TEST", doc_type="170") | {
        "periodStart": START.isoformat(),
        "periodEnd": MEASURED.isoformat(),
        "submitDateTime": "2026-12-08 17:09",
        "edinetCode": "E00000",
        "parentDocID": "S100ORIGINAL",
    }
    documents = [
        *([] if omit_parent else [original | (parent_changes or {})]),
        correction | (correction_changes or {}),
    ]
    return select_document_candidates(documents).candidates["5252"]


@pytest.mark.parametrize(
    ("parent_changes", "correction_changes", "omit_parent"),
    [
        ({"edinetCode": "E99999"}, None, False),
        ({"secCode": "99990"}, None, False),
        ({"edinetCode": None}, None, False),
        ({"periodStart": "2026-04-02"}, None, False),
        ({"periodEnd": None}, None, False),
        ({"docTypeCode": "120"}, None, False),
        ({"legalStatus": "0"}, None, False),
        ({"submitDateTime": "2026-11-13"}, None, False),
        ({"submitDateTime": "2026-09-29 16:06"}, None, False),
        (None, {"parentDocID": "S100OTHER"}, False),
        (None, None, True),
    ],
)
def test_corrected_hy_requires_exact_independent_original_metadata(
    parent_changes, correction_changes, omit_parent
):
    expected = _hy_correction_selection()
    assert expected.doc_id == "S100TEST"
    assert expected.hy_amendment_parent == ("S100ORIGINAL", "E00000")
    candidate = _hy_correction_selection(
        parent_changes=parent_changes,
        correction_changes=correction_changes,
        omit_parent=omit_parent,
    )
    assert candidate.hy_amendment_parent is None
    # Loss or correction of the supporting parent invalidates old date-only reuse.
    assert candidate.source_document_revision != expected.source_document_revision


@pytest.mark.parametrize(
    ("dei_change", "parent", "expected"),
    [
        ({}, ("S100ORIGINAL", "E00000"), MEASURED),
        (
            {"ReportAmendmentFlag": "false", "XBRLAmendmentFlag": "true"},
            ("S100ORIGINAL", "E00000"),
            MEASURED,
        ),
        ({}, None, None),
        ({}, ("S100OTHER", "E00000"), None),
        ({}, ("S100ORIGINAL", "E99999"), None),
        ({"EDINETCode": "E99999"}, ("S100ORIGINAL", "E00000"), None),
        (
            {"IdentificationOfDocumentSubjectToAmendment": "S100OTHER"},
            ("S100ORIGINAL", "E00000"),
            None,
        ),
        ({"AmendmentFlag": "false"}, ("S100ORIGINAL", "E00000"), None),
        ({"XBRLAmendmentFlag": "true"}, ("S100ORIGINAL", "E00000"), None),
        ({"ReportAmendmentFlag": "false"}, ("S100ORIGINAL", "E00000"), None),
        ({"TypeOfCurrentPeriod": "FY"}, ("S100ORIGINAL", "E00000"), None),
        ({"CurrentPeriodEndDate": "2026-09-29"}, ("S100ORIGINAL", "E00000"), None),
        ({"SecurityCode": "99990"}, ("S100ORIGINAL", "E00000"), None),
        (
            {"IdentificationOfDocumentSubjectToAmendment": "S100TEST"},
            ("S100TEST", "E00000"),
            None,
        ),
        ({"CurrentFiscalYearEndDate": MEASURED.isoformat()}, ("S100ORIGINAL", "E00000"), None),
    ],
)
def test_corrected_hy_endpoint_requires_matching_amendment_proof(dei_change, parent, expected):
    record = _parse(
        dei=CORRECTED_HY_ENDPOINT_DEI | dei_change,
        doc_type_code="170",
        period_end=MEASURED,
        submit_datetime="2026-12-08 17:09",
        hy_amendment_parent=parent,
    )
    assert record.balance_sheet_date == expected
    assert (record.cash, record.debt, record.investment_securities) == (
        721_760_000,
        363_746_000,
        37_949_000,
    )


def test_existing_corrected_fiscal_endpoint_does_not_require_new_parent_proof():
    record = _parse(dei=CORRECTED_HY_ENDPOINT_DEI, doc_type_code="170")
    assert record.balance_sheet_date == MEASURED

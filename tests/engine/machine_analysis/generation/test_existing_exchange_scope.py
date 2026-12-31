"""Completed stock exchange: prior consolidation is a separate fixed-source fact."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

import pytest
from tests.engine.machine_analysis.screening.test_capital_action_input_review import (
    positive_growth_documents,
)
from tests.helpers.edinet_csv_zip import csv_archive
from tests.helpers.edinet_native import native_edinet_store

from baibai_engine.data_collection.providers.edinet.archive_native import NativeArchive
from baibai_engine.data_collection.providers.edinet.models import EdinetResponse
from baibai_engine.machine_analysis.generation.edinet_inputs import (
    bind_existing_consolidated_exchanges,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.capital import (
    stock_exchange_boundaries,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    CompletedStockExchange,
)
from baibai_engine.machine_analysis.observations.financials.edinet_cash_bridge import Filing
from baibai_engine.machine_analysis.observations.financials.edinet_models import EdinetMetricRecord

AT = datetime(2026, 12, 31, 6, tzinfo=UTC)
RECEIVED = datetime(2026, 11, 20, 17, 16, tzinfo=UTC)
SUBMITTED = "2026-11-20T16:01:00+09:00"
PERIOD = date(2025, 9, 1), date(2026, 8, 31)
DOC = "S100ZDE3"
CONCEPT = (
    "jpcrp_cor:NotesSignificantEventsAfterReportingPeriodConsolidatedFinancialStatementsTextBlock"
)
NOTE = (
    "(重要な後発事象)(株式交換契約の締結)株式会社AFC-HDアムスライフサイエンス"
    "（以下「AFC-HD」といいます。）及び株式会社さいか屋（以下「さいか屋」といいます。）は、"
    "2026年10月16日開催の取締役会において、AFC-HDを株式交換完全親会社、さいか屋を株式交換完全子会社とする"
    "株式交換（以下「本株式交換」といいます。）を行うことを決議し、2026年10月16日付で株式交換契約を締結いたしました。"
    "1．本株式交換の目的AFC-HDはさいか屋を連結子会社としております。"
    "2．本株式交換の要旨（1）本株式交換の日程株式交換契約締結日2026年10月16日2026年10月16日"
    "本株式交換の効力発生日2026年12月15日（予定）2026年12月15日（予定）（2）本株式交換の方式"
)
ACTION = CompletedStockExchange(
    ticker="2927",
    effective_date=date(2026, 12, 15),
    received_at=AT - timedelta(minutes=1),
    source_url="https://www2.jpx.co.jp/disc/29270/140120261221500115.pdf",
    source_sha256="a" * 64,
    disclosure_number="140120261221500115",
    documented_on=date(2026, 12, 15),
    parent_legal_name="株式会社AFC-HDアムスライフサイエンス",
    child_legal_name="株式会社さいか屋",
    ordinary_shares_delivered=1_030_713,
    new_consolidation=None,
    description="法定事後開示",
)
RECORD = EdinetMetricRecord(
    ticker="2927",
    source_doc_id=DOC,
    document_type="120",
    consolidation_basis="consolidated",
    source_submit_datetime=SUBMITTED,
    source_period_start=PERIOD[0],
    source_period_end=PERIOD[1],
)


def archive(
    tmp_path,
    monkeypatch,
    *,
    note=NOTE,
    context="CurrentYearDuration",
    code="29270",
    duplicate=False,
):
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    dei = {
        "SecurityCode": code,
        "EDINETCode": "E01064",
        "AccountingStandards": "Japan GAAP",
        "WhetherConsolidatedFinancialStatementsArePrepared": "true",
        "CurrentFiscalYearStartDate": PERIOD[0].isoformat(),
        "CurrentFiscalYearEndDate": PERIOD[1].isoformat(),
        "CurrentPeriodEndDate": PERIOD[1].isoformat(),
        "TypeOfCurrentPeriod": "FY",
        "AmendmentFlag": "false",
    }
    rows = [("jpdei_cor:" + k + "DEI", "FilingDateInstant", "－", v) for k, v in dei.items()]
    rows += [(CONCEPT, context, "－", note)] * (2 if duplicate else 1)
    body = csv_archive(
        "要素ID\tコンテキストID\tユニットID\t値\n" + "\n".join("\t".join(r) for r in rows)
    )
    item = NativeArchive.from_response(DOC, 5, EdinetResponse(RECEIVED, body))
    return native.publish([item]), item.metadata


def test_fixed_existing_group_witness_is_not_actual_allotment_or_capital(tmp_path, monkeypatch):
    fixed, meta = archive(tmp_path, monkeypatch)
    result = bind_existing_consolidated_exchanges(
        [ACTION], RECORD, fixed, cutoff=AT, as_of=AT.date()
    )
    bound = result[0]
    assert isinstance(bound, CompletedStockExchange)
    proof = bound.existing_consolidation_evidence
    assert bound.new_consolidation is False
    assert bound.ordinary_shares_delivered == ACTION.ordinary_shares_delivered
    assert proof is not None
    assert proof.source_doc_id == DOC
    assert proof.source_archive_sha256 == meta.sha256
    assert proof.contract_on == date(2026, 10, 16)
    assert proof.planned_effective_on == ACTION.effective_date
    assert proof.source_period_end == PERIOD[1]
    assert proof.source_value_sha256 == sha256(NOTE.encode()).hexdigest()
    assert proof.source_received_at == RECEIVED
    assert bound.after_as_of(date(2026, 12, 30))
    assert replace(bound, new_consolidation=None, existing_consolidation_evidence=None) == ACTION


def test_preceding_annual_witness_uses_only_pinned_same_original(tmp_path, monkeypatch):
    fixed, meta = archive(tmp_path, monkeypatch)
    record = replace(
        RECORD,
        source_doc_id="S100ZABC",
        document_type="160",
        source_period_start=date(2026, 9, 1),
        source_period_end=date(2027, 2, 28),
    )
    prior = Filing(doc_id=DOC, sha256=meta.sha256, submitted_at=datetime.fromisoformat(SUBMITTED))
    kwargs = dict(cutoff=AT, as_of=AT.date(), preceding_period=PERIOD)
    assert (
        bind_existing_consolidated_exchanges(
            [ACTION], record, fixed, preceding_annual=prior, **kwargs
        )[0].new_consolidation
        is False
    )
    assert bind_existing_consolidated_exchanges(
        [ACTION],
        record,
        fixed,
        preceding_annual=prior.model_copy(update={"sha256": "b" * 64}),
        **kwargs,
    ) == (ACTION,)


@pytest.mark.parametrize(
    "delta",
    [
        {"note": NOTE.replace("連結子会社としております", "関連会社としております")},
        {"note": NOTE.replace("株式会社さいか屋", "株式会社別企業")},
        {"note": NOTE.replace("12月15日", "12月16日")},
        {"note": NOTE.replace("2026年10月16日付", "2026年10月17日付")},
        {"note": NOTE.replace("締結いたしました", "締結予定です")},
        {"context": "Prior1YearDuration"},
        {"code": "29280"},
        {"duplicate": True},
    ],
)
def test_unknown_or_mismatched_scope_stays_unknown(tmp_path, monkeypatch, delta):
    fixed, _ = archive(tmp_path, monkeypatch, **delta)
    assert bind_existing_consolidated_exchanges(
        [ACTION], RECORD, fixed, cutoff=AT, as_of=AT.date()
    ) == (ACTION,)


def test_ineligible_event_does_not_read_source(tmp_path, monkeypatch):
    fixed, _ = archive(tmp_path, monkeypatch)

    def fail(*args):
        raise AssertionError("No original needed")

    monkeypatch.setattr(fixed, "read_csv_zip", fail)
    for actions, record, cutoff, as_of in [
        ((), RECORD, AT, AT.date()),
        ((ACTION,), RECORD, ACTION.received_at - timedelta(seconds=1), AT.date()),
        ((ACTION,), RECORD, AT, date(2026, 12, 30)),
        ((ACTION,), replace(RECORD, ticker="2928"), AT, AT.date()),
        (
            (ACTION,),
            replace(RECORD, source_submit_datetime="2026-12-16T16:01:00+09:00"),
            AT,
            AT.date(),
        ),
        ((ACTION,), replace(RECORD, consolidation_basis="non_consolidated"), AT, AT.date()),
        ((ACTION, replace(ACTION, new_consolidation=True)), RECORD, AT, AT.date()),
    ]:
        assert (
            bind_existing_consolidated_exchanges(actions, record, fixed, cutoff=cutoff, as_of=as_of)
            == actions
        )


def test_known_existing_child_does_not_clear_other_unknown_child_on_same_day(tmp_path, monkeypatch):

    fixed, _ = archive(tmp_path, monkeypatch)
    other = replace(ACTION, child_legal_name="株式会社別企業")
    same_event = replace(ACTION, parent_legal_name="株式会社ＡＦＣ−ＨＤアムスライフサイエンス")
    known, unknown = bind_existing_consolidated_exchanges(
        [ACTION, other], RECORD, fixed, cutoff=AT, as_of=AT.date()
    )
    assert known.new_consolidation is False
    assert unknown == other
    # Corporate affix position is part of the signed legal identity.
    distinct_affix = replace(ACTION, child_legal_name="さいか屋株式会社")
    assert stock_exchange_boundaries([known, distinct_affix], []) == (
        ACTION.effective_date,
        ACTION.effective_date,
        "post_exchange_consolidation_scope_unconfirmed",
    )
    assert stock_exchange_boundaries([known, unknown], []) == (
        ACTION.effective_date,
        ACTION.effective_date,
        "post_exchange_consolidation_scope_unconfirmed",
    )
    # A duplicate legal receipt for the same party/date (including the exact known
    # Unicode glyph equivalence) is corroborated by the same-event witness.
    assert stock_exchange_boundaries([known, same_event], []) == (ACTION.effective_date, None, None)
    assert stock_exchange_boundaries([known, replace(same_event, new_consolidation=True)], []) == (
        ACTION.effective_date,
        ACTION.effective_date,
        "post_combination_scope_unobserved",
    )


def test_independent_unknown_child_keeps_observed_scope_flag_on_same_day():

    effective = date(2025, 5, 1)
    known = replace(ACTION, effective_date=effective, new_consolidation=False)
    rows = [
        replace(row, document_payload='{"SigChgInC":"true"}')
        if row.period_end == date(2025, 6, 30)
        else row
        for row in positive_growth_documents()
    ]
    other = replace(known, child_legal_name="株式会社別企業", new_consolidation=None)
    # A known existing target doesn't imply what caused a broad disclosure flag;
    # the distinct unresolved target still needs the observed period boundary.
    assert stock_exchange_boundaries([known], rows) == (effective, None, None)
    assert stock_exchange_boundaries([known, other], rows) == (
        effective,
        date(2025, 6, 30),
        "post_combination_scope_unobserved",
    )

"""S100ZI5K source-derived shares; no synthetic current treasury or native receipt claim."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from tests.helpers.edinet_csv_zip import csv_archive
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.edinet.archive_native import (
    ArchiveMetadata,
    FixedEdinetArchives,
)
from baibai_engine.machine_analysis.generation.edinet_inputs import (
    bind_completed_edinet_capital_action,
)
from baibai_engine.machine_analysis.models.company_financials.earnings import earnings_price
from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
    build_financial_snapshot,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    CompletedOrdinaryIssueDelta,
    combine_completed_capital_witnesses,
)
from baibai_engine.machine_analysis.observations.financials.edinet_decode import (
    decode_ordinary_share_basis,
    encode_ordinary_share_basis,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
    read_csv_zip_rows,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    EDINET_METRIC_REVISION,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
    _metric_record_payload,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.share_basis import (
    completed_post_period_issue_basis,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    read_edinet_metric_baseline,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.write import (
    store_edinet_metrics,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EDINET_POST_PERIOD_ISSUE_ELEMENT,
    EdinetCompletedPostPeriodIssue,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
    PriceBar,
)

FIXTURE = Path(__file__).parents[4] / "fixtures" / "edinet" / "S100ZI5K.tsv"
RECEIVED = datetime(2026, 11, 16, 18, 57, 22, 833294, tzinfo=UTC)
START = date(2026, 4, 1)
H1 = date(2026, 9, 30)
FY = date(2027, 3, 31)
PAID = date(2026, 11, 2)
FILED = date(2026, 11, 16)
AS_OF = date(2026, 12, 27)
SUBMITTED = "2026-11-16T15:53:00+09:00"
TICKER = "5252"
DOC = "S100ZI5K"
# Synthetic financial marker to exercise the existing consolidated statement
# selector. The 35-row fixture is a restricted source excerpt, not a complete
# native archive. The marker is not claimed as a captured taxonomy row.
MARKER = "jppfs_cor:NetSales\t売上高\tInterimDuration\t当中間期\t連結\t期間\tJPY\t円\t2490985000\n"


def csv_content(text=None):
    text = FIXTURE.read_text() if text is None else text
    return csv_archive(text + MARKER, encoding="utf-16-le")


def parse(text=None, **overrides):
    inputs = dict(
        ticker=TICKER,
        doc_id=DOC,
        doc_type_code="160",
        content=csv_content(text),
        period_start=START,
        period_end=FY,
        submit_datetime=SUBMITTED,
        archive_received_at_utc=RECEIVED,
    )
    return parse_csv_zip_metric_record(**(inputs | overrides))


def source_rows():
    return read_csv_zip_rows(csv_archive(FIXTURE.read_text(), encoding="utf-16-le"))


def extract(rows, **overrides):
    args = dict(
        ticker=TICKER,
        content=b"source-derived-subset-fixture",
        doc_type="160",
        period_start=START,
        period_end=FY,
        submit_datetime=SUBMITTED,
        archive_received_at_utc=RECEIVED,
    )
    return completed_post_period_issue_basis(rows, **(args | overrides))


def source_fixture(record, **overrides):
    issue = record.reported_ordinary_share_basis
    assert isinstance(issue, EdinetCompletedPostPeriodIssue)
    metadata = dict(
        doc_id=DOC,
        source_type=5,
        stored_on=RECEIVED.date(),
        received_at_utc=RECEIVED,
        sha256=issue.archive_sha256,
        size=100,  # synthetic fixture; binder reads only metadata, not bytes
    )
    return FixedEdinetArchives(
        MemoryR2Store(),
        {
            "format": "edinet-archive-native-v1",
            "archives": [ArchiveMetadata(**(metadata | overrides)).model_dump(mode="json")],
            "acquisition_scope": {"since": None, "doc_ids": [], "legacy_origins": []},
        },
    )


def test_actual_source_rows_and_native_persistence(tmp_path):
    source = extract(source_rows())
    assert isinstance(source, EdinetCompletedPostPeriodIssue)
    assert (source.period_start, source.period_end, source.filed_on, source.paid_on) == (
        START,
        H1,
        FILED,
        PAID,
    )
    assert (
        source.period_end_ordinary_shares,
        source.filing_date_ordinary_shares,
        source.period_end_treasury_shares,
        source.issued_shares_delta,
        source.issue_price_yen,
        source.gross_proceeds_yen,
    ) == (4164500, 5185500, 204, 1021000, 917, 936257000)
    assert source.archive_received_at_utc == RECEIVED
    assert source.archive_sha256 == sha256(b"source-derived-subset-fixture").hexdigest()
    content = csv_content()
    metric = parse(content=content)
    issue = metric.reported_ordinary_share_basis
    assert isinstance(issue, EdinetCompletedPostPeriodIssue)
    assert issue == replace(source, archive_sha256=sha256(content).hexdigest())
    assert decode_ordinary_share_basis(encode_ordinary_share_basis(issue)) == issue
    path = tmp_path / "market.sqlite"
    payload = _metric_record_payload(
        metric, extractor_revision=EDINET_METRIC_REVISION, source_document_revision="a" * 64
    )
    store_edinet_metrics(path, AS_OF, [payload])
    persisted = read_edinet_metric_baseline(path, AS_OF).rows[TICKER].record
    assert persisted.reported_ordinary_share_basis == issue
    assert persisted.consolidation_basis == "consolidated"
    archives = source_fixture(persisted)
    assert (
        bind_completed_edinet_capital_action(
            persisted, archives, RECEIVED - timedelta(microseconds=1)
        )
        is None
    )
    action = bind_completed_edinet_capital_action(persisted, archives, RECEIVED)
    assert action is not None
    assert action.issue == issue
    assert action.source_doc_id == DOC
    assert not action.after_as_of(FILED)
    assert action.after_as_of(PAID)
    assert bind_completed_edinet_capital_action(persisted, None, RECEIVED) is None
    with pytest.raises(ValueError, match="fixed type=5 source"):
        bind_completed_edinet_capital_action(
            persisted, source_fixture(persisted, sha256="c" * 64), RECEIVED
        )
    invalid = {**payload, "source_period_end": "2027-03-30"}
    with pytest.raises(ValueError, match="outside the selected statement"):
        store_edinet_metrics(path, AS_OF, [invalid])
    # No transaction destroys the already valid snapshot.
    assert read_edinet_metric_baseline(path, AS_OF).rows[TICKER].record == persisted


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("払込みが完了", "払込みを予定"),
        ("当社は、", "当社の子会社は、"),
        ("BBS社を割当先とする", "子会社のBBS社を割当先とする"),
        ("発行済株式総数が1,021,000株増加", "発行済株式総数が1,020,000株増加"),
        ("発行新株式数普通株式", "発行新株式数優先株式"),
        ("936,257,000円", "936,258,000円"),
        (
            "本第三者割当及び本売出しの実行日2026年11月２日",
            "本第三者割当及び本売出しの実行日2026年11月３日",
        ),
    ],
)
def test_actual_note_conflicts_are_not_completed_issue(old, new):
    rows = source_rows()
    # Only mutate the exact native textblock, not another table elsewhere.
    item = next(r for r in rows if r["要素ID"] == EDINET_POST_PERIOD_ISSUE_ELEMENT)
    text = item["値"]
    # The actual excerpt preserves native layout spacing; compare semantic text
    # after NFKC+whitespace compaction for this adversarial fixture.
    import re
    import unicodedata

    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    old = unicodedata.normalize("NFKC", old)
    new = unicodedata.normalize("NFKC", new)
    assert old in text
    item["値"] = text.replace(old, new, 1)
    assert extract(rows) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("SecurityCodeDEI", "52530"),
        ("WhetherConsolidatedFinancialStatementsArePreparedDEI", "false"),
        ("AccountingStandardsDEI", "IFRS"),
        ("CurrentPeriodEndDateDEI", "2026-10-01"),
        ("TypeOfCurrentPeriodDEI", "FY"),
        ("AmendmentFlagDEI", "true"),
    ],
)
def test_issuer_scope_and_period_are_exact(field, value):
    rows = source_rows()
    item = next(r for r in rows if r["要素ID"] == f"jpdei_cor:{field}")
    item["値"] = value
    assert extract(rows) is None


def test_gross_rows_without_completed_event_and_unknown_treasury():
    rows = source_rows()
    incomplete = [row for row in rows if row["要素ID"] != EDINET_POST_PERIOD_ISSUE_ELEMENT]
    assert extract(incomplete) is None  # no guess from a reported gross increase
    ordinary = extract(rows)
    assert ordinary is not None
    no_treasury = [
        row for row in rows if row["要素ID"] != "jpcrp_cor:IssuedSharesVotingRightsTextBlock"
    ]
    assert extract(no_treasury) == replace(ordinary, period_end_treasury_shares=None)
    ambiguous = next(
        row
        for row in rows
        if row["要素ID"].endswith(
            "NumberOfIssuedSharesAsOfFilingDateIssuedSharesTotalNumberOfSharesEtc"
        )
    )
    assert extract([*rows, {**ambiguous, "値": "5185501"}]) is None
    assert (
        extract(
            [
                *rows,
                {
                    **ambiguous,
                    "コンテキストID": "FilingDateInstant_PreferredShareMember",
                    "値": "1",
                },
            ]
        )
        is None
    )
    assert extract(rows, archive_received_at_utc=None) is None
    assert extract(rows, archive_received_at_utc=RECEIVED - timedelta(days=1)) is None
    assert extract(rows, doc_type="170") is None


def jq_row(**overrides):
    args = dict(
        ticker=TICKER,
        disclosed_at=FILED,
        disclosed_time="15:30:00",
        disclosure_number="20261116581170",
        document_type="2QFinancialStatements_Consolidated_JP",
        fiscal_period="2Q",
        fiscal_year_end=FY,
        period_start=START,
        period_end=H1,
        shares_outstanding=4164500.0,
        treasury_shares=204.0,
        sales=2490000000.0,
        operating_profit=72000000.0,
        forecast_eps=24.72,
        forecast_profit=105000000.0,
        forecast_ordinary_profit=157000000.0,
        forecast_period_start=START,
        forecast_period_end=FY,
        forecast_basis="consolidated",
        forecast_target_basis="consolidated",
        forecast_status="confirmed",
    )
    return JQuantsFinancialSummary(**(args | overrides))


def calculate(record, actions=(), rows=None, splits=()):
    rows = [jq_row()] if rows is None else rows
    earnings = earnings_price(
        rows,
        adjusted_price=PriceBar(date(2026, 12, 25), 930.0, None),
        adjustment_events=splits,
        as_of=AS_OF,
        ttm_rules=DEFAULT_TTM_RULES,
        capital_actions=actions,
        edinet=record,
    )
    financial = build_financial_snapshot(
        930.0,
        rows,
        record,
        DEFAULT_TTM_RULES,
        asof_date=AS_OF,
        adjustment_events=splits,
        capital_actions=actions,
    )
    assert earnings.capital_basis_source == financial.capital_basis_source
    assert earnings.market_cap_yen == financial.market_cap
    return earnings, financial


def test_existing_capital_owner_replaces_stale_basis_with_only_dated_gross_and_estimate():
    record = parse()
    action = bind_completed_edinet_capital_action(record, source_fixture(record), RECEIVED)
    assert action is not None
    before, f_before = calculate(record)
    assert before.market_cap_yen == 3872795280
    after, f_after = calculate(record, (action,))
    assert after.shares_ex_treasury is after.market_cap_yen is None
    assert f_after.shares_outstanding is None
    assert f_after.net_share_change_yoy is None
    assert f_after.shares_ex_treasury is None
    assert f_after.capital_basis_failure_reason == "indeterminate_treasury_after_capital_action"
    assert f_after.forecast_eps_yen == f_before.forecast_eps_yen == 24.72
    assert f_after.forecast_profit_yen == f_before.forecast_profit_yen == 105000000
    assert (
        f_after.forecast_ordinary_profit_yen == f_before.forecast_ordinary_profit_yen == 157000000
    )
    assert after.profit_ttm_yen is before.profit_ttm_yen is None
    assert f_after.cash == f_before.cash
    source = after.capital_basis_source
    assert source is not None
    assert source["reported_filing_date_ordinary_shares"] == 5185500
    assert source["reported_period_end_treasury_shares"] == 204
    assert source["treasury_measurement_date"] == "2026-09-30"
    assert source["shares_ex_treasury_estimate_if_unchanged"] == 5185296
    assert source["source_archive_received_at_utc"] == RECEIVED.isoformat()
    assert source["filing_date"] == "2026-11-16"
    assert source["paid_on"] == "2026-11-02"
    same = CompletedOrdinaryIssueDelta(
        ticker=TICKER,
        issued_shares_delta=1021000,
        source_period_end=H1,
        paid_on=PAID,
        received_at=RECEIVED,
        source_url="https://example.test/research-fixture",
        source_sha256="a" * 64,
        disclosure_number="fixture",
        published_on=FILED,
    )
    combined = combine_completed_capital_witnesses((same,), action)
    assert len(combined) == 1
    assert combined[0].corroborating_jpx_issues == (same,)
    assert calculate(record, combined) == (after, f_after)

    conflicting = combine_completed_capital_witnesses(
        (replace(same, issued_shares_delta=1021001),), action
    )
    assert len(conflicting) == 2
    conflict, conflict_f = calculate(record, conflicting)
    assert conflict.market_cap_yen is conflict_f.shares_outstanding is None
    assert conflict.capital_basis_source is not None
    assert "shares_ex_treasury_estimate_if_unchanged" not in conflict.capital_basis_source
    split = JQuantsAdjustmentFactorEvent(TICKER, date(2026, 12, 1), 0.5)
    split_out, split_f = calculate(record, (action,), splits=(split,))
    assert split_out.market_cap_yen is split_f.shares_outstanding is None
    assert split_out.capital_basis_source is not None
    assert "shares_ex_treasury_estimate_if_unchanged" not in split_out.capital_basis_source
    rights = JQuantsAdjustmentFactorEvent(TICKER, date(2026, 12, 1), 0.5, ex_right_type="3")
    rights_out, _ = calculate(record, (action,), splits=(rights,))
    assert "shares_ex_treasury_estimate_if_unchanged" not in rights_out.capital_basis_source
    bad_older_treasury, _ = calculate(record, (action,), rows=[jq_row(treasury_shares=300.0)])
    assert "shares_ex_treasury_estimate_if_unchanged" not in bad_older_treasury.capital_basis_source
    unknown = replace(action, issue=replace(action.issue, period_end_treasury_shares=None))
    unknown_out, unknown_f = calculate(record, (unknown,))
    assert unknown_out.market_cap_yen is None
    assert unknown_f.shares_outstanding is None
    assert "shares_ex_treasury_estimate_if_unchanged" not in unknown_out.capital_basis_source

    later = jq_row(
        disclosed_at=date(2026, 12, 20),
        period_end=date(2026, 12, 15),
        fiscal_period="3Q",
        shares_outstanding=5185600.0,
        treasury_shares=250.0,
    )
    restored, restored_financial = calculate(record, (action,), rows=[jq_row(), later])
    assert restored.shares_ex_treasury == 5185350
    assert restored_financial.market_cap == 5185350 * 930
    assert restored.capital_basis_source is None


def test_generated_model_uses_capital_owner_but_not_new_growth_or_cash_rules():
    from baibai_engine.machine_analysis.generation.financial_models import (
        generate_financial_and_price_models,
    )
    from baibai_engine.machine_analysis.models.company_growth.models import InputRelease

    record = parse()
    action = bind_completed_edinet_capital_action(record, source_fixture(record), RECEIVED)
    assert action is not None
    args = dict(
        ticker=TICKER,
        documents=(jq_row(),),
        adjusted_bars=(PriceBar(date(2026, 12, 25), 930.0, None),),
        adjustment_events=(),
        trading_dates=(date(2026, 12, 25),),
        expected_price_date=date(2026, 12, 25),
        sector="情報・通信業",
        as_of=AS_OF,
        input_release=InputRelease(release_id="fixture", manifest_sha256="d" * 64),
        ttm_rules=DEFAULT_TTM_RULES,
        edinet=record,
    )
    old = {model.model_id: model for model in generate_financial_and_price_models(**args)}
    new = {
        model.model_id: model
        for model in generate_financial_and_price_models(**args, capital_actions=(action,))
    }
    assert old["technical_analysis"] == new["technical_analysis"]
    assert old["company_growth"] == new["company_growth"]
    previous = old["company_financials"].payload
    current = new["company_financials"].payload
    assert previous["capital_action_evidence"] == []
    assert len(current["capital_action_evidence"]) == 1
    assert current["capital_action_evidence"][0]["source_doc_id"] == DOC
    assert current["capital_action_evidence"][0]["issue"]["issued_shares_delta"] == 1021000
    assert (
        current["financial"]["capital_basis_source"]["shares_ex_treasury_estimate_if_unchanged"]
        == 5185296
    )
    assert current["earnings_price"]["market_cap_yen"] is None
    for key in (
        "edinet_reported_balances",
        "edinet_reported_flows",
        "forecast_profit_yen",
        "forecast_eps_yen",
    ):
        assert previous["financial"][key] == current["financial"][key]


def test_native_metric_plan_binds_exact_fixture_archive_receipt(tmp_path):
    from baibai_engine.data_collection.providers.edinet.selection import (
        DocumentSelection,
        EdinetDocumentCandidate,
    )
    from baibai_engine.machine_analysis.observations.financials.edinet_metrics.planning import (
        make_metric_extraction_plan,
    )
    from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
        extract_edinet_metrics_from_plan,
    )
    from baibai_jobs.integration.edinet_metric_acceptance import metric_result_sha256

    body = csv_content()
    digest = sha256(body).hexdigest()
    store = MemoryR2Store()
    store.store_object(f"l1/edinet/archives/v1/objects/{digest}.zip", body)
    archives = FixedEdinetArchives(
        store,
        {
            "format": "edinet-archive-native-v1",
            "archives": [
                ArchiveMetadata(
                    doc_id=DOC,
                    source_type=5,
                    stored_on=RECEIVED.date(),
                    received_at_utc=RECEIVED,
                    sha256=digest,
                    size=len(body),
                ).model_dump(mode="json")
            ],
            "acquisition_scope": {"since": None, "doc_ids": [], "legacy_origins": []},
        },
    )
    selection = DocumentSelection(
        candidates={
            TICKER: EdinetDocumentCandidate(
                ticker=TICKER,
                doc_id=DOC,
                doc_type_code="160",
                submit_datetime=SUBMITTED,
                period_start=START,
                period_end=FY,
                source_document_revision="a" * 64,
            )
        }
    )
    path = tmp_path / "market.sqlite"
    plan = make_metric_extraction_plan(
        selection=selection, baseline=None, extractor_revision=EDINET_METRIC_REVISION
    )
    assert (
        extract_edinet_metrics_from_plan(
            asof_date=AS_OF, plan=plan, reader=archives, sqlite_path=path
        )
        == 0
    )
    saved = read_edinet_metric_baseline(path, AS_OF)
    assert saved is not None
    entry = saved.rows[TICKER]
    assert entry.extractor_revision == EDINET_METRIC_REVISION
    issue = entry.record.reported_ordinary_share_basis
    assert isinstance(issue, EdinetCompletedPostPeriodIssue)
    assert issue.archive_sha256 == digest
    assert issue.archive_received_at_utc == RECEIVED
    assert issue.filing_date_ordinary_shares == 5185500
    assert len(metric_result_sha256(entry.record)) == 64
    witness = bind_completed_edinet_capital_action(entry.record, archives, RECEIVED)
    assert witness is not None
    next_plan = make_metric_extraction_plan(
        selection=selection, baseline=saved, extractor_revision=EDINET_METRIC_REVISION
    )
    assert next_plan.archive_candidates == ()
    assert next_plan.reusable_records[TICKER] == entry.record

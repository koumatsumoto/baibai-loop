"""The retained dated pair is a capital boundary, never a new current balance."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from tests.engine.machine_analysis.generation.test_company_models import document
from tests.engine.machine_analysis.observations.financials.test_edinet_capital_action_report import (
    _GROSS_AS_OF,
    _GROSS_KNOWN,
    _gross_inputs,
    _inputs,
)
from tests.helpers.financial_native import seed_financial
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing, seed_listing_session
from tests.helpers.model_generation import materialize_generation
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.edinet.archive_native import (
    EdinetArchiveL1,
    NativeArchive,
)
from baibai_engine.data_collection.providers.edinet.list_native import (
    EdinetListL1,
    NativeListReceipt,
)
from baibai_engine.data_collection.providers.edinet.models import EdinetResponse
from baibai_engine.machine_analysis.generation.edinet_inputs import (
    bind_completed_edinet_capital_reports,
    read_edinet_input,
    retain_edinet_input,
)
from baibai_engine.machine_analysis.generation.financial_models import (
    generate_financial_and_price_models,
)
from baibai_engine.machine_analysis.generation.inputs import read_and_generate_models
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.disclosures.edinet_document_store import (
    ObservedFilingHistory,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import CapitalAction
from baibai_engine.machine_analysis.observations.financials.edinet_capital_action_report import (
    read_completed_ordinary_capital_report,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetCompletedOrdinaryIssueTotalReport,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.screening.policies.discovery import project_discovery_row
from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot
from baibai_jobs.integration.edinet_list_native import project_execution_lists
from baibai_jobs.integration.financial_native import model_input


def compare_paid_pair(
    tmp_path,
    receipt,
    archive,
    *,
    as_of,
    evaluated_at,
    price_day,
    period_kind="prior",
    price=10.0,
    post_forecast=False,
    correction=None,
):
    report = read_completed_ordinary_capital_report(
        receipt, archive, as_of=as_of, known_at=evaluated_at
    )
    ticker = report.ticker
    control = "5678"
    store = MemoryR2Store()
    lists = EdinetListL1(store, tmp_path / "lists")
    lists.freeze(require_existing=False)
    raw_lists = lists.publish((receipt,))
    archives = EdinetArchiveL1(store, tmp_path / "archives")
    empty = archives.initialize()
    admitted = archives.publish((archive,))
    before, after = [
        read_edinet_input(
            store, retain_edinet_input(store, raw_lists, source, selected_at=evaluated_at)
        )
        for source in (empty, admitted)
    ]
    market = market_store(
        tmp_path / "market.sqlite",
        daily_bars=tuple((t, price_day.isoformat(), price, 1.0) for t in (ticker, control)),
    )
    seed_listing_session(market, price_day)
    with closing(sqlite3.connect(market)) as c, c:
        day = price_day + timedelta(days=1)
        while day <= as_of:
            c.execute(
                "INSERT OR IGNORE INTO jquants_market_calendar VALUES (?, '0')", (day.isoformat(),)
            )
            day += timedelta(days=1)
    project_execution_lists(raw_lists, market)
    gross_only = isinstance(report, EdinetCompletedOrdinaryIssueTotalReport)
    if gross_only:
        # Independent synthetic financial records: the prior share pair matches
        # the issuer H1 basis; a newer treasury observation need not be the same.
        pre = SimpleNamespace(
            measured_on=date(2026, 9, 30),
            issued_shares=34_845_600,
            treasury_shares=2_386_545,
            ordinary_shares_ex_treasury=32_459_055,
        )
        post = SimpleNamespace(
            measured_on=report.completed_on,
            issued_shares=report.issued_shares,
            treasury_shares=2_399_000,
            ordinary_shares_ex_treasury=report.issued_shares - 2_399_000,
        )
    else:
        pre = report.before_share_register
        post = report.after_reported_allocation
    end = (
        pre.measured_on
        if period_kind == "prior"
        else report.completed_on
        if period_kind in {"same_day", "same_day_incomplete", "same_day_current"}
        else report.completed_on + timedelta(days=2 if period_kind == "after_correction" else 1)
    )
    shares = post if period_kind in {"newer", "after_correction", "same_day_current"} else pre
    disclosure = pre.measured_on + timedelta(days=1) if period_kind == "prior" else end
    start = end.replace(year=end.year - 1) + timedelta(days=1)
    row = {
        "DiscDate": disclosure.isoformat(),
        "DiscNo": "synthetic-fy",
        "DocType": "FYFinancialStatements_Consolidated_JP",
        "CurPerType": "FY",
        "CurPerSt": start.isoformat(),
        "CurPerEn": end.isoformat(),
        "CurFYSt": start.isoformat(),
        "CurFYEn": end.isoformat(),
        "NP": "1000000",
        "Sales": "10000000",
        "OP": "2000000",
        "ShOutFY": str(shares.issued_shares),
        "TrShFY": "" if period_kind == "same_day_incomplete" else str(shares.treasury_shares),
        "EPS": "10",
        "NxFEPS": "12",
        "NxFNp": "1200000",
        "NxtFYSt": (end + timedelta(days=1)).isoformat(),
        "NxtFYEn": end.replace(year=end.year + 1).isoformat(),
        "BPS": "20",
    }
    by_day = {
        disclosure: [
            {**row, "Code": t + "0", "DiscNo": "synthetic-fy-" + t} for t in (ticker, control)
        ]
    }
    if post_forecast:
        next_start, next_end = row["NxtFYSt"], row["NxtFYEn"]
        revision_day = report.completed_on + timedelta(days=1)
        by_day.setdefault(revision_day, []).append(
            {
                "Code": ticker + "0",
                "DiscDate": revision_day.isoformat(),
                "DiscNo": "synthetic-forecast",
                "DocType": "EarnForecastRevision",
                "CurPerType": "FY",
                "CurFYSt": next_start,
                "CurFYEn": next_end,
                "CurPerSt": next_start,
                "CurPerEn": next_end,
                "FEPS": "13.40",
                "FNP": "1340000",
            }
        )
    f = seed_financial(
        store, tmp_path / "financial-native", by_day=by_day, received_at=evaluated_at
    )
    financial = model_input(store, f.fixed(), as_of=as_of, evaluated_at=evaluated_at)

    def generated(fixed, snapshot):
        return materialize_generation(
            read_and_generate_models(
                generation_id="paid-pair-fixture",
                current_master=pinned_jp_listing(
                    as_of=as_of, tickers=(ticker, control), received_at=evaluated_at
                ),
                financial_input=financial,
                # Test receipts have a fixed clock independent of the CI wall time.
                market_snapshot=replace(snapshot, sealed_at=evaluated_at),
                market_release=InputRelease(release_id="fixed", manifest_sha256="a" * 64),
                economic_input=None,
                edinet_input=fixed,
                as_of=as_of,
                evaluation_time=evaluated_at,
                ttm_rules=DEFAULT_TTM_RULES,
                tickers=(ticker, control),
            )
        )

    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "lake") as snapshot:
        old, new = generated(before, snapshot), generated(after, snapshot)
    assert [m for m in old.models if (m.subject, m.model_id) != (ticker, "company_financials")] == [
        m for m in new.models if (m.subject, m.model_id) != (ticker, "company_financials")
    ]
    p = old.result("company_financials", ticker).payload
    q = new.result("company_financials", ticker).payload
    assert p["earnings_price"]["shares_ex_treasury"] == (
        None if period_kind == "same_day_incomplete" else shares.ordinary_shares_ex_treasury
    )
    assert p["earnings_price"]["profit_ttm_yen"] == q["earnings_price"]["profit_ttm_yen"]
    assert p["earnings_price"]["price_yen"] == q["earnings_price"]["price_yen"]
    assert p["capital_action_evidence"] == []
    [evidence] = q["capital_action_evidence"]
    assert evidence["archive_sha256"] == archive.metadata.sha256
    if gross_only:
        assert evidence["issued_shares"] == report.issued_shares
        assert "before_share_register" not in evidence
        assert "after_reported_allocation" not in evidence
        assert new.result("company_financials", ticker).calculation_revision.endswith(
            "-edinet-completed-ordinary-issue-total-v1"
        )
    else:
        assert evidence["before_share_register"]["measured_on"] == pre.measured_on.isoformat()
        assert (
            evidence["after_reported_allocation"]["ordinary_shares_ex_treasury"]
            == post.ordinary_shares_ex_treasury
        )
        assert new.result("company_financials", ticker).calculation_revision.endswith(
            "-edinet-completed-ordinary-paid-pair-v1"
        )
    if period_kind in {"newer", "after_correction", "same_day_current"}:
        assert q["earnings_price"]["shares_ex_treasury"] == post.ordinary_shares_ex_treasury
        assert q["earnings_price"]["market_cap_yen"] == p["earnings_price"]["market_cap_yen"]
    else:
        assert p["financial"]["forecast_eps_yen"] == (13.4 if post_forecast else 12)
        assert p["financial"]["per_forward"] is not None
        assert q["financial"]["earnings_forecast_source"]["reported_eps_yen"] == str(
            13.4 if post_forecast else 12.0
        )
        assert (
            q["earnings_price"]["unavailable_reason"]
            == "indeterminate_treasury_after_capital_action"
        )
        for key in ("shares_ex_treasury", "market_cap_yen", "earnings_yield"):
            assert q["earnings_price"][key] is None
        for key in (
            "shares_ex_treasury",
            "market_cap",
            "per_trailing",
            "pbr",
            "forecast_eps_yen",
            "per_forward",
        ):
            assert q["financial"][key] is None
        row = project_discovery_row(
            ticker, models=tuple(m for m in new.models if m.subject == ticker), metadata=new
        )
        assert row["coordinates"] == []
        assert "financial:indeterminate_treasury_after_capital_action" in row["missing"]
    if correction is not None:
        correction_day = (
            report.completed_on
            if correction == "same_day"
            else report.completed_on + timedelta(days=1)
        )
        correction_row = {
            "seqNumber": 2 if correction == "same_day" else 1,
            "docID": "STEST190",
            "docTypeCode": "190",
            "parentDocID": report.doc_id,
            "secCode": ticker + "0",
            "edinetCode": report.edinet_code,
            "legalStatus": "1",
            "disclosureStatus": "0",
            "withdrawalStatus": "0",
            "docInfoEditStatus": "0",
            "submitDateTime": correction_day.isoformat() + " 15:55",
        }
        payload = (
            json.loads(receipt.decoded().body)
            if correction == "same_day"
            else {"metadata": {"resultset": {"count": 0}}, "results": []}
        )
        payload["results"].append(correction_row)
        payload["metadata"]["resultset"]["count"] = len(payload["results"])
        correction_receipt = NativeListReceipt.from_response(
            correction_day,
            EdinetResponse(evaluated_at - timedelta(minutes=3), json.dumps(payload).encode()),
        )
        refreshed = NativeListReceipt.from_response(
            correction_day,
            EdinetResponse(evaluated_at - timedelta(minutes=1), correction_receipt.decoded().body),
        )
        corrected_lists = lists.publish((correction_receipt, refreshed))
        corrected_input = read_edinet_input(
            store, retain_edinet_input(store, corrected_lists, admitted, selected_at=evaluated_at)
        )
        project_execution_lists(corrected_lists, market)
        with sealed_sqlite_snapshot(
            sqlite_path=market, mirror_root=tmp_path / "corrected-lake"
        ) as snapshot:
            corrected = generated(corrected_input, snapshot)
        model = corrected.result("company_financials", ticker)
        payload = model.payload
        [barrier] = payload["capital_action_evidence"]
        assert barrier["description"] == "edinet_paid_pair_correction_unresolved"
        assert barrier["doc_id"] == report.doc_id
        assert barrier["correction_doc_id"] == "STEST190"
        assert barrier["correction_list_receipt_id"] == correction_receipt.receipt_id
        assert barrier["original_archive_sha256"] == archive.metadata.sha256
        assert "before_share_register" not in barrier
        assert "after_reported_allocation" not in barrier
        assert model.calculation_revision.endswith("-edinet-paid-pair-correction-barrier-v1")
        assert payload["earnings_price"]["profit_ttm_yen"] == q["earnings_price"]["profit_ttm_yen"]
        assert payload["earnings_price"]["price_yen"] == q["earnings_price"]["price_yen"]
        if period_kind in {"newer", "after_correction"}:
            assert (
                payload["earnings_price"]["shares_ex_treasury"] == post.ordinary_shares_ex_treasury
            )
            assert (
                payload["earnings_price"]["market_cap_yen"] == q["earnings_price"]["market_cap_yen"]
            )
        else:
            assert payload["earnings_price"]["unavailable_reason"] == (
                "indeterminate_treasury_after_capital_action"
            )
            for key in ("shares_ex_treasury", "market_cap_yen", "earnings_yield"):
                assert payload["earnings_price"][key] is None
            for key in ("market_cap", "per_trailing", "pbr", "forecast_eps_yen", "per_forward"):
                assert payload["financial"][key] is None
            assert payload["financial"]["earnings_forecast_source"]["reported_eps_yen"] == str(
                13.4 if post_forecast else 12.0
            )
            row = project_discovery_row(
                ticker,
                models=tuple(m for m in corrected.models if m.subject == ticker),
                metadata=corrected,
            )
            assert row["coordinates"] == []
            assert "financial:indeterminate_treasury_after_capital_action" in row["missing"]
        assert (
            corrected.result("company_financials", control).payload["earnings_price"]
            == (new.result("company_financials", control).payload["earnings_price"])
        )
        assert corrected.result("company_growth", ticker) == new.result("company_growth", ticker)
        assert corrected.result("technical_analysis", ticker) == new.result(
            "technical_analysis", ticker
        )
    return old, new


@pytest.mark.parametrize(
    ("period_kind", "post_forecast"),
    [
        ("prior", False),
        ("prior", True),
        ("same_day", False),
        ("same_day_incomplete", False),
        ("newer", False),
    ],
)
def test_paid_pair_reaches_generation_without_inventing_current_capital(
    tmp_path, period_kind, post_forecast
):
    receipt, archive = _inputs()
    compare_paid_pair(
        tmp_path,
        receipt,
        archive,
        as_of=date(2026, 12, 1),
        evaluated_at=datetime(2026, 12, 1, 8, tzinfo=UTC),
        price_day=date(2026, 12, 1),
        period_kind=period_kind,
        post_forecast=post_forecast,
    )


@pytest.mark.parametrize(
    ("correction", "period_kind", "post_forecast"),
    [
        ("next_day", "prior", False),
        ("next_day", "prior", True),
        ("same_day", "prior", True),
        ("next_day", "after_correction", False),
    ],
)
def test_corrected_paid_pair_is_uncertainty_not_restored_old_capital(
    tmp_path, correction, period_kind, post_forecast
):
    receipt, archive = _inputs()
    as_of = date(2026, 12, 2) if period_kind == "after_correction" else date(2026, 12, 1)
    compare_paid_pair(
        tmp_path,
        receipt,
        archive,
        as_of=as_of,
        evaluated_at=datetime.combine(as_of, datetime.min.time(), tzinfo=UTC) + timedelta(hours=8),
        price_day=as_of,
        period_kind=period_kind,
        post_forecast=post_forecast,
        correction=correction,
    )


@pytest.mark.parametrize(
    "problem",
    [
        "historical_asof",
        "known_correction",
        "known_withdrawal",
        "late_original_archive",
        "missing_archive",
        "different_selected_receipt",
        "non_target",
    ],
)
def test_paid_pair_binding_rejects_unproved_source_before_archive_read(tmp_path, mocker, problem):
    receipt, archive = _inputs()
    store = MemoryR2Store()
    list_owner = EdinetListL1(store, tmp_path / "lists")
    list_owner.freeze(require_existing=False)
    lists = list_owner.publish((receipt,))
    owner = EdinetArchiveL1(store, tmp_path / "archives")
    archives = owner.initialize()
    cutoff = datetime(2026, 12, 1, 8, tzinfo=UTC)
    if problem == "late_original_archive":
        archive = NativeArchive.from_response(
            archive.metadata.doc_id,
            1,
            EdinetResponse(cutoff - timedelta(minutes=2), archive.content),
        )
    if problem != "missing_archive":
        archives = owner.publish((archive,))
    as_of = date(2026, 11, 30) if problem == "historical_asof" else date(2026, 12, 1)
    if problem in {"known_correction", "known_withdrawal", "late_original_archive"}:
        correction = NativeListReceipt.from_response(
            as_of,
            EdinetResponse(
                cutoff - timedelta(minutes=3 if problem == "late_original_archive" else 1),
                json.dumps(
                    {
                        "metadata": {"resultset": {"count": 1}},
                        "results": [
                            {
                                "seqNumber": 1,
                                "docID": "STEST190",
                                "docTypeCode": "190",
                                "parentDocID": archive.metadata.doc_id,
                                "secCode": "12340",
                                **(
                                    {"edinetCode": "E12345"}
                                    if problem == "late_original_archive"
                                    else {}
                                ),
                                "legalStatus": "1",
                                "disclosureStatus": "0",
                                "withdrawalStatus": "1" if problem == "known_withdrawal" else "0",
                                "docInfoEditStatus": "0",
                                "submitDateTime": "2026-12-01 15:00",
                            }
                        ],
                    }
                ).encode(),
            ),
        )
        if problem == "late_original_archive":
            # A later refresh is selected, but the archive is later than the
            # first retained observation and was never eligible before it.
            refreshed = NativeListReceipt.from_response(
                as_of,
                EdinetResponse(cutoff - timedelta(minutes=1), correction.decoded().body),
            )
            lists = list_owner.publish((correction, refreshed))
        else:
            lists = list_owner.publish((correction,))
    fixed = read_edinet_input(
        store, retain_edinet_input(store, lists, archives, selected_at=cutoff)
    )
    market = market_store(tmp_path / "market.sqlite")
    project_execution_lists(lists, market)
    with closing(sqlite3.connect(market)) as connection, connection:
        if problem == "different_selected_receipt":
            connection.execute("UPDATE edinet_document_lists SET selected_receipt_id='other'")
        history = ObservedFilingHistory.read(connection, through=as_of)
        read = mocker.spy(fixed.archives, "read_xbrl_zip")
        assert (
            bind_completed_edinet_capital_reports(
                fixed,
                history,
                connection,
                tickers=("5678",) if problem == "non_target" else ("1234",),
                as_of=as_of,
                cutoff=cutoff,
            )
            == {}
        )
        read.assert_not_called()


@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("gross_only", [False, True])
def test_paid_report_does_not_add_overlapping_same_day_gross_witness(conflict, gross_only):
    receipt, archive = _gross_inputs() if gross_only else _inputs()
    as_of = _GROSS_AS_OF if gross_only else date(2026, 12, 1)
    cutoff = _GROSS_KNOWN if gross_only else datetime(2026, 12, 1, 8, tzinfo=UTC)
    pair = read_completed_ordinary_capital_report(receipt, archive, as_of=as_of, known_at=cutoff)
    gross = (
        pair.issued_shares
        if isinstance(pair, EdinetCompletedOrdinaryIssueTotalReport)
        else pair.after_reported_allocation.issued_shares
    )
    witness = CapitalAction(
        ticker=pair.ticker,
        issued_shares=gross + int(conflict),
        effective_date=pair.completed_on,
        received_at=cutoff,
        source_url="https://example.invalid",
        source_sha256="a" * 64,
        disclosure_number="synthetic-overlap",
        description="completed",
        published_on=pair.completed_on,
    )
    models = generate_financial_and_price_models(
        ticker=pair.ticker,
        documents=(document(ticker=pair.ticker),),
        adjusted_bars=(PriceBar(as_of, 10.0, None),),
        adjustment_events=(),
        trading_dates=(as_of,),
        expected_price_date=as_of,
        sector=None,
        as_of=as_of,
        input_release=InputRelease(release_id="fixed", manifest_sha256="a" * 64),
        ttm_rules=DEFAULT_TTM_RULES,
        capital_actions=(witness, pair),
    )
    payload = next(m.payload for m in models if m.model_id == "company_financials")
    assert payload["earnings_price"]["unavailable_reason"] == (
        "conflicting_capital_actions" if conflict else "indeterminate_treasury_after_capital_action"
    )
    assert payload["earnings_price"]["market_cap_yen"] is None
    assert len(payload["capital_action_evidence"]) == 2
    evidence = payload["capital_action_evidence"][1]
    assert (
        evidence["issued_shares"]
        if gross_only
        else evidence["after_reported_allocation"]["issued_shares"]
    ) == gross


@pytest.mark.parametrize(
    ("period_kind", "post_forecast", "correction"),
    [
        ("prior", True, "next_day"),
        ("same_day", False, None),
        ("same_day_current", False, None),
        ("newer", False, None),
        ("after_correction", False, "next_day"),
    ],
)
def test_gross_only_issue_uses_same_generation_and_correction_path(
    tmp_path, period_kind, post_forecast, correction
):
    receipt, archive = _gross_inputs()
    old, new = compare_paid_pair(
        tmp_path,
        receipt,
        archive,
        as_of=_GROSS_AS_OF,
        evaluated_at=_GROSS_KNOWN,
        price_day=_GROSS_AS_OF,
        price=1686.0,
        period_kind=period_kind,
        post_forecast=post_forecast,
        correction=correction,
    )
    if period_kind == "prior":
        before = old.result("company_financials", "9658").payload
        after = new.result("company_financials", "9658").payload
        assert before["earnings_price"]["market_cap_yen"] == 54_725_966_730
        assert after["earnings_price"]["market_cap_yen"] is None
        source = after["earnings_price"]["capital_basis_source"]
        assert source["method"] == "edinet_completed_ordinary_issue_total_dated_not_current"
        assert source["gross_reports"][0]["issued_shares"] == 38_715_600
        assert "shares_ex_treasury_estimate_if_unchanged" not in source

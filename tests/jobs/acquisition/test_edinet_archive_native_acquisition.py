"""ZIP GETは固定L1一覧とscopeだけで計画し、1件ずつ原本を確定する。"""

import io
import json
import sqlite3
import zipfile
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock
from uuid import UUID

import pytest
from tests.helpers.edinet_metrics import _edinet_csv_zip, _edinet_document
from tests.helpers.edinet_research_sources import source_zip
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.edinet.archive_native import (
    EdinetArchiveL1,
    NativeArchive,
)
from baibai_engine.data_collection.providers.edinet.facts_scope import FactsScope, merge_scope
from baibai_engine.data_collection.providers.edinet.list_native import (
    EdinetListL1,
    NativeListReceipt,
)
from baibai_engine.data_collection.providers.edinet.models import (
    EdinetAccessDeniedError,
    EdinetAcquisitionError,
    EdinetRateLimitError,
    EdinetResponse,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.service import (
    extract_edinet_facts_command,
)
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.acquisition.edinet_archive_native import (
    acquire_archives,
    acquire_capital_action_candidate,
)
from baibai_jobs.integration.edinet_list_native import materialize_lists
from baibai_jobs.maintenance import edinet_archive_native as archive_cli

DAY = date(2026, 11, 5)
AT = datetime(2026, 11, 5, 12, 34, 56, tzinfo=UTC)


def filing(doc_id, ticker="72030", **extra):
    return {
        **_edinet_document(ticker=ticker, doc_id=doc_id),
        "docInfoEditStatus": "0",
        **extra,
    }


def save_lists(owner, documents, *, day=DAY, receipt=1):
    body = json.dumps(
        {
            "metadata": {"resultset": {"count": len(documents)}},
            "results": [{"seqNumber": n, **doc} for n, doc in enumerate(documents, 1)],
        }
    ).encode()
    return owner.publish(
        [
            NativeListReceipt.from_response(
                day, EdinetResponse(AT + timedelta(seconds=receipt), body), UUID(int=receipt).hex
            )
        ]
    )


def setup(tmp_path, documents):
    store = MemoryR2Store()
    lists = EdinetListL1(store, tmp_path / "lists")
    lists.freeze(require_existing=False)
    fixed = save_lists(lists, documents)
    owner = EdinetArchiveL1(store, tmp_path / "archives")
    owner.initialize()
    client = Mock()
    client.fetch_archive.return_value = EdinetResponse(AT, source_zip())
    return owner, client, lists, fixed


def candidate_filing(doc_id="S100CAND", **changes):
    return filing(
        doc_id,
        ticker="37960",
        **{
            "docTypeCode": "180",
            "ordinanceCode": "010",
            "formCode": "053000",
            "currentReportReason": "第19条第2項第4号",
            "edinetCode": "E05551",
            "submitDateTime": "2026-11-05 15:31",
            "periodStart": None,
            "periodEnd": None,
            "parentDocID": None,
            **changes,
        },
    )


def test_one_capital_candidate_cli_preserves_native_archive_and_scope(
    tmp_path, monkeypatch, capsys
):
    owner, client, _, lists = setup(
        tmp_path, [candidate_filing(), candidate_filing("S100OTHER"), filing("S100FY")]
    )
    original = NativeArchive.from_response("S100FY", 1, EdinetResponse(AT, source_zip()))
    before = owner.publish((original,), scope=FactsScope(since=DAY, doc_ids=frozenset({"S100FY"})))
    client.fetch_archive.return_value = EdinetResponse(AT + timedelta(seconds=2), source_zip())
    monkeypatch.setattr(archive_cli, "Boto3R2Store", lambda **_: owner.store)
    monkeypatch.setattr(archive_cli, "EDINETHTTP", lambda _: client)
    args = [
        "acquire-capital-action",
        "--directory",
        str(owner.directory),
        "--bucket",
        "isolated",
        "--doc-id",
        "S100CAND",
        "--list-day",
        DAY.isoformat(),
        "--list-receipt-id",
        UUID(int=1).hex,
    ]
    # Reject an ambiguous explicit request before constructing a source client.
    assert archive_cli.main([*args, "--doc-id", "S100OTHER"]) == 1
    client.fetch_archive.assert_not_called()
    capsys.readouterr()
    assert archive_cli.main(args) == 0
    received = json.loads(capsys.readouterr().out)
    client.fetch_archive.assert_called_once_with("S100CAND", 1)
    after = owner.freeze()
    assert after.archive_keys == before.archive_keys | {("S100CAND", 1)}
    assert after.scope == before.scope
    assert after.metadata("S100FY", 1) == original.metadata
    assert received["archive_metadata"] == after.metadata("S100CAND", 1).model_dump(mode="json")
    assert received["list_identity"] == lists.identity
    assert received["list_receipt_id"] == UUID(int=1).hex
    assert received["list_sha256"] == lists.value()["receipts"][0]["sha256"]
    assert received["downloaded"] == 1
    assert (
        received["read_semantics"]
        == "major_shareholder_report_candidate_not_completed_capital_action"
    )
    client.reset_mock()
    assert archive_cli.main(args) == 0
    repeated = json.loads(capsys.readouterr().out)
    client.fetch_archive.assert_not_called()
    assert repeated["downloaded"] == 0
    assert repeated["retained_archives_reused"] == 1
    assert repeated["archive_metadata"] == received["archive_metadata"]
    assert owner.freeze().identity == after.identity


@pytest.mark.parametrize(
    ("changes", "receipt_id", "extra"),
    [
        ({"docTypeCode": "190"}, 1, ()),
        ({"formCode": "170000"}, 1, ()),
        ({"currentReportReason": "第19条第2項第3号"}, 1, ()),
        ({"withdrawalStatus": "1"}, 1, ()),
        ({"docInfoEditStatus": "1"}, 1, ()),
        ({"xbrlFlag": "0"}, 1, ()),
        ({"edinetCode": None}, 1, ()),
        ({"submitDateTime": "2026-11-06 15:31"}, 1, ()),
        ({}, 2, ()),
        ({}, 1, (candidate_filing(),)),
        ({}, 1, (candidate_filing("S100CORR", docTypeCode="190", parentDocID="S100CAND"),)),
    ],
)
def test_capital_candidate_rejects_unsupported_list_before_fetch(
    tmp_path, changes, receipt_id, extra
):
    owner, client, _, lists = setup(tmp_path, [candidate_filing(**changes), *extra])
    before = owner.freeze()
    with pytest.raises(ValueError, match="capital action candidate"):
        acquire_capital_action_candidate(
            owner,
            client,
            lists,
            doc_id="S100CAND",
            list_day=DAY,
            list_receipt_id=UUID(int=receipt_id).hex,
        )
    client.fetch_archive.assert_not_called()
    assert owner.freeze().identity == before.identity


def test_capital_candidate_does_not_use_previous_valid_list_when_latest_failed(tmp_path):
    owner, client, list_owner, _ = setup(tmp_path, [candidate_filing()])
    failed = list_owner.publish(
        [NativeListReceipt.from_response(DAY, EdinetResponse(AT + timedelta(seconds=2), b"{}"))]
    )
    before = owner.freeze()
    with pytest.raises(ValueError, match="selected usable list receipt"):
        acquire_capital_action_candidate(
            owner,
            client,
            failed,
            doc_id="S100CAND",
            list_day=DAY,
            list_receipt_id=UUID(int=1).hex,
        )
    client.fetch_archive.assert_not_called()
    assert owner.freeze().identity == before.identity


@pytest.mark.parametrize(
    "response",
    [EdinetResponse(AT, source_zip()), EdinetResponse(AT + timedelta(seconds=2), b"not ZIP")],
)
def test_capital_candidate_rejects_unproven_archive_receipt(tmp_path, response):
    owner, client, _, lists = setup(tmp_path, [candidate_filing()])
    before = owner.freeze()
    client.fetch_archive.return_value = response
    with pytest.raises(ValueError, match="archive response is invalid"):
        acquire_capital_action_candidate(
            owner,
            client,
            lists,
            doc_id="S100CAND",
            list_day=DAY,
            list_receipt_id=UUID(int=1).hex,
        )
    client.fetch_archive.assert_called_once_with("S100CAND", 1)
    assert owner.freeze().identity == before.identity


def test_metrics_gets_ignore_l2_and_do_not_retrieve_retained_zip_bodies(tmp_path):
    owner, client, _, lists = setup(tmp_path, [filing("S100ONE")])
    client.fetch_archive.return_value = EdinetResponse(AT, _edinet_csv_zip())
    report = acquire_archives(
        owner, client, lists, group="edinet-metrics", asof=DAY, lookback_days=0
    )
    assert report["status"] == "received"
    assert report["downloaded"] == 1
    client.fetch_archive.assert_called_once_with("S100ONE", 5)
    saved = owner.freeze()
    assert saved.metadata("S100ONE", 5).received_at_utc == AT
    body_keys = {key for key in owner.store.values if key.endswith(".zip")}
    assert len(body_keys) == 1
    owner.store.get_keys.clear()
    client.reset_mock()
    repeated = acquire_archives(
        owner, client, lists, group="edinet-metrics", asof=DAY, lookback_days=0
    )
    client.fetch_archive.assert_not_called()
    assert repeated["retained_archives_reused"] == 1
    assert repeated["l1_identity"] == saved.identity
    assert not body_keys.intersection(owner.store.get_keys)
    saved_input = json.loads((owner.directory / "input.json").read_bytes())
    assert saved_input["archive_head"] == saved.value()
    assert saved_input["list_head"] == lists.value()
    assert not list(owner.directory.glob("*.sqlite"))


@pytest.mark.parametrize("lookback", [1, 540])
@pytest.mark.parametrize("missing_kind", ["unreceived", "failed"])
def test_missing_list_days_allow_known_csv_acquisition_but_defer_l2(
    tmp_path, lookback, missing_kind
):
    from baibai_engine.machine_analysis.observations.financials.edinet_integration import (
        extract_saved_edinet,
    )

    owner, client, list_owner, lists = setup(tmp_path, [filing("S100ONE")])
    client.fetch_archive.return_value = EdinetResponse(AT, _edinet_csv_zip())
    failed_day = DAY - timedelta(days=1)
    if missing_kind == "failed":
        lists = list_owner.publish(
            [
                NativeListReceipt.from_response(
                    failed_day, EdinetResponse(AT + timedelta(seconds=2), b"{"), UUID(int=2).hex
                )
            ]
        )
    report = acquire_archives(
        owner, client, lists, group="edinet-metrics", asof=DAY, lookback_days=lookback
    )
    assert report["status"] == "failed"
    assert report["list_unavailable_days"] == [
        (DAY - timedelta(days=offset)).isoformat() for offset in range(lookback, 0, -1)
    ]
    assert report["list_failed_days"] == (
        [failed_day.isoformat()] if missing_kind == "failed" else []
    )
    assert report["downloaded"] == 1
    client.fetch_archive.assert_called_once_with("S100ONE", 5)
    fixed = owner.freeze()
    original = fixed.metadata("S100ONE", 5)
    assert original.received_at_utc == AT
    database = tmp_path / "market.sqlite"
    materialize_lists(lists, database)
    result = extract_saved_edinet(
        database, asof=DAY, lookback_days=lookback, metric_archives=fixed, fact_archives=fixed
    )
    assert result["edinet-metrics"]["status"] == "deferred_input"
    assert result["edinet-metrics"]["snapshot_asof"] is None
    assert result["edinet-metrics"]["deferred_inputs"] == ["document_window_incomplete"]

    # Once the missing list arrives, the same fixed-window acquisition reuses the
    # already received ZIP and clock. List repair does not authorize a replacement GET.
    if lookback == 1:
        complete_lists = save_lists(list_owner, [], day=failed_day, receipt=3)
        client.reset_mock()
        resumed = acquire_archives(
            owner, client, complete_lists, group="edinet-metrics", asof=DAY, lookback_days=1
        )
        assert resumed["status"] == "received"
        assert resumed["list_unavailable_days"] == []
        assert resumed["retained_archives_reused"] == 1
        assert owner.freeze().metadata("S100ONE", 5) == original
        assert owner.freeze().identity == fixed.identity
        client.fetch_archive.assert_not_called()


@pytest.mark.parametrize(
    "case", ["disjoint", "overlap", "unreported", "corrected", "edited_correction", "withdrawn"]
)
def test_old_metadata_edit_only_spares_an_independent_later_annual(tmp_path, case):
    edit = filing(
        "S100OLD",
        docInfoEditStatus="1",
        periodStart="2024-04-01",
        periodEnd="2025-03-31",
        submitDateTime="2025-06-10 12:00",
        opeDateTime=f"{DAY} 12:00",
    )
    documents = [filing("S100ONE"), edit]
    if case == "overlap":
        edit["periodEnd"] = "2025-04-01"
    elif case == "unreported":
        edit["periodEnd"] = None
    elif case == "edited_correction":
        edit.update(docTypeCode="130", parentDocID=documents[0]["docID"])
    elif case == "withdrawn":
        documents[0]["withdrawalStatus"] = "2"
    elif case == "corrected":
        documents.append(filing("S100FIX", docTypeCode="130", parentDocID="S100ONE"))
    owner, client, _, lists = setup(tmp_path, documents)
    acquire_archives(owner, client, lists, group="edinet-facts", asof=DAY, initialize_facts=True)
    if case == "disjoint":
        client.fetch_archive.assert_called_once_with("S100ONE", 1)
        assert owner.freeze().scope.doc_ids == frozenset({"S100ONE"})
    else:
        client.fetch_archive.assert_not_called()


def test_scope_precedes_get_partial_429_and_resume_preserve_success(tmp_path):
    owner, client, _, lists = setup(tmp_path, [filing("S100ONE"), filing("S100TWO", "67580")])
    responses = iter([EdinetResponse(AT, source_zip()), EdinetRateLimitError("limited")])

    def fetch(doc_id, source_type):
        assert owner.freeze().scope == FactsScope(doc_ids=frozenset({"S100ONE", "S100TWO"}))
        result = next(responses)
        if isinstance(result, Exception):
            assert owner.freeze().archive_keys == frozenset({("S100ONE", 1)})
            raise result
        return result

    client.fetch_archive.side_effect = fetch
    report = acquire_archives(
        owner, client, lists, group="edinet-facts", asof=DAY, initialize_facts=True
    )
    assert report["status"] == "failed"
    assert report["downloaded"] == 1
    assert owner.freeze().scope.since is None
    first = owner.freeze().metadata("S100ONE", 1)
    client.reset_mock()
    client.fetch_archive.side_effect = None
    client.fetch_archive.return_value = EdinetResponse(AT + timedelta(days=1), source_zip())
    repeated = acquire_archives(
        owner, client, lists, group="edinet-facts", asof=DAY, initialize_facts=True
    )
    assert repeated["status"] == "received"
    client.fetch_archive.assert_called_once_with("S100TWO", 1)
    assert owner.freeze().metadata("S100ONE", 1) == first
    assert owner.freeze().scope.since == DAY


@pytest.mark.parametrize(
    ("documents", "tickers", "enabled", "gets"),
    [
        ([filing("S100ONE")], (), True, 1),
        ([filing("S100ONE")], ("7203",), False, 1),
        ([], (), False, 0),
        ([filing("S100ONE", xbrlFlag="0")], (), True, 0),
        ([filing("S100ONE", submitDateTime="2026-11-06 12:00")], (), True, 0),
    ],
)
def test_explicit_initialization_preserves_existing_scope_semantics(
    tmp_path, documents, tickers, enabled, gets
):
    owner, client, _, lists = setup(tmp_path, documents)
    report = acquire_archives(
        owner, client, lists, group="edinet-facts", asof=DAY, initialize_facts=True, tickers=tickers
    )
    assert report["status"] == "received"
    assert client.fetch_archive.call_count == gets
    # 現行initializeの選択scope条件を保つ。未公表・未取得の抽出成功を意味しない。
    assert owner.freeze().scope.since == (DAY if enabled else None)
    assert owner.freeze().scope.doc_ids == frozenset(doc["docID"] for doc in documents)


def test_invalid_zip_keeps_requested_scope_without_global_enable(tmp_path):
    owner, client, _, lists = setup(tmp_path, [filing("S100ONE")])
    client.fetch_archive.return_value = EdinetResponse(AT, b"not zip")
    report = acquire_archives(
        owner, client, lists, group="edinet-facts", asof=DAY, initialize_facts=True
    )
    assert report["status"] == "failed"
    assert owner.freeze().scope == FactsScope(doc_ids=frozenset({"S100ONE"}))
    assert not owner.freeze().archive_keys


def with_damaged_zip_directory(body: bytes) -> bytes:
    # Keep the first directory record and footer readable; damage a later record.
    buffer = io.BytesIO(body)
    with zipfile.ZipFile(buffer, "a") as archive:
        archive.writestr("archive-note.txt", b"another file")
    body = buffer.getvalue()
    directory = body.rindex(b"PK\x01\x02")
    return body[:directory] + bytes(4) + body[directory + 4 :]


@pytest.mark.parametrize(("group", "kind"), [("edinet-metrics", 5), ("edinet-facts", 1)])
def test_damaged_zip_directory_leaves_archive_missing_for_next_acquisition(tmp_path, group, kind):
    owner, client, _, lists = setup(tmp_path, [filing("S100ONE")])
    valid = _edinet_csv_zip() if kind == 5 else source_zip()
    damaged = with_damaged_zip_directory(valid)
    later = AT + timedelta(seconds=1)
    client.fetch_archive.side_effect = [EdinetResponse(AT, damaged), EdinetResponse(later, valid)]
    options = {"lookback_days": 0, "initialize_facts": kind == 1}

    failed = acquire_archives(owner, client, lists, group=group, asof=DAY, **options)
    fixed = owner.freeze()
    assert (failed["status"], failed["downloaded"], fixed.archive_keys, fixed.scope.since) == (
        "failed",
        0,
        frozenset(),
        None,
    )
    assert not (owner.directory / "pending.json").exists()
    if kind == 1:
        assert fixed.scope.doc_ids == {"S100ONE"}

    received = acquire_archives(owner, client, lists, group=group, asof=DAY, **options)
    assert (received["status"], received["downloaded"], client.fetch_archive.call_count) == (
        "received",
        1,
        2,
    )
    fixed = owner.freeze()
    metadata = fixed.metadata("S100ONE", kind)
    assert metadata is not None
    assert metadata.received_at_utc == later
    assert fixed.read_archive("S100ONE", kind) == valid
    assert fixed.scope.since == (DAY if kind == 1 else None)


def test_saved_list_binding_does_not_advance_during_get(tmp_path):
    owner, client, list_owner, fixed = setup(tmp_path, [filing("S100ONE")])

    def fetch(*args):
        save_lists(list_owner, [filing("S100TWO")], receipt=2)
        return EdinetResponse(AT, _edinet_csv_zip())

    client.fetch_archive.side_effect = fetch
    report = acquire_archives(
        owner, client, fixed, group="edinet-metrics", asof=DAY, lookback_days=0
    )
    client.fetch_archive.assert_called_once_with("S100ONE", 5)
    assert report["list_identity"] == fixed.identity
    assert report["list_identity"] != list_owner.freeze().identity


def test_malformed_latest_list_is_reported_while_retaining_usable_prior_archive(tmp_path):
    owner, client, list_owner, _ = setup(tmp_path, [filing("S100ONE")])
    fixed = list_owner.publish(
        [
            NativeListReceipt.from_response(
                DAY, EdinetResponse(AT + timedelta(seconds=2), b"{"), UUID(int=2).hex
            )
        ]
    )
    report = acquire_archives(
        owner, client, fixed, group="edinet-metrics", asof=DAY, lookback_days=0
    )
    assert report["status"] == "failed"
    assert report["list_failed_days"] == [DAY.isoformat()]
    assert report["list_unavailable_days"] == []
    assert report["downloaded"] == 1
    assert owner.freeze().archive_keys == frozenset({("S100ONE", 5)})


def test_failed_annual_initialization_keeps_known_zip_but_does_not_enable_daily(tmp_path):
    old, new = filing("S100ONE"), filing("S100TWO", "67580")
    owner, client, list_owner, _ = setup(tmp_path, [old])
    broken = list_owner.publish(
        [
            NativeListReceipt.from_response(
                DAY, EdinetResponse(AT + timedelta(seconds=2), b"{"), UUID(int=2).hex
            )
        ]
    )
    report = acquire_archives(
        owner, client, broken, group="edinet-facts", asof=DAY, initialize_facts=True
    )
    assert report["status"] == "failed"
    assert report["list_failed_days"] == [DAY.isoformat()]
    client.fetch_archive.assert_called_once_with("S100ONE", 1)
    partial = owner.freeze()
    assert partial.scope == FactsScope(doc_ids=frozenset({"S100ONE"}))
    original = partial.metadata("S100ONE", 1)

    recovered = save_lists(list_owner, [old, new], receipt=3)
    client.reset_mock()
    normal = acquire_archives(owner, client, recovered, group="edinet-facts", asof=DAY)
    assert normal["status"] == "received"
    assert normal["annual_archive_plan"] == "skipped_not_initialized"
    client.fetch_archive.assert_not_called()
    assert owner.freeze().identity == partial.identity

    retry = acquire_archives(
        owner, client, recovered, group="edinet-facts", asof=DAY, initialize_facts=True
    )
    assert retry["status"] == "received"
    assert retry["retained_archives_reused"] == 1
    client.fetch_archive.assert_called_once_with("S100TWO", 1)
    final = owner.freeze()
    assert final.scope == FactsScope(since=DAY, doc_ids=frozenset({"S100ONE", "S100TWO"}))
    assert final.metadata("S100ONE", 1) == original


@pytest.mark.parametrize("group", ["edinet-facts", "edinet-metrics"])
def test_future_list_failure_does_not_fail_an_earlier_archive_plan(tmp_path, group):
    owner, client, list_owner, _ = setup(tmp_path, [filing("S100ONE")])
    future = DAY + timedelta(days=1)
    fixed = list_owner.publish(
        [
            NativeListReceipt.from_response(
                future, EdinetResponse(AT + timedelta(days=1), b"{"), UUID(int=2).hex
            )
        ]
    )
    report = acquire_archives(
        owner,
        client,
        fixed,
        group=group,
        asof=DAY,
        lookback_days=0,
        initialize_facts=group == "edinet-facts",
    )
    assert report["list_failed_days"] == []
    assert report["status"] == "received"
    client.fetch_archive.assert_called_once_with("S100ONE", 1 if group == "edinet-facts" else 5)
    assert owner.freeze().scope.since == (DAY if group == "edinet-facts" else None)


@pytest.mark.parametrize("failed_offset", [-2, -1], ids=["before-window", "first-day"])
def test_metrics_reports_window_failures_without_discarding_earlier_origins(
    tmp_path, failed_offset
):
    origin = DAY - timedelta(days=2)
    start = DAY - timedelta(days=1)
    owner, client, list_owner, _ = setup(
        tmp_path,
        [
            filing("S100ONE"),
            {"docID": "S100OLD", "docInfoEditStatus": "1", "opeDateTime": f"{DAY} 09:00"},
        ],
    )
    save_lists(
        list_owner,
        [filing("S100OLD", "67580", submitDateTime=f"{origin} 09:00")],
        day=origin,
        receipt=2,
    )
    save_lists(list_owner, [], day=start, receipt=3)
    failed_day = DAY + timedelta(days=failed_offset)
    fixed = list_owner.publish(
        [
            NativeListReceipt.from_response(
                failed_day, EdinetResponse(AT + timedelta(seconds=4), b"{"), UUID(int=4).hex
            )
        ]
    )

    report = acquire_archives(
        owner, client, fixed, group="edinet-metrics", asof=DAY, lookback_days=1
    )
    assert report["list_unavailable_days"] == []
    assert report["list_failed_days"] == ([start.isoformat()] if failed_day == start else [])
    assert report["status"] == ("failed" if failed_day == start else "received")
    # The older list resolves the edit but its filing is not a candidate in this window.
    assert report["document_events_quarantined"] == 0
    client.fetch_archive.assert_called_once_with("S100ONE", 5)
    assert owner.freeze().archive_keys == frozenset({("S100ONE", 5)})


def test_pending_work_blocks_new_http(tmp_path):
    owner, client, _, lists = setup(tmp_path, [filing("S100ONE")])
    (owner.directory / "pending.json").write_text("{}")
    with pytest.raises(LakePublishError, match="resume_work"):
        acquire_archives(owner, client, lists, group="edinet-metrics", asof=DAY, lookback_days=0)
    client.fetch_archive.assert_not_called()


def test_original_publication_failure_stops_next_get_and_resumes_same_receipt(tmp_path):
    owner, client, _, lists = setup(tmp_path, [filing("S100ONE"), filing("S100TWO", "67580")])
    put_file = owner.store.put_file
    owner.store.put_file = Mock(side_effect=LakePublishError("injected storage failure"))
    with pytest.raises(LakePublishError, match="storage failure"):
        acquire_archives(owner, client, lists, group="edinet-metrics", asof=DAY, lookback_days=0)
    client.fetch_archive.assert_called_once_with("S100TWO", 5)
    assert (owner.directory / "pending.json").exists()
    owner.store.put_file = put_file
    fixed = owner.resume_work()
    assert fixed.archive_keys == frozenset({("S100TWO", 5)})
    assert fixed.metadata("S100TWO", 5).received_at_utc == AT
    client.fetch_archive.assert_called_once()


def test_fixed_native_xbrl_reader_supports_fresh_fact_extraction(tmp_path):
    owner, client, _, lists = setup(tmp_path, [filing("S100YR5P", ticker="18730")])
    acquire_archives(owner, client, lists, group="edinet-facts", asof=DAY, initialize_facts=True)
    fixed = owner.freeze()
    outputs = []
    for name in ("first", "cold"):
        database = tmp_path / f"{name}.sqlite"
        materialize_lists(lists, database)
        with closing(open_connection(database)) as connection, connection:
            merge_scope(connection, fixed.scope)
            assert (
                connection.execute("SELECT count(*) FROM edinet_source_archives").fetchone()[0] == 0
            )
            assert (
                connection.execute("SELECT count(*) FROM edinet_segment_facts").fetchone()[0] == 0
            )
        assert (
            extract_edinet_facts_command(
                asof=DAY, sqlite_path=database, reader=fixed, stdout=io.StringIO()
            )
            == 0
        )
        with closing(sqlite3.connect(database)) as connection:
            rows = connection.execute(
                "SELECT * FROM edinet_segment_facts ORDER BY 1,2,3,4"
            ).fetchall()
            assert rows
            outputs.append(rows)
    assert outputs[0] == outputs[1]
    assert owner.freeze().identity == fixed.identity


def test_xbrl_identity_does_not_satisfy_csv_original(tmp_path):
    owner, client, _, lists = setup(tmp_path, [filing("S100ONE")])
    xbrl = EdinetResponse(AT - timedelta(days=1), source_zip())
    owner.publish([NativeArchive.from_response("S100ONE", 1, xbrl)])
    csv = _edinet_csv_zip()
    client.fetch_archive.return_value = EdinetResponse(AT, csv)
    report = acquire_archives(
        owner, client, lists, group="edinet-metrics", asof=DAY, lookback_days=0
    )
    client.fetch_archive.assert_called_once_with("S100ONE", 5)
    assert report["downloaded"] == 1
    fixed = owner.freeze()
    assert fixed.archive_keys == frozenset({("S100ONE", 1), ("S100ONE", 5)})
    assert fixed.read_archive("S100ONE", 1) == xbrl.body
    assert fixed.metadata("S100ONE", 1).received_at_utc == xbrl.received_at
    assert fixed.read_archive("S100ONE", 5) == csv
    assert {path.name for path in owner.directory.glob("*.object")} == {
        fixed.metadata("S100ONE", 1).sha256 + ".object",
        fixed.metadata("S100ONE", 5).sha256 + ".object",
    }


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("group", ["edinet-metrics", "edinet-facts"])
def test_archive_refusal_stops_after_partial_original_and_resumes_missing_only(
    tmp_path, status, group
):
    owner, client, _, lists = setup(
        tmp_path, [filing("S100ONE"), filing("S100TWO", "67580"), filing("S100THREE", "94320")]
    )
    client.fetch_archive.side_effect = [
        EdinetResponse(AT, source_zip()),
        EdinetAccessDeniedError(status),
    ]
    options = {"lookback_days": 0} if group == "edinet-metrics" else {"initialize_facts": True}
    report = acquire_archives(owner, client, lists, group=group, asof=DAY, **options)
    assert client.fetch_archive.call_count == 2
    assert report["status"] == "failed"
    assert report["downloaded"] == 1
    assert len(report["failed"]) == 1
    first = owner.freeze()
    assert len(first.archive_keys) == 1
    doc_id, source_type = client.fetch_archive.call_args_list[0].args
    retained = first.metadata(doc_id, source_type)
    client.reset_mock()
    client.fetch_archive.side_effect = None
    client.fetch_archive.return_value = EdinetResponse(AT + timedelta(hours=1), source_zip())
    resumed = acquire_archives(owner, client, lists, group=group, asof=DAY, **options)
    assert resumed["status"] == "received"
    assert resumed["downloaded"] == 2
    assert client.fetch_archive.call_count == 2
    assert owner.freeze().metadata(doc_id, source_type) == retained


@pytest.mark.parametrize(
    "failure",
    [
        EdinetAcquisitionError("EDINET request failed with status 404"),
        EdinetResponse(AT, b"invalid ZIP"),
    ],
)
def test_document_specific_failure_does_not_stop_other_archive_requests(tmp_path, failure):
    owner, client, _, lists = setup(tmp_path, [filing("S100ONE"), filing("S100TWO", "67580")])
    client.fetch_archive.side_effect = [failure, EdinetResponse(AT, source_zip())]
    report = acquire_archives(
        owner, client, lists, group="edinet-metrics", asof=DAY, lookback_days=0
    )
    assert client.fetch_archive.call_count == 2
    assert report["status"] == "failed"
    assert report["downloaded"] == 1


@pytest.mark.parametrize("group", ["edinet-metrics", "edinet-facts"])
def test_official_body_401_stops_after_saved_original_and_resumes_missing_only(tmp_path, group):
    from tests.engine.data_collection.providers.edinet.test_edinet_collection_http import Session
    from tests.helpers.http_doubles import response

    from baibai_engine.data_collection.providers.edinet.http import EDINETHTTP

    owner, _, _, lists = setup(
        tmp_path, [filing("S100ONE"), filing("S100TWO", "67580"), filing("S100THREE", "94320")]
    )
    replies = [response(source_zip()), response(b'{"StatusCode":401}'), response(source_zip())]
    session = Session(*replies)
    options = {"lookback_days": 0} if group == "edinet-metrics" else {"initialize_facts": True}
    report = acquire_archives(
        owner, EDINETHTTP("synthetic", session=session), lists, group=group, asof=DAY, **options
    )
    assert len(session.calls) == 2
    assert [item.close_count for item in replies] == [1, 1, 0]
    assert report["status"] == "failed"
    assert report["downloaded"] == 1
    assert report["failed"][0]["reason"] == "EdinetAccessDeniedError"
    fixed = owner.freeze()
    key = next(iter(fixed.archive_keys))
    original = fixed.metadata(*key)
    resumed_session = Session(response(source_zip()), response(source_zip()))
    resumed = acquire_archives(
        owner,
        EDINETHTTP("synthetic", session=resumed_session),
        lists,
        group=group,
        asof=DAY,
        **options,
    )
    assert resumed["status"] == "received"
    assert len(resumed_session.calls) == resumed["downloaded"] == 2
    assert resumed["retained_archives_reused"] == 1
    assert owner.freeze().metadata(*key) == original


@pytest.mark.parametrize("group", ["edinet-metrics", "edinet-facts"])
def test_http_429_with_broken_body_stops_after_original_and_resumes_missing_only(
    tmp_path, monkeypatch, group
):
    import requests
    from tests.engine.data_collection.providers.edinet.test_edinet_collection_http import Session
    from tests.helpers.http_doubles import response

    from baibai_engine.data_collection.providers.edinet.http import EDINETHTTP

    monkeypatch.setattr("time.sleep", lambda _: None)
    owner, _, _, lists = setup(
        tmp_path, [filing("S100ONE"), filing("S100TWO", "67580"), filing("S100THREE", "94320")]
    )
    refusals = []
    for _ in range(6):
        reply = requests.Response()
        reply.status_code = 429
        reply.headers["Retry-After"] = "0"
        reply.raw = Mock()
        reply.raw.stream.side_effect = requests.ConnectionError("broken refusal body")
        refusals.append(reply)
    later = response(source_zip())
    session = Session(response(source_zip()), *refusals, later)
    options = {"lookback_days": 0} if group == "edinet-metrics" else {"initialize_facts": True}
    report = acquire_archives(
        owner, EDINETHTTP("synthetic", session=session), lists, group=group, asof=DAY, **options
    )
    assert len(session.calls) == 7
    assert later.close_count == 0
    assert report["status"] == "failed"
    assert report["downloaded"] == 1
    assert report["failed"][0]["reason"] == "EdinetRateLimitError"
    assert all(reply.raw.stream.call_count == 0 for reply in refusals)
    assert all(
        reply.raw.close.call_count == reply.raw.release_conn.call_count == 1 for reply in refusals
    )
    fixed = owner.freeze()
    key = next(iter(fixed.archive_keys))
    original = fixed.metadata(*key)
    resumed_session = Session(response(source_zip()), response(source_zip()))
    resumed = acquire_archives(
        owner,
        EDINETHTTP("synthetic", session=resumed_session),
        lists,
        group=group,
        asof=DAY,
        **options,
    )
    assert resumed["status"] == "received"
    assert len(resumed_session.calls) == resumed["downloaded"] == 2
    assert resumed["retained_archives_reused"] == 1
    assert owner.freeze().metadata(*key) == original

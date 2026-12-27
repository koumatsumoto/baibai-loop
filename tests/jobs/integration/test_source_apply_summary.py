import json
from contextlib import closing
from datetime import date, datetime, timedelta

import pytest
from tests.helpers.edinet_native import empty_edinet_input
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.edinet.archive_native import EdinetArchiveL1
from baibai_engine.data_collection.providers.edinet.list_native import (
    EdinetListL1,
    NativeListReceipt,
)
from baibai_engine.data_collection.providers.edinet.models import EdinetResponse
from baibai_engine.machine_analysis.generation.edinet_inputs import retain_edinet_input
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.integration import sources
from baibai_jobs.integration.edinet_list_native import project_execution_lists
from baibai_jobs.observability.discord import render_deferred_inputs


@pytest.mark.parametrize("has_external", [False, True])
def test_apply_summary_changes_only_stdout(tmp_path, monkeypatch, capsys, has_external):
    store = MemoryR2Store()
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **_: store)
    edinet_input = empty_edinet_input(store, tmp_path)
    market = tmp_path / "market.sqlite"
    with closing(open_connection(market)):
        pass

    # A daily-sized manifest, including the independently retained plan details.
    digests = {f"synthetic-receipt-{i:05}": f"{i:064x}" for i in range(22_140)}
    plan = {"bundle_receipts": {"synthetic": digests}}
    external = {
        "plans": [plan],
        "failed": [{"reason": "synthetic failure"}],
        "changed": [["external_assessment.valuations", 2026, 11]],
        "selected_digests": digests,
    }
    monkeypatch.setattr(
        sources, "_apply_external", lambda _, refs, **__: (external if refs else None, None)
    )
    monkeypatch.setattr(
        sources, "extract_saved_edinet", lambda *_, **__: {"metrics": {"exit_code": 1}}
    )

    work = tmp_path / "integration"
    work.mkdir()
    (work / "plan.json").write_text(
        json.dumps(
            {
                "edinet_input": edinet_input.model_dump(mode="json"),
                "handoffs": [{"source": "synthetic", "market": True, "invalid": True}],
                "external": [{"source": "synthetic"}] if has_external else [],
                "external_failed": [{"source": "synthetic-unready"}],
            }
        )
    )
    args = ["apply", "--directory", str(work), "--market", str(market), "--asof", "2026-11-24"]
    assert sources.main(args) == 0
    original = (work / "applied.json").read_bytes()
    report = json.loads(original)
    assert json.loads(capsys.readouterr().out) == report
    assert report["external"] == (external if has_external else None)

    assert sources.main([*args, "--summary"]) == 0
    output = capsys.readouterr().out
    assert len(output) < 512
    assert json.loads(output) == {
        "asof": "2026-11-24",
        "handoff_count": 1,
        "applied_handoff_count": 0,
        "failed_handoff_count": 1,
        "extraction_count": 3,
        "failed_extraction_count": 1,
        "external_ready_failure_count": 1,
        "external": {
            "applied_plan_count": 1,
            "failed_plan_count": 1,
            "changed_partition_count": 1,
            "selected_receipt_count": 22_140,
        }
        if has_external
        else None,
    }
    assert (work / "applied.json").read_bytes() == original


def test_apply_summary_rejects_other_commands(tmp_path, capsys):
    assert sources.main(["check", "--directory", str(tmp_path), "--summary"]) == 1
    assert capsys.readouterr().err == "--summary is only valid with apply\n"


@pytest.mark.parametrize(
    ("mode", "status", "check_exit"),
    [
        ("current-unavailable", "deferred_input", 0),
        ("past-effective-day", "failed", 1),
        ("historical-request", "failed", 1),
        ("bad-json", "failed", 1),
        ("other-status", "failed", 1),
        ("mixed-invalid", "failed", 1),
        ("same-clock-conflict", "failed", 1),
        ("valid-then-404", "failed", 1),
        ("normal-empty", "completed", 0),
        ("later-valid", "completed", 0),
    ],
)
def test_common_defers_only_the_unavailable_current_list(
    tmp_path, monkeypatch, capsys, mode, status, check_exit
):
    # The real delayed acquisition on 2026-12-25 retained this exact body shape
    # at 00:07 JST. It is not a successful empty document list.
    today = date(2026, 12, 25)
    yesterday = today - timedelta(days=1)
    at = datetime.fromisoformat("2026-12-24T15:07:33.527316+00:00")
    not_found = {
        "metadata": {
            "title": "提出された書類を把握するためのAPI",
            "status": "404",
            "message": "Not Found",
        }
    }
    missing_body = json.dumps(not_found, ensure_ascii=False).encode()
    prior_body = json.dumps(
        {
            "metadata": {"resultset": {"count": 1}},
            "results": [{"seqNumber": 1, "docID": "S100TEST", "secCode": "12340"}],
        }
    ).encode()
    valid_empty = json.dumps({"metadata": {"resultset": {"count": 0}}, "results": []}).encode()

    def receipt(day, when, body):
        return NativeListReceipt.from_response(day, EdinetResponse(when, body))

    prior = receipt(yesterday, at - timedelta(hours=2), prior_body)
    current_body = (
        b"bad json"
        if mode == "bad-json"
        else json.dumps({"metadata": {**not_found["metadata"], "status": "500"}}).encode()
        if mode == "other-status"
        else valid_empty
        if mode == "normal-empty"
        else missing_body
    )
    current_time = at + timedelta(days=1) if mode == "historical-request" else at
    originals = [prior, receipt(today, current_time, current_body)]
    if mode == "mixed-invalid":
        originals.append(receipt(today, at - timedelta(seconds=1), b"bad json"))
    if mode == "same-clock-conflict":
        originals.append(receipt(today, at, missing_body + b" "))
    if mode == "valid-then-404":
        originals.append(receipt(today, at - timedelta(seconds=1), valid_empty))
    if mode == "later-valid":
        originals.append(receipt(today, at + timedelta(seconds=1), valid_empty))
    asof = today + timedelta(days=1) if mode == "past-effective-day" else today

    store = MemoryR2Store()
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **_: store)
    monkeypatch.delenv("EDINET_METRICS_ACCEPTANCE", raising=False)
    lists = EdinetListL1(store, tmp_path / "lists")
    lists.freeze(False)
    fixed = lists.publish(originals)
    archives = EdinetArchiveL1(store, tmp_path / "archives").initialize()
    identity = retain_edinet_input(store, fixed, archives, selected_at=at + timedelta(days=2))
    market = tmp_path / "market.sqlite"
    with closing(open_connection(market)):
        pass
    work = tmp_path / "integration"
    work.mkdir()
    (work / "plan.json").write_text(
        json.dumps(
            {
                "edinet_input": identity.model_dump(mode="json"),
                "handoffs": [],
                "external": [],
                "external_failed": [],
            }
        )
    )
    assert (
        sources.main(
            [
                "apply",
                "--directory",
                str(work),
                "--market",
                str(market),
                "--asof",
                str(asof),
            ]
        )
        == 0
    )
    capsys.readouterr()
    report = json.loads((work / "applied.json").read_bytes())
    native = report["extractions"]["native_lists"]
    assert native["status"] == status
    assert native["exit_code"] == check_exit
    assert native["failed_days"] == ([today.isoformat()] if check_exit else [])
    assert sources.main(["check", "--directory", str(work)]) == check_exit
    checked = json.loads(capsys.readouterr().out)
    with closing(open_connection(market)) as conn:
        assert conn.execute("SELECT doc_id FROM edinet_documents").fetchall() == [("S100TEST",)]
        coverage = conn.execute(
            "SELECT status FROM source_coverage WHERE source='edinet_documents' AND coverage_end=?",
            (today.isoformat(),),
        ).fetchone()
        if mode == "current-unavailable":
            assert coverage == ("failed",)
            assert conn.execute(
                "SELECT response_json,selected_receipt_id,rechecked_asof FROM edinet_document_lists"
                " WHERE doc_date=?",
                (today.isoformat(),),
            ).fetchone() == (None, None, None)
            assert conn.execute(
                "SELECT rechecked_asof FROM edinet_document_lists WHERE doc_date=?",
                (yesterday.isoformat(),),
            ).fetchone() == (None,)
        elif status == "completed" or mode == "valid-then-404":
            assert coverage == ("ok",)
    if status == "deferred_input":
        assert native["deferred_days"] == [today.isoformat()]
        assert native["input_asof"] == yesterday.isoformat()
        assert checked["integration_status"] == "completed_with_deferred_inputs"
        assert "edinet-list" not in report["extractions"]
        assert any("当日一覧未提供" in line for line in render_deferred_inputs(report))
        # Strict consumers retain the original error and the exact same invalid coverage.
        strict, evidence = project_execution_lists(fixed, tmp_path / "strict.sqlite")
        assert strict["exit_code"] == 1
        assert evidence.failed_days == (today.isoformat(),)
        assert original_bytes(fixed, today) == [missing_body]
    elif check_exit:
        assert checked["integration_status"] == "failed"
        assert "deferred_days" not in native


def original_bytes(fixed, day):
    return [item.decoded().body for item in fixed.iter_receipts([day])]

"""Explicit EDINET comparisons verify the current integration, independently of daily startup."""

import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from tests.helpers.edinet_metrics import _edinet_csv_zip, _edinet_document
from tests.helpers.edinet_native import native_edinet_store

from baibai_engine.data_collection.providers.edinet.archive_native import NativeArchive
from baibai_engine.data_collection.providers.edinet.models import EdinetResponse
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.generation.edinet_inputs import (
    read_edinet_input,
    retain_edinet_input,
)
from baibai_engine.machine_analysis.observations.financials.edinet_integration import (
    extract_saved_edinet,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    DEFERRED_CSV_REASON,
    EDINET_METRIC_REVISION,
    PARTIAL_CSV_COVERAGE,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    read_edinet_metric_baseline,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.write import (
    store_edinet_metrics,
)
from baibai_engine.storage.objects import r2
from baibai_jobs.integration import sources
from baibai_jobs.integration.edinet_list_native import materialize_lists
from baibai_jobs.integration.edinet_metric_acceptance import (
    decode_acceptance,
    main,
    metric_result_sha256,
    verify_acceptance,
)
from baibai_jobs.integration.workflow_inputs import WorkflowInputError, daily_acceptance_date

DAY = date(2026, 4, 1)
AT = datetime(2026, 4, 1, 12, tzinfo=UTC)


@pytest.fixture
def compared(tmp_path, monkeypatch):
    document = _edinet_document(ticker="72030", doc_id="S100CASE")
    store, list_owner, archive_owner = native_edinet_store(tmp_path, monkeypatch, {DAY: [document]})
    body = _edinet_csv_zip()
    lists = list_owner.freeze()
    archives = archive_owner.publish(
        [NativeArchive.from_response("S100CASE", 5, EdinetResponse(AT, body))]
    )
    saved = retain_edinet_input(store, lists, archives, selected_at=AT)
    database = tmp_path / "market.sqlite"
    materialize_lists(lists, database)
    extractions = extract_saved_edinet(
        database, asof=DAY, lookback_days=0, metric_archives=archives, fact_archives=archives
    )
    baseline = read_edinet_metric_baseline(database, DAY)
    row = baseline.rows["7203"]
    expected = {
        "as_of": DAY.isoformat(),
        "extractor_revision": EDINET_METRIC_REVISION,
        "list_sha256": lists.identity,
        "archive_sha256": archives.identity,
        "samples": [
            {
                "ticker": "7203",
                "source_doc_id": "S100CASE",
                "source_document_revision": row.source_document_revision,
                "archive_sha256": hashlib.sha256(body).hexdigest(),
                "metric_sha256": metric_result_sha256(row.record),
            }
        ],
    }
    report = {
        "asof": DAY.isoformat(),
        "edinet_input": saved.model_dump(mode="json"),
        "extractions": extractions,
    }
    store.get_keys.clear()
    store.put_keys.clear()
    return store, database, expected, report


def verify(compared):
    store, database, expected, report = compared
    return verify_acceptance(
        raw=json.dumps(expected), report=report, database=database, store=store
    )


@pytest.mark.parametrize("status", ["completed", "unchanged"])
def test_exact_saved_results_and_sources_are_read_only(compared, status):
    store, database, _expected, report = compared
    report["extractions"]["edinet-metrics"]["status"] = status
    before = database.read_bytes(), dict(store.values)
    result = verify(compared)
    assert result["status"] == "accepted"
    assert result["sample_count"] == result["metric_count"] == 1
    assert result["extractor_revision"] == EDINET_METRIC_REVISION
    assert database.read_bytes() == before[0]
    assert store.values == before[1]
    assert store.put_keys == []
    assert len(store.get_keys) == 3  # Fixed metadata only; no new source acquisition.
    assert "samples" not in result
    assert "cash" not in result


def test_partial_sample_cannot_borrow_completed_coverage_from_another_commit(compared, monkeypatch):
    from baibai_engine.machine_analysis.observations.financials.edinet_metrics import (
        store as reader,
    )

    _store, database, _, _ = compared
    row = read_edinet_metric_baseline(database, DAY).rows["7203"]
    sample = {
        **asdict(row.record),
        "source_document_revision": row.source_document_revision,
        "extractor_revision": EDINET_METRIC_REVISION,
    }
    deferred = {
        "ticker": "8306",
        "source_doc_id": "S100LATE",
        "extractor_revision": EDINET_METRIC_REVISION,
        "failure_reasons": [DEFERRED_CSV_REASON],
    }
    store_edinet_metrics(
        database,
        DAY,
        [sample, deferred],
        status="partial",
        error=json.dumps({"reason": PARTIAL_CSV_COVERAGE, "doc_ids": ["S100LATE"]}),
    )
    with pytest.raises(ValueError, match="partial"):
        verify(compared)

    def read_then_complete(path, day):
        snapshot = read_edinet_metric_baseline(path, day)
        # The first commit has the requested sample but is partial; the second
        # is complete but the sample differs. Neither can pass the fixed gate.
        store_edinet_metrics(path, day, [{**sample, "cash": sample["cash"] + 1}])
        return snapshot

    with monkeypatch.context() as patch:
        patch.setattr(reader, "read_edinet_metric_baseline", read_then_complete)
        with pytest.raises(ValueError, match="partial"):
            verify(compared)
    with pytest.raises(ValueError, match="sample"):
        verify(compared)


@pytest.mark.parametrize("status", ["deferred_input", "partial", "failed", "prepared", None])
def test_noncomplete_integration_never_reaches_remote_read(compared, status):
    store, _, _, report = compared
    report["extractions"]["edinet-metrics"]["status"] = status
    with pytest.raises(ValueError, match=r"EDINET|Expecting"):
        verify(compared)
    assert not store.get_keys
    assert not store.put_keys


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("exit_code", 1),
        ("exit_code", False),
        ("deferred_inputs", ["csv_archives_unavailable"]),
        ("snapshot_asof", "2026-03-31"),
        ("input_asof", "2026-03-31"),
    ],
)
def test_status_does_not_hide_unfinished_or_different_input(compared, field, value):
    compared[3]["extractions"]["edinet-metrics"][field] = value
    with pytest.raises(ValueError, match=r"EDINET|Expecting"):
        verify(compared)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("as_of", "2026-03-31"),
        ("extractor_revision", "edinet-metrics-v15-commercial-paper-debt"),
        ("list_sha256", "0" * 64),
        ("archive_sha256", "0" * 64),
    ],
)
def test_changed_date_revision_or_fixed_pair_is_rejected(compared, field, value):
    compared[2][field] = value
    with pytest.raises(ValueError, match=r"EDINET|Expecting"):
        verify(compared)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ticker", "9999"),
        ("source_doc_id", "S100OTHER"),
        ("source_document_revision", "0" * 64),
        ("archive_sha256", "0" * 64),
        ("metric_sha256", "0" * 64),
    ],
)
def test_compared_sample_identity_original_and_result_are_all_required(compared, field, value):
    compared[2]["samples"][0][field] = value
    with pytest.raises(ValueError, match=r"EDINET|Expecting"):
        verify(compared)


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE edinet_metrics SET extractor_revision='edinet-metrics-v15-commercial-paper-debt'",
        "UPDATE edinet_metrics SET cash=cash+1",
        "UPDATE edinet_metrics SET source_document_revision=NULL",
        "UPDATE source_coverage SET record_count=2 WHERE source='edinet_metrics'",
        "DELETE FROM edinet_metrics",
    ],
)
def test_saved_baseline_is_revalidated_instead_of_trusting_report(compared, change):
    with closing(sqlite3.connect(compared[1])) as connection, connection:
        connection.execute(change)
    with pytest.raises((ValueError, RuntimeError)):
        verify(compared)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda x: x.update(extra="ignored"),
        lambda x: x.update(as_of="20260401"),
        lambda x: x.update(samples=[]),
        lambda x: x.update(samples=x["samples"] * 2),
        lambda x: x["samples"][0].update(metric_sha256="bad"),
        lambda x: x["samples"][0].update(ticker="$(exit 99)"),
        lambda x: x["samples"][0].update(command="ignored"),
    ],
)
def test_conditions_have_no_freeform_commands_or_silent_missing_fields(compared, mutation):
    conditions = deepcopy(compared[2])
    mutation(conditions)
    with pytest.raises(ValueError, match=r"EDINET|Expecting"):
        decode_acceptance(json.dumps(conditions))


@pytest.mark.parametrize("raw", ["", "null", "[]", "{", " " * 16_385])
def test_invalid_or_unbounded_conditions_are_rejected(raw):
    with pytest.raises(ValueError, match=r"EDINET|Expecting"):
        decode_acceptance(raw)


def test_dispatch_uses_the_validated_acceptance_date(compared):
    raw = json.dumps(compared[2])
    assert daily_acceptance_date(raw) == DAY.isoformat()
    assert daily_acceptance_date("") == ""
    with pytest.raises(WorkflowInputError):
        daily_acceptance_date('{"as_of":"20260401"}')


def test_new_selection_clock_is_not_a_different_original_pair(compared):
    store, _, _, report = compared
    fixed = read_edinet_input(store, InputSnapshot.model_validate(report["edinet_input"]))
    replacement = retain_edinet_input(
        store, fixed.lists, fixed.archives, selected_at=AT + timedelta(seconds=1)
    )
    assert replacement.sha256 != fixed.identity.sha256
    report["edinet_input"] = replacement.model_dump(mode="json")
    assert verify(compared)["status"] == "accepted"


def test_explicit_comparison_needs_its_inputs(tmp_path):
    with pytest.raises(SystemExit) as missing:
        main(["--market", str(tmp_path / "market.sqlite")])
    assert missing.value.code == 2


@pytest.mark.parametrize("status", [403, 429])
def test_cli_stops_at_first_rejected_fixed_read(compared, tmp_path, monkeypatch, capsys, status):
    store, database, expected, report = compared
    conditions = tmp_path / "acceptance.json"
    integration = tmp_path / "integration.json"
    conditions.write_text(json.dumps(expected), encoding="utf-8")
    integration.write_text(json.dumps(report), encoding="utf-8")
    before = database.read_bytes(), dict(store.values)
    calls = []

    def rejected(_key):
        calls.append("get")
        raise r2.R2OperationStopped("private rejection detail", http_status=status)

    monkeypatch.setattr(store, "get_bytes_with_metadata", rejected)
    monkeypatch.setattr(store, "close", lambda: calls.append("close"))
    monkeypatch.setattr(r2, "Boto3R2Store", lambda **_: store)
    args = [
        "--conditions",
        str(conditions),
        "--integration-report",
        str(integration),
        "--market",
        str(database),
    ]
    assert main(args) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "EDINET metric acceptance failed: R2OperationStopped\n"
    assert calls == ["get", "close"]
    assert (database.read_bytes(), store.values) == before
    assert store.put_keys == []


def test_acceptance_validates_with_only_the_system_standard_library(compared):
    source = Path(__file__).resolve().parents[3] / "jobs/src"
    completed = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from baibai_jobs.integration.workflow_inputs import main; "
                "raise SystemExit(main(sys.argv[2:]))"
            ),
            str(source),
            "daily",
            "--edinet-metrics-acceptance",
            json.dumps(compared[2]),
        ],
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.decode() == f"{DAY.isoformat()}\n"


@pytest.mark.parametrize("field", ["list_sha256", "archive_sha256"])
def test_mismatched_input_stops_before_projection(compared, tmp_path, monkeypatch, capsys, field):
    store, database, expected, report = compared
    expected[field] = "0" * 64
    (tmp_path / "plan.json").write_text(
        json.dumps({"handoffs": [], "edinet_input": report["edinet_input"]})
    )
    monkeypatch.setenv("EDINET_METRICS_ACCEPTANCE", json.dumps(expected))
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **_: store)
    before = database.read_bytes()
    argv = ["apply", "--directory", str(tmp_path), "--market", str(database), "--asof", str(DAY)]
    assert sources.main(argv) == 1
    assert capsys.readouterr().err == "common source integration failed: ValueError\n"
    assert database.read_bytes() == before
    assert not (tmp_path / "applied.json").exists()
    assert len(store.get_keys) == 3  # Read the frozen metadata, not any original body.
    assert not store.put_keys


def test_exact_input_and_no_condition_apply_the_same_projection(
    compared, tmp_path, monkeypatch, capsys
):
    store, database, expected, report = compared
    (tmp_path / "plan.json").write_text(
        json.dumps({"handoffs": [], "edinet_input": report["edinet_input"]})
    )
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **_: store)
    extract = sources.extract_saved_edinet
    monkeypatch.setattr(
        sources, "extract_saved_edinet", lambda *a, **kw: extract(*a, **kw, lookback_days=0)
    )
    initial = database.read_bytes()
    argv = ["apply", "--directory", str(tmp_path), "--market", str(database), "--asof", str(DAY)]
    monkeypatch.setenv("EDINET_METRICS_ACCEPTANCE", "")
    assert sources.main(argv) == 0
    first_reads = store.get_keys.copy()
    first_result = (tmp_path / "applied.json").read_bytes()
    first_out = capsys.readouterr().out
    database.write_bytes(initial)
    store.get_keys.clear()
    monkeypatch.setenv("EDINET_METRICS_ACCEPTANCE", json.dumps(expected))
    assert sources.main(argv) == 0
    assert store.get_keys == first_reads
    assert not store.put_keys
    assert (tmp_path / "applied.json").read_bytes() == first_result
    assert capsys.readouterr().out == first_out
    final_report = json.loads(first_result)
    assert (
        verify_acceptance(
            raw=json.dumps(expected), report=final_report, database=database, store=store
        )["status"]
        == "accepted"
    )
    expected["samples"][0]["metric_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="sample"):
        verify_acceptance(
            raw=json.dumps(expected), report=final_report, database=database, store=store
        )

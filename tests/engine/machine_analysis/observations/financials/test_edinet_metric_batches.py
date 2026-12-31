"""The fixed type=5 metric reader shares the bounded type=1 ZIP read groups."""

from contextlib import closing, nullcontext
from datetime import date
from io import BytesIO, StringIO
from threading import Barrier, Event, Lock, get_ident
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from tests.helpers.edinet_comparisons import fixed_archives
from tests.helpers.edinet_csv_zip import _edinet_csv_zip
from tests.helpers.edinet_metrics import _edinet_document

from baibai_engine.data_collection.providers.edinet.archive_native import FixedEdinetArchives
from baibai_engine.data_collection.providers.edinet.document_events import QuarantinedDocumentEvent
from baibai_engine.data_collection.providers.edinet.selection import (
    DocumentSelection,
    select_document_candidates,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.planning import (
    make_metric_extraction_plan,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    EDINET_METRIC_REVISION,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
    extract_edinet_metrics_from_plan,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    read_edinet_metric_baseline,
)
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakePublishError,
    R2OperationStopped,
)

DAY = date(2026, 4, 24)


def fixture(*, count=11, corrupt=None):
    docs = [_edinet_document(doc_id=f"S100A{i:02d}", ticker=f"{1000 + i}0") for i in range(count)]
    selection = select_document_candidates(docs)
    assert len(selection.candidates) == count
    bodies = {
        (doc["docID"], 5): (
            b"invalid zip"
            if i == corrupt
            else _edinet_csv_zip(
                [
                    ("jppfs_cor:NetSales", "CurrentYearDuration", str(1000 + i)),
                    ("jppfs_cor:CashAndDeposits", "CurrentYearInstant", str(500 + i)),
                ],
                member=f"XBRL_TO_CSV/case{i}.csv",
            )
        )
        for i, doc in enumerate(docs)
    }
    bodies[("S100UNSEL", 5)] = b"unselected original"
    bodies[(docs[0]["docID"], 1)] = b"not a CSV"
    memory, archives = fixed_archives(bodies)
    return memory, archives, selection


def plan(selection, baseline=None):
    return make_metric_extraction_plan(
        selection=selection, baseline=baseline, extractor_revision=EDINET_METRIC_REVISION
    )


def run(path, reader, selection, *, baseline=None, unavailable=frozenset(), day=DAY):
    report = StringIO()
    status = extract_edinet_metrics_from_plan(
        asof_date=day,
        plan=plan(selection, baseline),
        reader=reader,
        sqlite_path=path,
        stdout=report,
        unavailable_doc_ids=unavailable,
    )
    return status, report.getvalue()


def ordinary_reader(monkeypatch, memory, fixed, *, strict=False, read=None):
    env = {
        "R2_ACCOUNT_ID": "a" * 32,
        "R2_ACCESS_KEY_ID": "fake",
        "R2_SECRET_ACCESS_KEY": "fake",
    }
    if strict:
        env["R2_STOP_ON_REJECTION"] = "1"
    store = Boto3R2Store(bucket="test", env=env)
    calls = []
    lock = Lock()
    keys = {
        f"l1/edinet/archives/v1/objects/{fixed.metadata(doc, kind).sha256}.zip": (doc, kind)
        for doc, kind in fixed.archive_keys
    }

    def get_object(**kwargs):
        key = kwargs["Key"]
        with lock:
            calls.append(keys[key])
        if read is not None:
            read(keys[key])
        return {"Body": BytesIO(memory.values[key].body)}

    monkeypatch.setattr(store, "_client", lambda *_: SimpleNamespace(get_object=get_object))
    return store, FixedEdinetArchives(store, fixed.value()), calls


def test_normal_fixed_read_overlap_only_selected_and_exact_metrics(tmp_path, monkeypatch):
    memory, fixed, selection = fixture()
    first = DocumentSelection({k: v for k, v in selection.candidates.items() if k == "1000"})
    for path in (tmp_path / "a.sqlite", tmp_path / "b.sqlite"):
        assert run(path, fixed, first)[0] == 0
    event = QuarantinedDocumentEvent("S100EDIT", "S100A01", "edit", "120", "1001")
    selection = DocumentSelection(selection.candidates, (event,))
    baseline_a = read_edinet_metric_baseline(tmp_path / "a.sqlite", DAY)
    baseline_b = read_edinet_metric_baseline(tmp_path / "b.sqlite", DAY)
    assert baseline_a is not None
    assert baseline_b is not None
    unavailable = frozenset({"S100A02"})
    next_day = date(2026, 4, 25)

    expected = run(
        tmp_path / "a.sqlite",
        fixed,
        selection,
        baseline=baseline_a,
        unavailable=unavailable,
        day=next_day,
    )
    admitted = [f"S100A{i:02d}" for i in range(3, 11)]
    owner = get_ident()
    groups = (admitted[1:5], admitted[5:])
    barriers = {
        doc: barrier for group in groups for barrier in (Barrier(len(group)),) for doc in group
    }
    lock = Lock()
    active = peak = 0

    def observe(key):
        nonlocal active, peak
        if get_ident() == owner:
            return
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            barriers[key[0]].wait(2)
        finally:
            with lock:
                active -= 1

    original = dict(memory.values)
    store, reader, calls = ordinary_reader(monkeypatch, memory, fixed, read=observe)
    with closing(store):
        observed = run(
            tmp_path / "b.sqlite",
            reader,
            selection,
            baseline=baseline_b,
            unavailable=unavailable,
            day=next_day,
        )
    a = read_edinet_metric_baseline(tmp_path / "a.sqlite", next_day)
    b = read_edinet_metric_baseline(tmp_path / "b.sqlite", next_day)
    assert a is not None
    assert b is not None
    assert a.rows == b.rows
    assert expected[0] == observed[0] == 0
    assert "reused=1 parsed=8" in expected[1]
    assert "reused=1 parsed=8" in observed[1]
    assert calls[0] == (admitted[0], 5)
    assert sorted(calls) == [(doc, 5) for doc in admitted]
    assert peak == 4
    assert memory.values == original
    assert memory.put_keys == []


@pytest.mark.parametrize("scope", ["strict", "paced"])
def test_strict_and_paced_fixed_store_keep_caller_serial(tmp_path, monkeypatch, scope):
    memory, fixed, selection = fixture(count=5)
    owner = get_ident()

    def observe(_key):
        assert get_ident() == owner

    store, reader, calls = ordinary_reader(
        monkeypatch, memory, fixed, strict=scope == "strict", read=observe
    )
    with (
        closing(store),
        store.serial_requests(min_interval_seconds=0.0001) if scope == "paced" else nullcontext(),
    ):
        assert run(tmp_path / "metrics.sqlite", reader, selection)[0] == 0
    assert calls == [(f"S100A{i:02d}", 5) for i in range(5)]


def test_strict_rejection_stops_without_another_get(tmp_path, monkeypatch):
    memory, fixed, selection = fixture(count=7)

    def reject(key):
        if key[0] == "S100A01":
            raise ClientError(
                {"Error": {"Code": "429"}, "ResponseMetadata": {"HTTPStatusCode": 429}},
                "GetObject",
            )

    store, reader, calls = ordinary_reader(monkeypatch, memory, fixed, strict=True, read=reject)
    with closing(store), pytest.raises(R2OperationStopped):
        run(tmp_path / "metrics.sqlite", reader, selection)
    assert calls == [("S100A00", 5), ("S100A01", 5)]
    assert not (tmp_path / "metrics.sqlite").exists()


@pytest.mark.parametrize("first", [True, False])
def test_fatal_archive_error_stops_before_next_group_in_input_order(tmp_path, monkeypatch, first):
    memory, fixed, selection = fixture(count=9)
    left = LakePublishError("leftmost exact archive refusal")
    right = LakePublishError("later exact archive refusal")
    right_arrived = Event()
    owner = get_ident()

    def refuse(key):
        doc, _ = key
        if first and doc == "S100A00":
            raise left
        if not first and doc == "S100A01":
            if get_ident() != owner:
                assert right_arrived.wait(2)
            raise left
        if not first and doc == "S100A02":
            right_arrived.set()
            raise right

    store, reader, calls = ordinary_reader(monkeypatch, memory, fixed, read=refuse)
    with closing(store), pytest.raises(LakePublishError) as caught:
        run(tmp_path / "metrics.sqlite", reader, selection)
    assert caught.value is left
    if first:
        assert calls == [("S100A00", 5)]
    else:
        assert {("S100A00", 5), ("S100A01", 5)} <= set(calls)
        assert set(calls) <= {(f"S100A{i:02d}", 5) for i in range(5)}
        assert len(calls) == len(set(calls))
    assert not (tmp_path / "metrics.sqlite").exists()


@pytest.mark.parametrize("damage", ["zip", "local_read"])
def test_per_filing_failure_continues_and_keeps_prior_baseline(tmp_path, monkeypatch, damage):
    memory, fixed, selection = fixture(count=9, corrupt=2 if damage == "zip" else None)
    path = tmp_path / "metrics.sqlite"
    prior = DocumentSelection({"1000": selection.candidates["1000"]})
    assert run(path, fixed, prior)[0] == 0
    before = read_edinet_metric_baseline(path, DAY)
    assert before is not None

    def fail(key):
        if damage == "local_read" and key[0] == "S100A02":
            raise OSError("same original local read failure")

    store, reader, calls = ordinary_reader(monkeypatch, memory, fixed, read=fail)
    with closing(store):
        status, output = run(path, reader, selection)
    after = read_edinet_metric_baseline(path, DAY)
    assert status == 1
    assert "parsed=9" in output
    assert "hard_failures=1" in output
    assert sorted(calls) == [(f"S100A{i:02d}", 5) for i in range(9)]
    assert before == after


def test_later_batch_hash_failure_prevents_output_and_next_group(tmp_path, monkeypatch):
    memory, fixed, selection = fixture(count=9)
    entry = fixed.metadata("S100A03", 5)
    assert entry is not None
    memory.store_object(
        f"l1/edinet/archives/v1/objects/{entry.sha256}.zip",
        b"changed physical original",
    )
    store, reader, calls = ordinary_reader(monkeypatch, memory, fixed)
    with closing(store), pytest.raises(LakePublishError, match="missing or changed"):
        run(tmp_path / "metrics.sqlite", reader, selection)
    assert {(f"S100A{i:02d}", 5) for i in range(4)} <= set(calls)
    assert set(calls) <= {(f"S100A{i:02d}", 5) for i in range(5)}
    assert len(calls) == len(set(calls))
    assert not (tmp_path / "metrics.sqlite").exists()

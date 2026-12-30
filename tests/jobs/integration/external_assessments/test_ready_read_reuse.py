"""Freezeの一走査だけで、検証済みの不変入力を共有する。"""

import json
from collections import Counter
from dataclasses import replace
from threading import Barrier, Event, Lock, current_thread

import pytest
from tests.helpers.external_assessment_publication import prepare_plan
from tests.helpers.external_assessment_publication import publication as publication
from tests.helpers.external_assessment_stages import completed_pair
from tests.helpers.external_assessment_stages import plan as fixture_plan
from tests.helpers.r2_store import CheckedMemoryR2Store
from tests.jobs.integration.external_assessments.test_cumulative_handoff import (
    add_cohort,
    make_partial,
)

import baibai_jobs.acquisition.external_assessments.staging as staging
import baibai_jobs.integration.external_assessment_ready as ready_owner
from baibai_engine.storage.objects.r2 import (
    LakeCASConflict,
    LakePublishError,
    R2Error,
    R2OperationStopped,
)
from baibai_jobs.acquisition.external_assessments.cohorts import new_result
from baibai_jobs.acquisition.external_assessments.staging import prefix
from baibai_jobs.integration.external_assessment_ready import (
    acknowledgement_key,
    available_ready,
    load_ready,
    save_ready,
)


def cumulative_pair(publication):
    store, plan = make_partial(publication)
    first = save_ready(store, prepare_plan(store, plan, cumulative=True))
    add_cohort(store, plan, 1)
    second = save_ready(store, prepare_plan(store, plan, cumulative=True))
    store.get_keys.clear()
    store.head_keys.clear()
    store.put_keys.clear()
    return store, plan, first, second


def test_scan_reads_each_immutable_once_and_keeps_mutable_marker_checks(publication):
    store, plan, first, second = cumulative_pair(publication)
    assert available_ready(store) == ([second], [])
    reads = Counter(store.get_keys)
    assert len(reads) == 5  # plan、ready二件、共有stageを含むstage二件
    assert set(reads.values()) == {1}
    assert reads[first["key"]] == reads[second["key"]] == 1
    assert reads[prefix(plan.run_id) + "/plan.json"] == 1
    heads = Counter(store.head_keys)
    assert all(heads[key] == 2 for key in reads)
    assert heads[prefix(plan.run_id) + "/published.json"] == 2
    assert heads[acknowledgement_key(plan, second)] == 1
    assert len(store.head_keys) == 13
    assert store.put_keys == []

    # 別のFreezeでは同じ固定入力もremoteから検証し直す。
    store.get_keys.clear()
    store.head_keys.clear()
    assert available_ready(store) == ([second], [])
    assert Counter(store.get_keys) == reads
    assert Counter(store.head_keys) == heads


@pytest.mark.parametrize("target", ["plan", "ready", "stage"])
def test_next_scan_and_independent_load_reject_changed_immutable(publication, target):
    store, plan, _, reference = cumulative_pair(publication)
    assert available_ready(store) == ([reference], [])
    key = {
        "plan": prefix(plan.run_id) + "/plan.json",
        "ready": reference["key"],
        "stage": json.loads(store.values[reference["key"]].body)["stages"][0]["key"],
    }[target]
    store.store_object(key, b"{}")
    pending, failed = available_ready(store)
    assert pending == []
    assert failed
    assert all(entry["run_id"] == plan.run_id for entry in failed)
    with pytest.raises((ValueError, KeyError, LakePublishError)):
        load_ready(store, reference)
    assert store.put_keys == []


@pytest.mark.parametrize("changed", ["run_id", "source", "stage_hash", "stage_index"])
def test_shared_stage_does_not_skip_each_ready_binding(publication, monkeypatch, changed):
    store, plan, first, second = cumulative_pair(publication)
    value = json.loads(store.values[second["key"]].body)
    if changed in {"run_id", "source"}:
        value[changed] = "other"
    elif changed == "stage_hash":
        value["stages"][0]["sha256"] = "0" * 64
    else:
        value["stages"][0]["index"] = 1
    store.store_object(second["key"], json.dumps(value).encode())
    # 必ず正常なfirstからstageを共有した後に、別の参照を検証する。
    monkeypatch.setattr(store, "iter_objects", lambda _: [(first["key"], 0), (second["key"], 0)])
    assert available_ready(store) == ([], [{"run_id": plan.run_id, "reason": "ValueError"}])
    shared_key = json.loads(store.values[first["key"]].body)["stages"][0]["key"]
    assert store.get_keys.count(shared_key) == 1


def test_new_terminal_during_scan_is_not_hidden_by_shared_plan(publication, monkeypatch):
    store, plan, first, second = cumulative_pair(publication)

    def listed(_):
        yield first["key"], 0
        store.store_object(prefix(plan.run_id) + "/published.json", b"{}")
        yield second["key"], 0

    monkeypatch.setattr(store, "iter_objects", listed)
    assert available_ready(store) == ([], [{"run_id": plan.run_id, "reason": "ValueError"}])
    assert store.get_keys.count(prefix(plan.run_id) + "/plan.json") == 1
    assert prefix(plan.run_id) + "/published.json" in store.get_keys


def test_new_ack_during_scan_is_read_after_immutable_selection(publication, monkeypatch):
    store, plan, first, second = cumulative_pair(publication)

    def listed(_):
        yield first["key"], 0
        yield second["key"], 0
        store.store_object(acknowledgement_key(plan, second), b"{}")

    monkeypatch.setattr(store, "iter_objects", listed)
    assert available_ready(store) == ([], [{"run_id": plan.run_id, "reason": "ValueError"}])
    assert acknowledgement_key(plan, second) in store.get_keys


def terminal(plan):
    from baibai_jobs.acquisition.external_assessments.identity import PUBLISHED_FORMAT

    return json.dumps(
        {
            "format": PUBLISHED_FORMAT,
            "plan_sha256": plan.plan_sha256,
            "release_id": "published-release",
            "release_manifest_sha256": "1" * 64,
            "expected_pairs": len(plan.tickers) * len(plan.sources),
            "observations": 0,
            "readback": "verified",
        }
    ).encode()


def test_many_ready_markers_read_terminal_only_at_scan_and_selection(publication, monkeypatch):
    store, plan, first, second = cumulative_pair(publication)
    monkeypatch.setattr(
        store, "iter_objects", lambda _: [(first["key"], 0)] * 20 + [(second["key"], 0)]
    )
    assert available_ready(store) == ([second], [])
    assert store.head_keys.count(prefix(plan.run_id) + "/published.json") == 2
    assert store.put_keys == []


@pytest.mark.parametrize("published_before_scan", [True, False])
def test_valid_terminal_before_or_during_scan_prevents_adoption(
    publication, monkeypatch, published_before_scan
):
    store, plan, first, second = cumulative_pair(publication)
    key = prefix(plan.run_id) + "/published.json"
    if published_before_scan:
        store.store_object(key, terminal(plan))

    def listed(_):
        if published_before_scan:
            yield key, 0
        yield first["key"], 0
        if not published_before_scan:
            store.store_object(key, terminal(plan))
        yield second["key"], 0

    monkeypatch.setattr(store, "iter_objects", listed)
    assert available_ready(store) == ([], [])
    assert store.get_keys.count(key) == 1
    assert store.put_keys == []
    if published_before_scan:
        assert first["key"] not in store.get_keys
        assert second["key"] not in store.get_keys


def test_terminal_created_after_discovery_supersedes_pending_selection(publication, monkeypatch):
    initial, plan, _, second = cumulative_pair(publication)
    store = CheckedMemoryR2Store()
    store.values.update(initial.values)
    marker = prefix(plan.run_id) + "/published.json"
    get = store.get_checked_object

    def seal_during_ready_validation(key, *, max_bytes):
        result = get(key, max_bytes=max_bytes)
        if key == second["key"]:
            store.store_object(marker, terminal(plan))
        return result

    monkeypatch.setattr(store, "get_checked_object", seal_during_ready_validation)
    assert available_ready(store) == ([], [])
    assert store.get_keys.count(marker) == 2
    assert marker not in store.head_keys
    assert not store.put_keys


def test_create_only_objects_use_one_get_while_current_markers_are_rechecked(
    publication, monkeypatch
):
    import hashlib

    from baibai_engine.storage.objects.json import MAX_PRIVATE_OBJECT_BYTES

    store, plan, first, second = cumulative_pair(publication)
    checked, pinned = [], []

    def checked_get(key, *, max_bytes):
        assert max_bytes == MAX_PRIVATE_OBJECT_BYTES
        checked.append(key)
        return store.get_bytes_with_metadata(key)

    def fixed_get(key, *, sha256, max_bytes):
        assert max_bytes == MAX_PRIVATE_OBJECT_BYTES
        body, metadata = store.get_bytes_with_metadata(key)
        assert hashlib.sha256(body).hexdigest() == sha256
        pinned.append(key)
        return body, metadata

    monkeypatch.setattr(store, "get_checked_object", checked_get, raising=False)
    monkeypatch.setattr(store, "get_verified_object", fixed_get, raising=False)
    assert available_ready(store) == ([second], [])
    terminal = prefix(plan.run_id) + "/published.json"
    assert Counter(checked) == Counter(
        [
            prefix(plan.run_id) + "/plan.json",
            first["key"],
            second["key"],
            terminal,
            terminal,
            acknowledgement_key(plan, second),
        ]
    )
    assert len(pinned) == 2
    assert all("/confirmed-stages/" in key for key in pinned)
    assert not store.head_keys
    assert not store.put_keys

    # The independently loaded ready selection has an expected body digest.
    pinned.clear()
    prepared = load_ready(store, second)
    assert len(prepared.stages) == 2
    assert pinned[0] == second["key"]
    assert len(pinned) == 3

    # A resumed export reuses the same two frozen cohorts and ready reference.
    fixed_keys = set(pinned)
    checked.clear()
    assert save_ready(store, prepared) == second
    assert Counter(key for key in checked if key in fixed_keys) == Counter(fixed_keys)
    assert fixed_keys.isdisjoint(store.head_keys)
    assert not store.put_keys


def test_selecting_overlapping_stages_does_not_rewalk_accounted_rows(publication, monkeypatch):
    import baibai_jobs.integration.external_assessment_ready as ready
    from baibai_jobs.acquisition.external_assessments.cohorts import CohortResult

    store, _, _, latest = cumulative_pair(publication)
    visits = Counter()
    observations, require_extension = CohortResult.observations, ready.require_extension

    def observed(result):
        visits["typed_rows"] += len(result.entries)
        return observations.__get__(result)

    def compare(previous, candidate):
        if previous is candidate:
            visits["identical_rows"] += len(previous.result.entries)
        return require_extension(previous, candidate)

    monkeypatch.setattr(CohortResult, "observations", property(observed))
    monkeypatch.setattr(ready, "require_extension", compare)
    assert available_ready(store) == ([latest], [])
    assert visits == {}


def test_incomplete_list_cannot_prove_terminal_absence(publication, monkeypatch):
    store, _, first, _ = cumulative_pair(publication)

    def interrupted(_):
        yield first["key"], 0
        raise R2Error("listing interrupted")

    monkeypatch.setattr(store, "iter_objects", interrupted)
    with pytest.raises(R2Error, match="listing interrupted"):
        available_ready(store)
    assert store.get_keys == []
    assert store.head_keys == []
    assert store.put_keys == []


def _freeze_test_cohort(store, plan, index):
    result = completed_pair(
        plan, new_result(plan, index), plan.cohorts[index].tickers[0], "observed"
    )
    store.store_object(
        staging.stage_key(plan, index),
        staging.stage_bytes(plan, staging.CohortStage(result)),
    )


def _ready_run(store, run_id, *, acknowledged=True, explicit_partial=False, complete=False):
    plan = replace(fixture_plan(tickers=("6758", "7203"), cohort_size=1), run_id=run_id)
    staging.save_new_plan(store, plan)
    _freeze_test_cohort(store, plan, 0)
    if complete:
        _freeze_test_cohort(store, plan, 1)
    prepared = prepare_plan(
        store, plan, confirmed_partial=explicit_partial, cumulative=not explicit_partial
    )
    reference = save_ready(store, prepared)
    if acknowledged:
        # The existing discovery owner only reads the exact verified ACK.
        # Native publication and raw membership are tested separately.
        store.store_object(
            acknowledgement_key(plan, reference),
            json.dumps(
                {
                    "format": "external-assessment-integration-ack-v1",
                    "reference": reference,
                    "plan_sha256": plan.plan_sha256,
                    "release_id": "fixture-release",
                    "release_manifest_sha256": "a" * 64,
                    "expected_pairs": len(plan.tickers),
                    "observations": 2 if complete else 1,
                    "readback": "verified",
                    "state_counts": prepared.accounting["state_counts"],
                    "bundle_receipts": {},
                }
            ).encode(),
        )
    return plan, reference


def _allow_parallel_ready_reads(monkeypatch, store):
    # The real owner enables bounded concurrency only for the default R2 store.
    monkeypatch.setattr(ready_owner, "Boto3R2Store", CheckedMemoryR2Store)
    monkeypatch.setattr(store, "allows_read_ahead", True, raising=False)


def test_ack_only_probes_overlap_and_keep_the_serial_selection(monkeypatch):
    store = CheckedMemoryR2Store()
    known = [
        _ready_run(store, f"monex-ack-{index:02d}", complete=index % 2 == 0) for index in range(6)
    ]
    pending_plan, pending = _ready_run(store, "monex-pending", acknowledged=False)
    mismatch_plan, mismatch = _ready_run(store, "monex-mismatch")
    del store.values[acknowledgement_key(mismatch_plan, mismatch)]
    store.store_object(prefix(mismatch_plan.run_id) + "/ack-" + "d" * 64 + ".json", b"{}")
    multi_plan, _ = _ready_run(store, "monex-multi")
    _freeze_test_cohort(store, multi_plan, 1)
    multi = save_ready(store, prepare_plan(store, multi_plan, cumulative=True))
    _, explicit = _ready_run(store, "monex-explicit", explicit_partial=True)
    extra_ack_plan, _ = _ready_run(store, "monex-extra-ack")
    store.store_object(prefix(extra_ack_plan.run_id) + "/ack-" + "e" * 64 + ".json", b"{}")
    terminal_plan, _ = _ready_run(store, "monex-terminal")
    store.store_object(prefix(terminal_plan.run_id) + "/published.json", terminal(terminal_plan))
    bad_ack_plan, bad_ack = _ready_run(store, "monex-invalid-ack")
    store.store_object(acknowledgement_key(bad_ack_plan, bad_ack), b"{}")
    bad_ready_plan, bad_ready = _ready_run(store, "monex-invalid-ready")
    store.store_object(bad_ready["key"], b"{}")

    store.get_keys.clear()
    store.head_keys.clear()
    store.put_keys.clear()
    serial = available_ready(store)
    assert serial == (
        [explicit, mismatch, multi, pending],
        [
            {"run_id": bad_ack_plan.run_id, "reason": "ValueError"},
            {"run_id": bad_ready_plan.run_id, "reason": "KeyError"},
        ],
    )
    serial_reads = Counter(store.get_keys)

    _allow_parallel_ready_reads(monkeypatch, store)
    store.get_keys.clear()
    store.head_keys.clear()
    get = store.get_checked_object
    main = current_thread()
    first_wave = {prefix(plan.run_id) + "/plan.json" for plan, _ in known[:4]}
    barrier = Barrier(4)
    lock = Lock()
    worker_reads = []
    active = maximum = 0

    def overlapping(key, *, max_bytes):
        nonlocal active, maximum
        if current_thread() is not main:
            with lock:
                worker_reads.append(key)
            if key in first_wave:
                with lock:
                    active += 1
                    maximum = max(maximum, active)
                # Deterministically require four admitted reads rather than a
                # wall clock threshold on a shared CI runner.
                barrier.wait(timeout=10)
                with lock:
                    active -= 1
        return get(key, max_bytes=max_bytes)

    monkeypatch.setattr(store, "get_checked_object", overlapping)
    assert available_ready(store) == serial
    assert maximum == 4
    assert all("/confirmed-stages/" not in key for key in worker_reads)
    assert all(not key.endswith("/published.json") for key in worker_reads)
    assert prefix(pending_plan.run_id) + "/plan.json" not in worker_reads
    assert prefix(multi_plan.run_id) + "/plan.json" not in worker_reads
    assert prefix(extra_ack_plan.run_id) + "/plan.json" not in worker_reads
    assert prefix(terminal_plan.run_id) + "/plan.json" not in worker_reads
    for plan, reference in known:
        for key in (
            prefix(plan.run_id) + "/plan.json",
            reference["key"],
            acknowledgement_key(plan, reference),
        ):
            assert Counter(store.get_keys)[key] == serial_reads[key] == 1
    assert store.put_keys == []

    # Strict/serial R2 and offline stores retain the original owner path.
    monkeypatch.setattr(store, "allows_read_ahead", False)
    monkeypatch.setattr(
        ready_owner, "ThreadPoolExecutor", lambda **kwargs: pytest.fail("read ahead forbidden")
    )
    assert available_ready(store) == serial


def test_ack_probe_defers_disappearing_ready_to_actual_late_terminal(monkeypatch):
    store = CheckedMemoryR2Store()
    plan, reference = _ready_run(store, "monex-late-terminal")
    list_objects = store.iter_objects
    marker = prefix(plan.run_id) + "/published.json"

    def listed(root):
        yield from list_objects(root)
        del store.values[reference["key"]]
        store.store_object(marker, terminal(plan))

    _allow_parallel_ready_reads(monkeypatch, store)
    monkeypatch.setattr(store, "iter_objects", listed)
    store.get_keys.clear()
    store.put_keys.clear()
    assert available_ready(store) == ([], [])
    assert store.get_keys.count(reference["key"]) == 2
    assert store.get_keys.count(marker) == 1
    assert not any("/confirmed-stages/" in key for key in store.get_keys)
    assert store.put_keys == []


@pytest.mark.parametrize("kind", ["denied", "stop", "cas", "hard"])
def test_ack_probe_stops_admission_and_preserves_the_original_failure(monkeypatch, kind):
    store = CheckedMemoryR2Store()
    known = [_ready_run(store, f"monex-probe-{index:02d}") for index in range(8)]
    first = [prefix(plan.run_id) + "/plan.json" for plan, _ in known[:2]]
    rejection = {
        "denied": R2Error("synthetic refusal", http_status=403),
        "stop": R2OperationStopped("synthetic stop", http_status=429),
        "cas": LakeCASConflict("synthetic conflict"),
        "hard": RuntimeError("synthetic unclassified failure"),
    }[kind]
    stopped, earlier_admitted = Event(), Event()
    _allow_parallel_ready_reads(monkeypatch, store)
    monkeypatch.setattr(ready_owner, "Event", lambda: stopped)
    get = store.get_checked_object
    lock = Lock()
    admitted = []

    def rejecting(key, *, max_bytes):
        with lock:
            admitted.append(key)
        if key == first[0]:
            earlier_admitted.set()
        if key == first[1]:
            assert earlier_admitted.wait(timeout=10)
            raise rejection
        assert stopped.wait(timeout=10)
        # This read had already been admitted, but the worker must not admit
        # its next ready/ACK read after the other worker's refusal.
        return get(key, max_bytes=max_bytes)

    monkeypatch.setattr(store, "get_checked_object", rejecting)
    store.get_keys.clear()
    store.put_keys.clear()
    with pytest.raises(type(rejection)) as caught:
        available_ready(store)
    assert caught.value is rejection
    assert set(first) <= set(admitted)
    assert 2 <= len(admitted) <= 4
    assert all(key.endswith("/plan.json") for key in admitted)
    assert store.put_keys == []

"""累積原本の反映は、取得planの終了ではない。"""

import hashlib
import json
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest
from botocore.exceptions import ConnectTimeoutError
from tests.helpers.external_assessment_publication import (
    RECEIVED,
    _plan,
    _stage,
    apply_native,
    pair_responses,
    prepare_plan,
    publish_native,
    refresh_native,
)
from tests.helpers.external_assessment_publication import publication as publication
from tests.helpers.r2_store import CheckedMemoryR2Store

import baibai_jobs.acquisition.external_assessments.sources as acquisition_sources
import baibai_jobs.acquisition.external_assessments.staging as staging
from baibai_engine.data_collection.receipts.public_pages.receipts import EquityWebReceiptError
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)
from baibai_engine.storage.objects.r2 import (
    LakeCASConflict,
    LakePublishError,
    R2Error,
    R2OperationStopped,
    R2PinnedObjectMismatch,
)
from baibai_jobs.integration.external_assessment_ready import (
    _pending_ready,
    acknowledged_bundles,
    acknowledgement_key,
    available_ready,
    load_ready,
    read_acknowledgement,
    reuse_complete_ready,
    save_ready,
)
from baibai_jobs.integration.external_assessments import verify_and_seal


def make_partial(publication, source="monex"):
    store, previous, *_ = publication
    plan = _plan(
        previous,
        run_id=f"cumulative-{source}",
        sources=(source,),
        tickers=("6758", "7203"),
        cohort_size=1,
    )
    staging.save_new_plan(store, plan)
    add_cohort(store, plan, 0)
    return store, plan


def add_cohort(store, plan, index, *, seconds=0):
    source, ticker = plan.cohorts[index].pairs[0]
    responses = pair_responses(
        source, ticker, received_at_utc=RECEIVED + timedelta(seconds=seconds)
    )
    _stage(
        store,
        plan,
        index,
        [(source, ticker, "observed", responses[0].attempt_id, decode_attempt(responses), 200)],
        responses,
    )


def test_partial_ack_keeps_plan_open_and_later_superset_integrates(publication, monkeypatch):
    store, plan = make_partial(publication)
    _, _, handle, database, mirror, directory = publication
    prepared = prepare_plan(store, plan, cumulative=True)
    (raw_key,) = prepared.stages[0][0].raw_bundle_keys
    store.get_keys.clear()
    store.head_keys.clear()
    first = save_ready(store, prepared)
    assert store.get_keys.count(raw_key) == 1
    assert raw_key not in store.head_keys
    state, handoff = apply_native(store, [first], database=database, mirror=mirror)
    assert state["failed"] == []
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    verify_and_seal(store, state, handle=handle, directory=directory / "first", receipt_set=handoff)
    assert staging.read_terminal(store, plan) is None
    ack = read_acknowledgement(store, load_ready(store, first), first)
    assert ack["state_counts"]["unattempted"] == 1
    assert reuse_complete_ready(store, prepared) is None
    assert ack["receipt_date_coverage"] == {"2026-10-01": {"monex": 1}}
    store.get_keys.clear()
    assert available_ready(store) == ([], [])
    assert acknowledgement_key(plan, first) in store.get_keys
    assert not any("/confirmed-stages/" in key for key in store.get_keys)

    # Reproduce the former initial terminal probe on the same fixed, acknowledged plan.
    # The actual scan now uses its listing instead; the three create-only reads remain.
    checked = CheckedMemoryR2Store()
    checked.values.update(store.values)
    marker_key = staging.prefix(plan.run_id) + "/published.json"
    ack_key = acknowledgement_key(plan, first)
    plan_key = staging.prefix(plan.run_id) + "/plan.json"
    assert (
        _pending_ready(checked, plan.run_id, [first["key"]], {ack_key}, terminal_listed=True)
        is None
    )
    assert checked.get_keys == [plan_key, marker_key, first["key"], ack_key]
    checked.get_keys.clear()
    assert available_ready(checked) == ([], [])
    assert checked.get_keys == [plan_key, first["key"], ack_key]
    assert not checked.head_keys
    assert not checked.put_keys

    # A terminal may complete after LIST. Exact ACK independently proves no new
    # adoption; the next inventory sees and checks that actual terminal.
    get = checked.get_checked_object
    with monkeypatch.context() as patch:

        def terminal_after_listing(key, *, max_bytes):
            result = get(key, max_bytes=max_bytes)
            if key == first["key"]:
                checked.store_object(
                    marker_key,
                    json.dumps(
                        {
                            "format": staging.PUBLISHED_FORMAT,
                            "plan_sha256": plan.plan_sha256,
                            "release_id": "published-release",
                            "release_manifest_sha256": "1" * 64,
                            "expected_pairs": len(plan.tickers) * len(plan.sources),
                            "observations": 1,
                            "readback": "verified",
                        }
                    ).encode(),
                )
            return result

        patch.setattr(checked, "get_checked_object", terminal_after_listing)
        checked.get_keys.clear()
        assert available_ready(checked) == ([], [])
        assert checked.get_keys == [plan_key, first["key"], ack_key]
    checked.get_keys.clear()
    assert available_ready(checked) == ([], [])
    assert checked.get_keys == [plan_key, marker_key]

    # A terminal actually listed is still independently validated, even with exact ACK.
    terminal_body = checked.values[marker_key].body
    checked.store_object(marker_key, b"{}")
    checked.get_keys.clear()
    assert available_ready(checked) == ([], [{"run_id": plan.run_id, "reason": "ValueError"}])
    assert checked.get_keys == [plan_key, marker_key]

    # A listed READY disappearing after the listing is not success by itself.
    # Only an actual valid terminal can resolve that closure window.
    for completed in (True, False):
        racing = CheckedMemoryR2Store()
        racing.values.update(store.values)
        read = racing.get_checked_object
        with monkeypatch.context() as patch:

            def missing_ready(key, *, max_bytes, racing=racing, completed=completed, read=read):
                if key == first["key"]:
                    racing.values.pop(key)
                    if completed:
                        racing.store_object(marker_key, terminal_body)
                return read(key, max_bytes=max_bytes)

            patch.setattr(racing, "get_checked_object", missing_ready)
            assert available_ready(racing) == (
                [],
                [] if completed else [{"run_id": plan.run_id, "reason": "ValueError"}],
            )
        assert racing.get_keys == [plan_key, first["key"], marker_key]

    # A listed ACK cannot suppress its own invalid body.
    bad_ack = CheckedMemoryR2Store()
    bad_ack.values.update(store.values)
    bad_ack.store_object(ack_key, b"{}")
    assert available_ready(bad_ack) == ([], [{"run_id": plan.run_id, "reason": "ValueError"}])
    assert bad_ack.get_keys == [plan_key, first["key"], ack_key]

    # Same key with different ready bytes has no receipt. Explicit replay always needs the stage.
    marker = json.loads(store.values[first["key"]].body)
    with monkeypatch.context() as patch:
        stage = marker["stages"][0]["key"]
        patch.delitem(store.values, stage)
        assert available_ready(store) == ([], [])
        with pytest.raises(ValueError, match="confirmed external cohort snapshot changed"):
            load_ready(store, first)
        patch.delitem(store.values, acknowledgement_key(plan, first))
        assert available_ready(store) == ([], [{"run_id": plan.run_id, "reason": "ValueError"}])
    with monkeypatch.context() as patch:
        patch.delitem(store.values, first["key"])
        marker["created_at"] = "2026-01-01T00:00:00Z"
        changed = json.dumps(marker, sort_keys=True).encode()
        store.store_object(first["key"], changed)
        assert available_ready(store) == (
            [{"key": first["key"], "sha256": hashlib.sha256(changed).hexdigest()}],
            [],
        )
    assert apply_native(store, [first], database=database, mirror=mirror)[0]["plans"] == []
    refresh_native(store, database, mirror)

    # 短期handoffが失効しても、先に公開済みの原受領はcanonical hydrateから再読する。
    for key in load_ready(store, first).stages[0][0].raw_bundle_keys:
        del store.values[key]
    add_cohort(store, plan, 1)
    store.get_keys.clear()
    second = save_ready(store, prepare_plan(store, plan, cumulative=True))
    assert store.get_keys.count(acknowledgement_key(plan, first)) == 1
    assert available_ready(store) == ([second], [])
    store.get_keys.clear()
    state, handoff = apply_native(store, [second], database=database, mirror=mirror)
    assert store.get_keys.count(plan_key) == 1
    shared_stage = json.loads(store.values[first["key"]].body)["stages"][0]["key"]
    assert store.get_keys.count(shared_stage) == 1
    assert state["failed"] == []
    assert state["plans"][0]["source_responses_added"] == 1
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    (result,) = verify_and_seal(
        store, state, handle=handle, directory=directory / "second", receipt_set=handoff
    )
    assert result["receipt_date_coverage"] == {"2026-10-01": {"monex": 2}}
    assert staging.read_terminal(store, plan) is None
    assert read_acknowledgement(store, load_ready(store, first), first) == ack
    checked = CheckedMemoryR2Store()
    checked.values.update(store.values)
    assert available_ready(checked) == ([], [])
    latest_ack = acknowledgement_key(plan, second)
    assert checked.get_keys.count(latest_ack) == 1
    assert latest_ack not in checked.head_keys
    assert not checked.put_keys

    # These are actual acknowledgements from two publications of a growing plan.
    ready_values = [json.loads(store.values[ref["key"]].body) for ref in (first, second)]
    shared = ready_values[0]["stages"][0]["key"]
    assert [row["key"] for row in ready_values[1]["stages"]].count(shared) == 1
    acknowledgement_keys = [acknowledgement_key(plan, ref) for ref in (first, second)]
    expected = {
        bundle: identities
        for key in acknowledgement_keys
        for bundle, identities in json.loads(store.values[key].body)["bundle_receipts"].items()
    }
    assert len(expected) == 2
    store.get_keys.clear()
    assert acknowledged_bundles(store, plan) == expected
    assert Counter(store.get_keys) == Counter(
        {
            staging.prefix(plan.run_id) + "/plan.json": 1,
            first["key"]: 1,
            second["key"]: 1,
            **dict.fromkeys(acknowledgement_keys, 1),
            **{row["key"]: 1 for row in ready_values[1]["stages"]},
        }
    )
    # The completed set with more than one ready/ACK still follows the history proof.
    prepared = prepare_plan(store, plan, cumulative=True)
    assert reuse_complete_ready(store, prepared) is None
    store.get_keys.clear()
    puts = list(store.put_keys)
    assert save_ready(store, prepared) == second
    confirmed_keys = {row["key"] for row in ready_values[1]["stages"]}
    assert Counter(key for key in store.get_keys if key in confirmed_keys) == Counter(
        dict.fromkeys(confirmed_keys, 1)
    )
    assert store.put_keys == puts

    # Sharing a stage is not proof of another acknowledgement's distinct raw scope.
    later_ack = max(acknowledgement_keys)
    invalid = json.loads(store.values[later_ack].body)
    invalid["bundle_receipts"]["unrelated"] = {"receipt": "digest"}
    with monkeypatch.context() as patch:
        patch.delitem(store.values, later_ack)
        store.store_object(later_ack, json.dumps(invalid).encode())
        with pytest.raises(ValueError, match="acknowledgement raw scope changed"):
            acknowledged_bundles(store, plan)

    # Subsequent operations must read even a previously shared stage again.
    store.store_object(shared, b"{}")
    with pytest.raises(LakePublishError, match="fixed private JSON failed integrity"):
        acknowledged_bundles(store, plan)


def test_save_ready_reuses_single_complete_ack_without_confirmed_stage_reads(
    publication, monkeypatch
):
    store, plan = make_partial(publication)
    _, _, handle, database, mirror, directory = publication
    source, ticker = plan.cohorts[1].pairs[0]
    responses = pair_responses(source, ticker, received_at_utc=RECEIVED, value="--")
    _stage(
        store,
        plan,
        1,
        [(source, ticker, "observed", responses[0].attempt_id, decode_attempt(responses), 200)],
        responses,
    )
    reference = save_ready(store, prepare_plan(store, plan, cumulative=True))
    state, handoff = apply_native(store, [reference], database=database, mirror=mirror)
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    (result,) = verify_and_seal(
        store, state, handle=handle, directory=directory / "complete", receipt_set=handoff
    )
    assert result["state_counts"] == {
        "success": 1,
        "normal_null": 1,
        "failure": 0,
        "unattempted": 0,
    }
    assert staging.read_terminal(store, plan) is None
    checked = CheckedMemoryR2Store()
    checked.values.update(store.values)
    prepared = prepare_plan(checked, plan, cumulative=True)
    assert Counter(checked.get_keys) == Counter(staging.stage_key(plan, i) for i in (0, 1))
    checked.get_keys.clear()
    checked.head_keys.clear()
    ack_key = acknowledgement_key(plan, reference)
    assert save_ready(checked, prepared) == reference
    assert checked.get_keys == [reference["key"], ack_key]
    assert not checked.head_keys
    assert not checked.put_keys

    # Acquisition already holds the mutable journal; prove this same handoff
    # before starting another runner or reading that journal again.
    checked.get_keys.clear()
    checked.head_keys.clear()
    with monkeypatch.context() as patch:
        patch.setattr(
            acquisition_sources.daily,
            "acquire_cohort",
            lambda *_args, **_kwargs: pytest.fail("a complete plan must not acquire again"),
        )
        report = acquisition_sources.acquire_source(checked, plan, source="monex")
    assert report["status"] == "acquired"
    assert report["handoff_acknowledged"] is True
    assert report["provider_requests"] == 0
    assert report["state_counts"] == result["state_counts"]
    assert report["reason_counts"] == {"all_values_missing": 1}
    marker_key = staging.prefix(plan.run_id) + "/published.json"
    stage_keys = [staging.stage_key(plan, index) for index in (0, 1)]
    assert checked.get_keys == [marker_key, *stage_keys, reference["key"], ack_key, marker_key]
    assert checked.head_keys == stage_keys
    assert not checked.put_keys
    # Ready first, ACK not committed yet: the ordinary separate handoff is required.
    with monkeypatch.context() as patch:
        patch.delitem(checked.values, ack_key)
        report = acquisition_sources.acquire_source(checked, plan, source="monex")
        assert "handoff_acknowledged" not in report

    # Optional proof transport uncertainty must not turn an otherwise complete
    # acquisition into a failure, nor suppress the normal handoff.
    attempts = []

    def proof_timeout(*args, **kwargs):
        attempts.append(True)
        raise R2Error("optional proof timeout") from ConnectTimeoutError(
            endpoint_url="https://synthetic.invalid"
        )

    with monkeypatch.context() as patch:
        patch.setattr(acquisition_sources, "reuse_complete_ready", proof_timeout)
        report = acquisition_sources.acquire_source(checked, plan, source="monex")
        assert report["status"] == "acquired"
        assert "handoff_acknowledged" not in report
        assert report["provider_requests"] == 0
        assert attempts == [True]

    for status in (408, 500, 502, 503, 504):
        with monkeypatch.context() as patch:

            def temporary_http(*args, status=status, **kwargs):
                raise R2Error("temporary proof read failure", http_status=status)

            patch.setattr(acquisition_sources, "reuse_complete_ready", temporary_http)
            report = acquisition_sources.acquire_source(checked, plan, source="monex")
            assert report["status"] == "acquired"
            assert "handoff_acknowledged" not in report
            assert report["provider_requests"] == 0

    # The same transport uncertainty during the optional final terminal read
    # also leaves the ordinary handoff owner responsible for the outcome.
    read_terminal = acquisition_sources.read_terminal
    calls = []

    def late_terminal_timeout(store, own):
        calls.append(True)
        if len(calls) == 2:
            proof_timeout()
        return read_terminal(store, own)

    with monkeypatch.context() as patch:
        patch.setattr(acquisition_sources, "read_terminal", late_terminal_timeout)
        report = acquisition_sources.acquire_source(checked, plan, source="monex")
        assert report["status"] == "acquired"
        assert "handoff_acknowledged" not in report
        assert len(calls) == 2

    for rejection in (
        R2Error("optional proof unauthorized", http_status=401),
        R2Error("optional proof forbidden", http_status=403),
        R2Error("optional proof throttled", http_status=429),
        R2Error("optional proof unclassified"),
        R2PinnedObjectMismatch("optional proof integrity failure"),
        LakeCASConflict("optional proof conditional conflict"),
        R2OperationStopped("shared rejection stop", http_status=429),
    ):
        with monkeypatch.context() as patch:

            def refused(*args, rejection=rejection, **kwargs):
                raise rejection

            patch.setattr(acquisition_sources, "reuse_complete_ready", refused)
            with pytest.raises(type(rejection)):
                acquisition_sources.acquire_source(checked, plan, source="monex")

    ready, reports = acquisition_sources.inspect_ready(
        checked, [{"source": "monex", "run_id": plan.run_id}], cumulative=True
    )
    assert reports["monex"]["status"] == "publication_unconfirmed"
    assert len(ready) == 1
    assert save_ready(checked, ready[0]) == reference
    assert not checked.put_keys

    # A concurrent explicit close remains the authoritative terminal.
    get = checked.get_checked_object
    terminal = {
        "format": staging.PUBLISHED_FORMAT,
        "plan_sha256": plan.plan_sha256,
        "release_id": "terminal-after-ack",
        "release_manifest_sha256": "f" * 64,
        "expected_pairs": len(plan.tickers),
        "observations": len(plan.tickers),
        "readback": "verified",
    }
    with monkeypatch.context() as patch:

        def terminal_after_ack(key, *, max_bytes):
            saved = get(key, max_bytes=max_bytes)
            if key == ack_key:
                checked.store_object(marker_key, json.dumps(terminal).encode())
            return saved

        patch.setattr(checked, "get_checked_object", terminal_after_ack)
        report = acquisition_sources.acquire_source(checked, plan, source="monex")
        assert report["status"] == "already_published"
        assert report["release_id"] == "terminal-after-ack"
        assert report["handoff_acknowledged"] is True
    del checked.values[marker_key]

    # An incomplete map must verify the old confirmed stages and missing raw bundle.
    ack_body = checked.values[ack_key].body
    incomplete = json.loads(ack_body)
    missing_bundle = next(iter(incomplete["bundle_receipts"]))
    del incomplete["bundle_receipts"][missing_bundle]
    checked.store_object(ack_key, json.dumps(incomplete).encode())
    report = acquisition_sources.acquire_source(checked, plan, source="monex")
    assert "handoff_acknowledged" not in report
    checked.get_keys.clear()
    assert save_ready(checked, prepared) == reference
    confirmed_keys = {
        row["key"] for row in json.loads(checked.values[reference["key"]].body)["stages"]
    }
    assert len(confirmed_keys) == 2
    assert Counter(key for key in checked.get_keys if key in confirmed_keys) == Counter(
        dict.fromkeys(confirmed_keys, 1)
    )
    assert missing_bundle in checked.get_keys
    assert not checked.put_keys

    # Coherent-looking ACKs are not enough: compare the actual stage state
    # counts and raw bundle keys, including a substituted same-cohort UUID.
    bad = json.loads(ack_body)
    bad["state_counts"].update(success=2, normal_null=0)
    checked.store_object(ack_key, json.dumps(bad).encode())
    assert "handoff_acknowledged" not in acquisition_sources.acquire_source(
        checked, plan, source="monex"
    )
    with pytest.raises(ValueError, match="acknowledgement binding changed"):
        save_ready(checked, prepared)

    bad = json.loads(ack_body)
    original_bundle = next(iter(bad["bundle_receipts"]))
    substitute = original_bundle[:-39] + "0" * 32 + ".tar.gz"
    assert substitute != original_bundle
    bad["bundle_receipts"][substitute] = bad["bundle_receipts"].pop(original_bundle)
    checked.store_object(ack_key, json.dumps(bad).encode())
    assert "handoff_acknowledged" not in acquisition_sources.acquire_source(
        checked, plan, source="monex"
    )
    with pytest.raises(ValueError, match="acknowledgement raw scope changed"):
        save_ready(checked, prepared)

    # The exact ACK still fails closed on changed binding and unrelated receipt scope.
    bad = json.loads(ack_body)
    bad["readback"] = "unverified"
    checked.store_object(ack_key, json.dumps(bad).encode())
    with pytest.raises(ValueError, match="acknowledgement binding changed"):
        save_ready(checked, prepared)
    bad = json.loads(ack_body)
    bad["bundle_receipts"]["unrelated"] = {"receipt": "digest"}
    checked.store_object(ack_key, json.dumps(bad).encode())
    with pytest.raises(ValueError, match="acknowledgement raw scope changed"):
        save_ready(checked, prepared)
    assert not checked.put_keys

    # A numerically equal JSON value is not the original explicit Boolean.
    bad_ready = json.loads(checked.values[reference["key"]].body)
    bad_ready["confirmed_partial"] = 0
    payload = json.dumps(bad_ready, sort_keys=True).encode()
    checked.store_object(reference["key"], payload)
    changed_reference = {"key": reference["key"], "sha256": hashlib.sha256(payload).hexdigest()}
    bad = json.loads(ack_body)
    bad["reference"] = changed_reference
    del checked.values[ack_key]
    checked.store_object(acknowledgement_key(plan, changed_reference), json.dumps(bad).encode())
    with pytest.raises(ValueError, match="external ready identity has different stage content"):
        save_ready(checked, prepared)
    assert not checked.put_keys


def test_late_subset_never_replaces_superset(publication):
    store, plan = make_partial(publication)
    small = prepare_plan(store, plan, cumulative=True)
    add_cohort(store, plan, 1)
    large = save_ready(store, prepare_plan(store, plan, cumulative=True))
    late = save_ready(store, small)
    assert late != large
    assert available_ready(store) == ([large], [])
    assert save_ready(store, small) == late


def test_incomparable_ready_is_reported_without_arbitrary_clock_selection(publication):
    store, plan = make_partial(publication)
    first = prepare_plan(store, plan, cumulative=True)
    save_ready(store, first)
    add_cohort(store, plan, 0, seconds=1)
    save_ready(store, prepare_plan(store, plan, cumulative=True))
    pending, failures = available_ready(store)
    assert pending == []
    assert failures == [{"run_id": plan.run_id, "reason": "ValueError"}]


def test_raw_only_parse_failure_can_be_handed_off_and_not_marked_success(publication):
    store, plan = make_partial(publication)
    from baibai_jobs.acquisition.external_assessments.cohorts import PairEntry

    previous, _ = staging.read_stage(store, plan, 0)
    entry = previous.result.entries[0]
    failed = PairEntry(
        entry.source,
        entry.ticker,
        "failure",
        "missing_theory_table",
        200,
        attempt_id=entry.attempt_id,
    )
    changed = replace(previous, result=replace(previous.result, entries=(failed,)))
    store.store_object(staging.stage_key(plan, 0), staging.stage_bytes(plan, changed))
    reference = save_ready(store, prepare_plan(store, plan, cumulative=True))
    _, _, handle, database, mirror, directory = publication
    state, handoff = apply_native(store, [reference], database=database, mirror=mirror)
    assert state["failed"] == []
    assert state["plans"][0]["rows_added"] == 0
    assert state["plans"][0]["source_responses_added"] == 1
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    verify_and_seal(
        store, state, handle=handle, directory=directory / "raw-only", receipt_set=handoff
    )
    ack = read_acknowledgement(store, load_ready(store, reference), reference)
    assert ack["observations"] == 0
    assert available_ready(store) == ([], [])
    assert ack["state_counts"] == {"failure": 1, "unattempted": 1, "success": 0, "normal_null": 0}
    assert staging.read_terminal(store, plan) is None


def test_empty_or_explicit_close_is_not_cumulative(publication):
    store, old, *_ = publication
    plan = _plan(old, run_id="empty-cumulative", sources=("monex",))
    staging.save_new_plan(store, plan)
    with pytest.raises(ValueError, match="at least one attempted"):
        prepare_plan(store, plan, cumulative=True)
    with pytest.raises(ValueError, match="cannot close"):
        prepare_plan(store, plan, cumulative=True, confirmed_partial=True)


def test_ack_write_response_loss_is_idempotent_without_closing_plan(publication, monkeypatch):
    import baibai_jobs.integration.external_assessments as integration
    from baibai_engine.storage.objects.r2 import LakePublishError

    store, plan = make_partial(publication)
    _, _, handle, database, mirror, directory = publication
    reference = save_ready(store, prepare_plan(store, plan, cumulative=True))
    state, handoff = apply_native(store, [reference], database=database, mirror=mirror)
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    put = integration.put_private

    def lost_response(*args, **kwargs):
        put(*args, **kwargs)
        raise LakePublishError("ack response lost")

    monkeypatch.setattr(integration, "put_private", lost_response)
    with pytest.raises(LakePublishError, match="ack response lost"):
        verify_and_seal(
            store, state, handle=handle, directory=directory / "lost", receipt_set=handoff
        )
    assert available_ready(store) == ([], [])
    assert apply_native(store, [reference], database=database, mirror=mirror)[0]["plans"] == []
    assert staging.read_terminal(store, plan) is None


def test_failed_readback_does_not_acknowledge_partial_originals(publication, monkeypatch):
    import baibai_jobs.integration.external_assessments as integration

    store, plan = make_partial(publication)
    _, _, handle, database, mirror, directory = publication
    reference = save_ready(store, prepare_plan(store, plan, cumulative=True))
    state, handoff = apply_native(store, [reference], database=database, mirror=mirror)
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )

    def reject(*args, **kwargs):
        raise ValueError("independent native verification failed")

    monkeypatch.setattr(integration, "verify_receipt_set", reject)
    with pytest.raises(ValueError, match="native verification"):
        verify_and_seal(
            store, state, handle=handle, directory=directory / "rejected", receipt_set=handoff
        )
    assert read_acknowledgement(store, load_ready(store, reference), reference) is None
    assert available_ready(store) == ([reference], [])


def test_cumulative_inspect_freezes_reported_stages_and_later_reads_progress(
    publication, monkeypatch
):
    import baibai_jobs.acquisition.external_assessments.sources as sources
    import baibai_jobs.integration.external_assessment_ready as ready

    store, plan = make_partial(publication)
    selected = [{"source": "monex", "run_id": plan.run_id}]
    assert sources.inspect_ready(store, selected)[0] == []
    read_stages = sources.read_stages

    def advance_after_read(store, plan):
        saved = read_stages(store, plan)
        add_cohort(store, plan, 1, seconds=1)
        return saved

    with monkeypatch.context() as patch:
        aggregate = Mock(wraps=sources.summarize)
        patch.setattr(sources, "summarize", aggregate)
        patch.setattr(ready, "summarize", aggregate)
        patch.setattr(sources, "read_stages", advance_after_read)
        prepared, reports = sources.inspect_ready(store, selected, cumulative=True)
    aggregate.assert_called_once()
    assert len(prepared) == 1
    assert prepared[0].cumulative
    assert reports["monex"] == {
        **prepared[0].accounting,
        "source": "monex",
        "status": "publication_unconfirmed",
    }
    assert reports["monex"]["state_counts"]["unattempted"] == 1
    assert set(prepared[0].stages) == {0}
    first = save_ready(store, prepared[0])
    assert set(load_ready(store, first).stages) == {0}

    progressed, reports = sources.inspect_ready(store, selected, cumulative=True)
    assert reports["monex"]["state_counts"]["unattempted"] == 0
    assert set(progressed[0].stages) == {0, 1}
    second = save_ready(store, progressed[0])
    assert available_ready(store) == ([second], [])


def test_invalid_ack_cannot_silently_remove_ready(publication):
    store, plan = make_partial(publication)
    reference = save_ready(store, prepare_plan(store, plan, cumulative=True))
    store.store_object(acknowledgement_key(plan, reference), b"[]")
    assert available_ready(store) == ([], [{"run_id": plan.run_id, "reason": "ValueError"}])


def test_missing_unacknowledged_original_never_seals_or_invents_zero(publication):
    store, plan = make_partial(publication)
    reference = save_ready(store, prepare_plan(store, plan, cumulative=True))
    for key in load_ready(store, reference).stages[0][0].raw_bundle_keys:
        del store.values[key]
    database, mirror = publication[3:5]
    state, _ = apply_native(store, [reference], database=database, mirror=mirror)
    assert state["plans"] == []
    assert state["failed"] == [{"reference": reference, "reason": "ValueError"}]
    assert read_acknowledgement(store, load_ready(store, reference), reference) is None


def test_legacy_spelled_reference_with_the_same_retained_body_still_seals(publication, monkeypatch):
    from baibai_jobs.acquisition.external_assessments.identity import (
        RAW_PREFIX,
        RETAINED_RAW_PREFIX,
    )

    store, plan = make_partial(publication)
    _, _, handle, database, mirror, directory = publication
    stage, _ = staging.read_stage(store, plan, 0)
    (retained,) = stage.raw_bundle_keys
    legacy = RAW_PREFIX + retained.removeprefix(RETAINED_RAW_PREFIX)
    # Represent a saved predecessor stage with only the durable alias still present.
    store.store_object(
        staging.stage_key(plan, 0),
        staging.stage_bytes(plan, replace(stage, raw_bundle_keys=(legacy,))),
    )
    assert legacy not in store.values
    assert retained in store.values

    put = store.put_file

    def control_only(key, *args, **kwargs):
        assert key.startswith(staging.prefix(plan.run_id) + "/")
        assert kwargs["content_type"] == "application/json"
        return put(key, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, "put_file", control_only)
        reference = save_ready(store, prepare_plan(store, plan, cumulative=True))
    state, handoff = apply_native(store, [reference], database=database, mirror=mirror)
    assert state["failed"] == []
    assert state["plans"][0]["source_responses_added"] == 1
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    verify_and_seal(store, state, handle=handle, directory=directory / "alias", receipt_set=handoff)
    ack = read_acknowledgement(store, load_ready(store, reference), reference)
    assert set(ack["bundle_receipts"]) == {legacy}
    assert legacy not in store.values
    assert retained in store.values


@pytest.mark.parametrize("source", ["monex", "kabumap"])
def test_corrupt_canonical_receipt_stays_fatal_during_cumulative_import(publication, source):
    store, plan = make_partial(publication, source=source)
    _, _, handle, database, mirror, directory = publication
    first = save_ready(store, prepare_plan(store, plan, cumulative=True))
    state, handoff = apply_native(store, [first], database=database, mirror=mirror)
    assert state["failed"] == []
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    verify_and_seal(store, state, handle=handle, directory=directory / "first", receipt_set=handoff)
    (receipt_id, *_) = next(iter(state["plans"][0]["bundle_receipts"].values()))
    add_cohort(store, plan, 1)
    extended = save_ready(store, prepare_plan(store, plan, cumulative=True))
    import sqlite3

    from baibai_engine.storage.snapshots.objects import LakeObjectError

    with closing(sqlite3.connect(database)) as conn:
        (key,) = conn.execute(
            "SELECT object_key FROM equity_web_receipt_headers WHERE receipt_id=?", (receipt_id,)
        ).fetchone()
    (mirror / key).unlink(missing_ok=True)
    item = store.values[key]
    store.values[key] = replace(item, body=b"X" + item.body[1:])
    with pytest.raises((LakeObjectError, EquityWebReceiptError)):
        apply_native(store, [extended], database=database, mirror=mirror)
    assert staging.read_terminal(store, plan) is None

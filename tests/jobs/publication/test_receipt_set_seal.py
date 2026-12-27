"""Actual native paired source publication and marker recovery using only MemoryR2."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from tests.helpers.financial_native import seed_empty_financial
from tests.helpers.master_calendar_native import pinned_jp_listing
from tests.jobs.publication.test_receipt_object_set_lineage import graph as graph
from tests.jobs.publication.test_receipt_set_owner import _objects
from tests.jobs.publication.test_receipt_set_owner import applied_cold_daily as applied_cold_daily
from tests.jobs.publication.test_receipt_set_owner import native as native

from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as HEADER,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW,
)
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.keys import current_release_pointer_key
from baibai_engine.storage.snapshots.objects import LakeObjectCache
from baibai_jobs.acquisition.external_assessments.staging import prefix
from baibai_jobs.integration import external_assessments as external
from baibai_jobs.integration import models as model_job
from baibai_jobs.integration import sources
from baibai_jobs.integration.external_assessment_ready import (
    acknowledgement_key,
    available_ready,
    load_ready,
)
from baibai_jobs.publication import snapshot_write_cli
from baibai_jobs.publication.lease import LeaseError, verify_held
from baibai_jobs.publication.lease import release as release_lease
from baibai_jobs.publication.machine_current import read_machine_current
from baibai_jobs.publication.machine_pull import pull_current_machine
from baibai_jobs.publication.receipt_set import ReceiptSetHandoff


def _publish(f, *, market, runs, mirror, base, report, economic, readback=None):
    initialize_database(economic).close()
    return model_job.integrate_models(
        store=f["store"],
        market=market,
        economic=economic,
        runs=runs,
        mirror=mirror,
        as_of=f["as_of"],
        lease_handle=f["lease_path"],
        growth_start=None,
        edinet_input=InputSnapshot.model_validate(report["edinet_input"]),
        current_master=pinned_jp_listing(as_of=f["as_of"], tickers=("7203",)),
        base=base,
        receipt_set_handoff=ReceiptSetHandoff.model_validate(report["receipt_set"]),
        receipt_source=f["source"],
        external_readback_dir=readback,
        external_partitions=frozenset(tuple(item) for item in report["external"]["changed"]),
    )


@pytest.fixture
def published_native(applied_cold_daily, tmp_path, monkeypatch):
    f = applied_cold_daily
    seed_empty_financial(f["store"], tmp_path / "actual-seal-financial", f["as_of"])
    monkeypatch.setattr(model_job, "producer_recipe_sha256", lambda: "d" * 64)
    store = f["store"]
    first, second = f["references"]
    a, b = load_ready(store, first), load_ready(store, second)
    assert not a.cumulative
    assert b.cumulative
    first_key, second_key = (
        prefix(a.plan.run_id) + "/published.json",
        acknowledgement_key(b.plan, second),
    )
    before = _objects(f["fixed"].dataset_manifest(RAW.name))
    readback = tmp_path / "verified-readbacks" / "actual-operation"
    result = _publish(
        f,
        market=f["market"],
        runs=f["runs"],
        mirror=f["mirror"],
        base=f["base"],
        report=f["persisted"],
        economic=tmp_path / "seal-economic.sqlite",
        readback=readback,
    )
    current = read_machine_current(store)
    with pull_current_machine(store, f["source"], directory=tmp_path) as pulled:
        fixed = pulled.release
    assert result["lake"]["release_manifest_sha256"] == fixed.manifest_sha256
    after = _objects(fixed.dataset_manifest(RAW.name))
    new_keys = after.keys() - before.keys()
    assert len(new_keys) == 1  # two independent plans, one immutable UTC-day object
    assert first_key not in store.values
    assert second_key not in store.values
    store.get_keys.clear()
    store.put_keys.clear()
    return {
        **f,
        "a": a,
        "b": b,
        "first": first,
        "second_ref": second,
        "first_key": first_key,
        "second_key": second_key,
        "before": before,
        "after": after,
        "new_keys": new_keys,
        "current": current,
        "after_fixed": fixed,
        "retained_readback": readback / fixed.manifest_sha256,
    }


def _seal(f, directory, *, state=None, handoff=None):
    return external.verify_and_seal(
        f["store"],
        f["persisted"]["external"] if state is None else state,
        handle=f["lease"],
        directory=directory,
        receipt_set=f["handoff"] if handoff is None else handoff,
    )


@pytest.mark.parametrize("applied_cold_daily", ["native-machine-seal"], indirect=True)
def test_native_source_cli_seals_exact_published_pair_and_selected_once(
    published_native, tmp_path, monkeypatch, capsys
):
    f = published_native
    store = f["store"]
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **kwargs: store)
    assert (
        sources.main(
            ["seal", "--lease-handle", str(f["lease_path"]), "--directory", str(f["directory"])]
        )
        == 0
    )
    assert store.get_keys.count(next(iter(f["new_keys"]))) == 1
    assert not f["before"].keys() & set(store.get_keys)
    assert {f["first_key"], f["second_key"]} <= store.values.keys()
    assert available_ready(store) == ([], [])
    marked = {key: store.values[key].body for key in (f["first_key"], f["second_key"])}
    for payload in marked.values():
        marker = json.loads(payload)
        assert marker["release_manifest_sha256"] == f["after_fixed"].manifest_sha256
        assert marker["readback"] == "verified"
    assert read_machine_current(store) == f["current"]
    verify_held(store, f["lease"])
    # The same result may be read again, but markers are create-once and the
    # already acknowledged ready work will not be rediscovered for reapply.
    store.put_keys.clear()
    store.get_keys.clear()
    assert (
        len(
            external.verify_and_seal(
                store,
                f["persisted"]["external"],
                handle=f["lease"],
                directory=tmp_path / "seal-idempotent",
                receipt_set=f["handoff"],
                same_run_readback=f["retained_readback"],
                same_run_mirror=f["mirror"],
            )
        )
        == 2
    )
    # Actually admitted publisher GET bytes for new objects and exact retained
    # immutable prior headers avoid an extra remote body read in this operation.
    assert not f["after"].keys() & set(store.get_keys)
    assert not _objects(f["after_fixed"].dataset_manifest(HEADER.name)).keys() & set(store.get_keys)
    assert not set(marked) & set(store.put_keys)
    assert {key: store.values[key].body for key in marked} == marked
    assert available_ready(store) == ([], [])
    release_lease(store, f["lease"])


@pytest.mark.parametrize("applied_cold_daily", ["native-machine-seal"], indirect=True)
@pytest.mark.parametrize(
    "fault",
    [
        "selected-digest",
        "selected-missing",
        "selected-omitted-one",
        "selected-omitted-all",
        "bundle-omitted",
        "bundle-empty",
        "headers-digest",
        "raw-digest",
        "missing-original",
        "corrupt-original",
        "lease",
    ],
)
def test_native_seal_never_marks_failed_original_or_header_proof(published_native, tmp_path, fault):
    f = published_native
    store = f["store"]
    state = json.loads(json.dumps(f["persisted"]["external"]))
    handoff = f["handoff"]
    missing = next(iter(f["new_keys"]))
    if fault == "selected-digest":
        rid = next(iter(state["selected_digests"]))
        state["selected_digests"][rid] = "0" * 64
    elif fault == "selected-missing":
        state["selected_digests"]["b43dbe50-d396-44f8-be41-cd75ccc0c999"] = "0" * 64
    elif fault == "selected-omitted-one":
        state["selected_digests"].pop(next(iter(state["selected_digests"])))
    elif fault == "selected-omitted-all":
        # A previously published marker still claims actual raw receipts, but
        # its selected proof is incomplete and the original object is gone.
        # Neither the full header digest nor typed readback can authorize ACK.
        state["selected_digests"].clear()
        store.values.pop(missing)
    elif fault in {"bundle-omitted", "bundle-empty"}:
        bundles = state["plans"][0]["bundle_receipts"]
        bundle = next(iter(bundles))
        if fault == "bundle-omitted":
            bundles.pop(bundle)
        else:
            bundles[bundle] = {}
    elif fault == "headers-digest":
        handoff = handoff.model_copy(update={"header_sha256": "0" * 64})
    elif fault == "raw-digest":
        handoff = handoff.model_copy(update={"raw_manifest_sha256": "0" * 64})
    elif fault == "missing-original":
        store.values.pop(missing)
    elif fault == "corrupt-original":
        item = store.values[missing]
        store.values[missing] = replace(item, body=item.body[:-1] + bytes([item.body[-1] ^ 1]))
    elif fault == "lease":
        release_lease(store, f["lease"])
    if fault in {"selected-omitted-one", "selected-omitted-all", "bundle-omitted", "bundle-empty"}:
        with pytest.raises(LakePublishError, match="marker receipts differ"):
            _seal(f, tmp_path / "seal-rejected", state=state, handoff=handoff)
    else:
        with pytest.raises((ValueError, LakePublishError, KeyError, LeaseError)):
            _seal(f, tmp_path / "seal-rejected", state=state, handoff=handoff)
    assert not {f["first_key"], f["second_key"]} & store.values.keys()
    assert not f["before"].keys() & set(store.get_keys)
    assert not any(key.startswith("lake/") for key in store.put_keys)
    assert read_machine_current(store) == f["current"]
    if fault not in {"missing-original", "corrupt-original"}:
        assert not f["after"].keys() & set(store.get_keys)


@pytest.mark.parametrize("applied_cold_daily", ["native-machine-seal"], indirect=True)
def test_native_post_cas_failed_ack_recovers_pending_only_from_fresh_compact_pair(
    published_native, tmp_path, monkeypatch
):
    f = published_native
    store = f["store"]
    put = external.put_private

    def fail_before_put(store, key, *args, **kwargs):
        if key == f["second_key"]:
            raise LakePublishError("fixture ACK failed before PUT")
        return put(store, key, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(external, "put_private", fail_before_put)
        with pytest.raises(LakePublishError, match="ACK failed before PUT"):
            _seal(f, tmp_path / "first-attempt-readback")
    first_bytes = store.values[f["first_key"]].body
    assert f["second_key"] not in store.values
    assert available_ready(store) == ([f["second_ref"]], [])
    assert read_machine_current(store) == f["current"]

    # A replacement runner uses only the verified current compact pair, its
    # own new private mirror/proof and remaining actual ready reference. It
    # must not need the previous mutable Market, mirror or applied.json.
    fresh_dir, fresh_mirror = tmp_path / "fresh-operation", tmp_path / "fresh-operation-mirror"
    fresh_dir.mkdir()
    with pull_current_machine(
        store, f["source"], directory=fresh_dir, daily_preflight=True
    ) as pulled:
        store.get_keys.clear()
        with lake_session() as session:
            loaded = snapshot_write_cli.hydrate_release(
                session,
                LakeObjectCache(root=fresh_mirror, source=f["source"]),
                store=pulled.market,
                release=pulled.release,
                bucket=None,
                mode="daily",
            )
        assert RAW.name not in loaded.rows
        assert not f["after"].keys() & set(store.get_keys)
        pending, failed = available_ready(store)
        assert not failed
        (fresh_dir / "plan.json").write_text(
            json.dumps(
                {
                    "handoffs": [],
                    "edinet_input": f["persisted"]["edinet_input"],
                    "external": pending,
                }
            )
        )
        sources.apply(
            store,
            fresh_dir,
            market=pulled.market,
            asof=f["as_of"],
            mirror=fresh_mirror,
            receipt_source=f["source"],
        )
        report = json.loads((fresh_dir / "applied.json").read_bytes())
        [applied] = report["external"]["plans"]
        assert applied["reference"] == f["second_ref"]
        assert applied["source_responses_added"] == applied["rows_added"] == 0
        assert report["external"]["failed"] == []
        handoff = ReceiptSetHandoff.model_validate(report["receipt_set"])
        assert handoff.raw_manifest_sha256 == f["after_fixed"].dataset_manifest_sha256[RAW.name]
        assert handoff.header_sha256 == f["handoff"].header_sha256
        store.get_keys.clear()
        store.put_keys.clear()
        _publish(
            f,
            market=pulled.market,
            runs=pulled.runs,
            mirror=fresh_mirror,
            base=pulled.current,
            report=report,
            economic=fresh_dir / "economic.sqlite",
        )
        current = read_machine_current(store)
        with pull_current_machine(store, f["source"], directory=fresh_dir) as new_pair:
            assert new_pair.current == current
            assert new_pair.release.dataset_manifest(RAW.name) == f["after_fixed"].dataset_manifest(
                RAW.name
            )
            assert new_pair.release.dataset_manifest(HEADER.name) == f[
                "after_fixed"
            ].dataset_manifest(HEADER.name)
        assert not f["after"].keys() & set(store.put_keys)
        assert not f["after"].keys() & set(store.get_keys)

        # Acknowledgement response loss after create-only PUT is a distinct
        # failure: the exact marker must stay and suppress the pending ready.
        def lose_after_put(store, key, *args, **kwargs):
            put(store, key, *args, **kwargs)
            if key == f["second_key"]:
                raise LakePublishError("fixture ACK response lost after PUT")

        store.get_keys.clear()
        store.put_keys.clear()
        with monkeypatch.context() as patch:
            patch.setattr(external, "put_private", lose_after_put)
            with pytest.raises(LakePublishError, match="response lost after PUT"):
                external.verify_and_seal(
                    store,
                    report["external"],
                    handle=f["lease"],
                    directory=fresh_dir / "seal-retry",
                    receipt_set=handoff,
                )
        assert store.get_keys.count(next(iter(f["new_keys"]))) == 1
        assert not f["before"].keys() & set(store.get_keys)
        assert store.put_keys.count(f["second_key"]) == 1
        assert store.values[f["first_key"]].body == first_bytes
        assert f["first_key"] not in store.put_keys
        assert available_ready(store) == ([], [])
        second_bytes = store.values[f["second_key"]].body
        assert (
            json.loads(second_bytes)["release_manifest_sha256"] == current.pointer.manifest_sha256
        )
        store.put_keys.clear()
        assert (
            len(
                external.verify_and_seal(
                    store,
                    report["external"],
                    handle=f["lease"],
                    directory=fresh_dir / "seal-idempotent",
                    receipt_set=handoff,
                )
            )
            == 1
        )
        assert f["second_key"] not in store.put_keys
        assert store.values[f["second_key"]].body == second_bytes
        assert store.values[f["first_key"]].body == first_bytes
    assert read_machine_current(store) == current
    assert available_ready(store) == ([], [])
    verify_held(store, f["lease"])
    release_lease(store, f["lease"])


@pytest.mark.parametrize("applied_cold_daily", ["native-machine-seal"], indirect=True)
@pytest.mark.parametrize("fault", ["pointer-bytes", "lease-lost"])
def test_native_seal_reconfirms_exact_pair_and_lease_after_actual_readback(
    published_native,
    tmp_path,
    monkeypatch,
    fault,
):
    f = published_native
    store = f["store"]
    verify = external.external_assessment_verify_release_history

    def interfere_after_typed_readback(*args, **kwargs):
        verify(*args, **kwargs)
        if fault == "pointer-bytes":
            # Even a new pointer document with the same logical pair cannot
            # be treated as the conditional generation admitted for this seal.
            key = current_release_pointer_key()
            store.store_object(key, store.values[key].body + b"\n")
        else:
            release_lease(store, f["lease"])

    monkeypatch.setattr(
        external, "external_assessment_verify_release_history", interfere_after_typed_readback
    )
    with pytest.raises(LakePublishError if fault == "pointer-bytes" else LeaseError):
        _seal(f, tmp_path / "seal-moved")
    assert store.get_keys.count(next(iter(f["new_keys"]))) == 1
    assert not f["before"].keys() & set(store.get_keys)
    assert not {f["first_key"], f["second_key"]} & store.values.keys()
    assert available_ready(store) == (f["references"], [])

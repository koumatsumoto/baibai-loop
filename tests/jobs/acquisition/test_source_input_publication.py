import json
from datetime import date, timedelta

import pytest
from tests.helpers.r2_store import MemoryR2Store

from baibai_jobs.acquisition.source_inputs import input_key, load_input, publish_input

DAY = date(2026, 9, 18)


@pytest.mark.parametrize(
    "group", ["tradingview", "jquants-market", "jquants-financial", "edinet-list", "fred_csv"]
)
def test_non_economic_groups_do_not_create_a_planning_input(tmp_path, group):
    remote = MemoryR2Store()
    with pytest.raises(ValueError, match="unsupported source input group"):
        publish_input(
            remote,
            group=group,
            economic=tmp_path / "unused",
            asof=DAY,
            identity="test",
            generations={"economic_etag": "fixed"},
        )
    assert not remote.put_keys


def test_read_scoped_input_from_same_group_previous_stage(tmp_path, monkeypatch):
    from baibai_engine.storage.objects.r2 import LakePublishError

    remote = MemoryR2Store()
    monkeypatch.setattr(
        "baibai_jobs.acquisition.source_inputs.export_economic_receipts",
        lambda _source, target, **_kwargs: target.write_bytes(b"fixed content"),
    )
    publish_input(
        remote,
        group="economic-fred_csv",
        economic=tmp_path / "economic",
        asof=DAY,
        identity="first",
        generations={"version": "one"},
    )
    first = "coordination/source-inputs/economic-fred_csv-first/handoff.json"
    value = json.loads(remote.values[first].body)
    value["result"]["canonical_generations"] = {"version": "two"}
    second = "coordination/source-inputs/economic-fred_csv-second/handoff.json"
    remote.store_object(second, json.dumps(value).encode())
    remote.store_object(
        input_key("economic-fred_csv"),
        json.dumps(
            {"stage_id": "economic-fred_csv-second", "canonical_generations": {"version": "two"}}
        ).encode(),
    )
    result = load_input(remote, "economic-fred_csv", tmp_path / "db", tmp_path / "read")
    assert result["canonical_generations"] == {"version": "two"}
    assert (tmp_path / "db").read_bytes() == b"fixed content"
    value["receipt_key"] = value["receipt_key"].replace("economic-fred_csv-", "other-")
    remote.store_object(second, json.dumps(value).encode())
    with pytest.raises(LakePublishError, match="identity differs"):
        load_input(remote, "economic-fred_csv", tmp_path / "db2", tmp_path / "read2")


def test_unchanged_input_reuses_receipt_and_refreshes_generation(tmp_path, monkeypatch):
    remote = MemoryR2Store()
    monkeypatch.setattr(
        "baibai_jobs.acquisition.source_inputs.export_economic_receipts",
        lambda _source, target, **_kwargs: target.write_bytes(b"identical database"),
    )
    args = dict(group="economic-fred_csv", economic=tmp_path / "economic", asof=DAY)
    for identity in ("first", "second", "third"):
        result = publish_input(remote, **args, identity=identity, generations={"version": identity})
        assert result == f"economic-fred_csv-{identity}"
    receipts = [key for key in remote.values if key.endswith(".sqlite")]
    assert len(receipts) == 1
    pointer = json.loads(remote.values[input_key("economic-fred_csv")].body)
    assert pointer["stage_id"] == "economic-fred_csv-third"
    result = load_input(remote, "economic-fred_csv", tmp_path / "db", tmp_path / "retrieved")
    assert result["canonical_generations"] == {"version": "third"}
    assert (tmp_path / "db").read_bytes() == b"identical database"


def test_changed_input_creates_new_receipt(tmp_path, monkeypatch):
    remote = MemoryR2Store()
    source = tmp_path / "input-data"
    monkeypatch.setattr(
        "baibai_jobs.acquisition.source_inputs.export_economic_receipts",
        lambda _source, target, **_kwargs: target.write_bytes(source.read_bytes()),
    )
    args = dict(group="economic-fred_csv", economic=tmp_path / "economic", asof=DAY)
    for identity in ("first", "second"):
        source.write_bytes(identity.encode())
        result = publish_input(remote, **args, identity=identity, generations={"version": identity})
        assert result == f"economic-fred_csv-{identity}"
    assert len([key for key in remote.values if key.endswith(".sqlite")]) == 2
    load_input(remote, "economic-fred_csv", tmp_path / "db", tmp_path / "retrieved")
    assert (tmp_path / "db").read_bytes() == b"second"


def test_missing_previous_blob_is_recreated_under_new_stage(tmp_path, monkeypatch):
    remote = MemoryR2Store()
    monkeypatch.setattr(
        "baibai_jobs.acquisition.source_inputs.export_economic_receipts",
        lambda _source, target, **_kwargs: target.write_bytes(b"same"),
    )
    args = dict(group="economic-fred_csv", economic=tmp_path / "economic", asof=DAY)
    publish_input(remote, **args, identity="first", generations={"version": "one"})
    old_key = next(key for key in remote.values if key.endswith(".sqlite"))
    del remote.values[old_key]
    result = publish_input(remote, **args, identity="second", generations={"version": "two"})
    assert result == "economic-fred_csv-second"
    assert old_key not in remote.values
    assert any("fred_csv-second/" in key for key in remote.values if key.endswith(".sqlite"))
    load_input(remote, "economic-fred_csv", tmp_path / "db", tmp_path / "retrieved")
    assert (tmp_path / "db").read_bytes() == b"same"


def test_reused_input_refuses_a_receipt_from_another_group(tmp_path, monkeypatch):
    from baibai_engine.storage.objects.r2 import LakePublishError

    remote = MemoryR2Store()
    monkeypatch.setattr(
        "baibai_jobs.acquisition.source_inputs.export_economic_receipts",
        lambda _source, target, **_kwargs: target.write_bytes(b"same"),
    )
    args = dict(group="economic-fred_csv", economic=tmp_path / "economic", asof=DAY)
    for identity in ("first", "second"):
        publish_input(remote, **args, identity=identity, generations={"version": identity})
    manifest_key = "coordination/source-inputs/economic-fred_csv-second/handoff.json"
    manifest = json.loads(remote.values[manifest_key].body)
    manifest["receipt_key"] = manifest["receipt_key"].replace("economic-fred_csv-", "other-")
    remote.store_object(manifest_key, json.dumps(manifest).encode())
    with pytest.raises(LakePublishError, match="identity differs"):
        load_input(remote, "economic-fred_csv", tmp_path / "db", tmp_path / "retrieved")
    assert not (tmp_path / "db").exists()


def test_invalid_previous_blob_is_not_reused(tmp_path, monkeypatch):
    remote = MemoryR2Store()
    monkeypatch.setattr(
        "baibai_jobs.acquisition.source_inputs.export_economic_receipts",
        lambda _source, target, **_kwargs: target.write_bytes(b"same"),
    )
    args = dict(group="economic-fred_csv", economic=tmp_path / "economic", asof=DAY)
    publish_input(remote, **args, identity="first", generations={"version": "one"})
    old_key = next(key for key in remote.values if key.endswith(".sqlite"))
    remote.values[old_key].metadata["sha256"] = "bad"
    result = publish_input(remote, **args, identity="second", generations={"version": "two"})
    assert result == "economic-fred_csv-second"
    load_input(remote, "economic-fred_csv", tmp_path / "db", tmp_path / "retrieved")
    assert (tmp_path / "db").read_bytes() == b"same"
    assert any("fred_csv-second/" in key for key in remote.values if key.endswith(".sqlite"))


@pytest.mark.parametrize("change", ["retry", "day", "generation", "body", "wrong_size_type"])
def test_economic_stage_reuse_needs_the_same_binding_and_exact_current_manifest(
    tmp_path, monkeypatch, change
):
    from baibai_engine.storage.objects.r2 import LakePublishError

    group = "economic-fred_csv"
    remote = MemoryR2Store()
    source = tmp_path / "receipt"
    source.write_bytes(b"current scope")
    monkeypatch.setattr(
        "baibai_jobs.acquisition.source_inputs.export_economic_receipts",
        lambda path, target, **_: target.write_bytes(path.read_bytes()),
    )
    args = dict(
        group=group,
        economic=source,
        asof=DAY,
        generations={"economic_etag": "one"},
    )
    first = publish_input(remote, **args, identity="first")
    if change == "day":
        args["asof"] += timedelta(days=1)
    elif change == "generation":
        args["generations"] = {"economic_etag": "two"}
    elif change == "body":
        source.write_bytes(b"changed scope")
    elif change == "wrong_size_type":
        key = f"coordination/source-inputs/{first}/handoff.json"
        manifest = json.loads(remote.values[key].body)
        manifest["receipt_bytes"] = float(manifest["receipt_bytes"])
        remote.store_object(key, json.dumps(manifest).encode())
    remote.put_keys.clear()
    chosen = publish_input(remote, **args, identity="second")
    assert chosen == (first if change == "retry" else group + "-second")
    assert len(remote.put_keys) == (0 if change == "retry" else 3 if change == "body" else 2)
    if chosen != first:
        with pytest.raises(LakePublishError, match="stage changed"):
            load_input(remote, group, None, tmp_path / "stale", expected_stage=first)
    dest = tmp_path / "input.sqlite"
    meta = load_input(remote, group, dest, tmp_path / "read", expected_stage=chosen)
    assert dest.read_bytes() == source.read_bytes()
    assert meta["canonical_generations"] == args["generations"]
    assert meta["asof"] == args["asof"].isoformat()

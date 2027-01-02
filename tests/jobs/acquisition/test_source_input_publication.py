import json
from datetime import date, timedelta

import pytest
from tests.helpers.native_handoff import publish_fixture_input
from tests.helpers.r2_store import MemoryR2Store

from baibai_jobs.acquisition.source_inputs import (
    GuardedInputStore,
    input_key,
    load_input,
    publish_input,
)

DAY = date(2026, 9, 18)


@pytest.mark.parametrize(
    "group", ["tradingview", "jquants-market", "jquants-financial", "edinet-list", "fred_csv"]
)
def test_non_economic_groups_do_not_create_a_planning_input(tmp_path, group):
    remote = MemoryR2Store()
    with pytest.raises(ValueError, match="unsupported source input group"):
        publish_input(
            GuardedInputStore(remote, lambda: None),
            group=group,
            economic=tmp_path / "unused",
            asof=DAY,
            identity="test",
            generations={"economic_etag": "fixed"},
            economic_readback=tmp_path / "readback",
        )
    assert not remote.put_keys


@pytest.mark.parametrize(
    "invalid", ["raw_store", "missing_readback", "generation_shape", "empty_etag", "nonstring_etag"]
)
def test_economic_input_publication_rejects_invalid_owner_before_io(tmp_path, invalid):
    remote = MemoryR2Store()
    store = remote if invalid == "raw_store" else GuardedInputStore(remote, lambda: None)
    generations = {
        "generation_shape": {"version": "one"},
        "empty_etag": {"economic_etag": ""},
        "nonstring_etag": {"economic_etag": 1},
    }.get(invalid, {"economic_etag": "one"})
    with pytest.raises(ValueError, match=r"publication owner|input generation"):
        publish_input(
            store,
            group="economic-fred_csv",
            economic=tmp_path / "unused",
            asof=DAY,
            identity="test",
            generations=generations,
            economic_readback=None if invalid == "missing_readback" else tmp_path / "readback",
        )
    assert not remote.put_keys
    assert not remote.get_keys
    assert not remote.head_keys


def test_read_scoped_input_from_same_group_previous_stage(tmp_path, monkeypatch):
    from baibai_engine.storage.objects.r2 import LakePublishError

    remote = MemoryR2Store()
    monkeypatch.setattr(
        "baibai_jobs.acquisition.source_inputs.export_economic_receipts",
        lambda _source, target, **_kwargs: target.write_bytes(b"fixed content"),
    )
    publish_fixture_input(
        remote,
        group="economic-fred_csv",
        economic=tmp_path / "economic",
        asof=DAY,
        identity="first",
        generations={"economic_etag": "one"},
    )
    first = "coordination/source-inputs/economic-fred_csv-first/handoff.json"
    value = json.loads(remote.values[first].body)
    value["result"]["canonical_generations"] = {"economic_etag": "two"}
    second = "coordination/source-inputs/economic-fred_csv-second/handoff.json"
    remote.store_object(second, json.dumps(value).encode())
    remote.store_object(
        input_key("economic-fred_csv"),
        json.dumps(
            {
                "stage_id": "economic-fred_csv-second",
                "canonical_generations": {"economic_etag": "two"},
            }
        ).encode(),
    )
    result = load_input(remote, "economic-fred_csv", tmp_path / "db", tmp_path / "read")
    assert result["canonical_generations"] == {"economic_etag": "two"}
    assert (tmp_path / "db").read_bytes() == b"fixed content"
    value["receipt_key"] = value["receipt_key"].replace("economic-fred_csv-", "other-")
    remote.store_object(second, json.dumps(value).encode())
    with pytest.raises(LakePublishError, match="identity differs"):
        load_input(remote, "economic-fred_csv", tmp_path / "db2", tmp_path / "read2")
    assert not (tmp_path / "db2").exists()


def test_missing_previous_blob_is_recreated_under_new_stage(tmp_path, monkeypatch):
    remote = MemoryR2Store()
    monkeypatch.setattr(
        "baibai_jobs.acquisition.source_inputs.export_economic_receipts",
        lambda _source, target, **_kwargs: target.write_bytes(b"same"),
    )
    args = dict(group="economic-fred_csv", economic=tmp_path / "economic", asof=DAY)
    publish_fixture_input(remote, **args, identity="first", generations={"economic_etag": "one"})
    old_key = next(key for key in remote.values if key.endswith(".sqlite"))
    del remote.values[old_key]
    result = publish_fixture_input(
        remote, **args, identity="second", generations={"economic_etag": "two"}
    )
    assert result == "economic-fred_csv-second"
    assert old_key not in remote.values
    assert any("fred_csv-second/" in key for key in remote.values if key.endswith(".sqlite"))
    load_input(remote, "economic-fred_csv", tmp_path / "db", tmp_path / "retrieved")
    assert (tmp_path / "db").read_bytes() == b"same"


def test_invalid_previous_blob_is_not_reused_or_deleted(tmp_path, monkeypatch):
    from baibai_engine.storage.objects.r2 import LakePublishError

    remote = MemoryR2Store()
    monkeypatch.setattr(
        "baibai_jobs.acquisition.source_inputs.export_economic_receipts",
        lambda _source, target, **_kwargs: target.write_bytes(b"same"),
    )
    args = dict(group="economic-fred_csv", economic=tmp_path / "economic", asof=DAY)
    publish_fixture_input(remote, **args, identity="first", generations={"economic_etag": "one"})
    old_key = next(key for key in remote.values if key.endswith(".sqlite"))
    remote.values[old_key].metadata["sha256"] = "bad"
    with pytest.raises(LakePublishError, match="cleanup member changed"):
        publish_fixture_input(
            remote, **args, identity="second", generations={"economic_etag": "two"}
        )
    assert old_key in remote.values
    assert old_key not in remote.delete_keys
    meta = load_input(
        remote,
        "economic-fred_csv",
        tmp_path / "db",
        tmp_path / "retrieved",
        expected_stage="economic-fred_csv-second",
    )
    assert meta["canonical_generations"] == {"economic_etag": "two"}
    assert (tmp_path / "db").read_bytes() == b"same"


@pytest.mark.parametrize("change", ["retry", "day", "generation", "body", "wrong_size_type"])
def test_economic_stage_reuse_keeps_original_binding_until_projection_changes(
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
    first = publish_fixture_input(remote, **args, identity="first")
    old_pointer = remote.values[input_key(group)]
    manifest_key = f"coordination/source-inputs/{first}/handoff.json"
    old_body = json.loads(remote.values[manifest_key].body)["receipt_key"]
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
    chosen = publish_fixture_input(remote, **args, identity="second")
    reused = change in {"retry", "day", "generation"}
    assert chosen == (first if reused else group + "-second")
    assert len(remote.put_keys) == (0 if reused else 3 if change == "body" else 2)
    if reused:
        assert remote.values[input_key(group)] is old_pointer
        assert not remote.delete_keys
    else:
        with pytest.raises(LakePublishError, match="stage changed"):
            load_input(remote, group, None, tmp_path / "stale", expected_stage=first)
        if change == "body":
            assert set(remote.delete_keys) == {old_body, manifest_key}
            assert old_body not in remote.values
            assert manifest_key not in remote.values
        else:
            # An invalid predecessor cannot authorize retirement.
            assert not remote.delete_keys
    dest = tmp_path / "input.sqlite"
    meta = load_input(remote, group, dest, tmp_path / "read", expected_stage=chosen)
    assert dest.read_bytes() == source.read_bytes()
    assert meta["canonical_generations"] == (
        {"economic_etag": "one"} if reused else args["generations"]
    )
    assert meta["asof"] == (DAY if reused else args["asof"]).isoformat()

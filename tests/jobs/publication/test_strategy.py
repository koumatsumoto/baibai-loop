"""Synthetic Strategy publication uses the existing private JSON CAS owner."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import Mock

import pytest
from tests.helpers.r2_store import CheckedMemoryR2Store

from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError
from baibai_engine.strategy_lab.artifact import (
    artifact_bytes,
    build_strategy_artifact,
    decode_artifact,
    decode_strategy_view,
)
from baibai_engine.strategy_lab.definition import StrategyMap, current_strategy_map
from baibai_jobs.publication.strategy import STRATEGY_VIEW_KEY, main, publish_artifact

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _map_only(revision=None):
    current = current_strategy_map()
    if revision:
        current = StrategyMap(revision=revision, objective=current.objective, stages=current.stages)
    return build_strategy_artifact(current, None, None)


def test_archive_and_current_are_distinct_and_retry_does_not_replace_either():
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    artifact = _map_only()
    result = publish_artifact(
        artifact_bytes(artifact),
        expected_generation="absent",
        private=private,
        serving=serving,
        now=NOW,
    )
    assert result.changed
    assert result.archive_key == f"strategy/artifacts/{artifact.generation}.json"
    assert private.put_keys == [result.archive_key]
    assert serving.put_keys == [STRATEGY_VIEW_KEY]
    assert decode_artifact(private.values[result.archive_key].body) == artifact
    assert decode_strategy_view(result.serving.payload).published_at == NOW
    assert b'"source_input"' not in result.serving.payload
    retry = publish_artifact(
        artifact_bytes(artifact),
        expected_generation="absent",
        private=private,
        serving=serving,
        now=NOW + timedelta(days=1),
    )
    assert not retry.changed
    assert retry.serving == result.serving
    assert private.put_keys == [result.archive_key]
    assert serving.put_keys == [STRATEGY_VIEW_KEY]


def test_new_generation_requires_the_expected_current_and_preserves_prior_artifact():
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    before, after = _map_only(), _map_only("synthetic-v2")
    first = publish_artifact(
        artifact_bytes(before),
        expected_generation="absent",
        private=private,
        serving=serving,
        now=NOW,
    )
    with pytest.raises(LakeCASConflict, match="current generation differs"):
        publish_artifact(
            artifact_bytes(after),
            expected_generation="absent",
            private=private,
            serving=serving,
            now=NOW,
        )
    assert private.put_keys == [first.archive_key]
    assert serving.put_keys == [STRATEGY_VIEW_KEY]
    result = publish_artifact(
        artifact_bytes(after),
        expected_generation=before.generation,
        private=private,
        serving=serving,
        now=NOW,
    )
    assert result.changed
    assert private.values[first.archive_key].body == artifact_bytes(before)
    assert private.values[result.archive_key].body == artifact_bytes(after)
    assert decode_strategy_view(result.serving.payload).generation == after.generation


def test_conflicting_archive_is_not_overwritten_and_current_stays_absent():
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    artifact = _map_only()
    key = f"strategy/artifacts/{artifact.generation}.json"
    private.store_object(key, b'{"synthetic":"different"}')
    with pytest.raises(LakePublishError, match="artifact readback differs"):
        publish_artifact(
            artifact_bytes(artifact),
            expected_generation="absent",
            private=private,
            serving=serving,
            now=NOW,
        )
    assert not private.put_keys
    assert not serving.put_keys


def test_current_cas_conflict_does_not_retry_or_discard_the_private_artifact(monkeypatch):
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    artifact = _map_only()
    original = serving.put_file

    def lose_cas(key, path, **kwargs):
        serving.store_object(key, b'{"synthetic":"concurrent writer"}')
        return original(key, path, **kwargs)

    monkeypatch.setattr(serving, "put_file", lose_cas)
    with pytest.raises(LakeCASConflict):
        publish_artifact(
            artifact_bytes(artifact),
            expected_generation="absent",
            private=private,
            serving=serving,
            now=NOW,
        )
    assert serving.put_keys == [STRATEGY_VIEW_KEY]
    assert private.values[f"strategy/artifacts/{artifact.generation}.json"].body == artifact_bytes(
        artifact
    )


def test_cli_private_receipt_and_no_payload_in_output(tmp_path, monkeypatch, capsys):
    from baibai_jobs.publication import strategy

    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    artifact = _map_only()
    payload = artifact_bytes(artifact)
    path = tmp_path / "artifact.json"
    path.write_bytes(payload)
    path.chmod(0o600)
    args = [
        "--artifact",
        str(path),
        "--artifact-sha256",
        sha256(payload).hexdigest(),
        "--expected-generation",
        "absent",
        "--receipt-dir",
        str(tmp_path / "receipt"),
    ]
    source = Mock(
        side_effect=lambda *, bucket, verify_put_with_head: {
            "baibai-stores": private,
            "baibai-serving": serving,
        }[bucket]
    )
    monkeypatch.setattr(strategy, "Boto3R2Store", source)
    assert main(args) == 0
    output = capsys.readouterr()
    assert artifact.generation not in output.out + output.err
    assert output.out == "strategy publication verified; private receipt saved\n"
    receipt_dir = tmp_path / "receipt"
    assert receipt_dir.stat().st_mode & 0o777 == 0o700
    assert (receipt_dir / "view.json").stat().st_mode & 0o777 == 0o600
    assert (receipt_dir / "receipt.json").stat().st_mode & 0o777 == 0o600
    assert (receipt_dir / "view.json").read_bytes() == serving.values[STRATEGY_VIEW_KEY].body
    assert main(args) == 1  # Never reuse a previous receipt destination.
    assert source.call_count == 2
    assert [call.kwargs["verify_put_with_head"] for call in source.call_args_list] == [False, False]
    assert serving.put_keys == [STRATEGY_VIEW_KEY]


def test_invalid_serialized_artifact_is_rejected_before_any_store_access():
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    artifact = _map_only()
    altered = artifact_bytes(artifact.model_copy(update={"objective": "Not the fixed artifact"}))
    with pytest.raises(ValueError, match="generation differs"):
        publish_artifact(
            altered, expected_generation="absent", private=private, serving=serving, now=NOW
        )
    assert not private.get_keys
    assert not private.head_keys
    assert not private.put_keys
    assert not serving.get_keys
    assert not serving.head_keys
    assert not serving.put_keys

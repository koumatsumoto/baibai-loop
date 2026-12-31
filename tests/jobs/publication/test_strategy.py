"""Synthetic Strategy publication uses the existing private JSON CAS owner."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from tests.helpers.r2_store import CheckedMemoryR2Store

from baibai_engine.primitives.json import encode_json
from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError
from baibai_engine.strategy_lab.artifact import (
    artifact_bytes,
    build_strategy_artifact,
    decode_artifact,
    decode_strategy_view,
    publish_strategy_view,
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
        expected_current_wire_sha256="absent",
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
        expected_current_wire_sha256="absent",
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
        expected_current_wire_sha256="absent",
        private=private,
        serving=serving,
        now=NOW,
    )
    with pytest.raises(LakeCASConflict, match="current wire SHA differs"):
        publish_artifact(
            artifact_bytes(after),
            expected_current_wire_sha256="absent",
            private=private,
            serving=serving,
            now=NOW,
        )
    assert private.put_keys == [first.archive_key]
    assert serving.put_keys == [STRATEGY_VIEW_KEY]
    result = publish_artifact(
        artifact_bytes(after),
        expected_current_wire_sha256=sha256(first.serving.payload).hexdigest(),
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
            expected_current_wire_sha256="absent",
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
            expected_current_wire_sha256="absent",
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
        "--expected-current-wire-sha256",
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
            altered,
            expected_current_wire_sha256="absent",
            private=private,
            serving=serving,
            now=NOW,
        )
    assert not private.get_keys
    assert not private.head_keys
    assert not private.put_keys
    assert not serving.get_keys
    assert not serving.head_keys
    assert not serving.put_keys


def _previous_v7_wire(artifact):
    # Synthetic original schema bytes, not an old live decoder or a migration registry.
    content = artifact.model_dump(
        mode="json",
        exclude={
            "generation",
            "source_input",
            "discovery_input",
            "price_observation_input",
        },
    )
    content["schema_version"] = 7
    if content["market_observation"] is not None:
        content["market_observation"].pop("us_real_consumption")
        content["market_observation"]["series"] = content["market_observation"]["series"][:3]
    generation = sha256(encode_json(content).encode()).hexdigest()
    return (
        generation,
        encode_json(
            {
                **content,
                "generation": generation,
                "source_input": None,
                "discovery_input": None,
                "price_observation_input": None,
            }
        ).encode(),
        encode_json(
            {**content, "generation": generation, "published_at": NOW.isoformat()}
        ).encode(),
    )


def test_exact_previous_wire_pin_replaces_v7_without_a_legacy_decoder():
    from baibai_engine.strategy_lab.market_observation import MarketObservation

    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    observation = MarketObservation.model_validate(
        {
            "as_of": NOW.date(),
            "economic_sha256": "a" * 64,
            "series": [
                {
                    "series_id": "jp.real_consumption",
                    "unit": "index",
                    "points": [
                        {"observed_at": f"2025-{month:02d}-01", "value": value, "received_at": NOW}
                        for month, value in enumerate((100, 100, 100, 99, 99, 99), start=6)
                    ],
                },
                {"series_id": "jp.policy_rate", "unit": "percent", "points": []},
                {"series_id": "jp.10y", "unit": "percent", "points": []},
                {"series_id": "jp.consumer_confidence", "unit": "pt", "points": []},
                {"series_id": "jp.real_wage_index", "unit": "index", "points": []},
                {"series_id": "jp.unemployment", "unit": "percent", "points": []},
                {"series_id": "us.fed_funds.lower", "unit": "percent", "points": []},
                {"series_id": "us.fed_funds.upper", "unit": "percent", "points": []},
                {"series_id": "us.10y", "unit": "percent", "points": []},
                {"series_id": "credit.us_hy_oas", "unit": "percent", "points": []},
                {"series_id": "credit.us_ccc_oas", "unit": "percent", "points": []},
                {"series_id": "usd_jpy", "unit": "jpy-per-usd", "points": []},
            ],
            "household_consumption": {
                "household": {
                    "series_id": "estat-dashboard-cti-household-real-2025",
                    "unit": "index",
                    "points": [
                        {"observed_at": f"2025-{month:02d}-01", "value": value, "received_at": NOW}
                        for month, value in enumerate((100, 100, 100, 98, 98, 98), start=6)
                    ],
                },
                "common_base_month": "2025-06-01",
                "recent_change": {
                    "period_start": "2025-09-01",
                    "period_end": "2025-11-01",
                    "activity_pct": 100 * (297 / 300 - 1),
                    "household_pct": 100 * (294 / 300 - 1),
                },
            },
            "housing_starts": {
                "unit": "dwellings",
                "latest": {
                    "months": [
                        {"observed_at": f"2025-{month:02d}-01", "value": value, "received_at": NOW}
                        for month, value in [(9, 30), (10, 50), (11, 40)]
                    ],
                    "total_dwellings": 120,
                },
                "previous_year": {
                    "months": [
                        {"observed_at": f"2024-{month:02d}-01", "value": value, "received_at": NOW}
                        for month, value in [(9, 50), (10, 60), (11, 30)]
                    ],
                    "total_dwellings": 140,
                },
                "year_on_year_pct": 100 * (120 / 140 - 1),
            },
            "existing_housing_volume": None,
            "residential_price": {
                "unit": "nominal_index_2010_100",
                "latest": {"observed_at": "2025-04-01", "value": 110, "received_at": NOW},
                "previous_year": None,
                "year_on_year_pct": None,
            },
            "new_long_term_loan_rate": None,
            "us_real_consumption": None,
        }
    )
    artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=observation
    )
    prior_generation, old_artifact, old_view = _previous_v7_wire(artifact)
    old_key = f"strategy/artifacts/{prior_generation}.json"
    private.store_object(old_key, old_artifact)
    serving.store_object(STRATEGY_VIEW_KEY, old_view)
    with pytest.raises(ValidationError):
        decode_strategy_view(old_view)
    with pytest.raises(ValidationError):
        decode_artifact(old_artifact)
    # Even the verified old generation is not the complete wire SHA precondition.
    with pytest.raises(LakeCASConflict, match="wire SHA differs"):
        publish_artifact(
            artifact_bytes(artifact),
            expected_current_wire_sha256=prior_generation,
            private=private,
            serving=serving,
            now=NOW,
        )
    assert not private.put_keys
    assert not serving.put_keys
    result = publish_artifact(
        artifact_bytes(artifact),
        expected_current_wire_sha256=sha256(old_view).hexdigest(),
        private=private,
        serving=serving,
        now=NOW,
    )
    assert result.changed
    assert private.values[old_key].body == old_artifact
    assert decode_strategy_view(result.serving.payload).schema_version == 8
    assert decode_strategy_view(result.serving.payload).market_observation == observation
    retry = publish_artifact(
        artifact_bytes(artifact),
        expected_current_wire_sha256=sha256(old_view).hexdigest(),
        private=private,
        serving=serving,
        now=NOW + timedelta(days=1),
    )
    assert not retry.changed
    assert retry.serving == result.serving
    assert private.put_keys == [result.archive_key]
    assert serving.put_keys == [STRATEGY_VIEW_KEY]


def test_changed_previous_wire_stamp_is_not_the_pinned_predecessor():
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    artifact = _map_only()
    _, _, old_view = _previous_v7_wire(artifact)
    changed = old_view.replace(
        NOW.isoformat().encode(), (NOW + timedelta(days=1)).isoformat().encode()
    )
    assert changed != old_view
    serving.store_object(STRATEGY_VIEW_KEY, changed)
    with pytest.raises(LakeCASConflict, match="wire SHA differs"):
        publish_artifact(
            artifact_bytes(artifact),
            expected_current_wire_sha256=sha256(old_view).hexdigest(),
            private=private,
            serving=serving,
            now=NOW,
        )
    assert not private.put_keys
    assert not serving.put_keys


def test_unvalidated_same_generation_is_not_an_idempotent_publication():
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    artifact = _map_only()
    view = publish_strategy_view(artifact, now=NOW)
    bad = encode_json({**view.model_dump(mode="json"), "unexpected": True}).encode()
    serving.store_object(STRATEGY_VIEW_KEY, bad)
    with pytest.raises(LakeCASConflict, match="wire SHA differs"):
        publish_artifact(
            artifact_bytes(artifact),
            expected_current_wire_sha256="absent",
            private=private,
            serving=serving,
            now=NOW,
        )
    assert not private.put_keys
    assert not serving.put_keys
    # A deliberate exact-wire replacement can repair it; it never receives an idempotence pass.
    result = publish_artifact(
        artifact_bytes(artifact),
        expected_current_wire_sha256=sha256(bad).hexdigest(),
        private=private,
        serving=serving,
        now=NOW,
    )
    assert result.changed
    assert result.serving.payload == artifact_bytes(view)


def test_unreviewed_draft_cannot_reach_any_publication_store():
    from tests.engine.strategy_lab.test_discovery_method import fixed

    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    draft = build_strategy_artifact(current_strategy_map(), None, None, discovery_input=fixed())
    with pytest.raises(ValidationError, match="requires a review for each comparison"):
        publish_artifact(
            artifact_bytes(draft),
            expected_current_wire_sha256="absent",
            private=private,
            serving=serving,
            now=datetime(2026, 2, 1, tzinfo=UTC),
        )
    assert not private.get_keys
    assert not private.head_keys
    assert not private.put_keys
    assert not serving.get_keys
    assert not serving.head_keys
    assert not serving.put_keys

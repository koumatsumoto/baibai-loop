"""World documents use the existing canonical receipt owner, not a new writer."""

from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256

import pytest

from baibai_engine.data_collection.acquisition.policy import acquisition_groups, selected_sources
from baibai_engine.data_collection.catalog import load_sources
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.handoff import (
    accept_rechecks,
    validate_handoff,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.observations.world_economy.profile import WORLD_SOURCE_PROFILE
from baibai_engine.storage.json import write_json_atomic
from baibai_jobs.integration.native_source_merge import merge_stores, verify_stores


def test_world_is_an_explicit_document_group_not_a_daily_batch():
    catalog = load_sources()
    assert "world" not in acquisition_groups()
    source_ids = selected_sources("world")
    assert set(source_ids) == {source_id for _, source_id in WORLD_SOURCE_PROFILE}
    assert all(catalog[source_id].acquisition == "on_demand" for source_id in source_ids)
    with pytest.raises(ValueError, match="selected acquisition group"):
        selected_sources("world", "fred-dgs10")


def _receipt(source_id, payload):
    return SourceDocument(
        source_id=source_id,
        request_key="current",
        source_url="https://example.org/source",
        content_type="text/plain",
        fetched_at=datetime(2026, 12, 31, tzinfo=UTC),
        payload=payload,
        metadata={},
    )


def test_world_packet_uses_native_receipt_acceptance_and_preserves_other_sources(tmp_path):
    # Synthetic bytes here test handoff scope/identity only, not the L2 economic parser.
    source_id = "world_oecd_g20_gdp"
    packet = tmp_path / "packet"
    packet.mkdir()
    receipt_path = packet / "receipts.sqlite"
    canonical = tmp_path / "canonical.sqlite"
    with closing(initialize_database(receipt_path)) as connection, connection:
        assert store_document(connection, _receipt(source_id, b"native fixture"))
    with closing(initialize_database(canonical)) as connection, connection:
        assert store_document(connection, _receipt("unrelated", b"untouched fixture"))
    write_json_atomic(
        packet / "result.json",
        {"group": "world", "sources": [{"source_id": source_id, "status": "ok"}]},
    )
    validate_handoff(packet, "world", standalone=True)
    accepted = tmp_path / "accepted.sqlite"
    result = accept_rechecks(receipt_path, canonical, accepted)
    assert result["accepted_receipts"] == 1
    merge_stores(accepted, canonical)
    verify_stores(accepted, canonical)
    before = sha256(canonical.read_bytes()).hexdigest()
    again = tmp_path / "again.sqlite"
    result = accept_rechecks(receipt_path, canonical, again)
    assert result["accepted_receipts"] == 1  # Exact identities retained for readback.
    assert merge_stores(again, canonical).inserted == 0
    assert sha256(canonical.read_bytes()).hexdigest() == before
    with closing(initialize_database(canonical)) as connection:
        assert (
            connection.execute(
                "SELECT payload FROM economic_source_documents WHERE source_id='unrelated'"
            ).fetchone()[0]
            == b"untouched fixture"
        )
    with closing(initialize_database(receipt_path)) as connection, connection:
        assert store_document(connection, _receipt("unrelated", b"out of scope"))
    with pytest.raises(ValueError, match="another acquisition group's receipts"):
        validate_handoff(packet, "world", standalone=True)


def test_manual_world_input_is_fresh_native_scratch_not_canonical(tmp_path, monkeypatch, capsys):
    from baibai_jobs.integration import economic_handoff

    def no_r2(**kwargs):
        pytest.fail("world input or invalid stage must not construct R2")

    monkeypatch.setattr(economic_handoff, "Boto3R2Store", no_r2)
    assert economic_handoff.main(["plan", "--group", "world", "--asof", "2027-01-02"]) == 0
    assert capsys.readouterr().out.strip() == '[{"group": "world"}]'
    assert (
        economic_handoff.main(["plan", "--group", "world", "--asof", "2027-01-02", "--scheduled"])
        == 1
    )
    database = tmp_path / "source.sqlite"
    args = [
        "input",
        "--group",
        "world",
        "--directory",
        str(tmp_path / "input"),
        "--db",
        str(database),
    ]
    assert economic_handoff.main(args) == 0
    before = sha256(database.read_bytes()).hexdigest()
    assert economic_handoff.main(args) == 1
    assert sha256(database.read_bytes()).hexdigest() == before
    assert (
        economic_handoff.main(
            [
                "stage",
                "--group",
                "world",
                "--stage-id",
                "world-invalid",
                "--directory",
                str(tmp_path / "nonexistent"),
            ]
        )
        == 1
    )

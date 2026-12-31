"""明示MCP原本から通常native統合とL3引用まで。実HTTP/本番storeは使わない。"""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
from tests.helpers.native_handoff import integrate_economic
from tests.helpers.r2_store import MemoryR2Store
from tests.helpers.tradingview_market import CLOCK, capture

import baibai_jobs.acquisition.market_context as evidence
from baibai_engine.data_collection.providers.tradingview.market_models import MARKET_GROUP
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.investment_judgment.market_assessment.models import AssessmentInput
from baibai_engine.storage.sqlite.source_cache.schema import SQLITE_SCHEMA_VERSION, open_connection
from baibai_jobs.acquisition.economic_staging import save_handoff
from baibai_jobs.acquisition.receipts import available_handoffs, seal_integrated
from baibai_jobs.integration.native_source_merge import verify_stores


def packet(tmp_path, *, label="first", received=CLOCK):
    value = capture(receipt_id=label, received=received)
    path = tmp_path / f"{label}.json"
    path.write_text(value.model_dump_json(by_alias=True))
    directory = tmp_path / label
    report = evidence.prepare([path], directory)
    return value, directory, report


def test_prepare_and_read_are_local_and_match_assessment_input(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, "Boto3R2Store", lambda **kwargs: pytest.fail("unexpected R2"))
    value, directory, report = packet(tmp_path)
    before = (directory / "receipts.sqlite").read_bytes()
    assert report["market_receipts"] == [{"receipt_id": value.receipt_id, "sha256": value.digest()}]
    output = evidence.read_exact(directory / "receipts.sqlite", value.receipt_id, value.digest())
    assert output["assessment_input"] is None
    assert output["retention"] == {"status": "local_only"}
    assert output["observation"]["formal_proposal_price"] is False
    assert (directory / "receipts.sqlite").read_bytes() == before
    with pytest.raises(FileExistsError):
        evidence.prepare([tmp_path / "first.json"], directory)
    assert (directory / "receipts.sqlite").read_bytes() == before


def test_stage_download_exact_manifest_and_read_without_refetch(tmp_path, monkeypatch, capsys):
    value, directory, _ = packet(tmp_path)
    store = MemoryR2Store()
    monkeypatch.setattr(evidence, "Boto3R2Store", lambda **kwargs: store)
    stage_id = MARKET_GROUP + "-first"
    assert evidence.main(["stage", "--directory", str(directory), "--stage-id", stage_id]) == 0
    staged = json.loads(capsys.readouterr().out)
    output = evidence.read_exact(directory / "receipts.sqlite", value.receipt_id, value.digest())
    ref = AssessmentInput.model_validate(output["assessment_input"])
    assert ref.layer == "L1"
    assert ref.observation_as_of is None
    assert ref.available_at == value.received_at_utc
    assert stage_id in ref.reference
    assert staged["manifest_sha256"] in ref.reference
    assert value.digest() in ref.reference
    before = dict(store.values)
    assert (
        evidence.main(
            ["stage", "--directory", str(directory), "--stage-id", stage_id, "--stage-id", stage_id]
        )
        == 0
    )
    capsys.readouterr()
    assert store.values == before
    restored = tmp_path / "restored"
    with pytest.raises(ValueError, match="manifest differs"):
        evidence.main(
            [
                "download",
                "--directory",
                str(restored),
                "--stage-id",
                stage_id,
                "--manifest-sha256",
                "0" * 64,
            ]
        )
    assert not restored.exists()
    assert (
        evidence.main(
            [
                "download",
                "--directory",
                str(restored),
                "--stage-id",
                stage_id,
                "--manifest-sha256",
                staged["manifest_sha256"],
                "--stage-id",
                stage_id,
                "--manifest-sha256=" + staged["manifest_sha256"],
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert evidence.read_exact(
        restored / "receipts.sqlite", value.receipt_id, value.digest()
    ) == evidence.read_exact(directory / "receipts.sqlite", value.receipt_id, value.digest())
    assert store.values == before
    # The ordinary read uses only the resolved local packet and the exact capture digest.
    monkeypatch.setattr(evidence, "Boto3R2Store", lambda **kwargs: pytest.fail("unexpected R2"))
    arguments = [
        "--directory",
        str(restored),
        "read",
        "--receipt-id",
        value.receipt_id,
        "--sha256",
        value.digest(),
        "--receipt-id",
        value.receipt_id,
        "--sha256=" + value.digest(),
    ]
    assert evidence.main(arguments) == 0
    assert json.loads(capsys.readouterr().out) == evidence.read_exact(
        restored / "receipts.sqlite", value.receipt_id, value.digest()
    )


@pytest.mark.parametrize(
    ("response", "expected_status", "pack_status"),
    [
        ("empty_bars", "missing", "failed"),
        ("all_quotes_missing", "missing", "failed"),
        ("partial_quotes", "ok", "failed"),
        ("null_close", "missing", "failed"),
        ("one_null_close", "ok", "failed"),
        ("change_only", "ok", "ok"),
        ("change_null", "missing", "failed"),
        ("change_absent", "missing", "failed"),
        ("bars", "ok", "ok"),
        ("provider_error", "failed", "failed"),
    ],
)
def test_retained_assessment_input_needs_an_observation(
    tmp_path, monkeypatch, capsys, response, expected_status, pack_status
):
    value = capture(bars=response in ("empty_bars", "bars"), error=response == "provider_error")
    payload = value.result.structured_content
    if response == "empty_bars":
        payload.update(bars=[], count=0)
    elif response == "all_quotes_missing":
        payload.update(
            data={},
            count=0,
            missing=[
                {"symbol": symbol, "reason": "Quote data not found"}
                for symbol in value.request_parameters["symbols"]
            ],
            missing_count=2,
        )
    elif response in ("null_close", "one_null_close") or response.startswith("change_"):
        value.request_parameters["symbols"] = ["CME:SYNTH"]
        payload.update(missing=[], missing_count=0)
        payload["data"]["CME:SYNTH"]["close"] = None
        if response == "one_null_close":
            value.request_parameters["symbols"].append("TSE:SYNTH")
            payload["data"]["TSE:SYNTH"] = {"close": 12}
            payload["count"] = 2
        elif response.startswith("change_"):
            value.request_parameters["columns"] = ["change"]
            payload["data"]["CME:SYNTH"] = {
                "change_only": {"change": 0},
                "change_null": {"change": None},
                "change_absent": {"update_mode": "streaming"},
            }[response]
    path = tmp_path / "capture.json"
    path.write_text(value.model_dump_json(by_alias=True))
    directory = tmp_path / "retained"
    packet_report = evidence.prepare([path], directory)
    store = MemoryR2Store()
    monkeypatch.setattr(evidence, "Boto3R2Store", lambda **_: store)
    assert (
        evidence.main(
            ["stage", "--directory", str(directory), "--stage-id", MARKET_GROUP + "-assessment"]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        evidence.main(
            [
                "read",
                "--directory",
                str(directory),
                "--receipt-id",
                value.receipt_id,
                "--sha256",
                value.digest(),
            ]
        )
        == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert output["observation"]["status"] == (
        "failed" if response == "provider_error" else "received"
    )
    assert AssessmentInput.model_validate(output["assessment_input"]).status == expected_status
    assert packet_report["sources"][0]["status"] == pack_status
    if response in ("null_close", "one_null_close"):
        rows = {row["symbol"]: row for row in output["observation"]["observations"]}
        assert rows["CME:SYNTH"]["status"] == "missing_or_invalid_close"
        if response == "one_null_close":
            assert rows["TSE:SYNTH"]["fields"]["close"] == 12


@pytest.mark.parametrize("keep_earlier", [False, True])
def test_exact_market_read_never_uses_a_future_bucket_as_the_latest_price(
    tmp_path, monkeypatch, capsys, keep_earlier
):
    value = capture(bars=True)
    bars = value.result.structured_content["bars"]
    if not keep_earlier:
        del bars[0]
    bars[-1]["t"] = int((CLOCK + timedelta(minutes=5)).timestamp())
    value.result.structured_content["count"] = len(bars)
    path = tmp_path / "capture.json"
    path.write_text(value.model_dump_json(by_alias=True))
    directory = tmp_path / "retained"
    report = evidence.prepare([path], directory)
    store = MemoryR2Store()
    monkeypatch.setattr(evidence, "Boto3R2Store", lambda **_: store)
    assert (
        evidence.main(
            ["stage", "--directory", str(directory), "--stage-id", MARKET_GROUP + "-assessment"]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        evidence.main(
            [
                "read",
                "--directory",
                str(directory),
                "--receipt-id",
                value.receipt_id,
                "--sha256",
                value.digest(),
            ]
        )
        == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert report["sources"][0]["status"] == "failed"
    assert output["assessment_input"]["status"] == ("ok" if keep_earlier else "failed")
    view = output["observation"]
    assert view["unusable_bar_count"] == 1
    assert view["latest_bar_status"] == "future_bar_timestamp"
    assert view["bars"] == (bars[:1] if keep_earlier else [])
    assert view["last_bar_at"] is None
    assert view["last_bar_may_change"] is False


@pytest.mark.parametrize(
    ("command", "option", "value"),
    [
        ("prepare", "--receipt-id", "elsewhere"),
        ("read", "--stage-id", "tradingview_market-elsewhere"),
        ("read", "--manifest-sha256", "b" * 64),
        ("stage", "--manifest-sha256", "b" * 64),
        ("stage", "--expected-captures", "3"),
        ("download", "--capture", "not-read.json"),
        ("download", "--sha256", "b" * 64),
    ],
)
def test_market_command_rejects_options_it_would_otherwise_ignore(
    tmp_path, monkeypatch, capsys, command, option, value
):
    from baibai_jobs import cli

    original, directory, _ = packet(tmp_path)
    app = directory / "receipts.sqlite"
    intact = app.read_bytes()
    monkeypatch.setattr(evidence, "Boto3R2Store", lambda **kwargs: pytest.fail("unexpected R2"))
    path = directory if command in ("read", "stage") else tmp_path / "output"
    args = ["market-evidence", command, "--directory", str(path)]
    if command == "prepare":
        args += ["--capture", str(tmp_path / "first.json")]
    if command == "read":
        args += ["--receipt-id", original.receipt_id, "--sha256", original.digest()]
    if command in ("stage", "download"):
        args += ["--stage-id", MARKET_GROUP + "-valid"]
    if command == "download":
        args += ["--manifest-sha256", "a" * 64]
    with pytest.raises(SystemExit) as caught:
        cli.main([*args, option, value])
    assert caught.value.code == 2
    response = capsys.readouterr()
    assert option in response.err
    assert "only valid for" in response.err
    assert response.out == ""
    assert not (tmp_path / "output").exists()
    assert app.read_bytes() == intact


@pytest.mark.parametrize("digest", [None, "not-a-sha256", "F" * 64])
def test_download_requires_valid_manifest_pin_before_constructing_store(
    tmp_path, monkeypatch, capsys, digest
):
    target = tmp_path / "download"
    monkeypatch.setattr(evidence, "Boto3R2Store", lambda **kwargs: pytest.fail("unexpected R2"))
    command = ["download", "--directory", str(target), "--stage-id", MARKET_GROUP + "-fixed"]
    if digest is not None:
        command += ["--manifest-sha256", digest]
    with pytest.raises(SystemExit) as caught:
        evidence.main(command)
    assert caught.value.code == 2
    assert "requires --manifest-sha256" in capsys.readouterr().err
    assert not target.exists()


@pytest.mark.parametrize(
    ("command", "option", "pinned", "conflicting"),
    [
        ("stage", "--stage-id", MARKET_GROUP + "-fixed", MARKET_GROUP + "-other"),
        ("download", "--stage-id", MARKET_GROUP + "-fixed", MARKET_GROUP + "-other"),
        ("download", "--manifest-sha256", "a" * 64, "b" * 64),
        ("read", "--receipt-id", "known", "other"),
        ("read", "--sha256", "a" * 64, "b" * 64),
    ],
)
@pytest.mark.parametrize("conflicting_first", [False, True])
def test_market_rejects_conflicting_explicit_pins_before_io(
    tmp_path, monkeypatch, capsys, command, option, pinned, conflicting, conflicting_first
):
    from baibai_jobs import cli

    def fail(*args, **kwargs):
        pytest.fail("unexpected store or capture access")

    monkeypatch.setattr(evidence, "read_exact", fail)
    monkeypatch.setattr(evidence, "Boto3R2Store", fail)
    target = tmp_path / "not-created"
    args = ["market-evidence", command, "--directory", str(target)]
    if command in ("stage", "download") and option != "--stage-id":
        args += ["--stage-id", MARKET_GROUP + "-fixed"]
    if command == "download" and option != "--manifest-sha256":
        args += ["--manifest-sha256", "a" * 64]
    if command == "read":
        if option != "--receipt-id":
            args += ["--receipt-id", "known"]
        if option != "--sha256":
            args += ["--sha256", "a" * 64]
    first, last = (conflicting, pinned) if conflicting_first else (pinned, conflicting)
    with pytest.raises(SystemExit) as caught:
        cli.main([*args, option + "=" + first, option, last])
    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert f"conflicting values for {option}" in captured.err
    assert captured.out == ""
    assert not target.exists()


def test_download_cannot_reuse_an_existing_destination_before_constructing_store(
    tmp_path, monkeypatch
):
    target = tmp_path / "download"
    target.mkdir()
    kept = target / "retained.json"
    kept.write_text("do not replace", encoding="utf-8")
    monkeypatch.setattr(evidence, "Boto3R2Store", lambda **kwargs: pytest.fail("unexpected R2"))
    with pytest.raises(FileExistsError):
        evidence.main(
            [
                "download",
                "--directory",
                str(target),
                "--stage-id",
                MARKET_GROUP + "-fixed",
                "--manifest-sha256",
                "a" * 64,
            ]
        )
    assert kept.read_text(encoding="utf-8") == "do not replace"


def test_common_integration_preserves_exact_market_receipts_without_schema_migration(
    tmp_path, monkeypatch
):
    value, directory, _ = packet(tmp_path)
    store = MemoryR2Store()
    save_handoff(store, MARKET_GROUP + "-first", directory)
    entries = available_handoffs(store)
    assert len(entries) == 1
    market, economic = tmp_path / "market.sqlite", tmp_path / "economic.sqlite"
    with closing(open_connection(market)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SQLITE_SCHEMA_VERSION
    with closing(initialize_database(economic)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 13
    market_before = market.read_bytes()
    work = tmp_path / "work"
    work.mkdir()
    (work / "plan.json").write_text(json.dumps({"handoffs": entries}))
    monkeypatch.setattr("baibai_jobs.integration.sources.extract_saved_edinet", lambda *a, **k: {})
    result = integrate_economic(store, work / "economic", economic, CLOCK.date())
    assert result["handoffs"][0]["applied"] is True
    assert result["handoffs"][0]["failed"] is False
    assert result["handoffs"][0]["result"]["accepted_receipts"] == 1
    assert (
        evidence.read_exact(economic, value.receipt_id, value.digest())["observation"][
            "capture_sha256"
        ]
        == value.digest()
    )
    accepted = next((work / "economic").glob("*/receipt-00000/accepted.sqlite"))
    verify_stores(accepted, economic)
    assert market.read_bytes() == market_before


def test_later_independent_capture_does_not_block_older_unique_receipt(tmp_path):
    _, newer, _ = packet(tmp_path, label="newer", received=CLOCK + timedelta(hours=1))
    _, older, _ = packet(tmp_path, label="older")
    store = MemoryR2Store()
    save_handoff(store, MARKET_GROUP + "-newer", newer)
    entry = available_handoffs(store)[0]
    seal_integrated(store, entry, generations={"synthetic": "generation"}, recovery=False)
    save_handoff(store, MARKET_GROUP + "-older", older)
    pending = available_handoffs(store)
    assert len(pending) == 1
    assert pending[0]["stage_id"] == MARKET_GROUP + "-older"
    assert pending[0]["late_before_integrated"] is False


def test_packet_rejects_unrelated_rows_before_private_upload(tmp_path, monkeypatch):
    _, directory, _ = packet(tmp_path)
    with closing(sqlite3.connect(directory / "receipts.sqlite")) as conn, conn:
        conn.execute("UPDATE economic_source_documents SET source_id='unrelated'")
    store = MemoryR2Store()
    monkeypatch.setattr(evidence, "Boto3R2Store", lambda **kwargs: store)
    with pytest.raises(ValueError, match="unrelated documents"):
        evidence.main(["stage", "--directory", str(directory), "--stage-id", MARKET_GROUP + "-bad"])
    assert store.values == {}


def test_capture_count_bound_does_not_create_partial_directory(tmp_path):
    target = tmp_path / "empty"
    with pytest.raises(ValueError, match="one to three"):
        evidence.prepare([], target)
    assert not target.exists()


def test_receipt_id_reuse_in_another_packet_cannot_ambiguate_canonical(tmp_path):
    from baibai_engine.data_collection.providers.tradingview.market_receipts import (
        retain_market_capture,
        validate_market_handoff,
    )

    old = capture(receipt_id="reused")
    later, directory, _ = packet(tmp_path, label="reused", received=CLOCK + timedelta(hours=1))
    canonical = tmp_path / "canonical.sqlite"
    with closing(initialize_database(canonical)) as conn:
        retain_market_capture(conn, old)
    before = canonical.read_bytes()
    with pytest.raises(ValueError, match="digest differs"):
        validate_market_handoff(directory, canonical=canonical)
    assert canonical.read_bytes() == before
    assert old.digest() != later.digest()


def test_modified_local_copy_cannot_supply_retained_assessment_input(tmp_path, monkeypatch, capsys):
    value, directory, _ = packet(tmp_path)
    store = MemoryR2Store()
    monkeypatch.setattr(evidence, "Boto3R2Store", lambda **kwargs: store)
    evidence.main(["stage", "--directory", str(directory), "--stage-id", MARKET_GROUP + "-frozen"])
    capsys.readouterr()
    with closing(sqlite3.connect(directory / "receipts.sqlite")) as conn, conn:
        conn.execute("PRAGMA user_version=13")
        conn.execute("CREATE TABLE unrelated(note TEXT)")
    with pytest.raises(ValueError, match="differs from retained"):
        evidence.read_exact(directory / "receipts.sqlite", value.receipt_id, value.digest())


def test_download_uses_requested_manifest_for_the_transfer(tmp_path, monkeypatch, capsys):
    from hashlib import sha256

    from baibai_engine.storage.objects.r2 import LakePublishError
    from baibai_jobs.acquisition.economic_staging import stage_prefix

    stage_id = MARKET_GROUP + "-restored"
    key = stage_prefix(stage_id) + "/handoff.json"
    original, source, _ = packet(tmp_path, label="original-manifest")
    _, alternate, _ = packet(tmp_path, label="other-manifest")
    responses = []

    class RestoredStore(MemoryR2Store):
        def get_checked_object(self, name, *, max_bytes):
            if name == key and responses:
                self.values[name] = responses.pop(0)
            return self.get_bytes_with_metadata(name)

    store = RestoredStore()
    save_handoff(store, stage_id, source)
    copy = MemoryR2Store()
    save_handoff(copy, stage_id, alternate)
    original_manifest, other_manifest = store.values[key], copy.values[key]
    assert original_manifest.body != other_manifest.body
    store.values.update({name: value for name, value in copy.values.items() if name != key})
    responses.extend([original_manifest, other_manifest, original_manifest])
    monkeypatch.setattr(evidence, "Boto3R2Store", lambda **_: store)
    store.get_keys.clear()
    store.put_keys.clear()
    restored = tmp_path / "download"
    args = [
        "download",
        "--directory",
        str(restored),
        "--stage-id",
        stage_id,
        "--manifest-sha256",
        sha256(original_manifest.body).hexdigest(),
    ]

    # Both surrounding reads would see the requested digest, but the transfer read does not.
    with pytest.raises(LakePublishError, match="fixed source handoff manifest changed"):
        evidence.main(args)
    assert capsys.readouterr().out == ""
    assert not restored.exists()
    assert store.get_keys == [key, key]
    assert not store.put_keys

    # No mismatched file or sidecar remains to interfere with an exact retry.
    store.values[key] = original_manifest
    responses.clear()
    assert evidence.main(args) == 0
    read = evidence.read_exact(restored / "receipts.sqlite", original.receipt_id, original.digest())
    assert read["retention"]["manifest_sha256"] == sha256(original_manifest.body).hexdigest()
    assert read["assessment_input"]["status"] == "ok"
    assert not store.put_keys

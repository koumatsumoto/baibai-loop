"""Exact native mirror use of the existing one-attempt object read owner."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import pytest
from tests.helpers.r2_store import StoredObject, VerifiedMemoryR2Store, expect_parallel_reads

from baibai_jobs.maintenance import native_input_mirror as native


class _Store(VerifiedMemoryR2Store):
    @contextmanager
    def fixed_get_worker_scope(self, admit):
        self.admit = admit
        yield True

    def get_verified_object(self, key, *, sha256, max_bytes, single_attempt=False):
        assert single_attempt
        self.admit()
        return super().get_verified_object(key, sha256=sha256, max_bytes=max_bytes)


def _entry(key_template: str, body: bytes, *, unknown=False):
    digest = hashlib.sha256(body).hexdigest()
    return {
        "key": key_template.format(sha=digest),
        "sha256": digest,
        "bytes": None if unknown else len(body),
        **({"max_bytes": 2_000_000} if unknown else {}),
    }


def _seed(store, entry, body):
    store.values[entry["key"]] = StoredObject(
        body, "fixture-etag", {"sha256": entry["sha256"]}, "application/octet-stream"
    )


def _args(tmp_path: Path, entries, *, raw: bytes | None = None, digest: str | None = None):
    plan = tmp_path / "plan.json"
    payload = (
        raw
        if raw is not None
        else json.dumps({"format": "native-mirror-plan-v1", "entries": entries}).encode()
    )
    plan.write_bytes(payload)
    digest = digest or hashlib.sha256(payload).hexdigest()
    return [
        "--plan",
        str(plan),
        "--plan-sha256",
        digest,
        "--mirror",
        str(tmp_path / "mirror"),
        "--bucket",
        "fixture",
    ]


def _exact_originals():
    sources = (
        "l1/edinet/archives/v1/objects/{sha}.zip",
        "l1/edinet/lists/v1/objects/{sha}.body.gz",
        "l1/jquants/daily-bars/v1/packs/{sha}.json.gz",
        "fixed-inputs/edinet/v1/selections/{sha}.json",
        "fixed-inputs/jquants-financial/v1/months/{sha}.json",
        "fixed-inputs/economic/v1/{sha}.json",
        "l1/sec/edgar/v1/objects/{sha}",
        "l1/sec/edgar/v1/current.json.zst",
        "l1/alpaca/sip-history/v1/2025/chunks/0010.json",
        "l1/alpaca/sip-history/v1/2026/through-2026-12-02/manifest.json",
        "l1/alpaca/sip-daily/v1/2026-12-30.json",
        "l1/alpaca/sip-split-window/v2/current.json.zst",
        "l1/alpaca/current-split-prices.sqlite.zst",
        "l1/nasdaq/symbol-history-boundaries/v1/current.json",
        "l2/us/sec-financial/v1/current.bin",
        "market/listing-master/current.json",
    )
    return [
        (_entry(key, body, unknown="economic" in key), body)
        for i, key in enumerate(sources)
        for body in [f"fixture original {i}".encode()]
    ]


def test_exact_native_mirror_uses_bounded_reads_and_same_plan_reuses_all(
    tmp_path, monkeypatch, capsys
):
    pairs = _exact_originals()
    entries = [entry for entry, _ in pairs]
    root = tmp_path / "mirror"
    entry, body = pairs[0]
    preexisting = root / entry["key"]
    preexisting.parent.mkdir(parents=True)
    preexisting.write_bytes(body)
    store = _Store()
    for entry, body in pairs:
        _seed(store, entry, body)
    opened = []

    def open_fixture(*, bucket):
        opened.append(bucket)
        return store

    monkeypatch.setattr(native, "Boto3R2Store", open_fixture)
    args = _args(tmp_path, [*entries, entries[0]])
    with expect_parallel_reads(store, "get_verified_object", max_workers=4):
        assert native.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["complete"] is True
    assert report["objects"] == len(entries)
    assert report["bytes"] == sum(len(body) for _, body in pairs)
    assert report["fetched_objects"] == len(entries) - 1
    assert report["reused_objects"] == 1
    assert len(store.get_keys) == len(entries) - 1
    assert set(store.get_keys) == {entry["key"] for entry in entries[1:]}
    assert not store.head_keys
    assert not store.put_keys
    assert not store.delete_keys
    assert all((root / entry["key"]).read_bytes() == body for entry, body in pairs)
    store.get_keys.clear()
    assert native.main(args) == 0
    repeated = json.loads(capsys.readouterr().out)
    assert repeated["fetched_objects"] == 0
    assert repeated["fetched_bytes"] == 0
    assert repeated["reused_objects"] == len(entries)
    assert opened == ["fixture"]
    assert not store.get_keys


@pytest.mark.parametrize(
    "fault",
    [
        "conflict",
        "traversal",
        "outside",
        "address",
        "unknown",
        "boolean",
        "too-large",
        "plan-digest",
        "duplicate-field",
    ],
)
def test_native_mirror_rejects_invalid_plan_before_opening_r2(tmp_path, monkeypatch, capsys, fault):
    entry = _entry("l1/alpaca/sip-daily/v1/2026-12-30.json", b"body")
    other = dict(entry)
    raw = digest = None
    if fault == "conflict":
        other["sha256"] = "a" * 64
    elif fault == "traversal":
        other["key"] = "l1/edinet/archives/v1/../secret"
    elif fault == "outside":
        other["key"] = "application/baibai.sqlite"
    elif fault == "address":
        other["key"] = "l1/sec/edgar/v1/objects/" + "a" * 64
    elif fault == "unknown":
        other["bytes"] = None
    elif fault == "boolean":
        other["bytes"] = True
    elif fault == "too-large":
        other["bytes"] = 64 * 1024**2 + 1
    elif fault == "plan-digest":
        digest = "0" * 64
    else:
        raw = b'{"format":"native-mirror-plan-v1","format":"native-mirror-plan-v1","entries":[]}'
    monkeypatch.setattr(native, "Boto3R2Store", lambda **unused: pytest.fail("opened R2"))
    assert native.main(_args(tmp_path, [entry, other], raw=raw, digest=digest)) == 1
    failure = capsys.readouterr()
    assert not failure.out
    assert "error:" in failure.err
    assert not (tmp_path / "mirror").exists()


@pytest.mark.parametrize("fault", ["different-bytes", "symlink", "non-directory-parent"])
def test_native_mirror_does_not_overwrite_or_follow_existing_path(
    tmp_path, monkeypatch, capsys, fault
):
    entry = _entry("l1/alpaca/sip-daily/v1/2026-12-30.json", b"new")
    extra = _entry("market/listing-master/current.json", b"other")
    root = tmp_path / "mirror"
    root.mkdir()
    target = root / entry["key"]
    if fault == "symlink":
        unrelated = tmp_path / "unrelated"
        unrelated.mkdir()
        (root / "l1").symlink_to(unrelated, target_is_directory=True)
    elif fault == "non-directory-parent":
        (root / "l1").write_bytes(b"old")
    else:
        target.parent.mkdir(parents=True)
        target.write_bytes(b"old")
    monkeypatch.setattr(native, "Boto3R2Store", lambda **unused: pytest.fail("opened R2"))
    assert native.main(_args(tmp_path, [extra, entry])) == 1
    assert not capsys.readouterr().out
    assert not (root / extra["key"]).exists()
    if fault == "symlink":
        assert not list(unrelated.iterdir())
    elif fault == "non-directory-parent":
        assert (root / "l1").read_bytes() == b"old"
    else:
        assert target.read_bytes() == b"old"


def test_worker_failure_stops_queued_gets_and_keeps_verified_body(tmp_path, monkeypatch, capsys):
    pairs = _exact_originals()[:6]
    entries = [entry for entry, _ in pairs]
    observed_stop, good_admitted = Event(), Event()
    good, missing = entries[0]["key"], entries[1]["key"]

    class FailingStore(_Store):
        def get_verified_object(self, key, *, sha256, max_bytes, single_attempt=False):
            if key == missing:
                assert good_admitted.wait(5)
            elif key != good:
                assert observed_stop.wait(5)
            else:
                self.admit()
                good_admitted.set()
                # The verified request was admitted before the failing one.
                assert single_attempt
                return VerifiedMemoryR2Store.get_verified_object(
                    self, key, sha256=sha256, max_bytes=max_bytes
                )
            return super().get_verified_object(
                key, sha256=sha256, max_bytes=max_bytes, single_attempt=single_attempt
            )

    failure_store = FailingStore()
    _seed(failure_store, *pairs[0])
    monkeypatch.setattr(native, "Event", lambda: observed_stop)
    monkeypatch.setattr(native, "Boto3R2Store", lambda **unused: failure_store)
    args = _args(tmp_path, entries)
    assert native.main(args) == 1
    failure = capsys.readouterr()
    assert not failure.out
    assert "fixed native object is missing" in failure.err
    root = tmp_path / "mirror"
    assert (root / good).read_bytes() == pairs[0][1]
    assert set(failure_store.get_keys) == {good, missing}
    assert not (root / missing).exists()
    assert all(not (root / entry["key"]).exists() for entry in entries[2:])
    assert not failure_store.head_keys

    repaired = _Store()
    for entry, body in pairs:
        _seed(repaired, entry, body)
    monkeypatch.setattr(native, "Event", Event)
    monkeypatch.setattr(native, "Boto3R2Store", lambda **unused: repaired)
    assert native.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["reused_objects"] == 1
    assert report["fetched_objects"] == len(entries) - 1
    assert good not in repaired.get_keys


@pytest.mark.parametrize("fault", ["digest", "size"])
def test_remote_wrong_identity_never_installs_a_body(tmp_path, monkeypatch, capsys, fault):
    body = b"exact body"
    entry = _entry("l1/alpaca/sip-daily/v1/2026-12-30.json", body)
    store = _Store()
    if fault == "digest":
        _seed(store, entry, b"changed")
    else:
        entry["bytes"] += 1
        _seed(store, entry, body)
    monkeypatch.setattr(native, "Boto3R2Store", lambda **unused: store)
    assert native.main(_args(tmp_path, [entry])) == 1
    assert not capsys.readouterr().out
    assert not (tmp_path / "mirror" / entry["key"]).exists()
    assert store.get_keys == [entry["key"]]
    assert not store.head_keys

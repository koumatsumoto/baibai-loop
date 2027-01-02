"""A US analyst can read one retained filing without a CompanyFacts result or a new request."""

import json
import stat
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from httpx2 import MockTransport
from tests.jobs.integration import test_us_sec_filing_acquisition as sec
from tests.jobs.integration.test_us_sec_source import target as target
from tools.experiments import us_research_report as cli

from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
    capture_sec_edgar,
)
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SEC_INTAKE_CURRENT_KEY,
    SEC_ORIGINAL_OBJECT_PREFIX,
    read_sec_intake_current,
    write_sec_intake_current,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.r2 import LakePublishError, R2Error, R2OperationStopped
from baibai_jobs.integration.us_sec_source import _save_sec_original


def _pending(monkeypatch, target, status, *, preclose_recent=False):
    store = sec._Store()
    wire = sec._native(store, target, preclose_recent=preclose_recent)
    original = wire.primary_cover().replace(
        b"</body>", b"<p>Reported operating income: 0 USD.</p></body>"
    )
    monkeypatch.setattr(wire, "primary_cover", lambda: original)
    wire.ready_facts = False
    wire.companyfacts_status = status
    observed = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=1
    )
    assert observed.outcomes == {(sec._CIK, sec._ACC_A): "companyfacts_unavailable"}
    issuer = observed.checkpoint.checkpoint.issuers[sec._CIK]
    assert issuer.filings[sec._ACC_A].acquisition is None
    assert (issuer.companyfacts is None) == (status == 503)

    def local_store(*, bucket):
        assert bucket == "baibai-stores"
        return store

    monkeypatch.setattr(cli, "Boto3R2Store", local_store)
    return store, wire, issuer, original


def _args(output, target, **changes):
    values = {
        "--cik": sec._CIK,
        "--accession": sec._ACC_A,
        "--period-end": "2026-09-30",
        "--cutoff": target.price_close_at.isoformat(),
        "--output": str(output),
        **changes,
    }
    return ["sec-filing", *(arg for pair in values.items() for arg in pair)]


def _local_mirror(store, mirror, monkeypatch):
    # Export the actual native fixture objects, not reconstructed receipts or heads.
    for key, value in store.values.items():
        if key == SEC_INTAKE_CURRENT_KEY or key.startswith(SEC_ORIGINAL_OBJECT_PREFIX):
            path = mirror / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value.body)
    digest = store.values[SEC_INTAKE_CURRENT_KEY].metadata["sha256"]
    assert sha256((mirror / SEC_INTAKE_CURRENT_KEY).read_bytes()).hexdigest() == digest

    def no_r2(*_args, **_kwargs):
        pytest.fail("local SEC research constructed R2")

    monkeypatch.setattr(cli, "Boto3R2Store", no_r2)
    return ["--sec-mirror", str(mirror), digest]


def test_local_mirror_returns_identical_original_packet_without_storage_calls(
    monkeypatch, target, tmp_path, capsys
):
    store, wire, _, _ = _pending(monkeypatch, target, 503)
    remote = tmp_path / "remote.json"
    assert cli.main(_args(remote, target), now=target.price_close_at) == 0

    args = _local_mirror(store, tmp_path / "mirror", monkeypatch)
    operations = (store.get_keys[:], store.head_keys[:], store.put_keys[:], wire.starts[:])
    local = tmp_path / "local.json"
    assert cli.main(_args(local, target) + args, now=target.price_close_at) == 0
    assert local.read_bytes() == remote.read_bytes()
    assert stat.S_IMODE(local.stat().st_mode) == 0o600
    assert operations == (store.get_keys, store.head_keys, store.put_keys, wire.starts)
    assert tuple(capsys.readouterr()) == ("", "")


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("checkpoint_missing", "checkpoint_unverified"),
        ("checkpoint_changed", "checkpoint_unverified"),
        ("checkpoint_trailing", "checkpoint_unverified"),
        ("original_missing", "original_unverified"),
        ("original_changed", "original_unverified"),
        ("original_outside", "original_unverified"),
        ("period", "filing_mismatch"),
        ("cutoff", "filing_after_cutoff"),
    ],
)
def test_local_mirror_never_substitutes_sources_or_receipt_clocks(
    damage, reason, monkeypatch, target, tmp_path, capsys
):
    store, _, issuer, _ = _pending(monkeypatch, target, 503)
    mirror = tmp_path / "mirror"
    args = _local_mirror(store, mirror, monkeypatch)
    checkpoint = mirror / SEC_INTAKE_CURRENT_KEY
    cover = issuer.filings[sec._ACC_A].cover
    original = mirror / (SEC_ORIGINAL_OBJECT_PREFIX + cover.body_sha256)
    changes = {}
    if damage == "checkpoint_missing":
        checkpoint.unlink()
    elif damage == "checkpoint_changed":
        checkpoint.write_bytes(checkpoint.read_bytes() + b"x")
    elif damage == "checkpoint_trailing":
        payload = checkpoint.read_bytes() + b"x"
        checkpoint.write_bytes(payload)
        args[-1] = sha256(payload).hexdigest()
    elif damage == "original_missing":
        original.unlink()
    elif damage == "original_changed":
        original.write_bytes(b"x" * cover.size)
    elif damage == "original_outside":
        outside = tmp_path / "outside"
        original.rename(outside)
        original.symlink_to(outside)
    elif damage == "period":
        changes["--period-end"] = "2025-09-30"
    else:
        changes["--cutoff"] = (cover.received_at - timedelta(microseconds=1)).isoformat()
    output = tmp_path / "local.json"
    assert cli.main(_args(output, target, **changes) + args, now=target.price_close_at) == 2
    assert not output.exists()
    assert tuple(capsys.readouterr()) == ("", f"FAIL retained SEC filing: {reason}\n")


@pytest.mark.parametrize("status", [503, 200], ids=["transport_failure", "wrong_period_in_facts"])
def test_reads_the_complete_primary_filing_while_companyfacts_is_still_pending(
    status, monkeypatch, target, tmp_path, capsys
):
    store, wire, issuer, original = _pending(monkeypatch, target, status)
    refs = issuer.filings[sec._ACC_A]
    before = len(store.get_keys), len(store.head_keys)
    requests, writes = list(wire.starts), list(store.put_keys)
    out = tmp_path / "source.json"
    assert cli.main(_args(out, target), now=target.price_close_at) == 0
    captured = capsys.readouterr()
    assert not captured.out
    assert not captured.err
    assert store.get_keys[before[0] :] == [
        SEC_INTAKE_CURRENT_KEY,
        *(
            SEC_ORIGINAL_OBJECT_PREFIX + ref.body_sha256
            for ref in (issuer.submissions, refs.index, refs.cover)
        ),
    ]
    assert store.head_keys[before[1] :] == [SEC_INTAKE_CURRENT_KEY]
    assert wire.starts == requests
    assert store.put_keys == writes
    assert not store.delete_keys
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    saved = json.loads(out.read_text())
    assert saved == {
        "issuer_cik": sec._CIK,
        "accession": sec._ACC_A,
        "period_end": "2026-09-30",
        "source_url": refs.cover.url,
        "accepted_at": datetime.fromisoformat(sec._ACCEPTED).isoformat(),
        "received_at": refs.cover.received_at.isoformat(),
        "body_sha256": sha256(original).hexdigest(),
        "original_html": original.decode(),
    }
    assert out.read_bytes() == (canonical_json(saved) + "\n").encode()
    assert datetime.fromisoformat(saved["accepted_at"]) < refs.cover.received_at
    assert "Reported operating income: 0 USD" in saved["original_html"]
    out.write_text("prior private work")
    reads = len(store.get_keys), len(store.head_keys)
    assert cli.main(_args(out, target), now=target.price_close_at) == 2
    assert (len(store.get_keys), len(store.head_keys)) == reads
    assert out.read_text() == "prior private work"
    captured = capsys.readouterr()
    assert not captured.out
    assert captured.err == "FAIL retained SEC output\n"


@pytest.mark.parametrize("failure", [LakePublishError, ValueError])
def test_storage_setup_failure_does_not_attempt_a_filing_lookup(
    failure, monkeypatch, target, tmp_path, capsys
):
    def fail_setup(*_args, **_kwargs):
        raise failure("private R2 setup details")

    def unexpected_lookup(*_args, **_kwargs):
        pytest.fail("attempted a filing lookup after storage setup failed")

    monkeypatch.setattr(cli, "Boto3R2Store", fail_setup)
    monkeypatch.setattr(cli, "read_retained_sec_filing", unexpected_lookup)
    out = tmp_path / "source.json"
    assert cli.main(_args(out, target), now=target.price_close_at) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert captured.err == "FAIL retained SEC storage setup\n"
    assert not out.exists()


@pytest.mark.parametrize("binding", ["pending_only", "index_without_cover"])
def test_retained_original_bytes_require_the_matching_checkpoint_binding(
    binding, monkeypatch, target, tmp_path, capsys
):
    store, wire, issuer, original = _pending(monkeypatch, target, 503)
    ref = issuer.filings[sec._ACC_A]
    boundary = target.price_close_at
    positive = tmp_path / "verified.json"
    assert cli.main(_args(positive, target), now=boundary) == 0
    verified_bytes = positive.read_bytes()
    assert json.loads(verified_bytes)["body_sha256"] == ref.cover.body_sha256
    assert tuple(capsys.readouterr()) == ("", "")

    # The immutable successful body is still there but is no longer a fixed
    # provenance witness for this filing in the authoritative intake snapshot.
    saved = read_sec_intake_current(store)
    checkpoint = saved.checkpoint
    assert (sec._CIK, sec._ACC_A) in checkpoint.pending
    filings = issuer.filings.copy()
    if binding == "pending_only":
        del filings[sec._ACC_A]
    else:
        filings[sec._ACC_A] = ref.model_copy(update={"cover": None})
    updated = checkpoint.model_copy(
        update={
            "issuers": {
                **checkpoint.issuers,
                sec._CIK: issuer.model_copy(update={"filings": filings}),
            }
        }
    )
    write_sec_intake_current(store, updated, previous=saved)
    cover_key = SEC_ORIGINAL_OBJECT_PREFIX + ref.cover.body_sha256
    assert store.values[cover_key].body == original
    reads = len(store.get_keys)
    requests, writes = wire.starts[:], store.put_keys[:]
    unverified = tmp_path / "unverified.json"
    assert cli.main(_args(unverified, target), now=boundary) == 2
    assert tuple(capsys.readouterr()) == (
        "",
        "FAIL retained SEC filing: checkpoint_binding_missing\n",
    )
    assert store.get_keys[reads:] == [SEC_INTAKE_CURRENT_KEY]
    assert not unverified.exists()
    assert positive.read_bytes() == verified_bytes
    assert wire.starts == requests
    assert store.put_keys == writes
    assert not store.delete_keys

    local = tmp_path / "local.json"
    args = _local_mirror(store, tmp_path / "mirror", monkeypatch)
    assert cli.main(_args(local, target) + args, now=boundary) == 2
    assert tuple(capsys.readouterr()) == (
        "",
        "FAIL retained SEC filing: checkpoint_binding_missing\n",
    )
    assert not local.exists()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (R2Error("private object rejected", http_status=403), "FAIL retained SEC storage read\n"),
        (R2OperationStopped("private denial marker"), "FAIL R2 reads stopped\n"),
        (
            LakePublishError("private checkpoint marker"),
            "FAIL retained SEC filing: checkpoint_unverified\n",
        ),
    ],
)
def test_storage_and_checkpoint_failures_do_not_expose_exception_bodies(
    error, expected, monkeypatch, target, tmp_path, capsys
):
    store, wire, _, _ = _pending(monkeypatch, target, 503)

    def fail_read(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(store, "head", fail_read)
    requests, writes = wire.starts[:], store.put_keys[:]
    out = tmp_path / "source.json"
    assert cli.main(_args(out, target), now=target.price_close_at) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert captured.err == expected
    assert not out.exists()
    assert wire.starts == requests
    assert store.put_keys == writes
    assert not store.delete_keys


@pytest.mark.parametrize(
    ("mismatch", "reason"),
    [
        ("issuer", "checkpoint_binding_missing"),
        ("accession", "checkpoint_binding_missing"),
        ("period", "filing_mismatch"),
        ("cutoff", "filing_after_cutoff"),
        ("missing_body", "original_unverified"),
    ],
)
def test_absent_or_wrong_filing_never_returns_a_substitute(
    mismatch, reason, monkeypatch, target, tmp_path, capsys
):
    store, wire, issuer, _ = _pending(monkeypatch, target, 503)
    cover = issuer.filings[sec._ACC_A].cover
    changes = {}
    if mismatch == "issuer":
        changes["--cik"] = "0000021344"
    elif mismatch == "accession":
        changes["--accession"] = sec._ACC_B
    elif mismatch == "period":
        changes["--period-end"] = "2025-09-30"
    elif mismatch == "cutoff":
        changes["--cutoff"] = (cover.received_at - timedelta(microseconds=1)).isoformat()
    else:
        del store.values[SEC_ORIGINAL_OBJECT_PREFIX + cover.body_sha256]
    requests, writes = list(wire.starts), list(store.put_keys)
    out = tmp_path / "source.json"
    reads = len(store.get_keys)
    assert cli.main(_args(out, target, **changes), now=target.price_close_at) == 2
    assert not out.exists()
    if mismatch in {"issuer", "accession", "cutoff"}:
        assert store.get_keys[reads:] == [SEC_INTAKE_CURRENT_KEY]
    elif mismatch == "period":
        assert store.get_keys[reads:] == [
            SEC_INTAKE_CURRENT_KEY,
            SEC_ORIGINAL_OBJECT_PREFIX + issuer.submissions.body_sha256,
        ]
    assert wire.starts == requests
    assert store.put_keys == writes
    assert not store.delete_keys
    captured = capsys.readouterr()
    assert not captured.out
    assert captured.err == f"FAIL retained SEC filing: {reason}\n"


@pytest.mark.parametrize(
    ("previous_has_filing", "refresh_after_cutoff", "expected"),
    [(True, True, 0), (False, True, 2), (True, False, 2)],
    ids=["recover-fixed-original", "no-matching-preclose-row", "in-cutoff-conflict"],
)
def test_retained_filing_respects_submissions_refresh_time(
    previous_has_filing, refresh_after_cutoff, expected, monkeypatch, target, tmp_path, capsys
):
    store, wire, issuer, original = _pending(
        monkeypatch, target, 503, preclose_recent=previous_has_filing
    )
    saved = read_sec_intake_current(store)
    checkpoint = saved.checkpoint
    preclose = checkpoint.identity.submissions[sec._CIK]
    cover = issuer.filings[sec._ACC_A].cover
    cutoff = target.price_close_at
    assert preclose.received_at < cutoff
    assert cover.received_at < cutoff

    # Emulate the next admitted Submissions response changing just this rolling pointer.
    wire.clock = cutoff + timedelta(minutes=1 if refresh_after_cutoff else -1)
    if refresh_after_cutoff:
        wire.rows = {
            **wire.rows,
            f"{sec._CIK}-26-000013": ("10-Q/A", cutoff.isoformat(), "2026-09-30", "amended.htm"),
        }
    else:
        form, accepted, _, document = wire.rows[sec._ACC_A]
        wire.rows = {sec._ACC_A: (form, accepted, "2026-06-30", document)}
    refresh = capture_sec_edgar(
        SecEdgarQuery("submissions", sec._CIK),
        transport=MockTransport(wire.request),
        contact_email=wire.contact_email,
        attempt_id=uuid4(),
        clock=lambda: wire.clock,
    )
    assert isinstance(refresh, SecEdgarReceipt)
    assert refresh.state == "received"
    latest = _save_sec_original(store, refresh)
    assert latest.body_sha256 != preclose.body_sha256
    updated = checkpoint.model_copy(
        update={"issuers": {sec._CIK: issuer.model_copy(update={"submissions": latest})}}
    )
    write_sec_intake_current(store, updated, previous=saved)

    requests, writes = wire.starts[:], store.put_keys[:]
    read_from = len(store.get_keys)
    out = tmp_path / "selected-primary.json"
    assert cli.main(_args(out, target), now=cutoff) == expected
    key = preclose if refresh_after_cutoff else latest
    reads = store.get_keys[read_from:]
    assert reads[:2] == [SEC_INTAKE_CURRENT_KEY, SEC_ORIGINAL_OBJECT_PREFIX + key.body_sha256]
    assert out.is_file() == (expected == 0)
    if expected == 0:
        assert json.loads(out.read_text())["body_sha256"] == sha256(original).hexdigest()
    else:
        assert len(reads) == 2  # A conflicting/missing row cannot substitute another filing.
    assert capsys.readouterr().err == (
        "FAIL retained SEC filing: filing_mismatch\n" if expected else ""
    )
    assert wire.starts == requests
    assert store.put_keys == writes

    local = tmp_path / "local.json"
    args = _local_mirror(store, tmp_path / "mirror", monkeypatch)
    assert cli.main(_args(local, target) + args, now=cutoff) == expected
    assert capsys.readouterr().err == (
        "FAIL retained SEC filing: filing_mismatch\n" if expected else ""
    )
    assert local.is_file() == (expected == 0)
    if expected == 0:
        assert local.read_bytes() == out.read_bytes()

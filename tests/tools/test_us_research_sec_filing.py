"""A US analyst can read one retained filing without a CompanyFacts result or a new request."""

import json
import stat
from datetime import timedelta
from hashlib import sha256

import pytest
from tests.jobs.integration import test_us_sec_filing_acquisition as sec
from tests.jobs.integration.test_us_sec_source import target as target
from tools.experiments import us_research_report as cli

from baibai_engine.data_collection.providers.sec_edgar_native import (
    SEC_INTAKE_CURRENT_KEY,
    SEC_ORIGINAL_OBJECT_PREFIX,
)


def _pending(monkeypatch, target, status):
    store = sec._Store()
    wire = sec._native(store, target)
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
        "received_at": refs.cover.received_at.isoformat(),
        "body_sha256": sha256(original).hexdigest(),
        "original_html": original.decode(),
    }
    assert "Reported operating income: 0 USD" in saved["original_html"]
    out.write_text("prior private work")
    assert cli.main(_args(out, target), now=target.price_close_at) == 2
    assert out.read_text() == "prior private work"


@pytest.mark.parametrize("mismatch", ["issuer", "accession", "period", "cutoff", "missing_body"])
def test_absent_or_wrong_filing_never_returns_a_substitute(
    mismatch, monkeypatch, target, tmp_path, capsys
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
    assert cli.main(_args(out, target, **changes), now=target.price_close_at) == 2
    assert not out.exists()
    assert wire.starts == requests
    assert store.put_keys == writes
    assert not store.delete_keys
    captured = capsys.readouterr()
    assert not captured.out
    assert captured.err == "FAIL retained SEC filing\n"

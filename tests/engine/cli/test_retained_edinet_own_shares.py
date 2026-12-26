"""Read exact local original files through the existing source interpretation owner."""

import json
from datetime import UTC, date, datetime
from hashlib import sha256

import pytest
from tests.engine.machine_analysis.observations.financials.test_edinet_own_shares import (
    own_share_inputs,
)

from baibai_engine.cli import opportunity
from baibai_engine.machine_analysis.observations.financials import edinet_own_shares

_AS_OF = date(2026, 4, 2)
_KNOWN_AT = datetime(2026, 4, 2, 4, tzinfo=UTC)


def _inputs(tmp_path):
    receipt, archive = own_share_inputs()
    list_entry = {
        "receipt_id": receipt.receipt_id,
        "doc_date": receipt.doc_date.isoformat(),
        "received_at_utc": receipt.received_at.isoformat(timespec="microseconds"),
        "sha256": sha256(receipt.body_gzip).hexdigest(),
    }
    files = {
        "--list-body": receipt.body_gzip,
        "--list-receipt": json.dumps(list_entry).encode(),
        "--archive": archive.content,
        "--archive-metadata": archive.metadata.model_dump_json().encode(),
    }
    arguments = ["retained-edinet-own-shares"]
    originals = {}
    for flag, content in files.items():
        path = tmp_path / flag.removeprefix("--")
        path.write_bytes(content)
        originals[path] = content
        arguments.extend((flag, str(path)))
    arguments.extend(("--as-of", _AS_OF.isoformat(), "--known-at", _KNOWN_AT.isoformat()))
    return arguments, originals, receipt, archive


def test_exact_local_receipts_give_the_identical_report_without_writes(tmp_path, capsys):
    arguments, originals, receipt, archive = _inputs(tmp_path)
    expected = edinet_own_shares.read_own_share_report(
        receipt, archive, as_of=_AS_OF, known_at=_KNOWN_AT
    ).model_dump(mode="json")
    assert opportunity.main(arguments) == 0
    assert json.loads(capsys.readouterr().out) == expected
    assert {path: path.read_bytes() for path in originals} == originals


@pytest.mark.parametrize("file", ["list-body", "archive"])
def test_changed_original_is_rejected_before_interpretation(file, tmp_path, capsys, monkeypatch):
    arguments, *_ = _inputs(tmp_path)
    (tmp_path / file).write_bytes(b"different original")

    def unexpected(*args, **kwargs):
        pytest.fail("unverified input reached the source parser")

    monkeypatch.setattr(edinet_own_shares, "read_own_share_report", unexpected)
    assert opportunity.main(arguments) == 1
    got = capsys.readouterr()
    assert got.out == ""
    assert "differ" in got.err


def test_future_cutoff_is_rejected_without_interpreting_source(tmp_path, capsys, monkeypatch):
    arguments, *_ = _inputs(tmp_path)
    arguments[-1] = "9999-01-01T00:00:00Z"

    def unexpected(*args, **kwargs):
        pytest.fail("future cutoff reached source parser")

    monkeypatch.setattr(edinet_own_shares, "read_own_share_report", unexpected)
    assert opportunity.main(arguments) == 1
    assert "nonfuture" in capsys.readouterr().err


def test_digest_matching_but_truncated_list_body_is_not_a_readable_receipt(tmp_path, capsys):
    arguments, *_ = _inputs(tmp_path)
    damaged = b"\x1f\x8b"
    (tmp_path / "list-body").write_bytes(damaged)
    entry = tmp_path / "list-receipt"
    value = json.loads(entry.read_text())
    value["sha256"] = sha256(damaged).hexdigest()
    entry.write_text(json.dumps(value))
    assert opportunity.main(arguments) == 1
    assert "invalid gzip stream" in capsys.readouterr().err

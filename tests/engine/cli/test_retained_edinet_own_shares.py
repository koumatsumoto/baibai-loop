"""Read exact local original files through the existing source interpretation owner."""

import json
from datetime import UTC, date, datetime
from hashlib import sha256

import pytest
from tests.engine.machine_analysis.observations.financials.test_edinet_own_shares import (
    linked_own_share_inputs,
    own_share_inputs,
)

from baibai_engine.cli import opportunity
from baibai_engine.machine_analysis.observations.financials import edinet_own_shares

_AS_OF = date(2026, 4, 2)
_KNOWN_AT = datetime(2026, 4, 2, 4, tzinfo=UTC)


def _source_files(tmp_path, receipt, archive, *, prefix=""):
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
    arguments = []
    originals = {}
    for flag, content in files.items():
        flag = "--" + prefix + flag.removeprefix("--")
        path = tmp_path / flag.removeprefix("--")
        path.write_bytes(content)
        originals[path] = content
        arguments.extend((flag, str(path)))
    return arguments, originals


def _inputs(tmp_path):
    receipt, archive = own_share_inputs()
    arguments, originals = _source_files(tmp_path, receipt, archive)
    arguments = ["retained-edinet-own-shares", *arguments]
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


def test_partial_correction_paths_are_not_silently_ignored(tmp_path, capsys, monkeypatch):
    arguments, *_ = _inputs(tmp_path)
    arguments.extend(("--correction-list-body", str(tmp_path / "nonexistent")))

    def unexpected(*args, **kwargs):
        pytest.fail("an incomplete explicitly requested correction reached the source parser")

    monkeypatch.setattr(edinet_own_shares, "read_own_share_report", unexpected)
    assert opportunity.main(arguments) == 1
    assert "all four" in capsys.readouterr().err


def _linked_sources(tmp_path):
    receipt, archive, correction_receipt, correction_archive = linked_own_share_inputs()
    arguments, originals = _source_files(tmp_path, receipt, archive)
    correction_arguments, correction_originals = _source_files(
        tmp_path, correction_receipt, correction_archive, prefix="correction-"
    )
    cutoff = correction_archive.metadata.received_at_utc
    assert cutoff is not None
    arguments = [
        "retained-edinet-own-shares",
        *arguments,
        *correction_arguments,
        "--as-of",
        correction_receipt.doc_date.isoformat(),
        "--known-at",
        cutoff.isoformat(),
    ]
    return (
        arguments,
        originals | correction_originals,
        (receipt, archive),
        (correction_receipt, correction_archive),
        cutoff,
    )


def test_explicit_linked_correction_is_same_source_proof_without_replacing_original(
    tmp_path, capsys
):
    arguments, originals, original, correction, cutoff = _linked_sources(tmp_path)
    expected = edinet_own_shares.read_own_share_report(
        *original,
        as_of=correction[0].doc_date,
        known_at=cutoff,
        correction_list_receipt=correction[0],
        correction_archive=correction[1],
    ).model_dump(mode="json")
    assert opportunity.main(arguments) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == expected
    assert result["settlement_basis"] == "reported_month_end"
    assert result["original_disposals_reported_none"] is True
    assert result["correction"]["scope"] == "disposals_only_verified"
    assert result["archive_sha256"] != result["correction"]["archive_sha256"]
    assert {path: path.read_bytes() for path in originals} == originals


def test_correction_original_must_match_its_separate_pin(tmp_path, capsys, monkeypatch):
    arguments, *_ = _linked_sources(tmp_path)
    (tmp_path / "correction-archive").write_bytes(b"different correction")

    def unexpected(*args, **kwargs):
        pytest.fail("unverified correction reached the source parser")

    monkeypatch.setattr(edinet_own_shares, "read_own_share_report", unexpected)
    assert opportunity.main(arguments) == 1
    assert "archive bytes differ" in capsys.readouterr().err

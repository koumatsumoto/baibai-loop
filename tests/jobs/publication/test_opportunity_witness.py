"""One private witness of the actual delivered edition, never derived from stage alone."""

import json
from datetime import timedelta
from hashlib import sha256
from unittest.mock import Mock

import pytest
from tests.helpers.r2_store import CheckedMemoryR2Store
from tests.jobs.publication.test_opportunities import NOW, _save_finding

from baibai_engine.opportunities.store import read_current
from baibai_engine.primitives.json import encode_json
from baibai_engine.storage.objects.r2 import Boto3R2Store, LakePublishError, R2Error, RemoteObject
from baibai_jobs.cli import main
from baibai_jobs.publication.opportunities import (
    _project,
    bind_verified_edition,
    read_verified_assessments,
    read_verified_edition,
    record_verified_edition,
    witness_key,
)


def _inputs(db, *, market="JP", published_at=NOW, verified_at=None):
    rows = read_current(db, market)
    source = encode_json(
        {
            "schema_version": 1,
            "market": market,
            "records": [row.model_dump(mode="json") for row in rows],
        }
    ).encode()
    view = _project(rows, market, published_at=published_at)
    ids = [item.assessment_id for item in view.items]
    receipt = {
        "market": market,
        "count": len(ids),
        "generation": view.generation,
        "body_sha256": sha256(encode_json(view.model_dump(mode="json")).encode()).hexdigest(),
        "collection_published_at": view.model_dump(mode="json")["published_at"],
        "verified_at": (verified_at or published_at + timedelta(minutes=1)).isoformat(),
        "expected_ids_sha256": sha256(encode_json(sorted(ids)).encode()).hexdigest(),
        **({"assessment_id": ids[0]} if ids else {"status": "empty"}),
    }
    return dict(
        market=market,
        source_payload=source,
        source_sha256=sha256(source).hexdigest(),
        expected_ids_payload=encode_json(ids).encode(),
        verification_payload=encode_json(receipt).encode(),
    )


def _record(db, store, *, previous=None, **kwargs):
    bound = bind_verified_edition(**_inputs(db, **kwargs))
    result = record_verified_edition(bound, private=store, previous_body_sha256=previous)
    return bound, result


def _key(edition):
    return witness_key(edition.receipt.market, edition.receipt.body_sha256)


def test_actual_86_scope_shape_baseline_once_then_one_changed_envelope(tmp_path):
    # The observed prior research scope had 86 displayed rows and 3 hidden
    # unvalued signed rows. These synthetic envelopes preserve that actual shape,
    # not the prior reports' contents or an invented first-publication history.
    db = tmp_path / "source.sqlite"
    for number in range(1000, 1089):
        value = None if number >= 1086 else "0" if number == 1001 else "100"
        _save_finding(db, ticker=str(number), current_value_per_share=value)
    store = CheckedMemoryR2Store()
    initial, before = _record(db, store)
    assert len(initial.rows) == len(before.members) == len(before.new_envelopes) == 86
    assert before.previous_body_sha256 is None
    assert before.new_envelopes == initial.rows
    assert before.receipt.verified_at == (NOW + timedelta(minutes=1)).isoformat()
    assert [r.assessment.ticker for r in before.new_envelopes] == [
        str(i) for i in range(1000, 1086)
    ]
    assert before.new_envelopes[1].assessment.current_value_per_share == 0
    assert [m.assessment_id for m in before.members] == [r.assessment_id for r in initial.rows]
    assert [m.assessment_id for m in before.members] != sorted(
        m.assessment_id for m in before.members
    )
    assert all(m.origin_body_sha256 == before.receipt.body_sha256 for m in before.members)
    for row, member in zip(before.new_envelopes, before.members, strict=True):
        assert (
            member.reviewed_row_sha256
            == sha256(encode_json(row.model_dump(mode="json")).encode()).hexdigest()
        )
    assert store.put_keys == [_key(before)]
    first_bytes = store.values[_key(before)].body
    assert read_verified_edition(store, "JP", before.receipt.body_sha256) == before
    assert read_verified_assessments(store, before) == initial.rows

    next_time = NOW + timedelta(days=1)
    _save_finding(db, ticker="1000", when=next_time, reason="Later evidence.")
    updated, after = _record(db, store, previous=before.receipt.body_sha256, published_at=next_time)
    assert len(after.members) == 86
    assert after.previous_body_sha256 == before.receipt.body_sha256
    assert after.new_envelopes == updated.rows[:1]
    assert after.members[1:] == before.members[1:]
    assert after.members[0].origin_body_sha256 == after.receipt.body_sha256
    assert after.members[0].assessment_id != before.members[0].assessment_id
    assert store.put_keys == [_key(before), _key(after)]
    assert store.values[_key(before)].body == first_bytes
    store.get_keys.clear()
    # All 85 inherited rows are resolved through one origin read, not 85 reads
    # or walking the historical chain; the current row is in the current witness.
    reconstructed_rows = read_verified_assessments(store, after)
    assert reconstructed_rows == updated.rows
    assert store.get_keys == [_key(before)]
    reconstructed = _project(reconstructed_rows, "JP", published_at=next_time)
    assert reconstructed.generation == after.receipt.generation
    assert (
        sha256(encode_json(reconstructed.model_dump(mode="json")).encode()).hexdigest()
        == after.receipt.body_sha256
    )
    store.get_keys.clear()
    assert (
        read_verified_assessments(store, after, frozenset({after.members[0].assessment_id}))
        == updated.rows[:1]
    )
    assert not store.get_keys
    with pytest.raises(ValueError, match="not a member"):
        read_verified_assessments(store, after, frozenset({before.members[0].assessment_id}))
    assert not store.get_keys


def test_same_body_recheck_keeps_actual_first_retained_receipt(tmp_path):
    db = tmp_path / "source.sqlite"
    _save_finding(db, ticker="1000")
    _save_finding(db, ticker="1001")
    private = CheckedMemoryR2Store()
    bound, first = _record(db, private)
    recheck = _inputs(db, verified_at=NOW + timedelta(hours=1))
    receipt = json.loads(recheck["verification_payload"])
    receipt["assessment_id"] = bound.rows[1].assessment_id
    recheck["verification_payload"] = encode_json(receipt).encode()
    again = record_verified_edition(
        bind_verified_edition(**recheck),
        private=private,
        previous_body_sha256=first.receipt.body_sha256,
    )
    assert again == first
    assert private.put_keys == [_key(first)]


def test_full_reader_rechecks_order_and_exact_observed_wire_without_more_reads(tmp_path):
    db = tmp_path / "source.sqlite"
    _save_finding(db, ticker="1000")
    _save_finding(db, ticker="1001")
    store = CheckedMemoryR2Store()
    _, edition = _record(db, store)
    reordered = edition.model_copy(
        update={
            "members": tuple(reversed(edition.members)),
            "new_envelopes": tuple(reversed(edition.new_envelopes)),
        }
    )
    bad_generation = edition.model_copy(
        update={
            "receipt": edition.receipt.model_copy(update={"generation": "f" * 64}),
        }
    )
    store.get_keys.clear()
    for malformed in (reordered, bad_generation):
        with pytest.raises(LakePublishError, match="observed body"):
            read_verified_assessments(store, malformed)
    assert not store.get_keys


def test_a_b_a_same_assessment_id_new_review_envelope_and_body(tmp_path):
    db = tmp_path / "source.sqlite"
    store = CheckedMemoryR2Store()
    _save_finding(db, ticker="1000", reason="A.")
    _, a = _record(db, store)
    _save_finding(db, ticker="1000", reason="B.", when=NOW + timedelta(days=1))
    _, b = _record(db, store, previous=a.receipt.body_sha256, published_at=NOW + timedelta(days=1))
    _save_finding(db, ticker="1000", reason="A.", when=NOW + timedelta(days=2))
    _, later_a = _record(
        db, store, previous=b.receipt.body_sha256, published_at=NOW + timedelta(days=2)
    )
    assert a.receipt.generation == later_a.receipt.generation
    assert a.receipt.body_sha256 != later_a.receipt.body_sha256
    assert a.members[0].assessment_id == later_a.members[0].assessment_id
    assert a.members[0].reviewed_row_sha256 != later_a.members[0].reviewed_row_sha256
    assert later_a.new_envelopes[0].review.reviewed_at == NOW + timedelta(days=2)
    assert read_verified_assessments(store, a) == a.new_envelopes
    assert read_verified_assessments(store, later_a) == later_a.new_envelopes
    assert store.put_keys == [_key(a), _key(b), _key(later_a)]


def test_inherited_origin_is_direct_even_through_multiple_editions(tmp_path):
    db = tmp_path / "source.sqlite"
    store = CheckedMemoryR2Store()
    _save_finding(db, ticker="1000")
    _, first = _record(db, store)
    next_edition = first
    for i in range(1, 4):
        _save_finding(db, ticker="1001", reason=f"Revision {i}.", when=NOW + timedelta(days=i))
        _, next_edition = _record(
            db,
            store,
            previous=next_edition.receipt.body_sha256,
            published_at=NOW + timedelta(days=i),
        )
    assert next_edition.members[0] == first.members[0]
    store.get_keys.clear()
    assert read_verified_assessments(store, next_edition) == read_current(db, "JP")
    assert store.get_keys == [_key(first)]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("generation", "f" * 64),
        ("body_sha256", "e" * 64),
        ("count", 2),
        ("expected_ids_sha256", "d" * 64),
        ("assessment_id", "c" * 64),
        ("verified_at", "2020-01-01T00:00:00Z"),
        ("verified_at", "2026-12-10T01:00:00"),
        ("market", "US"),
        ("collection_published_at", "2026-12-09T00:00:00Z"),
    ],
)
def test_invalid_verifier_receipt_never_binds(tmp_path, field, value):
    db = tmp_path / "source.sqlite"
    _save_finding(db)
    kwargs = _inputs(db)
    receipt = json.loads(kwargs["verification_payload"])
    receipt[field] = value
    kwargs["verification_payload"] = encode_json(receipt).encode()
    with pytest.raises(ValueError, match=r"verified|verification|publication|timezone"):
        bind_verified_edition(**kwargs)


def test_source_and_expected_set_must_be_exact_before_io(tmp_path, monkeypatch, capsys):
    db = tmp_path / "source.sqlite"
    _save_finding(db)
    kwargs = _inputs(db)
    for name, value in (
        ("source_sha256", "f" * 64),
        ("expected_ids_payload", b"[]"),
        (
            "expected_ids_payload",
            encode_json([json.loads(kwargs["expected_ids_payload"])[0]] * 2).encode(),
        ),
    ):
        with pytest.raises(ValueError, match="verified"):
            bind_verified_edition(**{**kwargs, name: value})
    # A noncanonical source with its own hash is not the staged source bytes.
    alternate = kwargs["source_payload"] + b"\n"
    with pytest.raises(ValueError, match="exact staged form"):
        bind_verified_edition(
            **{
                **kwargs,
                "source_payload": alternate,
                "source_sha256": sha256(alternate).hexdigest(),
            }
        )
    from baibai_jobs.publication import opportunities

    monkeypatch.setattr(opportunities, "Boto3R2Store", lambda **kw: pytest.fail("R2 opened"))
    paths = {}
    for name in ("source_payload", "expected_ids_payload", "verification_payload"):
        paths[name] = tmp_path / name
        paths[name].write_bytes(kwargs[name])
    assert (
        main(
            [
                "publish-opportunities",
                "--record-verification",
                "--market",
                "JP",
                "--source-file",
                str(paths["source_payload"]),
                "--source-sha256",
                "f" * 64,
                "--expected-ids-file",
                str(paths["expected_ids_payload"]),
                "--verification-receipt",
                str(paths["verification_payload"]),
                "--baseline",
            ]
        )
        == 1
    )
    assert "witness failed" in capsys.readouterr().err

    future = json.loads(kwargs["verification_payload"])
    future["verified_at"] = "2099-01-01T00:00:00Z"
    paths["verification_payload"].write_bytes(encode_json(future).encode())
    assert (
        main(
            [
                "publish-opportunities",
                "--record-verification",
                "--market",
                "JP",
                "--source-file",
                str(paths["source_payload"]),
                "--source-sha256",
                kwargs["source_sha256"],
                "--expected-ids-file",
                str(paths["expected_ids_payload"]),
                "--verification-receipt",
                str(paths["verification_payload"]),
                "--baseline",
            ]
        )
        == 1
    )
    assert "witness failed" in capsys.readouterr().err


@pytest.mark.parametrize(
    "options",
    [
        ["--record-verification"],
        [
            "--record-verification",
            "--source-file",
            "SOURCE",
            "--expected-ids-file",
            "IDS",
            "--verification-receipt",
            "RECEIPT",
        ],
        [
            "--record-verification",
            "--source-file",
            "SOURCE",
            "--expected-ids-file",
            "IDS",
            "--verification-receipt",
            "RECEIPT",
            "--baseline",
            "--previous-body-sha256",
            "a" * 64,
        ],
        ["--record-verification", "--stage-reviewed"],
        ["--source-file", "SOURCE"],
        ["--baseline"],
    ],
)
def test_witness_mode_never_falls_through_to_publication(options, monkeypatch):
    from baibai_jobs.publication import opportunities

    monkeypatch.setattr(opportunities, "Boto3R2Store", lambda **kw: pytest.fail("R2 opened"))
    with pytest.raises(SystemExit) as result:
        main(["publish-opportunities", "--market", "JP", "--source-sha256", "a" * 64, *options])
    assert result.value.code == 2


def test_previous_missing_cross_market_or_later_stops_without_write(tmp_path):
    db = tmp_path / "source.sqlite"
    _save_finding(db, ticker="1000")
    _save_finding(db, market="US", ticker="AAA")
    store = CheckedMemoryR2Store()
    _, us = _record(db, store, market="US")
    bound = bind_verified_edition(**_inputs(db))
    for prior in ("f" * 64, us.receipt.body_sha256):
        with pytest.raises(ValueError, match="predecessor"):
            record_verified_edition(bound, private=store, previous_body_sha256=prior)
    _, future = _record(db, store, published_at=NOW + timedelta(days=1))
    with pytest.raises(ValueError, match="predecessor"):
        record_verified_edition(
            bound, private=store, previous_body_sha256=future.receipt.body_sha256
        )
    assert store.put_keys == [_key(us), _key(future)]


def test_same_wire_different_hidden_source_does_not_replace_witness(tmp_path):
    db = tmp_path / "source.sqlite"
    _save_finding(db, ticker="1000")
    _save_finding(db, ticker="1001", current_value_per_share=None)
    store = CheckedMemoryR2Store()
    _, first = _record(db, store)
    _save_finding(
        db,
        ticker="1001",
        current_value_per_share=None,
        reason="Only hidden source changes.",
        when=NOW + timedelta(hours=1),
    )
    changed = bind_verified_edition(**_inputs(db, published_at=NOW + timedelta(hours=1)))
    # The current publisher would retain the unchanged served body clock; using
    # that old clock with a later review cannot pass source projection. A same-
    # clock hidden difference is tested with a separately valid held source.
    hidden = tmp_path / "other.sqlite"
    _save_finding(hidden, ticker="1000")
    _save_finding(hidden, ticker="1001", current_value_per_share=None, reason="Other hidden row.")
    other = bind_verified_edition(**_inputs(hidden))
    assert other.source_sha256 != first.source_sha256
    assert other.receipt.body_sha256 == first.receipt.body_sha256
    assert changed.receipt.body_sha256 != first.receipt.body_sha256
    with pytest.raises(LakePublishError, match="conflicts"):
        record_verified_edition(other, private=store, previous_body_sha256=None)
    assert store.put_keys == [_key(first)]


def test_empty_verified_edition_keeps_no_hidden_envelopes(tmp_path):
    db = tmp_path / "source.sqlite"
    _save_finding(db, current_value_per_share=None)
    private = CheckedMemoryR2Store()
    _, result = _record(db, private)
    assert result.receipt.status == "empty"
    assert not result.members
    assert not result.new_envelopes
    assert private.put_keys == [_key(result)]


@pytest.mark.parametrize("status", [403, 429])
def test_explicit_write_rejection_never_retries_or_republishes(tmp_path, status):
    db = tmp_path / "source.sqlite"
    _save_finding(db)
    bound = bind_verified_edition(**_inputs(db))

    class Rejected(CheckedMemoryR2Store):
        def put_file(self, key, *args, **kwargs):
            self.put_keys.append(key)
            raise R2Error("rejected", http_status=status)

    private = Rejected()
    key = witness_key("JP", bound.receipt.body_sha256)
    with pytest.raises(R2Error):
        record_verified_edition(bound, private=private, previous_body_sha256=None)
    assert private.get_keys == [key]
    assert private.put_keys == [key]
    assert not private.values


def test_witness_cli_stops_after_explicit_write_rejection(tmp_path, monkeypatch, capsys):
    from botocore.exceptions import ClientError

    db = tmp_path / "source.sqlite"
    _save_finding(db)
    kwargs = _inputs(db)
    paths = {}
    for name in ("source_payload", "expected_ids_payload", "verification_payload"):
        paths[name] = tmp_path / name
        paths[name].write_bytes(kwargs[name])

    monkeypatch.setenv("R2_ACCOUNT_ID", "a" * 32)
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "fake")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "fake")
    monkeypatch.setenv("R2_STORES_BUCKET", "private")
    monkeypatch.delenv("R2_STOP_ON_REJECTION", raising=False)
    monkeypatch.delenv("R2_REJECTION_STOP_FILE", raising=False)
    client = Mock()
    client.get_object.side_effect = ClientError(
        {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
        "GetObject",
    )
    client.put_object.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}},
        "PutObject",
    )
    monkeypatch.setattr(Boto3R2Store, "_client", lambda *_args, **_kwargs: client)
    assert (
        main(
            [
                "publish-opportunities",
                "--record-verification",
                "--market",
                "JP",
                "--source-file",
                str(paths["source_payload"]),
                "--source-sha256",
                kwargs["source_sha256"],
                "--expected-ids-file",
                str(paths["expected_ids_payload"]),
                "--verification-receipt",
                str(paths["verification_payload"]),
                "--baseline",
            ]
        )
        == 1
    )
    assert [call[0] for call in client.method_calls] == ["get_object", "put_object"]
    assert client.put_object.call_args.kwargs["IfNoneMatch"] == "*"
    assert client.put_object.call_args.kwargs["Key"] == client.get_object.call_args.kwargs["Key"]
    captured = capsys.readouterr()
    assert not captured.out
    assert "witness failed: R2OperationStopped" in captured.err


def test_lost_ack_exact_readback_and_resume_same_receipt_no_duplicate(tmp_path):
    db = tmp_path / "source.sqlite"
    _save_finding(db)
    bound = bind_verified_edition(**_inputs(db))

    class LostAck(CheckedMemoryR2Store):
        def put_file(self, *args, **kwargs):
            super().put_file(*args, **kwargs)
            raise LakePublishError("acknowledgement lost")

    private = LostAck()
    first = record_verified_edition(bound, private=private, previous_body_sha256=None)
    assert read_verified_edition(private, "JP", first.receipt.body_sha256) == first
    again = record_verified_edition(bound, private=private, previous_body_sha256=None)
    assert again == first
    assert private.put_keys == [_key(first)]


def test_native_r2_exact_write_and_readback_are_single_attempt(tmp_path):
    db = tmp_path / "source.sqlite"
    _save_finding(db)
    bound = bind_verified_edition(**_inputs(db))
    store = Mock(spec=Boto3R2Store)
    store.get_checked_object.return_value = None
    bodies = []

    def put(key, path, **kwargs):
        body = path.read_bytes()
        bodies.append(body)
        assert kwargs["if_none_match"] is True
        assert kwargs["if_match"] is None
        assert kwargs["single_attempt"] is True
        assert kwargs["defer_head_to_readback"] is True
        assert kwargs["sha256"] == sha256(body).hexdigest()
        return RemoteObject("etag", len(body), {"sha256": kwargs["sha256"]}, "application/json")

    def read(key, *, sha256, max_bytes, single_attempt):
        body = bodies[0]
        assert single_attempt is True
        assert len(body) <= max_bytes
        return body, RemoteObject("etag", len(body), {"sha256": sha256}, "application/json")

    store.put_file.side_effect = put
    store.get_verified_object.side_effect = read
    result = record_verified_edition(bound, private=store, previous_body_sha256=None)
    assert store.get_checked_object.call_count == 1
    assert store.put_file.call_count == 1
    assert store.get_verified_object.call_count == 1
    assert store.put_file.call_args.args[0] == _key(result)
    assert not store.head.called


def test_ambiguous_staged_source_is_rejected_before_verified_binding(tmp_path):
    db = tmp_path / "source.sqlite"
    _save_finding(db)
    kwargs = _inputs(db)
    original = kwargs["source_payload"]
    bad = original.replace(b'"quote_price":"100"', b'"quote_price":"999","quote_price":"100"')
    assert bad != original
    assert json.loads(bad) == json.loads(original)
    with pytest.raises(ValueError, match="invalid reviewed source collection"):
        bind_verified_edition(
            **{
                **kwargs,
                "source_payload": bad,
                "source_sha256": sha256(bad).hexdigest(),
            }
        )

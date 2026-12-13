"""Independent financial L1 publication, retries and source-native change semantics."""

import gzip
import hashlib
import io
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber
from tests.helpers.r2_store import MemoryR2Store

import baibai_engine.data_collection.providers.jquants.contracts as contracts
from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage, complete_request
from baibai_engine.data_collection.providers.jquants.financial_native import (
    HEAD_KEY,
    PREFIX,
    FinancialAttempt,
    FinancialL1,
    FixedFinancialL1,
)
from baibai_engine.data_collection.providers.jquants.full_day_native import full_day_content_facts
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakeCASConflict,
    LakePublishError,
    R2Error,
    R2OperationStopped,
)

DAY = date(2026, 11, 1)
AT = datetime(2026, 11, 2, tzinfo=UTC)


def attempt(identity, value=1, *, at=AT, day=DAY, partial=False, no_pages=False):
    body = {"data": [{"Code": "13010", "DiscDate": day.isoformat(), "DiscNo": "1", "Sales": value}]}
    if partial:
        body["pagination_key"] = "next"
    pages = (
        ()
        if no_pages
        else (
            JQuantsPage(
                "financial_summaries", {"date": day.isoformat()}, at, json.dumps(body).encode()
            ),
        )
    )
    return FinancialAttempt(
        identity, day, at, pages, "interrupted" if partial or no_pages else None
    )


@pytest.fixture
def owner(tmp_path):
    result = FinancialL1(MemoryR2Store(), tmp_path)
    result.initialize()
    return result


def packs(owner):
    return [key for key in owner.store.values if key.startswith(PREFIX + "packs/")]


def test_complete_request_equivalence_preserves_values_unknowns_and_duplicates():
    contract = FixedFinancialL1.contract
    a = attempt("a")
    first = a.pages[0]
    records = json.loads(first.body)["data"]
    paged = complete_request(
        (
            replace(first, body=json.dumps({"data": [], "pagination_key": "x"}).encode()),
            replace(
                first,
                query={**first.query, "pagination_key": "x"},
                body=json.dumps({"data": records}).encode(),
            ),
        )
    )
    digest, row_count = full_day_content_facts(paged, contract)
    assert row_count == len(records)
    assert full_day_content_facts(complete_request(a.pages), contract) == (digest, row_count)
    for extra in (None, 0, "", False):
        changed = replace(
            first, body=json.dumps({"data": [{**records[0], "Unknown": extra}]}).encode()
        )
        changed_digest, changed_count = full_day_content_facts(
            complete_request((changed,)), contract
        )
        assert changed_digest != digest
        assert changed_count == row_count
    duplicate = replace(first, body=json.dumps({"data": records + records}).encode())
    duplicate_digest, duplicate_count = full_day_content_facts(
        complete_request((duplicate,)), contract
    )
    assert duplicate_digest != digest
    assert duplicate_count == 2 * row_count
    extra_envelope = replace(first, body=json.dumps({"data": records, "Unknown": None}).encode())
    assert full_day_content_facts(complete_request((extra_envelope,)), contract)[0] != digest


def test_equal_changes_and_return_to_prior_content(owner):
    assert owner.commit([attempt("a")])["changed"] == ["a"]
    first = owner.fixed()
    first_packs = packs(owner)
    repeated = owner.commit([attempt("a"), attempt("a2", at=AT + timedelta(hours=1))])
    assert repeated["retried"] == ["a"]
    assert repeated["equal"] == ["a2"]
    assert packs(owner) == first_packs
    state = owner.fixed().value()["scopes"][DAY.isoformat()]
    assert state["adopted"] == "a"
    assert state["confirmed_at"] > state["changed_at"]
    assert owner.commit([attempt("b", 2, at=AT + timedelta(hours=2))])["changed"] == ["b"]
    assert owner.commit([attempt("a3", at=AT + timedelta(hours=3))])["changed"] == ["a3"]
    assert len(packs(owner)) == 3
    assert [item.request_id for item in first.requests(owner.store, days=[DAY])] == ["a"]
    assert [item.request_id for item in owner.fixed().requests(owner.store, days=[DAY])] == ["a3"]
    before = len(owner.store.put_keys)
    assert owner.commit([attempt("a3", at=AT + timedelta(hours=3))])["retried"] == ["a3"]
    assert len(owner.store.put_keys) == before
    with pytest.raises(ValueError, match="identity conflicts"):
        owner.commit([attempt("a3", 5, at=AT + timedelta(hours=3))])


@pytest.mark.parametrize("no_pages", [False, True])
def test_failure_then_equal_success_updates_plan_and_fixed_incomplete(owner, no_pages):
    owner.commit([attempt("a")])
    failed = attempt("f", at=AT + timedelta(hours=1), partial=not no_pages, no_pages=no_pages)
    assert owner.commit([failed])["failed"] == ["f"]
    fixed_failure = owner.fixed()
    end = DAY + timedelta(days=10)
    assert DAY in fixed_failure.plan(start=DAY, end=end, revision_overlap_days=0)
    assert [r.request_id for r in fixed_failure.requests(owner.store, days=[DAY])] == ["a", "f"]
    count = len(packs(owner))
    assert owner.commit([attempt("equal", at=AT + timedelta(hours=2))])["equal"] == ["equal"]
    assert len(packs(owner)) == count
    assert DAY not in owner.fixed().plan(start=DAY, end=end, revision_overlap_days=0)
    assert [r.request_id for r in owner.fixed().requests(owner.store, days=[DAY])] == ["a"]
    assert [r.request_id for r in fixed_failure.requests(owner.store, days=[DAY])] == ["a", "f"]


def test_late_and_same_clock_attempts_do_not_roll_back(owner):
    owner.commit([attempt("new", 2, at=AT + timedelta(hours=2))])
    assert owner.commit([attempt("late", 1)])["held"] == ["late"]
    assert owner.commit([attempt("same", 3, at=AT + timedelta(hours=2))])["held"] == ["same"]
    assert owner.fixed().value()["scopes"][DAY.isoformat()]["adopted"] == "new"
    # The business period is old, but this is a genuinely newer receipt.
    assert owner.commit([attempt("correction", 4, at=AT + timedelta(hours=3))])["changed"] == [
        "correction"
    ]


def test_normal_empty_is_a_completed_replacement(owner):
    owner.commit([attempt("a")])
    empty = attempt("empty", at=AT + timedelta(hours=1))
    empty = replace(empty, pages=(replace(empty.pages[0], body=b'{"data": []}'),))
    assert owner.commit([empty])["changed"] == ["empty"]
    assert next(owner.fixed().requests(owner.store, days=[DAY])).request.records() == []


@pytest.mark.parametrize(
    "body",
    [
        *(
            b'{"data":[{"Sales":' + number + b"}]}"
            for number in (b"NaN", b"Infinity", b"-Infinity", b"1e309", b"-1e309")
        ),
        b'{"data":[{"Unknown":"\\ud800"}]}',
        b'{"data":[],"extra":{"\\udfff":["value"]}}',
    ],
)
def test_invalid_body_is_retained_without_blocking_other_attempts_in_the_batch(owner, body):
    days = [DAY + timedelta(days=offset) for offset in range(3)]
    good_first = attempt("first", day=days[0])
    bad = attempt("bad", day=days[1])
    bad = replace(bad, pages=(replace(bad.pages[0], body=body),))
    good_last = attempt("last", day=days[2])

    report = owner.commit([good_first, bad, good_last])
    assert report["changed"] == ["first", "last"]
    assert report["failed"] == ["bad"]
    fixed = FinancialL1(owner.store, owner.directory / "fresh-reader").resume()
    assert fixed.value()["scopes"][days[1].isoformat()]["failure"] == "bad"
    retained = {item.request_id: item for item in fixed.requests(owner.store, days=days)}
    assert retained["first"].request.records() == complete_request(good_first.pages).records()
    assert retained["last"].request.records() == complete_request(good_last.pages).records()
    assert retained["bad"].request is None
    assert retained["bad"].error == "incomplete request"
    stored = [
        raw
        for key in packs(owner)
        for raw in json.loads(gzip.decompress(owner.store.values[key].body))
    ]
    assert next(raw for raw in stored if raw["request_id"] == "bad") == bad.value()


class FailPacks(MemoryR2Store):
    fail = True
    uploaded = False

    def put_file(self, key, path, **kwargs):
        if "/packs/" in key and self.fail:
            if self.uploaded:
                super().put_file(key, path, **kwargs)
            raise R2Error("lost acknowledgement")
        return super().put_file(key, path, **kwargs)


def test_pack_failure_never_publishes_a_head_requiring_the_lost_work_directory(tmp_path):
    store = FailPacks()
    owner = FinancialL1(store, tmp_path / "work")
    owner.initialize()
    before = owner.fixed()
    with pytest.raises(R2Error):
        owner.commit([attempt("uncommitted")])
    fresh = FinancialL1(store, tmp_path / "fresh")
    assert fresh.resume().payload == before.payload
    assert fresh.fixed().plan(start=DAY, end=DAY, revision_overlap_days=0) == (DAY,)
    store.fail = False
    assert fresh.commit([attempt("new-receipt")])["changed"] == ["new-receipt"]
    assert set(fresh.fixed().value()["receipts"]) == {"new-receipt"}


class FailHead(MemoryR2Store):
    fail_head = False
    uploaded = False

    def put_file(self, key, path, **kwargs):
        if key == HEAD_KEY and self.fail_head:
            if self.uploaded:
                super().put_file(key, path, **kwargs)
            raise R2Error("lost head acknowledgement")
        return super().put_file(key, path, **kwargs)


def test_pack_before_unpublished_head_is_unreferenced_and_fresh_runner_can_continue(tmp_path):
    store = FailHead()
    owner = FinancialL1(store, tmp_path / "first")
    owner.initialize()
    before = owner.fixed()
    store.fail_head = True
    with pytest.raises(R2Error):
        owner.commit([attempt("uncommitted")])
    assert len(packs(owner)) == 1
    fresh = FinancialL1(store, tmp_path / "fresh")
    assert fresh.resume().payload == before.payload
    assert list(fresh.fixed().requests(store, days=[DAY])) == []
    store.fail_head = False
    fresh.commit([attempt("new-receipt", at=AT + timedelta(hours=1))])
    assert len(packs(fresh)) == 2
    assert [item.request_id for item in fresh.fixed().requests(store, days=[DAY])] == [
        "new-receipt"
    ]


def test_lost_head_response_is_read_back_without_republishing_or_refetching(tmp_path):
    store = FailHead()
    owner = FinancialL1(store, tmp_path / "first")
    owner.initialize()
    store.fail_head = store.uploaded = True
    assert owner.commit([attempt("a")])["changed"] == ["a"]
    assert [
        item.request_id
        for item in FinancialL1(store, tmp_path / "fresh").resume().requests(store, days=[DAY])
    ] == ["a"]
    assert len(packs(owner)) == 1


def test_head_cas_conflict_never_overwrites_another_writer(tmp_path, monkeypatch):
    import baibai_engine.data_collection.providers.jquants.financial_native as native

    store = MemoryR2Store()
    first = FinancialL1(store, tmp_path / "first")
    first.initialize()
    other = FinancialL1(store, tmp_path / "other")
    build = native.FinancialL1._packs

    def race(owner, rows, value):
        result = build(owner, rows, value)
        if owner is first:
            other.commit([attempt("rival", value=2, at=AT + timedelta(hours=1))])
        return result

    monkeypatch.setattr(native.FinancialL1, "_packs", race)
    with pytest.raises(LakeCASConflict):
        first.commit([attempt("stale")])
    assert set(other.fixed().value()["receipts"]) == {"rival"}
    assert [item.request_id for item in other.fixed().requests(store, days=[DAY])] == ["rival"]
    assert len(packs(other)) == 2


def test_legacy_pending_head_requires_explicit_recovery_instead_of_silent_adoption(tmp_path):
    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "first")
    owner.initialize()
    value = owner.fixed().value()
    value["pending"] = {"packs": ["unknown"], "days": [DAY.isoformat()], "next": value.copy()}
    store.store_object(HEAD_KEY, json.dumps(value).encode())
    fresh = FinancialL1(store, tmp_path / "fresh")
    with pytest.raises(LakePublishError, match=r"legacy pending.*explicit recovery"):
        fresh.resume()
    with pytest.raises(LakePublishError, match=r"legacy pending.*explicit recovery"):
        fresh.fixed()


def test_lost_put_response_is_verified_without_new_request(tmp_path):
    store = FailPacks()
    store.uploaded = True
    owner = FinancialL1(store, tmp_path)
    owner.initialize()
    assert owner.commit([attempt("a")])["changed"] == ["a"]
    assert owner.fixed().value()["pending"] is None
    assert len(packs(owner)) == 1


def test_packs_stage_canonical_receipts_once_at_the_v1_boundary(owner, monkeypatch):
    import baibai_engine.data_collection.providers.jquants.full_day_native as full_day
    from baibai_engine.data_collection.providers.jquants.native_objects import _json

    writes = []
    write = Path.write_bytes

    def record(path, data):
        writes.append(path)
        return write(path, data)

    first = attempt("開示")
    partial = attempt("partial", day=DAY + timedelta(days=1), partial=True)
    last = attempt("last", day=DAY + timedelta(days=2))
    pair = _json([first.value(), partial.value()])
    monkeypatch.setattr(full_day, "MAX_PACK_BYTES", len(pair) + 1)
    monkeypatch.setattr(Path, "write_bytes", record)
    report = owner.commit([first, partial, last])
    assert report["changed"] == ["開示", "last"]
    assert report["failed"] == ["partial"]
    receipts = owner.fixed().value()["receipts"]
    for expected, items in [(pair, [first, partial]), (_json([last.value()]), [last])]:
        body = gzip.compress(expected, mtime=0)
        digest = hashlib.sha256(body).hexdigest()
        assert owner.store.values[PREFIX + f"packs/{digest}.json.gz"].body == body
        assert writes.count(owner.directory / f"{digest}.object") == 1
        for item in items:
            assert receipts[item.request_id]["pack"] == digest


def test_packs_are_bounded_and_no_single_request_is_truncated(owner, monkeypatch):
    import baibai_engine.data_collection.providers.jquants.full_day_native as full_day

    monkeypatch.setattr(full_day, "MAX_PACK_BYTES", 600)
    owner.commit([attempt("a"), attempt("b", day=DAY + timedelta(days=1))])
    assert len(packs(owner)) == 2
    before = owner.fixed().content_id
    with pytest.raises(ValueError, match="exceeds pack limit"):
        owner.commit(
            [
                attempt("c", day=DAY + timedelta(days=2)),
                attempt("d", day=DAY + timedelta(days=3)),
                attempt("big", "x" * 2000, at=AT + timedelta(hours=1)),
            ]
        )
    assert owner.fixed().content_id == before
    assert len(packs(owner)) == 2


def test_missing_or_corrupt_head_is_not_an_empty_source(owner):
    owner.commit([attempt("a")])
    del owner.store.values[HEAD_KEY]
    with pytest.raises(LakePublishError, match="not initialized"):
        owner.fixed()


def test_filtered_query_is_not_a_full_day(owner):
    item = attempt("a")
    filtered = replace(
        item, pages=(replace(item.pages[0], query={"date": DAY.isoformat(), "code": "13010"}),)
    )
    with pytest.raises(ValueError, match="unfiltered"):
        owner.commit([filtered])


def test_older_equal_confirmation_retry_never_stores_a_body(owner):
    owner.commit([attempt("a")])
    equal = attempt("a2", at=AT + timedelta(hours=1))
    owner.commit([equal])
    owner.commit([attempt("a3", at=AT + timedelta(hours=2))])
    before = len(packs(owner))
    assert owner.commit([equal])["retried"] == ["a2"]
    assert len(packs(owner)) == before
    assert "pack" not in owner.fixed().value()["receipts"]["a2"]
    with pytest.raises(ValueError, match="identity conflicts"):
        owner.commit([replace(equal, failure="changed metadata")])


def test_lost_head_cannot_be_reinitialized_over_retained_originals(owner):
    owner.commit([attempt("a")])
    del owner.store.values[HEAD_KEY]
    with pytest.raises(ValueError, match="restore its head"):
        owner.initialize()


def test_success_older_than_known_failure_is_held_until_recheck(owner):
    owner.commit([attempt("f", at=AT + timedelta(hours=1), partial=True)])
    assert owner.commit([attempt("old", at=AT)])["held"] == ["old"]
    assert [item.request_id for item in owner.fixed().requests(owner.store, days=[DAY])] == ["f"]
    assert owner.commit([attempt("fresh", at=AT + timedelta(hours=2))])["changed"] == ["fresh"]


def test_same_clock_conflict_is_fixed_as_missing_and_planned_for_recheck(owner):
    owner.commit([attempt("a")])
    owner.commit([attempt("conflict", 2)])
    fixed = owner.fixed()
    assert DAY in fixed.plan(start=DAY, end=DAY + timedelta(days=10), revision_overlap_days=0)
    requests = list(fixed.requests(owner.store, days=[DAY]))
    assert [item.request_id for item in requests] == ["a", "conflict"]
    assert requests[0].request is not None
    assert requests[1].request is None
    owner.commit([attempt("confirmed", at=AT + timedelta(hours=1))])
    assert DAY not in owner.fixed().plan(
        start=DAY, end=DAY + timedelta(days=10), revision_overlap_days=0
    )
    assert len(list(owner.fixed().requests(owner.store, days=[DAY]))) == 1


def test_migrated_receipt_preserves_unknown_start_without_fabrication(owner):
    migrated = replace(attempt("old"), attempted_at=None)
    raw = migrated.value()
    assert raw["attempted_at"] is None
    assert FinancialAttempt.from_value(raw) == migrated
    assert owner.commit([migrated])["changed"] == ["old"]
    fixed = owner.fixed()
    assert fixed.value()["scopes"][DAY.isoformat()]["changed_at"] == AT.isoformat()
    retained = next(fixed.requests(owner.store, days=[DAY]))
    assert retained.request.received_at == AT
    assert owner.commit([migrated])["retried"] == ["old"]
    with pytest.raises(ValueError, match="without pages"):
        replace(migrated, pages=())


@pytest.mark.parametrize(
    "body",
    [
        '{"data":[{"日本語":["😀",null,true,false,1,1.5]}]}'.encode(),
        b'{"data":[{"text":"\\ud83d\\ude00"}]}',
        b'{"data":[{"text":"\\\\ud800"}]}',
        b'{"data":[]}',
    ],
)
def test_valid_unicode_keeps_content_hash_and_raw_identity(owner, body, monkeypatch):
    original = attempt("normal")
    original = replace(original, pages=(replace(original.pages[0], body=body),))
    raw = original.value()
    with monkeypatch.context() as baseline:
        baseline.setattr(contracts, "_require_unicode_scalars", lambda value: None)
        previous = full_day_content_facts(complete_request(original.pages), owner.contract)
    assert full_day_content_facts(complete_request(original.pages), owner.contract) == previous
    assert original.value() == raw


def test_fixed_pack_atomic_get_and_legacy_reads_preserve_old_receipts(owner):
    owner.commit([attempt("a"), attempt("f", day=DAY + timedelta(days=1), partial=True)])
    fixed = owner.fixed()
    original_payload = fixed.payload
    owner.commit([attempt("correction", 2, at=AT + timedelta(hours=1))])
    store = owner.store
    legacy = SimpleNamespace(head=store.head, get_bytes=store.get_bytes)
    days = [DAY, DAY + timedelta(days=1)]
    store.head_keys.clear()
    store.get_keys.clear()
    previous = tuple(fixed.requests(legacy, days=days))
    assert len(store.get_keys) == 1  # Both selected receipts share one pack.
    pack_key = store.get_keys[0]
    assert store.head_keys == [pack_key, pack_key]

    store.head_keys.clear()
    store.get_keys.clear()
    assert tuple(fixed.requests(store, days=days)) == previous
    assert store.get_keys == [pack_key]
    assert store.head_keys == []
    assert [item.request_id for item in previous] == ["a", "f"]
    assert previous[1].request is None
    assert fixed.payload == original_payload
    current = owner.fixed()
    assert store.head_keys == [HEAD_KEY, HEAD_KEY]
    assert store.get_keys == [pack_key, HEAD_KEY]
    assert next(current.requests(store, days=[DAY])).request_id == "correction"


@pytest.mark.parametrize("fault", ["missing", "bytes", "size", "metadata_hash", "path_hash"])
def test_atomic_pack_read_preserves_integrity_failures(owner, monkeypatch, fault):
    owner.commit([attempt("a")])
    fixed = owner.fixed()
    pack_key = packs(owner)[0]
    payload, remote = owner.store.get_bytes_with_metadata(pack_key)
    if fault == "missing":
        response = None
    elif fault == "bytes":
        response = (payload[:-1] + bytes([payload[-1] ^ 1]), remote)
    elif fault == "size":
        response = (payload, replace(remote, size=remote.size + 1))
    elif fault == "metadata_hash":
        response = (payload, replace(remote, metadata={}))
    else:
        changed = gzip.compress(b"[]", mtime=0)
        response = (
            changed,
            replace(
                remote, size=len(changed), metadata={"sha256": hashlib.sha256(changed).hexdigest()}
            ),
        )
    monkeypatch.setattr(owner.store, "get_bytes_with_metadata", lambda key: response)
    with pytest.raises(LakePublishError):
        list(fixed.requests(owner.store, days=[DAY]))


def test_atomic_pack_failure_is_not_cached_or_replaced_with_empty(owner, monkeypatch):
    owner.commit([attempt("a")])
    fixed = owner.fixed()
    read = owner.store.get_bytes_with_metadata

    def unavailable(key):
        raise R2Error("temporary transport failure")

    monkeypatch.setattr(owner.store, "get_bytes_with_metadata", unavailable)
    with pytest.raises(R2Error, match="temporary transport failure"):
        list(fixed.requests(owner.store, days=[DAY]))
    monkeypatch.setattr(owner.store, "get_bytes_with_metadata", read)
    assert next(fixed.requests(owner.store, days=[DAY])).request_id == "a"


@pytest.mark.parametrize("fault", ["fingerprint", "membership"])
def test_atomic_pack_still_checks_selected_receipts(owner, fault):
    owner.commit([attempt("a")])
    fixed = owner.fixed()
    value = fixed.value()
    if fault == "fingerprint":
        value["receipts"]["a"]["fingerprint"] = "0" * 64
    else:
        value["scopes"][DAY.isoformat()]["adopted"] = "absent"
        value["receipts"]["absent"] = value["receipts"]["a"]
    altered = replace(fixed, payload=json.dumps(value).encode())
    with pytest.raises(LakePublishError, match=r"fixed head|lacks a fixed receipt"):
        list(altered.requests(owner.store, days=[DAY]))


@pytest.fixture
def pack_wire(monkeypatch):
    store = Boto3R2Store(
        bucket="local-fixture",
        env={
            "R2_ACCOUNT_ID": "a" * 32,
            "R2_ACCESS_KEY_ID": "fixture",
            "R2_SECRET_ACCESS_KEY": "fixture",
            "R2_STOP_ON_REJECTION": "1",
        },
    )
    client = store._client()
    monkeypatch.setattr(store, "_client", lambda *_: client)
    try:
        with Stubber(client) as stub:
            yield store, stub
            stub.assert_no_pending_responses()
    finally:
        store.close()


def test_fixed_pack_uses_one_real_adapter_get_and_closes_body(owner, pack_wire):
    owner.commit([attempt("a")])
    fixed = owner.fixed()
    key = packs(owner)[0]
    payload, remote = owner.store.get_bytes_with_metadata(key)
    store, stub = pack_wire
    stream = io.BytesIO(payload)
    stub.add_response(
        "get_object",
        {
            "Body": StreamingBody(stream, len(payload)),
            "ETag": '"different-etag-same-content"',
            "ContentLength": len(payload),
            "Metadata": dict(remote.metadata),
        },
        {"Bucket": "local-fixture", "Key": key},
    )
    assert tuple(fixed.requests(store, days=[DAY])) == tuple(
        fixed.requests(owner.store, days=[DAY])
    )
    assert stream.closed


@pytest.mark.parametrize("status", [403, 429])
def test_fixed_pack_get_keeps_rejection_stop_and_blocks_next_request(owner, pack_wire, status):
    owner.commit([attempt("a")])
    fixed = owner.fixed()
    store, stub = pack_wire
    stub.add_client_error(
        "get_object",
        service_error_code=str(status),
        http_status_code=status,
        expected_params={"Bucket": "local-fixture", "Key": packs(owner)[0]},
    )
    with pytest.raises(R2OperationStopped, match=f"HTTP {status}"):
        list(fixed.requests(store, days=[DAY]))
    with pytest.raises(R2OperationStopped, match="previously stopped"):
        list(fixed.requests(store, days=[DAY]))

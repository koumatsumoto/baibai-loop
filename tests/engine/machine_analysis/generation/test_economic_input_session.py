"""A normal retain/rebuild pair reuses only its own verified immutable metadata."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from io import BytesIO

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from tests.engine.machine_analysis.generation.test_economic_fixed_inputs import (
    ASOF,
    EVALUATED,
    current,
    freeze,
    root,
    run,
    seed,
)
from tests.engine.machine_analysis.generation.test_economic_fixed_transport import seed_months
from tests.helpers.r2_store import MemoryR2Store
from tests.helpers.tradingview_market import capture

from baibai_engine.data_collection.providers.tradingview.market_receipts import (
    retain_market_capture,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.generation import economic_inputs as inputs
from baibai_engine.machine_analysis.generation.runners.reading_rules import DEFAULT_RULES_PATH
from baibai_engine.storage.objects.json import MAX_PRIVATE_OBJECT_BYTES, put_private
from baibai_engine.storage.objects.r2 import Boto3R2Store, LakePublishError, R2Error


def retain(session, path, **kwargs):
    return session.retain(path, as_of=ASOF, evaluation_time=EVALUATED, **kwargs)


def assert_closed(session):
    assert session._state == "closed"
    assert session._saved_json is None
    assert session._objects._payloads == {}
    assert session._objects._bytes == 0


def test_session_preserves_identity_context_and_halves_warm_metadata_reads(tmp_path):
    path = tmp_path / "economic.sqlite"
    seed_months(path)
    run(path, "latest-failed")
    with closing(initialize_database(path)) as connection:
        retain_market_capture(connection, capture(receipt_id="failed", error=True))
    before = path.read_bytes()
    store = MemoryR2Store()
    saved = freeze(store, path)
    expected = inputs.rebuild_economic_input(store, path, saved)
    count = len(root(store, saved)["months"]) + 1
    store.head_keys.clear()
    store.get_keys.clear()
    store.put_keys.clear()
    session = inputs.EconomicInputSession(store)
    assert retain(session, path) == saved
    assert len(store.head_keys) == len(store.get_keys) == count
    assert session.rebuild(path, saved) == expected
    assert len(store.head_keys) == len(store.get_keys) == count
    assert not store.put_keys
    assert path.read_bytes() == before
    assert_closed(session)
    with pytest.raises(ValueError, match="once"):
        session.rebuild(path, saved)
    with pytest.raises(ValueError, match="retains once"):
        retain(session, path)
    # Another call has to authenticate and verify the same remote objects anew.
    later = inputs.EconomicInputSession(store)
    assert later.rebuild(path, retain(later, path)) == expected
    assert len(store.head_keys) == len(store.get_keys) == count * 2


def test_verified_response_halves_warm_requests_without_changing_saved_input_or_cold_context(
    tmp_path, monkeypatch
):
    path = tmp_path / "economic.sqlite"
    seed_months(path)
    run(path, "latest-failed")
    before = path.read_bytes()
    memory = MemoryR2Store()
    saved = freeze(memory, path)
    expected = inputs.rebuild_economic_input(memory, path, saved)
    count = len(root(memory, saved)["months"]) + 1
    store = Boto3R2Store(
        bucket="test",
        env={
            "R2_ACCOUNT_ID": "a" * 32,
            "R2_ACCESS_KEY_ID": "fake",
            "R2_SECRET_ACCESS_KEY": "fake",
        },
    )
    calls, bodies = [], []

    class Client:
        def get_object(self, **kwargs):
            calls.append(kwargs["Key"])
            item = memory.values[kwargs["Key"]]
            body = BytesIO(item.body)
            bodies.append(body)
            return {
                "Body": body,
                "ETag": item.etag,
                "ContentLength": len(item.body),
                "Metadata": item.metadata,
                "ContentType": item.content_type,
            }

        def head_object(self, **kwargs):
            pytest.fail("fixed metadata GET must not add HEAD")

        def put_object(self, **kwargs):
            pytest.fail("unchanged objects must not be rewritten")

    monkeypatch.setattr(store, "_client", lambda *_: Client())
    session = inputs.EconomicInputSession(store)
    assert retain(session, path) == saved
    assert len(calls) == count
    assert session.rebuild(path, saved) == expected
    assert len(calls) == count
    assert_closed(session)
    assert inputs.rebuild_economic_input(store, path, saved) == expected
    assert len(calls) == count * 2
    assert all(body.closed for body in bodies)
    assert path.read_bytes() == before


class _FixedObjectClient:
    """In-memory S3 HTTP boundary; no provider, live bucket or SDK retries."""

    def __init__(self, change=None):
        self.calls = []
        self.objects = {}
        self.change = change

    @staticmethod
    def _error(status, method):
        code = {403: "AccessDenied", 404: "NoSuchKey", 412: "PreconditionFailed", 429: "429"}
        return ClientError(
            {"Error": {"Code": code[status]}, "ResponseMetadata": {"HTTPStatusCode": status}},
            method,
        )

    def put_object(self, *, Key, **request):
        self.calls.append(("PUT", Key))
        assert request["IfNoneMatch"] == "*"
        assert request["ContentType"] == "application/json"
        assert request["Metadata"]["content-md5"] == request["ContentMD5"]
        if Key in self.objects:
            raise self._error(412, "PutObject")
        payload = request["Body"].read()
        assert request["Metadata"]["sha256"] == hashlib.sha256(payload).hexdigest()
        self.objects[Key] = (payload, request["Metadata"])
        if self.change == "lost_ack":
            raise ReadTimeoutError(endpoint_url="https://example.invalid")
        if self.change in {"same_race", "wrong_race"}:
            if self.change == "wrong_race":
                self.objects[Key] = (b"changed", request["Metadata"])
            raise self._error(412, "PutObject")
        return {} if self.change == "missing_ack" else {"ETag": '"generation"'}

    def _stored(self, key, method):
        try:
            payload, metadata = self.objects[key]
        except KeyError:
            raise self._error(404, method) from None
        return payload, {
            "ETag": '"generation"',
            "ContentLength": len(payload),
            "ContentType": "application/json",
            "Metadata": dict(metadata),
        }

    def head_object(self, *, Key, **_):
        self.calls.append(("HEAD", Key))
        return self._stored(Key, "HeadObject")[1]

    def get_object(self, *, Key, **_):
        self.calls.append(("GET", Key))
        payload, meta = self._stored(Key, "GetObject")
        if type(self.change) is int:
            raise self._error(self.change, "GetObject")
        if self.change == "missing_sha":
            del meta["Metadata"]["sha256"]
        elif self.change == "different_sha":
            meta["Metadata"]["sha256"] = "0" * 64
        elif self.change == "no_etag":
            meta["ETag"] = '""'
        elif self.change == "invalid_length":
            meta["ContentLength"] = MAX_PRIVATE_OBJECT_BYTES + 1
        elif self.change == "truncated":
            payload = payload[:-1]
        elif self.change == "corrupt":
            payload = b"?" + payload[1:]
        return {**meta, "Body": BytesIO(payload)}


def _fixed_sdk(monkeypatch, change=None):
    store = Boto3R2Store(
        bucket="test",
        env={"R2_ACCOUNT_ID": "a" * 32, "R2_ACCESS_KEY_ID": "fake", "R2_SECRET_ACCESS_KEY": "fake"},
    )
    client = _FixedObjectClient(change)
    monkeypatch.setattr(store, "_client", lambda *_, **__: client)
    return store, client


def test_economic_create_confirms_with_one_get_but_other_private_put_keeps_head(monkeypatch):
    store, client = _fixed_sdk(monkeypatch)
    data = b'{"sample":42}'
    key = inputs._key(hashlib.sha256(data).hexdigest())
    assert inputs._find(store, hashlib.sha256(data).hexdigest()) is None
    put_private(store, key, data, previous_etag=None)
    assert inputs._find(store, hashlib.sha256(data).hexdigest()) == data
    assert client.calls == [(method, key) for method in ("GET", "PUT", "HEAD", "GET")]
    client.calls.clear()
    client.objects.clear()
    assert inputs._retain(store, {"sample": 42}) == hashlib.sha256(data).hexdigest()
    assert client.calls == [(method, key) for method in ("GET", "PUT", "GET")]
    client.calls.clear()
    assert inputs._retain(store, {"sample": 42}) == hashlib.sha256(data).hexdigest()
    assert client.calls == [("GET", key)]


@pytest.mark.parametrize("change", ["same_race", "lost_ack", "missing_ack"])
def test_economic_create_recovers_only_the_same_key_and_bytes(monkeypatch, change):
    store, client = _fixed_sdk(monkeypatch, change)
    digest = hashlib.sha256(b'{"sample":42}').hexdigest()
    assert inputs._retain(store, {"sample": 42}) == digest
    assert client.calls == [(method, inputs._key(digest)) for method in ("GET", "PUT", "GET")]


@pytest.mark.parametrize(
    "change",
    [
        "missing_sha",
        "different_sha",
        "no_etag",
        "invalid_length",
        "truncated",
        "corrupt",
        "wrong_race",
        403,
        404,
        429,
    ],
)
def test_economic_create_never_publishes_unverified_metadata(monkeypatch, change):
    store, client = _fixed_sdk(monkeypatch, change)
    digest = hashlib.sha256(b'{"sample":42}').hexdigest()
    with pytest.raises(LakePublishError), store.serial_requests(min_interval_seconds=1e-9) as scope:
        inputs._retain(store, {"sample": 42})
    assert scope.request_count == 3
    assert scope.stopped is (change == 429)
    assert client.calls == [(method, inputs._key(digest)) for method in ("GET", "PUT", "GET")]


def test_cold_and_one_new_root_save_only_the_post_write_head(tmp_path, monkeypatch):
    path = tmp_path / "economic.sqlite"
    seed_months(path)
    run(path, "latest-failed")
    baseline = MemoryR2Store()
    store, client = _fixed_sdk(monkeypatch)

    def compare(clock, expected_writes, expected_gets):
        expected = inputs.EconomicInputSession(baseline).retain(
            path, as_of=ASOF, evaluation_time=clock
        )
        context = inputs.rebuild_economic_input(baseline, path, expected)
        session = inputs.EconomicInputSession(store)
        client.calls.clear()
        with store.serial_requests(min_interval_seconds=1e-9) as scope:
            assert session.retain(path, as_of=ASOF, evaluation_time=clock) == expected
            assert sum(method == "PUT" for method, _ in client.calls) == expected_writes
            assert sum(method == "GET" for method, _ in client.calls) == expected_gets
            assert scope.request_count == expected_writes + expected_gets
            assert session.rebuild(path, expected) == context
            assert scope.request_count == expected_writes + expected_gets
        assert {key: value.body for key, value in baseline.values.items()} == {
            key: body for key, (body, _) in client.objects.items()
        }

    compare(EVALUATED, 4, 8)
    compare(EVALUATED + timedelta(seconds=1), 1, 5)


@pytest.mark.parametrize("capacity", [0, 1, 2500])
def test_zero_tiny_or_partial_capacity_uses_normal_reads_without_changing_results(
    tmp_path, monkeypatch, capacity
):
    path = tmp_path / "economic.sqlite"
    seed_months(path)
    store = MemoryR2Store()
    saved = freeze(store, path)
    expected = inputs.rebuild_economic_input(store, path, saved)
    monkeypatch.setattr(inputs, "_MAX_RETAINED_BYTES", capacity)
    session = inputs.EconomicInputSession(store)
    assert retain(session, path) == saved
    cached = dict(session._objects._payloads)
    count = len(root(store, saved)["months"]) + 1
    if capacity == 2500:
        assert 0 < len(cached) < count
    assert session._objects._bytes == sum(map(len, cached.values())) <= capacity
    store.head_keys.clear()
    store.get_keys.clear()
    assert session.rebuild(path, saved) == expected
    assert len(store.head_keys) == len(store.get_keys) == count - len(cached)
    assert_closed(session)


def test_read_miss_does_not_evict_or_admit_and_index_has_a_bound(monkeypatch):
    store = MemoryR2Store()
    first = {"fixture": "one"}
    second = {"fixture": "two"}
    third = {"fixture": "three"}
    monkeypatch.setattr(inputs, "_MAX_RETAINED_OBJECTS", 1)
    objects = inputs._RetainedObjects(store, max_bytes=1000)
    one = objects.retain(first)
    two = objects.retain(second)
    three = inputs._retain(store, third)
    before = dict(objects._payloads)
    assert set(before) == {one}
    assert hashlib.sha256(objects.read(two)).hexdigest() == two
    assert hashlib.sha256(objects.read(three)).hexdigest() == three
    assert objects._payloads == before
    store.head_keys.clear()
    store.get_keys.clear()
    assert hashlib.sha256(objects.read(one)).hexdigest() == one
    assert not store.head_keys
    assert not store.get_keys


@pytest.mark.parametrize("remote_damage", ["none", "metadata", "read-error"])
def test_evicted_block_is_read_remotely_and_remote_failure_is_not_hidden(
    tmp_path, monkeypatch, remote_damage
):
    path = tmp_path / "economic.sqlite"
    seed_months(path)
    store = MemoryR2Store()
    session = inputs.EconomicInputSession(store)
    saved = retain(session, path)
    digest = next(iter(root(store, saved)["months"].values()))
    objects = session._objects
    objects._bytes -= len(objects._payloads.pop(digest))
    store.head_keys.clear()
    store.get_keys.clear()
    if remote_damage == "metadata":
        store.store_object(inputs._key(digest), b"{}")
        with pytest.raises(LakePublishError, match="missing or changed"):
            session.rebuild(path, saved)
        assert not store.get_keys
    elif remote_damage == "read-error":

        def fail_read(key):
            store.get_keys.append(key)
            raise R2Error("remote quota stop")

        monkeypatch.setattr(store, "get_bytes", fail_read)
        with pytest.raises(R2Error, match="remote quota stop"):
            session.rebuild(path, saved)
        assert store.get_keys == [inputs._key(digest)]
    else:
        assert session.rebuild(path, saved).context == current(path)
        assert store.get_keys == [inputs._key(digest)]
    assert store.head_keys == [inputs._key(digest)]
    assert_closed(session)


def test_new_session_cannot_hide_changed_remote_bytes_with_prior_session_cache(tmp_path):
    path = tmp_path / "economic.sqlite"
    seed_months(path)
    store = MemoryR2Store()
    first = inputs.EconomicInputSession(store)
    saved = retain(first, path)
    first.rebuild(path, saved)
    digest = next(iter(root(store, saved)["months"].values()))
    store.store_object(inputs._key(digest), b"{}")
    second = inputs.EconomicInputSession(store)
    with pytest.raises(LakePublishError, match="missing or changed"):
        retain(second, path)
    assert_closed(second)


@pytest.mark.parametrize("damage", ["empty", "large", "different"])
def test_corrupt_cached_bytes_stop_without_remote_repair(tmp_path, damage):
    path = tmp_path / "economic.sqlite"
    seed(path)
    store = MemoryR2Store()
    session = inputs.EconomicInputSession(store)
    saved = retain(session, path)
    digest = saved.descriptor["selection_sha256"]
    session._objects._payloads[digest] = (
        b""
        if damage == "empty"
        else b"x" * (MAX_PRIVATE_OBJECT_BYTES + 1)
        if damage == "large"
        else b"{}"
    )
    store.head_keys.clear()
    store.get_keys.clear()
    with pytest.raises(LakePublishError, match=r"retained.*failed integrity"):
        session.rebuild(path, saved)
    assert not store.head_keys
    assert not store.get_keys
    assert_closed(session)


def test_same_digest_from_another_store_cannot_use_previous_verified_bytes():
    first, second = MemoryR2Store(), MemoryR2Store()
    one = inputs._RetainedObjects(first, max_bytes=1000)
    two = inputs._RetainedObjects(second, max_bytes=1000)
    digest = one.retain({"fixture": "one"})
    with pytest.raises(LakePublishError, match="missing or changed"):
        two.read(digest)
    assert second.head_keys == [inputs._key(digest)]
    assert not second.get_keys
    assert one.read(digest) == first.values[inputs._key(digest)].body


@pytest.mark.parametrize("damage", ["reference", "descriptor"])
def test_session_rejects_another_fixed_identity_and_clears_its_cache(tmp_path, damage):
    path = tmp_path / "economic.sqlite"
    seed(path)
    store = MemoryR2Store()
    session = inputs.EconomicInputSession(store)
    saved = retain(session, path)
    if damage == "reference":
        other = saved.model_copy(update={"reference": "another-fixed-identity"})
    else:
        other = saved
        other.descriptor["format"] = "economic-input-v1"
    with pytest.raises(ValueError, match="retained identity once"):
        session.rebuild(path, other)
    assert_closed(session)
    with pytest.raises(ValueError, match="once"):
        session.rebuild(path, saved)


@pytest.mark.parametrize("operation", ["retain", "rebuild"])
def test_session_rejects_out_of_sequence_calls_and_releases_cached_objects(tmp_path, operation):
    path = tmp_path / "economic.sqlite"
    seed(path)
    store = MemoryR2Store()
    saved = freeze(store, path)
    session = inputs.EconomicInputSession(store)
    if operation == "retain":
        retain(session, path)
        with pytest.raises(ValueError, match="retains once"):
            retain(session, path)
    else:
        with pytest.raises(ValueError, match="retained identity once"):
            session.rebuild(path, saved)
    assert_closed(session)


def test_partial_retain_failure_clears_cache_and_retry_must_read_remote_objects(tmp_path):
    path = tmp_path / "economic.sqlite"
    seed_months(path)

    class FailedRoot(MemoryR2Store):
        failed = True

        def put_file(self, key, path, **kwargs):
            if self.failed and json.loads(path.read_bytes()).get("format"):
                raise LakePublishError("root write failed")
            return super().put_file(key, path, **kwargs)

    store = FailedRoot()
    failed = inputs.EconomicInputSession(store)
    with pytest.raises(LakePublishError, match="root write failed"):
        retain(failed, path)
    assert len(store.values) == 3
    assert_closed(failed)
    with pytest.raises(ValueError, match="retains once"):
        retain(failed, path)
    store.failed = False
    store.get_keys.clear()
    fresh = inputs.EconomicInputSession(store)
    saved = retain(fresh, path)
    assert len(store.get_keys) == 4
    assert fresh.rebuild(path, saved).context == current(path)
    assert len(store.get_keys) == 4
    assert_closed(fresh)


@pytest.mark.parametrize("damage", ["record", "run", "document", "recipe"])
def test_session_still_checks_original_receipts_and_recipe_after_retain(tmp_path, damage):
    path = tmp_path / "economic.sqlite"
    seed(path)
    run(path, "failed")
    with closing(initialize_database(path)) as connection:
        retain_market_capture(connection, capture())
    rules = tmp_path / DEFAULT_RULES_PATH.name
    rules.write_bytes(DEFAULT_RULES_PATH.read_bytes())
    store = MemoryR2Store()
    session = inputs.EconomicInputSession(store)
    saved = retain(session, path, rules_path=rules)
    if damage == "recipe":
        rules.write_text(rules.read_text() + "\n# changed\n")
    else:
        table, column = {
            "record": ("records", "record_count"),
            "run": ("runs", "record_count"),
            "document": ("documents", "metadata"),
        }[damage]
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(f"UPDATE economic_source_{table} SET {column}='999'")
    before = path.read_bytes()
    with pytest.raises(ValueError, match=r"recipe differs|failed integrity"):
        session.rebuild(path, saved, rules_path=rules)
    assert path.read_bytes() == before
    assert_closed(session)

"""初回ZIPとscopeの独立保存は、L2や最新headへのfallbackを必要としない。"""

from datetime import UTC, date, datetime, timedelta

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.edinet.archive_native import (
    HEAD_KEY,
    ArchiveMetadata,
    EdinetArchiveL1,
    FixedEdinetArchives,
    NativeArchive,
)
from baibai_engine.data_collection.providers.edinet.facts_scope import FactsScope
from baibai_engine.data_collection.providers.edinet.models import EdinetResponse
from baibai_engine.storage.json import canonical_json
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakeCASConflict,
    LakePublishError,
    R2Error,
)

AT = datetime(2026, 11, 5, 12, 34, 56, 123456, tzinfo=UTC)


def archive(doc_id="S100ONE", source_type=1, body=b"retained bytes", at=AT):
    return NativeArchive.from_response(doc_id, source_type, EdinetResponse(at, body))


def owner(tmp_path, store=None):
    store = store or MemoryR2Store()
    writer = EdinetArchiveL1(store, tmp_path)
    writer.initialize()
    return writer, store


def test_explicit_initialization_and_strict_missing_head(tmp_path):
    writer = EdinetArchiveL1(MemoryR2Store(), tmp_path)
    with pytest.raises(LakePublishError, match="initialization"):
        writer.freeze()
    empty = writer.initialize()
    assert empty.archive_keys == frozenset()
    assert empty.scope == FactsScope()
    with pytest.raises(FileExistsError):
        writer.initialize()
    for missing in ("format", "archives", "acquisition_scope"):
        value = empty.value()
        del value[missing]
        with pytest.raises(ValueError, match="Field required"):
            FixedEdinetArchives(writer.store, value)
    value = empty.value()
    del value["acquisition_scope"]["since"]
    with pytest.raises(ValueError, match="Field required"):
        FixedEdinetArchives(writer.store, value)


def test_missing_head_keeps_received_bytes_but_never_initializes_from_them(tmp_path):
    writer = EdinetArchiveL1(MemoryR2Store(), tmp_path)
    original = archive()
    with pytest.raises(LakePublishError, match="disappeared"):
        writer.publish([original])
    assert (tmp_path / (original.metadata.sha256 + ".object")).read_bytes() == original.content
    assert (tmp_path / "pending.json").is_file()
    with pytest.raises(LakePublishError, match="disappeared"):
        writer.resume_work()
    with pytest.raises(LakePublishError, match="resume_work"):
        writer.initialize()
    assert writer.store.values == {}


def test_first_retained_bytes_day_and_type_identity(tmp_path):
    writer, store = owner(tmp_path)
    first = archive()
    fixed = writer.publish([first, archive(source_type=5)])
    assert fixed.archive_keys == frozenset({("S100ONE", 1), ("S100ONE", 5)})
    assert len([key for key in store.put_keys if key != HEAD_KEY]) == 1
    puts = list(store.put_keys)
    assert writer.publish([archive(at=AT + timedelta(days=1))]).identity == fixed.identity
    assert store.put_keys == puts
    assert fixed.metadata("S100ONE", 1) == first.metadata
    assert fixed.read_csv_zip("S100ONE") == first.content
    with pytest.raises(ValueError, match="conflicting bytes"):
        writer.publish([archive(body=b"different")])
    assert writer.freeze().identity == fixed.identity
    assert (tmp_path / "pending.json").exists()
    with pytest.raises(LakePublishError, match="resume_work"):
        writer.publish([])


def test_published_archive_index_matches_a_fresh_read_and_is_independent(tmp_path):
    writer, store = owner(tmp_path)
    first = archive()
    fixed = writer.publish([first, archive(source_type=5)], scope=FactsScope(since=AT.date()))
    snapshot = store.get_bytes(HEAD_KEY)
    restored = writer.freeze()
    fixed.value()["archives"].clear()
    writer.publish([archive("S100NEXT")])

    assert canonical_json(fixed.value()) == snapshot
    assert fixed.identity == restored.identity
    assert fixed.scope == restored.scope
    assert fixed.metadata("S100ONE", 1) == restored.metadata("S100ONE", 1) == first.metadata
    assert ("S100NEXT", 1) not in fixed.archive_keys


def test_legacy_day_is_not_promoted_to_a_receipt_timestamp(tmp_path):
    writer, _ = owner(tmp_path)
    item = archive()
    metadata = item.metadata.model_copy(
        update={"stored_on": date(2021, 1, 1), "received_at_utc": None}
    )
    fixed = writer.publish([NativeArchive(metadata, item.content)])
    assert fixed.metadata("S100ONE", 1).stored_on == date(2021, 1, 1)
    assert fixed.metadata("S100ONE", 1).received_at_utc is None
    writer.publish([item])
    assert writer.freeze().identity == fixed.identity


def test_fixed_reader_never_consults_latest_head_or_unrelated_body(tmp_path):
    writer, store = owner(tmp_path)
    fixed = writer.publish([archive()])
    value = fixed.value()
    restored = FixedEdinetArchives(store, value)
    value["archives"].clear()
    assert restored.identity == fixed.identity
    store.get_keys.clear()
    writer.publish([archive("S100TWO", body=b"another")])
    old_body = next(key for key, item in store.values.items() if item.body == b"retained bytes")
    assert old_body not in store.get_keys
    del store.values[HEAD_KEY]
    store.get_keys.clear()
    store.head_keys.clear()
    assert restored.read_xbrl_zip("S100ONE") == b"retained bytes"
    assert store.get_keys == [old_body]
    assert store.head_keys == []
    with pytest.raises(ValueError, match="unavailable"):
        restored.read_xbrl_zip("S100TWO")
    assert store.get_keys == [old_body]


@pytest.mark.parametrize("tamper", ["missing", "hash", "size"])
def test_missing_or_changed_fixed_bytes_fail_closed(tmp_path, tamper):
    writer, store = owner(tmp_path)
    fixed = writer.publish([archive()])
    key = next(key for key in store.values if key != HEAD_KEY)
    if tamper == "missing":
        del store.values[key]
    elif tamper == "hash":
        store.store_object(key, b"x" * len(store.values[key].body))
    else:
        head = fixed.value()
        head["archives"][0]["size"] += 1
        fixed = FixedEdinetArchives(store, head)
    store.head_keys.clear()
    store.get_keys.clear()
    with pytest.raises(LakePublishError, match="missing or changed") as raised:
        fixed.read_xbrl_zip("S100ONE")
    if tamper == "missing":
        assert isinstance(raised.value.__cause__, KeyError)
    assert store.get_keys == [key]
    assert store.head_keys == []


@pytest.mark.parametrize("header", ["etag", "metadata", "content_type"])
def test_same_fixed_bytes_do_not_depend_on_remote_headers(tmp_path, header):
    writer, store = owner(tmp_path)
    fixed = writer.publish([archive()])
    key = next(key for key in store.values if key != HEAD_KEY)
    value = store.values[key]
    if header == "etag":
        value.etag = "different-generation"
    elif header == "metadata":
        value.metadata = {"sha256": "0" * 64}
    else:
        value.content_type = "application/octet-stream"
    store.head_keys.clear()
    store.get_keys.clear()
    assert fixed.read_xbrl_zip("S100ONE") == b"retained bytes"
    assert store.get_keys == [key]
    assert store.head_keys == []


@pytest.mark.parametrize("when", ["before_get", "after_get"])
def test_fixed_read_authenticates_the_one_get_body_not_a_later_generation(
    tmp_path, monkeypatch, when
):
    writer, store = owner(tmp_path)
    fixed = writer.publish([archive()])
    key = next(key for key in store.values if key != HEAD_KEY)
    get_bytes = store.get_bytes

    def replace(requested):
        if when == "before_get":
            store.store_object(key, b"changed")
        body = get_bytes(requested)
        if when == "after_get":
            store.store_object(key, b"changed")
        return body

    monkeypatch.setattr(store, "get_bytes", replace)
    store.head_keys.clear()
    store.get_keys.clear()
    if when == "before_get":
        with pytest.raises(LakePublishError, match="missing or changed"):
            fixed.read_xbrl_zip("S100ONE")
    else:
        assert fixed.read_xbrl_zip("S100ONE") == b"retained bytes"
    assert store.get_keys == [key]
    assert store.head_keys == []
    with pytest.raises(LakePublishError, match="missing or changed"):
        fixed.read_xbrl_zip("S100ONE")


@pytest.mark.parametrize(
    ("doc_id", "source_type"),
    [(" S100ONE ", 1), ("S100ONE", True), ("S100ONE", "1"), ("S100ONE", 2), ("S100ONE", 5)],
)
def test_invalid_or_unretained_identity_never_reads_another_archive(tmp_path, doc_id, source_type):
    writer, store = owner(tmp_path)
    fixed = writer.publish([archive()])
    store.head_keys.clear()
    store.get_keys.clear()
    with pytest.raises(ValueError, match=r"lookup identity|unavailable"):
        fixed.read_archive(doc_id, source_type)
    assert store.get_keys == store.head_keys == []


@pytest.mark.parametrize("failure", ["missing", "auth", "timeout"])
def test_fixed_reads_keep_real_adapter_transport_failures(tmp_path, monkeypatch, failure):
    writer, _ = owner(tmp_path)
    fixed = writer.publish([archive()])
    store = Boto3R2Store(
        bucket="offline-fixture",
        env={
            "R2_ACCOUNT_ID": "a" * 32,
            "R2_ACCESS_KEY_ID": "fixture",
            "R2_SECRET_ACCESS_KEY": "fixture",
        },
    )
    cause = (
        ReadTimeoutError(endpoint_url="https://redacted.invalid")
        if failure == "timeout"
        else ClientError(
            {"Error": {"Code": "NoSuchKey" if failure == "missing" else "AccessDenied"}},
            "GetObject",
        )
    )
    requests = []

    class Client:
        def get_object(self, **kwargs):
            requests.append(kwargs)
            raise cause

    monkeypatch.setattr(store, "_client", lambda *_: Client())
    restored = FixedEdinetArchives(store, fixed.value())
    with pytest.raises(R2Error, match="get-object") as raised:
        restored.read_xbrl_zip("S100ONE")
    assert raised.value.__cause__ is cause
    assert requests == [
        {"Bucket": store.bucket, "Key": next(key for key in writer.store.values if key != HEAD_KEY)}
    ]


def test_mutable_head_still_requires_stable_head_get_head(tmp_path, monkeypatch):
    writer, store = owner(tmp_path)
    get_bytes = store.get_bytes

    def replace_etag(key):
        body = get_bytes(key)
        store.values[key].etag = "changed-after-get"
        return body

    monkeypatch.setattr(store, "get_bytes", replace_etag)
    store.head_keys.clear()
    store.get_keys.clear()
    with pytest.raises(LakePublishError, match="object failed integrity"):
        writer.freeze()
    assert store.head_keys == [HEAD_KEY, HEAD_KEY]
    assert store.get_keys == [HEAD_KEY]


def test_next_append_reuses_only_its_own_last_confirmed_head(tmp_path):
    writer, store = owner(tmp_path)
    first = archive("S100ONE", body=b"one")
    second = archive("S100TWO", body=b"two")
    other = EdinetArchiveL1(store, tmp_path / "other")

    store.get_keys.clear()
    writer.publish([first])
    assert store.get_keys.count(HEAD_KEY) == 2  # Cold base and confirmed append.

    store.get_keys.clear()
    fixed = writer.publish([second])
    assert fixed.archive_keys == frozenset({first.metadata.key, second.metadata.key})
    assert store.get_keys.count(HEAD_KEY) == 1  # Still full readback of the new write.
    assert canonical_json(fixed.value()) == store.values[HEAD_KEY].body

    store.get_keys.clear()
    third = archive("S100NEXT", body=b"three")
    other.publish([third])
    assert store.get_keys.count(HEAD_KEY) == 2  # No hand-off across owners.

    store.get_keys.clear()
    fourth = archive("S100LAST", body=b"four")
    fixed = writer.publish([fourth])
    assert store.get_keys.count(HEAD_KEY) == 2  # Intervening append changes the head.
    assert fixed.archive_keys == frozenset(
        item.metadata.key for item in (first, second, third, fourth)
    )
    assert canonical_json(fixed.value()) == store.values[HEAD_KEY].body


@pytest.mark.parametrize("change", ["etag", "sha256", "size"])
def test_warm_head_change_uses_complete_verification_before_append(tmp_path, change):
    writer, store = owner(tmp_path)
    original = archive("S100ONE", body=b"one")
    writer.publish([original])
    head = store.values[HEAD_KEY]
    next_item = archive("S100TWO", body=b"two")
    store.get_keys.clear()
    if change == "etag":
        head.etag = "some-other-object-version"
        assert writer.publish([next_item]).archive_keys == frozenset(
            {original.metadata.key, next_item.metadata.key}
        )
        assert store.get_keys.count(HEAD_KEY) == 2
    else:
        if change == "sha256":
            head.metadata["sha256"] = "0" * 64
        else:
            head.body += b" "
        put_keys = tuple(store.put_keys)
        with pytest.raises(LakePublishError, match="object failed integrity"):
            writer.publish([next_item])
        assert store.get_keys == [HEAD_KEY]
        assert tuple(store.put_keys) == put_keys
        assert (writer.directory / "pending.json").exists()


def test_publication_still_checks_immutable_body_remote_integrity(tmp_path):
    writer, store = owner(tmp_path)
    fixed = writer.publish([archive()])
    key = next(key for key in store.values if key != HEAD_KEY)
    store.values[key].metadata["sha256"] = "0" * 64
    assert fixed.read_xbrl_zip("S100ONE") == b"retained bytes"
    with pytest.raises(LakePublishError, match="object failed integrity"):
        writer.publish([archive()])
    assert (tmp_path / "pending.json").exists()


def test_scope_union_retains_uninitialized_and_earliest_since(tmp_path):
    writer, _ = owner(tmp_path)
    scope = FactsScope(doc_ids=frozenset({"S100ONE"}), legacy_origins=frozenset({"a" * 64}))
    fixed = writer.publish([], scope=scope)
    assert fixed.scope.since is None
    writer.publish([], scope=FactsScope(since=date(2025, 1, 1)))
    current = writer.publish([], scope=FactsScope(date(2026, 1, 1), frozenset({"S100TWO"})))
    assert current.scope == FactsScope(
        date(2025, 1, 1), frozenset({"S100ONE", "S100TWO"}), frozenset({"a" * 64})
    )
    assert fixed.scope == scope
    assert writer.publish([], scope=FactsScope()).identity == current.identity


class FailedStore(MemoryR2Store):
    failure: tuple[str, bool] | None = None

    def put_file(self, key, path, **kwargs):
        fail = self.failure and (key == HEAD_KEY) == (self.failure[0] == "head")
        if fail:
            _, committed = self.failure
            self.failure = None
            if committed:
                super().put_file(key, path, **kwargs)
            raise LakePublishError("lost acknowledgement")
        return super().put_file(key, path, **kwargs)


@pytest.mark.parametrize("target", ["body", "head"])
@pytest.mark.parametrize("committed", [False, True])
def test_failed_or_uncertain_put_keeps_original_and_resumes(tmp_path, target, committed):
    writer, store = owner(tmp_path, FailedStore())
    original = archive()
    store.failure = target, committed
    if committed:
        store.get_keys.clear()
        store.put_keys.clear()
        fixed = writer.publish([original])
        assert store.get_keys == [HEAD_KEY, *store.put_keys]
    else:
        with pytest.raises(LakePublishError):
            writer.publish([original])
        assert (tmp_path / "pending.json").exists()
        fixed = writer.resume_work()
    assert not (tmp_path / "pending.json").exists()
    assert fixed.metadata("S100ONE", 1) == original.metadata
    assert fixed.read_xbrl_zip("S100ONE") == original.content


@pytest.mark.parametrize("target", ["body", "head"])
def test_reconciled_uncertain_put_does_not_seed_another_append(tmp_path, target):
    writer, store = owner(tmp_path, FailedStore())
    writer.publish([archive("S100ONE", body=b"one")])
    store.failure = target, True
    writer.publish([archive("S100TWO", body=b"two")])
    assert not (writer.directory / "pending.json").exists()

    store.get_keys.clear()
    fixed = writer.publish([archive("S100NEXT", body=b"three")])
    assert store.get_keys.count(HEAD_KEY) == 2
    assert len(fixed.archive_keys) == 3


def test_competing_head_join_is_explicit_safe_retry(tmp_path):
    writer, store = owner(tmp_path / "first")
    writer.publish([archive("S100PREV", body=b"previous")])
    other = EdinetArchiveL1(store, tmp_path / "other")
    put_file = store.put_file
    triggered = False

    def compete(key, path, **kwargs):
        nonlocal triggered
        if key == HEAD_KEY and not triggered:
            triggered = True
            other.publish([archive("S100TWO")], scope=FactsScope(date(2025, 1, 1)))
        return put_file(key, path, **kwargs)

    store.put_file = compete
    with pytest.raises(LakeCASConflict):
        writer.publish([archive()], scope=FactsScope(doc_ids=frozenset({"S100ONE"})))
    store.get_keys.clear()
    fixed = writer.resume_work()
    assert store.get_keys.count(HEAD_KEY) == 2
    assert fixed.archive_keys == frozenset({("S100PREV", 1), ("S100ONE", 1), ("S100TWO", 1)})
    assert fixed.scope == FactsScope(date(2025, 1, 1), frozenset({"S100ONE"}))
    assert not (writer.directory / "pending.json").exists()


def test_lost_canonical_head_cannot_be_recreated_from_partial_work(tmp_path):
    writer, store = owner(tmp_path, FailedStore())
    store.failure = "head", False
    with pytest.raises(LakePublishError):
        writer.publish([archive()])
    del store.values[HEAD_KEY]
    with pytest.raises(LakePublishError, match="disappeared"):
        writer.resume_work()
    assert HEAD_KEY not in store.values


@pytest.mark.parametrize(
    "change",
    [
        {"source_type": True},
        {"source_type": "1"},
        {"source_type": 2},
        {"doc_id": " S100ONE "},
        {"received_at_utc": AT.replace(tzinfo=None)},
        {"stored_on": date(2020, 1, 1)},
        {"sha256": "bad"},
    ],
)
def test_invalid_archive_metadata_is_rejected(change):
    values = archive().metadata.model_dump()
    with pytest.raises(ValueError, match="validation error"):
        ArchiveMetadata(**(values | change))

import json
from datetime import UTC, datetime, timedelta

import pytest
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError
from baibai_jobs.acquisition.cooldown import CooldownError, extend, quota_key, read_deadline


def test_quota_wait_is_shared_across_work_ids_but_not_other_providers():
    store = MemoryR2Store()
    now = datetime(2026, 11, 1, 9, tzinfo=UTC)
    key = quota_key("minkabu")
    extend(store, key, now + timedelta(hours=5))
    assert read_deadline(store, quota_key("minkabu"))[0] == now + timedelta(hours=5)
    writes = list(store.put_keys)
    extend(store, key, now + timedelta(hours=1))
    assert store.put_keys == writes
    assert read_deadline(store, quota_key("monex")) == (None, None)


@pytest.mark.parametrize("quota", ["", "../minkabu", "Minkabu", "a/b", "x" * 65])
def test_quota_identity_does_not_create_arbitrary_object_paths(quota):
    with pytest.raises(ValueError, match="invalid acquisition quota"):
        quota_key(quota)


@pytest.mark.parametrize("competing", [False, True])
def test_quota_extension_confirms_an_uncertain_write_or_later_winner(monkeypatch, competing):
    store = MemoryR2Store()
    key = quota_key("minkabu")
    deadline = datetime(2026, 11, 1, 9, tzinfo=UTC)
    later = deadline + timedelta(hours=1)
    put = store.put_file

    def uncertain(target, path, **conditions):
        put(target, path, **conditions)
        if competing:
            store.store_object(target, json.dumps({"not_before_utc": later.isoformat()}).encode())
            raise LakeCASConflict("another writer extended the same quota")
        raise LakePublishError("write acknowledgement unavailable")

    monkeypatch.setattr(store, "put_file", uncertain)
    extend(store, key, deadline)

    assert read_deadline(store, key)[0] == (later if competing else deadline)
    writes = list(store.put_keys)
    extend(store, key, deadline - timedelta(hours=1))
    assert store.put_keys == writes


@pytest.mark.parametrize(
    ("method", "error"), [("head", LakePublishError), ("put_file", CooldownError)]
)
def test_quota_storage_failure_does_not_claim_a_saved_deadline(monkeypatch, method, error):
    store = MemoryR2Store()

    def fail(*args, **kwargs):
        raise LakePublishError("store unavailable")

    monkeypatch.setattr(store, method, fail)
    with pytest.raises(error):
        extend(store, quota_key("minkabu"), datetime(2026, 11, 1, 9, tzinfo=UTC))


@pytest.mark.parametrize(
    "body",
    [
        b"bad",
        b"{}",
        b'{"not_before_utc":"2026-11-01"}',
        b'{"not_before_utc":"2026-11-01T09:00:00+09:00"}',
    ],
)
def test_quota_deadline_rejects_corrupt_or_non_utc_state(body):
    store = MemoryR2Store()
    key = quota_key("minkabu")
    store.store_object(key, body)
    with pytest.raises(CooldownError):
        read_deadline(store, key)


def test_quota_reader_rejects_a_generation_change_during_the_get(monkeypatch):
    store = MemoryR2Store()
    key = quota_key("minkabu")
    extend(store, key, datetime(2026, 11, 1, 9, tzinfo=UTC))
    get = store.get_bytes

    def moved(target):
        value = get(target)
        store.store_object(target, b'{"not_before_utc":"2026-11-01T12:00:00+00:00"}')
        return value

    monkeypatch.setattr(store, "get_bytes", moved)
    with pytest.raises(CooldownError, match="cooldown changed during read"):
        read_deadline(store, key)

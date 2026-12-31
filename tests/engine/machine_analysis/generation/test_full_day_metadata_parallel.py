"""Only ordinary immutable metadata checks may overlap; retention proof is unchanged."""

from collections import Counter
from copy import deepcopy
from datetime import date
from threading import get_ident

import pytest
from tests.helpers.r2_store import MemoryR2Store, expect_parallel_reads

from baibai_engine.machine_analysis.generation.financial_inputs import (
    read_financial_input,
    retain_financial_input,
)
from baibai_engine.machine_analysis.generation.full_day_inputs import share_full_day_input_reads
from baibai_engine.storage.objects.r2 import Boto3R2Store, LakePublishError, R2Error


def _selected(months=36):
    days = tuple(date(2023 + i // 12, 1 + i % 12, 10).isoformat() for i in range(months))
    return {
        "as_of": days[-1],
        "head_sha256": "a" * 64,
        "summary": {"projection_revision": "jquants-financial-projection-v1"},
        "scopes": {day: {"adopted": f"receipt-{day}"} for day in days},
        "receipts": {f"receipt-{day}": {"pack": "1" * 64} for day in days},
    }


def _adapter(memory, monkeypatch, *, strict=False):
    store = Boto3R2Store(
        bucket="fixture",
        env={
            "R2_ACCOUNT_ID": "a" * 32,
            "R2_ACCESS_KEY_ID": "test",
            "R2_SECRET_ACCESS_KEY": "test",
            "R2_STOP_ON_REJECTION": "1" if strict else "0",
        },
    )
    owner = get_ident()

    def put(*args, **kwargs):
        assert get_ident() == owner
        assert kwargs["if_none_match"] is True
        return memory.put_file(*args, **kwargs)

    def get(key):
        assert get_ident() == owner
        return memory.get_bytes_with_metadata(key)

    monkeypatch.setattr(store, "head", memory.head)
    monkeypatch.setattr(store, "put_file", put)
    monkeypatch.setattr(store, "get_bytes_with_metadata", get)
    return store


def _warm():
    memory = MemoryR2Store()
    selected = _selected()
    saved = retain_financial_input(memory, selected)
    months = [key for key in memory.put_keys if "/months/" in key]
    assert len(months) == len(selected["scopes"])
    memory.head_keys.clear()
    memory.get_keys.clear()
    memory.put_keys.clear()
    return memory, selected, saved, months


def test_warm_descriptor_overlaps_bounded_heads_with_no_byte_or_request_change(monkeypatch):
    memory, selected, saved, months = _warm()
    original = deepcopy(memory.values)
    store = _adapter(memory, monkeypatch)
    with expect_parallel_reads(store, "head", max_workers=8):
        current = retain_financial_input(store, selected)
    assert current == saved
    assert Counter(memory.head_keys) == Counter(original.keys())
    assert memory.get_keys == memory.put_keys == []
    assert memory.values == original
    # A later cold consumer still independently reads and validates exactly the selected bodies.
    last_day = date.fromisoformat(selected["as_of"])
    result = read_financial_input(store, current, days=(last_day,))
    assert result["scopes"][last_day.isoformat()] == selected["scopes"][last_day.isoformat()]
    assert len(memory.get_keys) == 2
    assert months[-1] in memory.get_keys


@pytest.mark.parametrize("mode", ["strict", "serial", "shared"])
def test_restricted_execution_is_not_prefetched(monkeypatch, mode):
    memory, selected, saved, _months = _warm()
    store = _adapter(memory, monkeypatch, strict=mode == "strict")
    owner = get_ident()
    real_head = store.head

    def head(key):
        assert get_ident() == owner
        return real_head(key)

    monkeypatch.setattr(store, "head", head)
    if mode == "strict":
        assert not store.allows_read_ahead
        assert retain_financial_input(store, selected) == saved
    elif mode == "serial":
        with store.serial_requests(min_interval_seconds=0.001):
            assert not store.allows_read_ahead
            assert retain_financial_input(store, selected) == saved
    else:
        with share_full_day_input_reads(store):
            assert retain_financial_input(store, selected) == saved
            assert retain_financial_input(store, selected) == saved
    assert Counter(memory.head_keys) == Counter(memory.values.keys())
    assert memory.get_keys == memory.put_keys == []


@pytest.mark.parametrize("failure", ["metadata", "transport"])
def test_earlier_failed_head_never_retains_later_keys_or_root(monkeypatch, failure):
    memory, selected, saved, months = _warm()
    root = next(key for key in memory.values if "/selections/" in key)
    first = months[0]
    if failure == "metadata":
        memory.values[first].metadata["sha256"] = "0" * 64
    del memory.values[months[1]]
    original = deepcopy(memory.values)
    store = _adapter(memory, monkeypatch)
    real_head = store.head

    def head(key):
        if failure == "transport" and key == first:
            raise R2Error("injected earlier failure")
        return real_head(key)

    monkeypatch.setattr(store, "head", head)
    with pytest.raises(
        LakePublishError, match="identity conflicts" if failure == "metadata" else "earlier failure"
    ):
        retain_financial_input(store, selected)
    assert root not in memory.head_keys
    assert len(memory.head_keys) <= 9  # One bounded lookahead, never the whole population.
    assert memory.get_keys == memory.put_keys == []
    assert memory.values == original
    assert saved["selection_sha256"] in root


@pytest.mark.parametrize("response", ["normal", "lost_ack", "bad_readback"])
def test_missing_month_always_uses_conditional_write_and_verified_readback(monkeypatch, response):
    memory, selected, saved, months = _warm()
    first = months[0]
    root = next(key for key in memory.values if "/selections/" in key)
    expected = deepcopy(memory.values[first])
    del memory.values[first]
    store = _adapter(memory, monkeypatch)
    real_put = store.put_file

    def put(key, path, **kwargs):
        result = real_put(key, path, **kwargs)
        if key == first and response == "lost_ack":
            raise R2Error("lost response after identical object became present")
        if key == first and response == "bad_readback":
            memory.values[key].body = b"wrong"
        return result

    monkeypatch.setattr(store, "put_file", put)
    if response == "bad_readback":
        with pytest.raises(LakePublishError, match="failed integrity"):
            retain_financial_input(store, selected)
        assert root not in memory.head_keys
    else:
        assert retain_financial_input(store, selected) == saved
        assert memory.values[first] == expected
    assert memory.put_keys == [first]
    assert memory.get_keys == [first]
    assert memory.head_keys.count(first) == (3 if response == "lost_ack" else 2)

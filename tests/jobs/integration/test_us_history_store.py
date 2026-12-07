from base64 import b64decode, b64encode
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from json import dumps, loads
from typing import Literal

import pytest
from tests.helpers.r2_store import CheckedMemoryR2Store, MemoryR2Store

from baibai_engine.data_collection.providers.alpaca import (
    MAX_PAGES,
    BarsResponse,
    DailyBarsQuery,
    capture_daily_bars,
)
from baibai_engine.data_collection.providers.alpaca_http import BARS_BODY_MAX_BYTES
from baibai_engine.machine_analysis.observations.prices.us_sip_coverage import AlpacaSIPDailyBatch
from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError, R2Error
from baibai_jobs.integration import us_history_store
from baibai_jobs.integration.us_history_scope import history_period_prefix
from baibai_jobs.integration.us_history_store import (
    history_shard_key,
    read_history_shard,
    save_history_shard,
)

_FIRST = date(2025, 1, 2)
_LAST = date(2025, 1, 6)
_START = datetime(2026, 1, 2, 15, tzinfo=UTC)
_DIGEST = "a" * 64
_KEY = history_shard_key(2025, 0)


def _batch(adjustment: Literal["raw", "split"] = "split") -> AlpacaSIPDailyBatch:
    return AlpacaSIPDailyBatch(
        DailyBarsQuery(("AAPL", "SOXX"), _FIRST, _LAST, "-", adjustment, "sip", 400),
        (_FIRST, _LAST),
    )


def _bar(day: date = _FIRST, *, volume: int = 100) -> dict[str, object]:
    return {"t": f"{day.isoformat()}T05:00:00Z", "o": 100, "h": 104, "l": 99, "c": 101, "v": volume}


def _body(groups, token=None):
    return dumps({"bars": groups, "next_page_token": token}, indent=2).encode()


def _capture(*pages, batch=None, stamp=_START, attempt="history-2025-0000"):
    plan = _batch() if batch is None else batch
    pending = iter(pages)
    requests = []

    def read(url):
        status, body = next(pending)
        requests.append(url)
        return BarsResponse(status, stamp + timedelta(seconds=len(requests)), body)

    result = capture_daily_bars(plan.query, request_id=attempt, transport=read)
    assert next(pending, None) is None
    return result


@pytest.mark.parametrize("adjustment", ["raw", "split"])
def test_shard_keeps_original_page_receipts_and_counts_zero_and_missing_separately(adjustment):
    store = CheckedMemoryR2Store()
    batch = _batch(adjustment)
    bodies = (_body({"AAPL": [_bar()]}, "next"), _body({"SOXX": [_bar(_LAST, volume=0)]}))
    capture = _capture(*((200, body) for body in bodies), batch=batch)
    assert read_history_shard(store, _KEY, batch=batch, plan_sha256=_DIGEST) is None
    status, saved = save_history_shard(
        store, _KEY, batch=batch, plan_sha256=_DIGEST, capture=capture
    )
    payload = store.values[_KEY].body
    assert status == "saved"
    assert saved.sha256 == sha256(payload).hexdigest()
    assert saved.etag == store.values[_KEY].etag
    assert saved.size == len(payload)
    assert (saved.pages, saved.expected, saved.priced, saved.zero_volume, saved.missing) == (
        2,
        4,
        1,
        1,
        2,
    )
    assert [(r.returned_symbol, r.trade_date) for r in saved.observations] == [
        ("AAPL", _FIRST),
        ("SOXX", _LAST),
    ]
    for archived, page in zip(loads(payload)["pages"], capture.pages, strict=True):
        assert archived[:3] == [
            page.request_url,
            page.response.received_at.isoformat(),
            page.body_sha256,
        ]
        assert b64decode(archived[-1], validate=True) == page.response.body
    assert read_history_shard(store, _KEY, batch=batch, plan_sha256=_DIGEST) == saved
    assert store.put_keys == [_KEY]
    assert store.get_keys == [_KEY, _KEY, _KEY]
    assert not store.delete_keys


@pytest.mark.parametrize(
    ("store_type", "head_keys"),
    [(CheckedMemoryR2Store, []), (MemoryR2Store, [_KEY, _KEY])],
)
def test_shard_keeps_exact_opaque_r2_tag_without_an_extra_lookup(store_type, head_keys):
    store = store_type()
    batch = _batch()
    _, first = save_history_shard(
        store, _KEY, batch=batch, plan_sha256=_DIGEST, capture=_capture((200, _body({})))
    )
    # The R2 tag is an opaque generation token, not a projection of SHA-256.
    store.values[_KEY] = replace(store.values[_KEY], etag="opaque-tag-fixture")
    store.head_keys.clear()
    store.get_keys.clear()
    second = read_history_shard(store, _KEY, batch=batch, plan_sha256=_DIGEST)
    assert second is not None
    assert second == replace(first, etag="opaque-tag-fixture")
    assert store.get_keys == [_KEY]
    assert store.head_keys == head_keys


def test_complete_empty_response_is_missing_coverage_not_unverified_or_zero():
    store = CheckedMemoryR2Store()
    batch = _batch()
    archive = _capture((200, _body({})))
    _, saved = save_history_shard(store, _KEY, batch=batch, plan_sha256=_DIGEST, capture=archive)
    assert saved.missing == saved.expected == 4
    assert not saved.priced
    assert not saved.zero_volume
    assert not saved.observations


@pytest.mark.parametrize(
    ("capture", "problem"),
    [
        (_capture((401, b"")), "chain"),
        (_capture((200, _body({}, "next")), (429, b"")), "chain"),
        (
            _capture((200, _body({"AAPL": [_bar()]}, "now")), (200, _body({"AAPL": [_bar()]}))),
            "repeats",
        ),
        (_capture((200, _body({"AAPL": [_bar(date(2025, 1, 3))]}))), "chain"),
        (_capture((200, _body({"AAPL": [_bar()]})), stamp=_START - timedelta(days=2)), "clock"),
    ],
)
def test_incomplete_or_invalid_batch_never_writes(capture, problem):
    store = CheckedMemoryR2Store()
    with pytest.raises(ValueError, match=problem):
        save_history_shard(store, _KEY, batch=_batch(), plan_sha256=_DIGEST, capture=capture)
    assert not store.put_keys
    assert not store.get_keys


@pytest.mark.parametrize(
    "tamper", ["plan", "page_sha", "receipt", "url", "no_terminal", "terminal_extra"]
)
def test_corrupt_existing_shard_is_not_absent(tamper):
    store = CheckedMemoryR2Store()
    batch = _batch()
    capture = _capture((200, _body({"AAPL": [_bar()]})))
    save_history_shard(store, _KEY, batch=batch, plan_sha256=_DIGEST, capture=capture)
    wire = loads(store.values[_KEY].body)
    page = wire["pages"][0]
    if tamper == "plan":
        wire["plan_sha256"] = "b" * 64
    elif tamper == "page_sha":
        page[2] = "b" * 64
    elif tamper == "receipt":
        page[1] = "2025-12-31T12:00:00Z"
    elif tamper == "url":
        page[0] = page[0].replace("feed=sip", "feed=iex")
    elif tamper == "terminal_extra":
        wire["pages"].append(page)
    else:
        old_body = _body({}, "non-terminal")
        page[2:4] = sha256(old_body).hexdigest(), b64encode(old_body).decode()
    store.store_object(_KEY, dumps(wire).encode())  # Metadata itself remains intact.
    with pytest.raises(ValueError, match="SIP history"):
        read_history_shard(store, _KEY, batch=batch, plan_sha256=_DIGEST)
    assert store.put_keys == [_KEY]


def test_bad_key_plan_or_api_basis_fails_before_any_store_access():
    store = CheckedMemoryR2Store()
    batch = _batch()
    for key in (
        history_shard_key(2024, 0),
        "l1/alpaca/sip-daily/v1/2025-01-02.json",
        _KEY.replace("0000.json", "../current.json"),
    ):
        with pytest.raises(ValueError, match="exact year or plan"):
            read_history_shard(store, key, batch=batch, plan_sha256=_DIGEST)
    with pytest.raises(ValueError, match="exact year or plan"):
        read_history_shard(store, _KEY, batch=batch, plan_sha256="")
    with pytest.raises(ValueError, match="exact year or plan"):
        read_history_shard(
            store,
            _KEY,
            batch=replace(batch, query=replace(batch.query, page_limit=10_000)),
            plan_sha256=_DIGEST,
        )
    assert not store.get_keys
    assert not store.put_keys


def test_real_r2_adapter_uses_a_single_bounded_get_instead_of_head(monkeypatch):
    class R2Fixture(CheckedMemoryR2Store):
        def get_checked_object(self, key, *, max_bytes, single_attempt):
            assert single_attempt is True
            assert max_bytes == 3_000_000
            return super().get_checked_object(key, max_bytes=max_bytes)

    monkeypatch.setattr(us_history_store, "Boto3R2Store", R2Fixture)
    store = R2Fixture()
    assert read_history_shard(store, _KEY, batch=_batch(), plan_sha256=_DIGEST) is None
    assert store.get_keys == [_KEY]
    assert not store.head_keys


@pytest.mark.parametrize("status", [401, 403, 429])
def test_r2_explicit_rejection_does_not_trigger_readback_or_second_put(status):
    class R2Fixture(CheckedMemoryR2Store):
        def put_file(self, key, path, **kw):
            assert kw["if_none_match"] is True
            assert kw["if_match"] is None
            self.put_keys.append(key)
            raise R2Error("explicit refusal", http_status=status)

    store = R2Fixture()
    with pytest.raises(R2Error, match="explicit refusal"):
        save_history_shard(
            store, _KEY, batch=_batch(), plan_sha256=_DIGEST, capture=_capture((200, _body({})))
        )
    assert store.put_keys == [_KEY]
    assert not store.get_keys


@pytest.mark.parametrize(
    "outcome",
    [
        "normal",
        "cas",
        "lost_ack",
        "uncertain_wrong_body",
        "unconfirmed",
        "invalid_body",
        "other_body",
    ],
)
def test_at_most_one_create_and_one_verified_readback(outcome, monkeypatch):
    batch = _batch()
    capture = _capture((200, _body({})))
    if outcome in {"cas", "uncertain_wrong_body", "other_body"}:
        prior_store = CheckedMemoryR2Store()
        _, other = save_history_shard(
            prior_store,
            _KEY,
            batch=batch,
            plan_sha256=_DIGEST,
            capture=_capture((200, _body({"AAPL": [_bar()]})), attempt="history-other"),
        )
        prior_body = prior_store.values[_KEY].body

    validated = []
    inspect = us_history_store.inspect_alpaca_sip_daily_batch

    def observed(batch, capture):
        validated.append(capture.request_id)
        return inspect(batch, capture)

    monkeypatch.setattr(us_history_store, "inspect_alpaca_sip_daily_batch", observed)

    class FaultStore(CheckedMemoryR2Store):
        def put_file(self, key, path, **kw):
            if outcome in {"cas", "uncertain_wrong_body"}:
                self.put_keys.append(key)
                self.store_object(key, prior_body)
                error = LakeCASConflict if outcome == "cas" else LakePublishError
                raise error("PUT outcome")
            result = super().put_file(key, path, **kw)
            if outcome == "lost_ack":
                raise LakePublishError("lost write acknowledgement")
            if outcome == "unconfirmed":
                del self.values[key]
            elif outcome == "other_body":
                self.store_object(key, prior_body)
            elif outcome == "invalid_body":
                wire = loads(self.values[key].body)
                wire["pages"][0][2] = "f" * 64
                self.store_object(key, dumps(wire).encode())
            return result

    store = FaultStore()
    if outcome == "invalid_body":
        with pytest.raises(ValueError, match="receipt digest"):
            save_history_shard(store, _KEY, batch=batch, plan_sha256=_DIGEST, capture=capture)
    elif outcome in {"uncertain_wrong_body", "unconfirmed", "other_body"}:
        with pytest.raises(LakePublishError, match=r"PUT outcome|readback"):
            save_history_shard(store, _KEY, batch=batch, plan_sha256=_DIGEST, capture=capture)
    else:
        status, result = save_history_shard(
            store, _KEY, batch=batch, plan_sha256=_DIGEST, capture=capture
        )
        assert status == ("already_saved" if outcome == "cas" else "saved")
        if outcome == "cas":
            assert result == other
    assert validated == (
        [capture.request_id, "history-other"]
        if outcome in {"cas", "uncertain_wrong_body", "other_body"}
        else [capture.request_id]
    )
    assert store.put_keys == [_KEY]
    assert store.get_keys == [_KEY]


def test_all_max_size_pages_fit_bounded_single_shard():
    store = CheckedMemoryR2Store()
    pages = tuple(
        (200, _body({}, f"next-{n}" if n + 1 < MAX_PAGES else None).ljust(BARS_BODY_MAX_BYTES))
        for n in range(MAX_PAGES)
    )
    capture = _capture(*pages)
    status, saved = save_history_shard(
        store, _KEY, batch=_batch(), plan_sha256=_DIGEST, capture=capture
    )
    assert status == "saved"
    assert saved.pages == MAX_PAGES
    assert 2_000_000 < saved.size <= 3_000_000


def test_explicit_period_shard_checks_actual_page_clock_against_ny_day_end():
    close = datetime(2026, 11, 27, 18, tzinfo=UTC)  # 13:00 EST; no NY regular 16:00 assumption.
    days = (date(2026, 11, 25), date(2026, 11, 27))
    batch = AlpacaSIPDailyBatch(
        DailyBarsQuery(("SOXX",), *days, "-", "split", "sip", 400),
        days,
    )
    midnight = datetime(2026, 11, 28, 5, tzinfo=UTC)
    body = _body({"SOXX": [_bar(days[-1])]})
    through = days[-1]
    key = history_shard_key(2026, 1, through=through)
    store = CheckedMemoryR2Store()
    # The fixture advances one second for the page receipt. Both of these receive
    # times are after regular close, but still before the NY date is complete.
    for stamp in (close, midnight - timedelta(seconds=2)):
        early = _capture((200, body), batch=batch, stamp=stamp)
        with pytest.raises(ValueError, match="clock or size"):
            save_history_shard(
                store,
                key,
                batch=batch,
                plan_sha256=_DIGEST,
                capture=early,
                through=through,
                end_close_at=close,
            )
    capture = _capture((200, body), batch=batch, stamp=midnight - timedelta(seconds=1))
    for different in (None, close.replace(tzinfo=None), close - timedelta(days=1)):
        with pytest.raises(ValueError, match="exact year or plan"):
            read_history_shard(
                store,
                key,
                batch=batch,
                plan_sha256=_DIGEST,
                through=through,
                end_close_at=different,
            )
    assert not store.put_keys
    assert not store.get_keys
    _, admitted = save_history_shard(
        store,
        key,
        batch=batch,
        plan_sha256=_DIGEST,
        capture=capture,
        through=through,
        end_close_at=close,
    )
    assert admitted.priced == 1
    assert admitted.missing == 1
    assert admitted == read_history_shard(
        store, key, batch=batch, plan_sha256=_DIGEST, through=through, end_close_at=close
    )
    # Replay enforces the same rule, independent of the now-completed date of the run.
    saved = loads(store.values[key].body)
    saved["pages"][0][1] = (midnight - timedelta(seconds=1)).isoformat()
    store.store_object(key, dumps(saved).encode())
    with pytest.raises(ValueError, match="clock or size"):
        read_history_shard(
            store, key, batch=batch, plan_sha256=_DIGEST, through=through, end_close_at=close
        )


def test_annual_and_explicit_partitions_are_disjoint_and_exact():
    batch = _batch()
    through = date(2025, 6, 30)
    other = date(2025, 6, 27)
    close = datetime.combine(batch.query.end, datetime.min.time(), tzinfo=UTC) + timedelta(hours=21)
    key = history_shard_key(2025, 0, through=through)
    assert key == f"{history_period_prefix(2025, through=through)}chunks/0000.json"
    assert key == "l1/alpaca/sip-history/v1/2025/through-2025-06-30/chunks/0000.json"
    assert _KEY == "l1/alpaca/sip-history/v1/2025/chunks/0000.json"
    store = CheckedMemoryR2Store()
    for supplied_key, supplied_through, supplied_close in (
        (_KEY, through, close),
        (_KEY, None, close),
        (key, None, None),
        (key, other, close),
        (
            history_shard_key(2025, 0, through=batch.query.start),
            batch.query.start,
            close,
        ),
    ):
        with pytest.raises(ValueError, match="exact year or plan"):
            read_history_shard(
                store,
                supplied_key,
                batch=batch,
                plan_sha256=_DIGEST,
                through=supplied_through,
                end_close_at=supplied_close,
            )
    with pytest.raises(ValueError, match="belong to its requested year"):
        history_shard_key(2025, 0, through=date(2026, 1, 2))
    assert not store.get_keys
    assert not store.put_keys
    # A shard can belong to an explicitly later cutoff. Its own NY day end is the
    # lower bound for receipts of that shard, not the final date of the period.
    capture = _capture((200, _body({})), batch=batch, stamp=close + timedelta(days=1))
    assert (
        save_history_shard(
            store,
            key,
            batch=batch,
            plan_sha256=_DIGEST,
            capture=capture,
            through=through,
            end_close_at=close,
        )[0]
        == "saved"
    )
    assert store.put_keys == [key]
    assert store.get_keys == [key]

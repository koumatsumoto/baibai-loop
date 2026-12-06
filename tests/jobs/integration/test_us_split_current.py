"""Cross two real Jobs processes/owners through the actual fixed source, using in-memory R2 only."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from io import BytesIO
from uuid import UUID

import pytest
from botocore.awsrequest import AWSResponse
from botocore.httpsession import URLLib3Session
from compression import zstd
from tests.jobs.integration.test_alpaca_research_scope import _CLOSE
from tests.jobs.integration.test_listing_master_current import _JP, _refresh, _Store
from tests.jobs.integration.test_us_split_starter import _acquire, _raw
from tests.jobs.integration.test_us_technical_handoff import _preclose_test_roster
from tests.jobs.integration.test_us_technical_input import _CUTOFF, _DAYS, _FRI, _calendars

from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    decode_current_listing_master,
    encode_current_listing_master,
)
from baibai_engine.storage.objects.r2 import Boto3R2Store, R2Error, R2OperationStopped
from baibai_jobs.integration.us_split_current import (
    SPLIT_CURRENT_KEY,
    read_current_us_technical,
    read_us_split_retry_listing,
    save_current_us_split,
    save_us_split_retry_listing,
    split_acquisition_status,
)
from baibai_jobs.integration.us_split_starter import admit_us_split_starter
from baibai_jobs.integration.us_split_wire import (
    SplitWire,
    decode_wire,
    encode_source,
    source_from_wire,
)

pytest_plugins = ("tests.jobs.integration.test_us_split_starter",)


@pytest.mark.parametrize("offset_days", [2, 3, 0])
def test_retries_restore_roster_without_relabelling_raw_day(offset_days):
    prior = _DAYS[-2]
    observed_at = _CLOSE - timedelta(days=offset_days, minutes=1)
    pinned = _preclose_test_roster(observed_at)
    listing = decode_current_listing_master(pinned)["US"]
    raw = _raw(pinned, previous_session=prior)
    session = _calendars(start=prior, end=_FRI)[0].session(_FRI)
    assert session is not None
    store = _Store()
    assert (
        save_us_split_retry_listing(
            store,
            listing=listing,
            session=session,
            raw=raw,
            cutoff=_CUTOFF,
            before_write=lambda: True,
            previous_session=prior,
        )
        == "preserved"
    )
    args = dict(session=session, raw=raw, cutoff=_CUTOFF)
    assert read_us_split_retry_listing(store, **args, previous_session=prior) == (
        pinned,
        listing,
    )
    legacy = read_us_split_retry_listing(store, **args)
    assert legacy == ((pinned, listing) if offset_days == 0 else None)
    rejected = raw.model_copy(update={"day": raw.day.model_copy(update={"scope_sha256": "0" * 64})})
    if listing.slice.session == prior:
        with pytest.raises(ValueError, match="scope"):
            read_us_split_retry_listing(
                store, session=session, raw=rejected, cutoff=_CUTOFF, previous_session=prior
            )
    else:
        # A fallback cannot attest this RAW, but it must not hide a different valid pin.
        assert (
            read_us_split_retry_listing(
                store, session=session, raw=rejected, cutoff=_CUTOFF, previous_session=prior
            )
            is None
        )


def test_complete_saved_window_and_native_raw_skip_split_even_with_new_listing():
    prior = _DAYS[-2]
    observed_at = _CLOSE - timedelta(days=(_FRI - prior).days)
    pin = _preclose_test_roster(observed_at)
    raw = _raw(pin, previous_session=prior)
    source, *_ = _acquire(pin, raw, previous_session=prior)
    assert source is not None
    store = _Store()
    assert save_current_us_split(store, source, raw_day=raw) == "updated"
    store.get_keys.clear()
    args = dict(session=_FRI, raw_sha256=raw.sha256)
    covered = split_acquisition_status(store, **args, listing_bytes=pin)
    assert covered.status == "covered"
    assert store.get_keys == [SPLIT_CURRENT_KEY]
    assert (
        split_acquisition_status(store, session=_FRI, raw_sha256="1" * 64, listing_bytes=pin).status
        == "acquire"
    )
    late = _preclose_test_roster(_CLOSE + timedelta(minutes=1))
    # Refreshing the current inventory does not change a valid acquired range.
    assert split_acquisition_status(store, **args, listing_bytes=late).status == "covered"


def test_same_day_split_reopens_an_older_short_query(capture, monkeypatch):
    from baibai_jobs.integration import us_split_starter

    pin, raw, _, _, _ = capture
    # Simulate a valid old acquisition that intentionally requested only five sessions.
    with monkeypatch.context() as patch:
        patch.setattr(
            us_split_starter,
            "starter_history_first",
            lambda scope: {symbol: len(scope.calendar.trading_dates) - 5 for symbol in scope.first},
        )
        source, _, queries = _acquire(pin, raw, failure="mixed_missing")
    assert source is not None
    assert queries == [(("AAPL", "BRK.B", "EXT"), _DAYS[-5], _FRI, True)]
    store = _Store()
    store.store_object(SPLIT_CURRENT_KEY, encode_source(source, raw=raw))
    store.get_keys.clear()
    before = store.values[SPLIT_CURRENT_KEY]
    checked = split_acquisition_status(
        store, session=source.session, raw_sha256=raw.sha256, listing_bytes=pin
    )
    assert checked.status == "acquire"
    assert checked.prior_etag == before.etag
    assert store.get_keys == [SPLIT_CURRENT_KEY]
    assert store.values[SPLIT_CURRENT_KEY] == before


def test_one_checked_read_matches_real_acquisition_and_never_reloads_raw(capture):
    pin, raw, source, _, _ = capture
    expected = admit_us_split_starter(source, raw_day=raw)
    assert expected is not None
    empty = _Store()  # Deliberately does NOT contain the raw day, master or marker.
    assert save_current_us_split(empty, source, raw_day=raw) == "updated"
    assert set(empty.values) == {SPLIT_CURRENT_KEY}
    stored = empty.values[SPLIT_CURRENT_KEY]
    assert stored.content_type == "application/zstd"
    doc = decode_wire(stored.body)
    assert doc.listing.encode() == pin
    assert doc.raw_sha256 == raw.sha256
    assert doc.raw_expected == raw.day.expected
    replay = source_from_wire(doc)
    assert replay == source
    empty.get_keys.clear()
    empty.head_keys.clear()
    ready = read_current_us_technical(empty, cutoff=source.cutoff_at)
    assert ready is not None
    assert ready.technical == expected
    assert ready.raw_sha256 == raw.sha256
    assert ready.sha256 == sha256(stored.body).hexdigest()
    assert empty.get_keys == [SPLIT_CURRENT_KEY]
    assert empty.head_keys == []
    assert (
        read_current_us_technical(empty, cutoff=source.cutoff_at - timedelta(microseconds=1))
        is None
    )
    assert read_current_us_technical(_Store(), cutoff=source.cutoff_at) is None


def test_retries_do_not_regress_or_grow_history(capture):
    _, raw, source, _, _ = capture
    store = _Store()
    assert save_current_us_split(store, source, raw_day=raw) == "updated"
    assert save_current_us_split(store, source, raw_day=raw) == "unchanged"
    newer = replace(source, cutoff_at=source.cutoff_at + timedelta(seconds=1))
    assert save_current_us_split(store, newer, raw_day=raw) == "updated"
    assert save_current_us_split(store, source, raw_day=raw) == "older"
    assert store.put_keys == [SPLIT_CURRENT_KEY] * 2
    assert len(store.values) == 1
    ready = read_current_us_technical(store, cutoff=newer.cutoff_at)
    assert ready is not None
    assert ready.technical.cutoff_at == newer.cutoff_at
    # No fallback to the new source if it is in the consumer's future.
    assert read_current_us_technical(store, cutoff=source.cutoff_at) is None


def test_real_native_membership_required_before_put(capture):
    _, raw, source, _, _ = capture
    store = _Store()
    broken = raw.model_copy(update={"day": raw.day.model_copy(update={"bars": raw.day.bars[1:]})})
    assert save_current_us_split(store, source, raw_day=broken) == "not_ready"
    assert (
        save_current_us_split(store, source, raw_day=raw.model_copy(update={"sha256": "0" * 64}))
        == "not_ready"
    )
    assert not store.put_keys
    assert not store.values


@pytest.mark.parametrize(
    "change",
    [
        "raw_scope_sha256",
        "raw_expected",
        "raw_closed_at",
        "cross_url",
        "trailing_frame",
        "metadata",
    ],
)
def test_malformed_or_mismatched_evidence_is_unavailable_not_fallback(capture, change):
    _, raw, src, _, _ = capture
    store = _Store()
    body = encode_source(src, raw=raw)
    doc = decode_wire(body)
    if change == "metadata":
        store.store_object(SPLIT_CURRENT_KEY, body, sha256="1" * 64)
    elif change == "trailing_frame":
        store.store_object(SPLIT_CURRENT_KEY, body + zstd.compress(b"{}"))
    else:
        updated = doc.model_dump()
        if change == "raw_scope_sha256":
            updated[change] = "a" * 64
        if change == "raw_expected":
            updated[change] += 1
        if change == "raw_closed_at":
            updated[change] += timedelta(seconds=1)
        if change == "cross_url":
            rid, report, cap, pages = updated["captures"][0]
            url, status, seen, original = pages[0]
            updated["captures"] = (
                (
                    rid,
                    report,
                    cap,
                    ((url + "&x=1", status, seen, original), *pages[1:]),
                ),
                *updated["captures"][1:],
            )
        store.store_object(
            SPLIT_CURRENT_KEY,
            zstd.compress(SplitWire.model_validate(updated).model_dump_json().encode()),
        )
    assert read_current_us_technical(store, cutoff=src.cutoff_at) is None
    assert store.get_keys == [SPLIT_CURRENT_KEY]
    assert not store.head_keys


@pytest.mark.parametrize(
    "unpriced",
    [None, (UUID(int=42),), (UUID(int=1), UUID(int=1)), (UUID(int=1), UUID(int=2), UUID(int=3))],
    ids=["unproved-old-wire", "unknown-asset", "duplicate-asset", "all-unpriced"],
)
def test_reader_cannot_certify_missing_or_invalid_raw_proof(capture, unpriced):
    pin, raw, source, _, _ = capture
    wire = decode_wire(encode_source(source, raw=raw)).model_copy(
        update={"raw_unpriced_asset_ids": unpriced}
    )
    if unpriced is None:
        body = wire.model_dump_json(exclude={"raw_unpriced_asset_ids"}).encode()
    else:
        body = wire.model_dump_json().encode()
    store = _Store()
    store.store_object(SPLIT_CURRENT_KEY, zstd.compress(body))
    assert read_current_us_technical(store, cutoff=source.cutoff_at) is None
    assert store.get_keys == [SPLIT_CURRENT_KEY]
    if unpriced is None:
        # Read the original order/ETag for replacement. Do not mistake the old
        # object for corruption and prevent the next eligible session's write.
        assert (
            split_acquisition_status(
                store,
                session=source.session + timedelta(days=1),
                raw_sha256=raw.sha256,
                listing_bytes=pin,
            ).status
            == "acquire"
        )


def test_stop_is_not_reclassified_as_missing(capture):
    _, _, src, _, _ = capture

    class Stopped(_Store):
        def get_checked_object(self, key, *, max_bytes):
            raise R2OperationStopped()

    with pytest.raises(R2OperationStopped):
        read_current_us_technical(Stopped(), cutoff=src.cutoff_at)


def test_concurrent_create_never_overwrites_winner(capture):
    _, raw, src, _, _ = capture
    store = _Store()
    later = replace(src, cutoff_at=src.cutoff_at + timedelta(seconds=2))
    store.before_put = lambda: save_current_us_split(store, later, raw_day=raw)
    assert save_current_us_split(store, src, raw_day=raw) == "conflict"
    kept = read_current_us_technical(store, cutoff=later.cutoff_at)
    assert kept is not None
    assert kept.technical.cutoff_at == later.cutoff_at


def test_caps_apply_at_r2_and_after_decompression(capture, monkeypatch):
    from baibai_jobs.integration import us_split_current, us_split_wire

    _pin, raw, source, _, _ = capture
    small = encode_source(source, raw=raw)
    store = _Store()
    store.store_object(SPLIT_CURRENT_KEY, small)
    monkeypatch.setattr(us_split_current, "WIRE_LIMIT", len(small) - 1)
    assert read_current_us_technical(store, cutoff=source.cutoff_at) is None
    monkeypatch.setattr(us_split_wire, "EXPANDED_LIMIT", 1024)
    with pytest.raises(ValueError, match=r"frame|exceeds"):
        decode_wire(small)
    with pytest.raises(ValueError, match="limit"):
        encode_source(source, raw=raw)
    with pytest.raises(ValueError, match="frame"):
        decode_wire(small[:-1])


def test_wrong_native_request_does_not_become_a_new_origin(capture):
    _pin, raw, source, _, _ = capture
    store = _Store()
    c = source.captures[0]
    raw_as_split = replace(source, captures=(replace(c, query=replace(c.query, adjustment="raw")),))
    assert save_current_us_split(store, raw_as_split, raw_day=raw) == "not_ready"
    assert not store.values


@pytest.mark.parametrize("damage", ["bad_sha", "bad_zstd", "bad_schema"])
def test_corrupt_incumbent_is_reported_without_blind_overwrite(capture, damage):
    _, raw, src, _, _ = capture
    dead = _Store()
    if damage == "bad_sha":
        dead.store_object(SPLIT_CURRENT_KEY, b"wrong", sha256="7" * 64)
    else:
        dead.store_object(
            SPLIT_CURRENT_KEY,
            b"wrong" if damage == "bad_zstd" else zstd.compress(b"{}"),
        )
    assert save_current_us_split(dead, src, raw_day=raw) == "corrupt_current"
    assert not dead.put_keys
    assert not dead.delete_keys
    assert dead.get_keys == [SPLIT_CURRENT_KEY]


@pytest.mark.parametrize("status", [403, 429, None])
def test_optional_unavailable_distinct_from_corruption_and_global_stop(capture, status):
    from baibai_engine.storage.objects.r2 import R2Error

    _, raw, src, _, _ = capture

    class Failing(_Store):
        def get_checked_object(self, key, *, max_bytes):
            raise R2Error("service unavailable", http_status=status)

    store = Failing()
    assert read_current_us_technical(store, cutoff=src.cutoff_at) is None
    assert save_current_us_split(store, src, raw_day=raw) == "unavailable"
    assert not store.put_keys
    assert not store.delete_keys


@pytest.mark.parametrize("missing_header", [None, "etag", "content-length"])
def test_optional_get_rejects_incomplete_success_metadata(capture, monkeypatch, missing_header):
    _, raw, source, _, _ = capture
    payload = encode_source(source, raw=raw)
    requests = []

    class Raw(BytesIO):
        read_count = 0

        def read(self, size=-1):
            self.read_count += 1
            return super().read(size)

    body = Raw(payload)
    store = Boto3R2Store(
        bucket="offline-test",
        env={
            "R2_ACCOUNT_ID": "a" * 32,
            "R2_ACCESS_KEY_ID": "example",
            "R2_SECRET_ACCESS_KEY": "example",
        },
        socket_timeout_seconds=5,
    )

    def send(_client, request):
        requests.append((request.method, request.url))
        assert request.headers["Authorization"].startswith(b"AWS4-HMAC-SHA256")
        headers = {
            "etag": '"0123456789abcdef0123456789abcdef"',
            "content-length": str(len(payload)),
            "content-type": "application/zstd",
            "x-amz-meta-sha256": sha256(payload).hexdigest(),
        }
        if missing_header is not None:
            del headers[missing_header]
        return AWSResponse(request.url, 200, headers, body)

    monkeypatch.setattr(URLLib3Session, "send", send)
    try:
        accepted = read_current_us_technical(store, cutoff=source.cutoff_at)
    finally:
        store.close()
    if missing_header is None:
        assert accepted is not None
        assert accepted.sha256 == sha256(payload).hexdigest()
        assert body.read_count == 1
    else:
        assert accepted is None
        assert body.read_count == 0
    assert body.closed
    assert requests == [("GET", store.endpoint + "/offline-test/" + SPLIT_CURRENT_KEY)]


def test_exact_previous_digest_performs_one_checked_get_and_no_decode_or_replay(
    capture, monkeypatch
):
    from baibai_jobs.integration import us_split_current

    _, raw, src, _, _ = capture
    store = _Store()
    assert save_current_us_split(store, src, raw_day=raw) == "updated"
    digest = store.values[SPLIT_CURRENT_KEY].metadata["sha256"]
    store.get_keys.clear()
    store.head_keys.clear()

    def reject(*args, **kw):
        pytest.fail("same digest cannot trigger source replay")

    monkeypatch.setattr(us_split_current, "decode_wire", reject)
    monkeypatch.setattr(us_split_current, "replay_us_split_starter", reject)
    assert read_current_us_technical(store, cutoff=src.cutoff_at, previous_sha256=digest) is None
    assert store.get_keys == [SPLIT_CURRENT_KEY]
    assert store.head_keys == []


def test_producer_preflight_avoids_duplicate_vendor_reads_without_false_coverage(
    capture,
):
    pin, raw, src, _, _ = capture
    store = _Store()
    spec = {
        "session": src.session,
        "raw_sha256": raw.sha256,
        "listing_bytes": pin,
    }

    def status(**changes):
        return split_acquisition_status(store, **(spec | changes)).status

    assert status() == "acquire"
    assert save_current_us_split(store, src, raw_day=raw) == "updated"
    store.head_keys.clear()
    store.get_keys.clear()
    assert status() == "covered"
    assert store.get_keys == [SPLIT_CURRENT_KEY]
    assert store.head_keys == []
    assert status(session=src.session - timedelta(days=1)) == "newer"
    assert status(session=src.session + timedelta(days=1)) == "acquire"
    assert status(raw_sha256="7" * 64) == "acquire"
    # Incorrect data are neither already produced nor a reason to waste 662 paid vendor reads.
    store.store_object(SPLIT_CURRENT_KEY, b"bad")
    assert status() == "corrupt_current"


def test_preflight_one_get_and_lease_uses_exact_etag_no_second_lookup(capture):
    pin, raw, src, _, _ = capture
    store = _Store()
    check = split_acquisition_status(
        store,
        session=src.session,
        raw_sha256=raw.sha256,
        listing_bytes=pin,
    )
    assert check.status == "acquire"
    assert check.prior_etag is None
    assert save_current_us_split(store, src, raw_day=raw, preflight=check) == "updated"
    assert store.get_keys == [SPLIT_CURRENT_KEY]
    assert store.put_keys == [SPLIT_CURRENT_KEY]
    assert (
        save_current_us_split(store, src, raw_day=raw, preflight=check) == "conflict"
    )  # CAS remains bound to observed absence
    assert store.get_keys == [SPLIT_CURRENT_KEY]
    wrong = split_acquisition_status(
        store, session=src.session, raw_sha256=raw.sha256, listing_bytes=b" " + pin
    )
    with pytest.raises(ValueError, match="preflight"):
        save_current_us_split(store, src, raw_day=raw, preflight=wrong)


def test_jp_only_master_replacement_keeps_original_us_object_without_vendor_retry(capture):
    _, raw, src, _, _ = capture
    jp = _Store()
    assert _refresh(jp, "JP", (_JP,)) == "updated"
    master = decode_current_listing_master(src.listing_bytes)
    from baibai_jobs.integration.listing_master_current import read_current_listing_master

    version_a = {**master, **read_current_listing_master(jp)}
    pin = encode_current_listing_master(version_a)
    source, _, _ = _acquire(pin, raw, failure="mixed_missing")
    assert source is not None
    result = _Store()
    assert save_current_us_split(result, source, raw_day=raw) == "updated"
    original = result.values[SPLIT_CURRENT_KEY].body

    # A real app JP refresh changes the complete current JSON, not the US section.
    assert _refresh(jp, "JP", (_JP,), day=src.session + timedelta(days=1)) == "updated"
    version_b = {**master, **read_current_listing_master(jp)}
    replacement = encode_current_listing_master(version_b)
    assert sha256(pin).hexdigest() != sha256(replacement).hexdigest()
    assert version_a["JP"] != version_b["JP"]
    result.get_keys.clear()
    same = split_acquisition_status(
        result, session=src.session, raw_sha256=raw.sha256, listing_bytes=replacement
    )
    assert same.status == "covered"
    assert same.target == (src.session, raw.sha256, sha256(replacement).hexdigest())
    assert result.get_keys == [SPLIT_CURRENT_KEY]
    assert result.values[SPLIT_CURRENT_KEY].body == original
    replay = read_current_us_technical(result, cutoff=source.cutoff_at)
    assert replay is not None
    assert replay.technical.listing_sha256 == sha256(pin).hexdigest()

    version_b["US"] = replace(version_b["US"], alpaca_assets_sha256="4" * 64)
    changed_us = split_acquisition_status(
        result,
        session=src.session,
        raw_sha256=raw.sha256,
        listing_bytes=encode_current_listing_master(version_b),
    )
    assert changed_us.status == "covered"
    assert result.put_keys == [SPLIT_CURRENT_KEY]


def test_optional_write_deadline_is_checked_after_encoding(capture, monkeypatch):
    from baibai_jobs.integration import us_split_current

    pin, raw, source, _, _ = capture
    result = _Store()
    observed = split_acquisition_status(
        result, session=source.session, raw_sha256=raw.sha256, listing_bytes=pin
    )
    assert observed.status == "acquire"
    events = []

    def finish_encoding(*args, **kwargs):
        encoded = encode_source(*args, **kwargs)
        events.append("cutoff passed")
        return encoded

    def before_write():
        assert events == ["cutoff passed"]
        events.append("checked before PUT")
        return False

    monkeypatch.setattr(us_split_current, "encode_source", finish_encoding)
    assert (
        save_current_us_split(
            result, source, raw_day=raw, preflight=observed, before_write=before_write
        )
        == "cutoff"
    )
    assert events == ["cutoff passed", "checked before PUT"]
    assert result.get_keys == [SPLIT_CURRENT_KEY]
    assert not result.put_keys
    assert not result.values


@pytest.mark.parametrize("put_status", [200, 500, 301])
def test_optional_put_uses_real_sdk_single_attempt_no_extra_probe(capture, monkeypatch, put_status):
    pin, raw, source, _, _ = capture
    store = Boto3R2Store(
        bucket="offline-test",
        env={
            "R2_ACCOUNT_ID": "a" * 32,
            "R2_ACCESS_KEY_ID": "example",
            "R2_SECRET_ACCESS_KEY": "example",
        },
        verify_put_with_head=False,
    )
    calls = []
    key_url = store.endpoint + "/offline-test/" + SPLIT_CURRENT_KEY

    class Raw(BytesIO):
        def stream(self, *_args, **_kwargs):
            yield self.read()

    def wire(_client, request):
        calls.append(request.method)
        assert request.url == key_url
        assert request.headers["Authorization"].startswith(b"AWS4-HMAC-SHA256")
        if len(calls) == 1:
            assert request.method == "GET"
            payload = b"<Error><Code>NoSuchKey</Code></Error>"
            return AWSResponse(
                key_url,
                404,
                {"content-type": "application/xml", "content-length": str(len(payload))},
                Raw(payload),
            )
        assert calls == ["GET", "PUT"]
        assert request.headers["If-None-Match"] == b"*"
        if put_status == 200:
            return AWSResponse(
                key_url,
                200,
                {"etag": '"0123456789abcdef0123456789abcdef"', "content-length": "0"},
                Raw(),
            )
        code = "PermanentRedirect" if put_status == 301 else "InternalError"
        payload = f"<Error><Code>{code}</Code><Region>us-east-1</Region></Error>".encode()
        return AWSResponse(
            key_url,
            put_status,
            {
                "content-type": "application/xml",
                "content-length": str(len(payload)),
                "x-amz-bucket-region": "us-east-1",
            },
            Raw(payload),
        )

    monkeypatch.setattr(URLLib3Session, "send", wire)
    try:
        checked = split_acquisition_status(
            store, session=source.session, raw_sha256=raw.sha256, listing_bytes=pin
        )
        assert checked.status == "acquire"
        if put_status == 200:
            assert (
                save_current_us_split(
                    store, source, raw_day=raw, preflight=checked, before_write=lambda: True
                )
                == "updated"
            )
        else:
            with pytest.raises(R2Error):
                save_current_us_split(
                    store, source, raw_day=raw, preflight=checked, before_write=lambda: True
                )
        assert calls == ["GET", "PUT"]
    finally:
        store.close()

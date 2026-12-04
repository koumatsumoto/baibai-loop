from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from uuid import UUID

import pytest
from botocore.exceptions import NoCredentialsError, ReadTimeoutError
from tests.helpers.r2_store import CheckedMemoryR2Store, VerifiedMemoryR2Store

from baibai_engine.data_collection.providers import sec_edgar_native
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SEC_INTAKE_CURRENT_KEY,
    SecFilingReceipts,
    SecIntakeCurrent,
    SecIssuerReceipts,
    SecPrecloseIdentity,
    SecRawReceipt,
    read_sec_intake_current,
    read_sec_original,
    write_sec_intake_current,
    write_sec_original,
)
from baibai_engine.data_collection.transport.http import AcquisitionDeadlineExceeded
from baibai_engine.storage.objects.r2 import (
    LakeCASConflict,
    LakePublishError,
    R2Error,
    R2OperationStopped,
)

DAY = date(2026, 11, 27)
PREVIOUS_DAY = date(2026, 11, 25)
CIK = "0000021344"
ACCESSION = "0000021344-26-000123"
DIRECTORY = "https://www.sec.gov/files/company_tickers_exchange.json"
SUBMISSIONS = "https://data.sec.gov/submissions/CIK0000021344.json"
FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK0000021344.json"
FILING = "https://www.sec.gov/Archives/edgar/data/21344/000002134426000123/0000021344-26-000123-index.htm"
RECEIVED = datetime(2026, 11, 27, 14, 10, 0, 123456, tzinfo=UTC)


class _Store(CheckedMemoryR2Store, VerifiedMemoryR2Store):
    pass


def _receipt(url, body, *, sequence=0, headers=()):
    return SecRawReceipt(
        url=url,
        received_at=RECEIVED + timedelta(minutes=sequence),
        status_code=200,
        body_sha256=sha256(body).hexdigest(),
        size=len(body),
        attempt_id=UUID(int=sequence + 1),
        receipt_id=f"fixture:{sequence}",
        headers=headers,
    )


def test_keeps_exact_original_and_clock_of_each_distinct_capture():
    store = _Store()
    directory_body, submissions_body = b'{"data": []}\r\n', b'{ "cik": "0000021344" }\r\n'
    directory = _receipt(DIRECTORY, directory_body)
    preclose = _receipt(SUBMISSIONS, submissions_body)
    after_close = _receipt(SUBMISSIONS, submissions_body, sequence=360)
    for ref, body in (
        (directory, directory_body),
        (preclose, submissions_body),
        (after_close, submissions_body),
    ):
        write_sec_original(store, ref, body)
    assert read_sec_intake_current(store) is None

    checkpoint = SecIntakeCurrent(
        scanned_through=PREVIOUS_DAY,
        identity=SecPrecloseIdentity(
            listing_session=DAY,
            listing_sha256="a" * 64,
            directory=directory,
            submissions={CIK: preclose},
        ),
        issuers={CIK: SecIssuerReceipts(submissions=after_close)},
    )
    saved = write_sec_intake_current(store, checkpoint, previous=None)

    assert read_sec_intake_current(store) == saved
    assert saved.checkpoint.identity.submissions[CIK].received_at == RECEIVED
    assert saved.checkpoint.issuers[CIK].submissions.received_at == after_close.received_at
    assert preclose.receipt_id != after_close.receipt_id
    assert read_sec_original(store, body_sha256=preclose.body_sha256) == submissions_body
    assert set(store.values) == {
        SEC_INTAKE_CURRENT_KEY,
        "l1/sec/edgar/v1/objects/" + directory.body_sha256,
        "l1/sec/edgar/v1/objects/" + preclose.body_sha256,
    }
    assert len(store.put_keys) == 3


def test_original_browser_bytes_reopen_by_digest_after_checkpoint_rotation():
    store = _Store()
    body = b"<!doctype html>\n"
    ref = _receipt(
        FILING,
        body,
        headers=(("Content-Type", "text/html"), ("Content-Length", "16"), ("Set-Cookie", "x")),
    )
    write_sec_original(store, ref, body)
    first = write_sec_intake_current(
        store,
        SecIntakeCurrent(
            issuers={CIK: SecIssuerReceipts(filings={ACCESSION: SecFilingReceipts(index=ref)})}
        ),
        previous=None,
    )
    replayed = read_sec_intake_current(store)
    assert replayed.checkpoint.issuers[CIK].filings[ACCESSION].index.headers == (
        ("Content-Type", "text/html"),
        ("Content-Length", "16"),
    )
    write_sec_intake_current(store, SecIntakeCurrent(scanned_through=DAY), previous=first)

    assert read_sec_original(store, body_sha256=ref.body_sha256, size=ref.size) == body
    object_key = next(key for key in store.values if key.endswith(ref.body_sha256))
    # A store-side metadata match is not a substitute for hashing the returned body.
    store.store_object(object_key, b"<!doctype xml!>\n", sha256=ref.body_sha256)
    with pytest.raises(LakePublishError, match="fixed receipt read failed"):
        read_sec_original(store, body_sha256=ref.body_sha256)


def test_partial_upload_cannot_advance_and_replay_reuses_first_original():
    store = _Store()
    first = write_sec_intake_current(
        store,
        SecIntakeCurrent(scanned_through=PREVIOUS_DAY, pending=((CIK, ACCESSION),)),
        previous=None,
    )
    submissions_body, facts_body = b"submissions\n", b"facts\n"
    submissions, facts = _receipt(SUBMISSIONS, submissions_body), _receipt(FACTS, facts_body)
    write_sec_original(store, submissions, submissions_body)
    checkpoint = SecIntakeCurrent(
        scanned_through=DAY,
        issuers={CIK: SecIssuerReceipts(submissions=submissions, companyfacts=facts)},
    )

    with pytest.raises(LakePublishError, match="original is missing"):
        write_sec_intake_current(store, checkpoint, previous=first)
    assert read_sec_intake_current(store) == first

    previous_writes = tuple(store.put_keys)
    write_sec_original(store, submissions, submissions_body)
    assert tuple(store.put_keys) == previous_writes
    write_sec_original(store, facts, facts_body)
    saved = write_sec_intake_current(store, checkpoint, previous=first)
    assert read_sec_intake_current(store) == saved
    assert saved.checkpoint.pending == ()
    assert len(store.put_keys) == 4


def test_lost_raw_put_ack_does_not_require_uploading_the_same_bytes_again():
    class _LostOnce(_Store):
        def put_file(self, key, path, **kwargs):
            saved = super().put_file(key, path, **kwargs)
            if len(self.put_keys) == 1:
                raise R2Error("lost write acknowledgement")
            return saved

    store = _LostOnce()
    body = b"original"
    ref = _receipt(SUBMISSIONS, body)
    with pytest.raises(R2Error, match="lost write acknowledgement"):
        write_sec_original(store, ref, body)

    assert read_sec_intake_current(store) is None
    write_sec_original(store, ref, body)
    assert len(store.put_keys) == 1
    assert read_sec_original(store, body_sha256=ref.body_sha256, size=ref.size) == body


@pytest.mark.parametrize(
    ("failure", "retained", "reads", "recovered"),
    [
        (500, b"original", 1, True),
        (502, b"original", 1, True),
        (503, None, 1, False),
        (502, b"modified", 1, False),  # Same size, even with the claimed original digest.
        (504, b"original!", 1, False),
        (401, b"original", 0, False),
        (403, b"original", 0, False),
        (429, b"original", 0, False),
        (501, b"original", 0, False),
        (None, b"original", 0, False),
        (NoCredentialsError(), b"original", 0, False),
        (ReadTimeoutError(endpoint_url="https://example.invalid"), b"original", 1, True),
        (ReadTimeoutError(endpoint_url="https://example.invalid"), None, 1, False),
        (ReadTimeoutError(endpoint_url="https://example.invalid"), b"modified", 1, False),
    ],
)
def test_failed_original_create_reconciles_only_verified_bytes_without_a_second_put(
    failure, retained, reads, recovered
):
    body = b"original"
    ref = _receipt(SUBMISSIONS, body)
    status = failure if isinstance(failure, int) else None
    cause = failure if isinstance(failure, Exception) else None
    put_error = R2Error("failed conditional PUT", http_status=status)

    class _FailedPut(_Store):
        def put_file(self, key, path, **kwargs):
            self.put_keys.append(key)
            assert kwargs["if_none_match"] is True
            assert kwargs["if_match"] is None
            if retained is not None:
                self.store_object(key, retained, sha256=ref.body_sha256)
            raise put_error from cause

        def get_verified_object(self, key, *, sha256, max_bytes):
            assert (sha256, max_bytes) == (ref.body_sha256, len(body))
            return super().get_verified_object(key, sha256=sha256, max_bytes=max_bytes)

    store = _FailedPut()
    if recovered:
        write_sec_original(store, ref, body)
    else:
        with pytest.raises(R2Error) as raised:
            write_sec_original(store, ref, body)
        assert raised.value is put_error
    key = sec_edgar_native.SEC_ORIGINAL_OBJECT_PREFIX + ref.body_sha256
    assert store.put_keys == [key]
    assert store.get_keys == [key] * reads


@pytest.mark.parametrize(
    ("read_error", "stop"),
    [
        (KeyError("ETag"), False),
        (R2Error("read denied", http_status=403), False),
        (AcquisitionDeadlineExceeded("expired"), True),
        (R2OperationStopped("stopped"), True),
    ],
)
def test_inconclusive_original_read_preserves_put_failure_but_respects_operation_stops(
    read_error, stop
):
    put_error = R2Error("failed conditional PUT", http_status=502)

    class _FailedRead(_Store):
        def put_file(self, key, path, **kwargs):
            self.put_keys.append(key)
            raise put_error

        def get_verified_object(self, key, *, sha256, max_bytes):
            self.get_keys.append(key)
            raise read_error

    store = _FailedRead()
    expected = read_error if stop else put_error
    body = b"original"
    with pytest.raises(type(expected)) as raised:
        write_sec_original(store, _receipt(SUBMISSIONS, body), body)
    assert raised.value is expected
    assert len(store.put_keys) == 1
    assert store.get_keys == store.put_keys


def test_cas_prevents_stale_writers_and_exact_replay_is_a_noop():
    store = _Store()
    first = write_sec_intake_current(
        store, SecIntakeCurrent(scanned_through=PREVIOUS_DAY), previous=None
    )
    winner = write_sec_intake_current(
        store,
        SecIntakeCurrent(scanned_through=DAY, pending=((CIK, ACCESSION),)),
        previous=first,
    )
    with pytest.raises(LakeCASConflict, match="stale"):
        write_sec_intake_current(store, SecIntakeCurrent(scanned_through=DAY), previous=first)
    with pytest.raises(ValueError, match="cursor backwards"):
        write_sec_intake_current(store, first.checkpoint, previous=winner)
    assert read_sec_intake_current(store) == winner
    before = tuple(store.put_keys)
    assert write_sec_intake_current(store, winner.checkpoint, previous=winner) == winner
    assert tuple(store.put_keys) == before


@pytest.mark.parametrize("replace", [False, True])
def test_lost_checkpoint_ack_accepts_current_exact_payload_without_another_write(
    monkeypatch, replace
):
    store = _Store()
    previous = (
        write_sec_intake_current(
            store, SecIntakeCurrent(scanned_through=PREVIOUS_DAY), previous=None
        )
        if replace
        else None
    )
    ref = _receipt(SUBMISSIONS, b"saved original")
    write_sec_original(store, ref, b"saved original")
    candidate = SecIntakeCurrent(
        scanned_through=DAY, issuers={CIK: SecIssuerReceipts(submissions=ref)}
    )
    put = store.put_file

    def lose_ack(key, path, **kwargs):
        assert key == SEC_INTAKE_CURRENT_KEY
        assert kwargs["if_match"] == (previous.etag if previous else None)
        assert kwargs["if_none_match"] is (previous is None)
        put(key, path, **kwargs)
        raise R2Error("checkpoint acknowledgement lost") from ReadTimeoutError(
            endpoint_url="https://example.invalid"
        )

    monkeypatch.setattr(store, "put_file", lose_ack)
    before = len(store.put_keys)
    saved = write_sec_intake_current(store, candidate, previous=previous)
    assert store.put_keys[before:] == [SEC_INTAKE_CURRENT_KEY]
    assert store.get_keys == [SEC_INTAKE_CURRENT_KEY]
    assert saved.checkpoint == candidate
    assert read_sec_intake_current(store) == saved
    assert read_sec_original(store, body_sha256=ref.body_sha256, size=ref.size) == b"saved original"


@pytest.mark.parametrize(
    ("state", "status", "reads"),
    [
        ("unchanged", None, 1),
        ("missing", None, 1),
        ("competing", None, 1),
        ("bad_integrity", None, 1),
        ("empty_etag", None, 1),
        ("old_etag", None, 1),
        ("changed_during_readback", None, 1),
        ("read_failed", None, 1),
        ("read_stopped", None, 1),
        ("definitive_error", 403, 0),
        ("definitive_error", 429, 0),
        ("definitive_error", 503, 0),
    ],
)
def test_unconfirmed_checkpoint_preserves_error_and_does_not_retry_write(
    monkeypatch, state, status, reads
):
    store = _Store()
    previous = write_sec_intake_current(
        store, SecIntakeCurrent(scanned_through=PREVIOUS_DAY), previous=None
    )
    candidate = SecIntakeCurrent(scanned_through=DAY)
    put = store.put_file
    get = store.get_checked_object
    put_error = R2Error("checkpoint write failed", http_status=status)
    stop_error = R2OperationStopped("checkpoint read stopped", http_status=429)

    def lose_ack(key, path, **kwargs):
        assert key == SEC_INTAKE_CURRENT_KEY
        if state in {"bad_integrity", "empty_etag", "old_etag", "changed_during_readback"}:
            put(key, path, **kwargs)
            if state == "bad_integrity":
                store.values[key].metadata["sha256"] = "0" * 64
            elif state == "empty_etag":
                store.values[key].etag = ""
            elif state == "old_etag":
                store.values[key].etag = previous.etag
        else:
            store.put_keys.append(key)
            if state == "missing":
                store.values.pop(key)
            elif state == "competing":
                store.store_object(key, b"different checkpoint wire")
        raise put_error from ReadTimeoutError(endpoint_url="https://example.invalid")

    def readback(key, *, max_bytes):
        if state in {"read_failed", "read_stopped"}:
            store.get_keys.append(key)
            if state == "read_stopped":
                raise stop_error
            raise R2Error("checkpoint read failed")
        response = get(key, max_bytes=max_bytes)
        if state == "changed_during_readback":
            store.store_object(key, b"different checkpoint wire")
        return response

    monkeypatch.setattr(store, "put_file", lose_ack)
    monkeypatch.setattr(store, "get_checked_object", readback)
    before = len(store.put_keys)
    expected = stop_error if state == "read_stopped" else put_error
    with pytest.raises(type(expected)) as caught:
        write_sec_intake_current(store, candidate, previous=previous)
    assert caught.value is expected
    assert store.put_keys[before:] == [SEC_INTAKE_CURRENT_KEY]
    assert store.get_keys == [SEC_INTAKE_CURRENT_KEY] * reads


@pytest.mark.parametrize("same_body", [True, False])
def test_concurrent_original_create_reuses_only_the_verified_content(same_body):
    body = b"concurrent bytes"
    ref = _receipt(SUBMISSIONS, body)

    class _Contended(_Store):
        def put_file(self, key, path, **kwargs):
            self.store_object(key, body if same_body else b"not the original")
            return super().put_file(key, path, **kwargs)

    store = _Contended()
    if not same_body:
        with pytest.raises(LakePublishError, match="fixed receipt read failed"):
            write_sec_original(store, ref, body)
    else:
        write_sec_original(store, ref, body)
        assert read_sec_original(store, body_sha256=ref.body_sha256, size=ref.size) == body
    assert len(store.put_keys) == 1
    assert read_sec_intake_current(store) is None


def test_valid_raw_larger_than_small_json_bound_and_wrong_body_is_refused():
    store = _Store()
    body = b"0" * 2_001_000
    ref = _receipt(FACTS, body)
    with pytest.raises(ValueError, match="captured receipt"):
        write_sec_original(store, ref, body[:-1] + b"1")
    assert not store.put_keys

    write_sec_original(store, ref, body)
    assert read_sec_original(store, body_sha256=ref.body_sha256, size=ref.size) == body


@pytest.mark.parametrize(
    ("bound", "message"),
    [
        ("_MAX_EXPANDED_BYTES", "expanded size bound"),
        ("_MAX_CURRENT_BYTES", "compressed size bound"),
    ],
)
def test_oversized_checkpoint_rejects_before_contacting_the_store(monkeypatch, bound, message):
    store = _Store()
    previous = write_sec_intake_current(
        store, SecIntakeCurrent(scanned_through=PREVIOUS_DAY), previous=None
    )
    body = b"new original"
    receipt = _receipt(SUBMISSIONS, body)
    write_sec_original(store, receipt, body)
    head_before = tuple(store.head_keys)
    put_before = tuple(store.put_keys)
    candidate = SecIntakeCurrent(
        scanned_through=DAY,
        issuers={CIK: SecIssuerReceipts(submissions=receipt)},
    )

    with monkeypatch.context() as limits:
        limits.setattr(sec_edgar_native, bound, 1)
        with pytest.raises(ValueError, match=message):
            write_sec_intake_current(store, candidate, previous=previous)

    assert tuple(store.head_keys) == head_before
    assert tuple(store.put_keys) == put_before
    assert read_sec_intake_current(store) == previous


def test_current_requires_one_complete_wire_frame_not_only_matching_object_sha():
    store = _Store()
    write_sec_intake_current(store, SecIntakeCurrent(scanned_through=DAY), previous=None)
    stored = store.values[SEC_INTAKE_CURRENT_KEY]
    assert stored.content_type == "application/zstd"
    body = stored.body

    for bad in (body[:-1], body + body, b"not a compressed checkpoint"):
        store.store_object(SEC_INTAKE_CURRENT_KEY, bad, content_type="application/zstd")
        with pytest.raises(LakePublishError, match="SEC intake checkpoint"):
            read_sec_intake_current(store)


def _proof(store, day, fingerprint, *, hour=14, minute=10, submissions=True):
    published = datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)
    directory_body = b"directory " + published.isoformat().encode()
    directory = SecRawReceipt(
        url=DIRECTORY,
        received_at=published,
        status_code=200,
        body_sha256=sha256(directory_body).hexdigest(),
        size=len(directory_body),
    )
    write_sec_original(store, directory, directory_body)
    by_cik = {}
    if submissions:
        body = b"submissions " + published.isoformat().encode()
        ref = SecRawReceipt(
            url=SUBMISSIONS,
            received_at=published,
            status_code=200,
            body_sha256=sha256(body).hexdigest(),
            size=len(body),
        )
        write_sec_original(store, ref, body)
        by_cik[CIK] = ref
    return SecPrecloseIdentity(
        listing_session=day,
        listing_sha256=fingerprint * 64,
        directory=directory,
        submissions=by_cik,
    )


def _close(day, *, hour=21):
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


def _lookup(state, day, fingerprint, *, hour=21):
    return state.preclose_identity(
        listing_session=day, listing_sha256=fingerprint * 64, price_close_at=_close(day, hour=hour)
    )


def test_first_open_session_after_weekend_keeps_exact_prior_shortened_session():
    store = _Store()
    monday = date(2026, 11, 30)
    wednesday = _proof(store, PREVIOUS_DAY, "a")
    friday = _proof(store, DAY, "b")
    # Thursday was a holiday; Friday closes early. Monday's identity must not displace Friday.
    initial = write_sec_intake_current(
        store,
        SecIntakeCurrent().with_observed_identity(wednesday, as_of=_close(PREVIOUS_DAY)),
        previous=None,
    )
    before_weekend = write_sec_intake_current(
        store,
        initial.checkpoint.with_observed_identity(friday, as_of=_close(DAY, hour=18)),
        previous=initial,
    )
    monday_proof = _proof(store, monday, "c")
    write_sec_intake_current(
        store,
        before_weekend.checkpoint.with_observed_identity(monday_proof, as_of=_close(monday)),
        previous=before_weekend,
    )

    reread = read_sec_intake_current(store).checkpoint
    assert _lookup(reread, monday, "c") == monday_proof
    assert _lookup(reread, DAY, "b", hour=18) == friday
    assert _lookup(reread, DAY, "c", hour=18) is None
    # D=Friday still retries with P=Wednesday after R=Monday is captured.
    assert (
        reread.preclose_identity(
            listing_session=PREVIOUS_DAY,
            previous_session=PREVIOUS_DAY,
            listing_sha256="a" * 64,
            price_close_at=_close(DAY, hour=18),
        )
        == wednesday
    )
    assert (
        reread.preclose_identity(
            listing_session=PREVIOUS_DAY,
            previous_session=PREVIOUS_DAY,
            listing_sha256="b" * 64,
            price_close_at=_close(DAY, hour=18),
        )
        is None
    )
    # A real older pin keeps its own identity, not Friday's, when the calendar expects Friday.
    assert (
        reread.preclose_identity(
            listing_session=PREVIOUS_DAY,
            previous_session=DAY,
            listing_sha256="a" * 64,
            price_close_at=_close(monday),
        )
        == wednesday
    )
    assert (
        reread.preclose_identity(
            listing_session=PREVIOUS_DAY,
            previous_session=DAY,
            listing_sha256="b" * 64,
            price_close_at=_close(monday),
        )
        is None
    )
    # Same-day capture can be useful, but must already have existed by the actual close.
    assert (
        reread.preclose_identity(
            listing_session=monday,
            previous_session=DAY,
            listing_sha256="c" * 64,
            price_close_at=_close(monday),
        )
        == monday_proof
    )
    late = _proof(store, monday, "f", hour=21, minute=1)
    late_state = SecIntakeCurrent().with_observed_identity(
        late, as_of=datetime(2026, 11, 30, 21, 2, tzinfo=UTC)
    )
    assert (
        late_state.preclose_identity(
            listing_session=monday,
            previous_session=DAY,
            listing_sha256="f" * 64,
            price_close_at=_close(monday),
        )
        is None
    )
    with pytest.raises(ValueError, match="verified close"):
        reread.preclose_identity(
            listing_session=monday,
            previous_session=DAY,
            listing_sha256="c" * 64,
            price_close_at=_close(DAY),
        )
    tuesday = date(2026, 12, 1)
    following = reread.with_observed_identity(_proof(store, tuesday, "d"), as_of=_close(tuesday))
    assert _lookup(following, PREVIOUS_DAY, "a") is None
    assert _lookup(following, DAY, "b", hour=18) == friday
    assert reread.with_observed_identity(friday, as_of=_close(DAY, hour=18)) == reread
    # A saved report can still open the raw original by SHA, not a stale identity scope.
    assert sha256(
        read_sec_original(store, body_sha256=wednesday.directory.body_sha256)
    ).hexdigest() == (wednesday.directory.body_sha256)
    assert [key for key in store.values if "/current" in key] == [SEC_INTAKE_CURRENT_KEY]


def test_same_scope_retry_reuses_clock_and_does_not_drop_prior_or_partial_issuer_data():
    store = _Store()
    first = _proof(store, PREVIOUS_DAY, "a")
    active = _proof(store, DAY, "b", minute=20)
    latest_directory = _proof(store, DAY, "b", minute=30, submissions=False)
    older = _proof(store, DAY, "b", minute=15)
    initial = SecIntakeCurrent().with_observed_identity(first, as_of=_close(PREVIOUS_DAY))
    current = initial.with_observed_identity(active, as_of=_close(DAY, hour=18))

    assert current.with_observed_identity(active, as_of=_close(DAY, hour=18)) is current
    updated = current.with_observed_identity(latest_directory, as_of=_close(DAY, hour=18))
    assert updated.with_observed_identity(older, as_of=_close(DAY, hour=18)) == updated
    reread = _lookup(updated, DAY, "b", hour=18)
    assert reread.directory == latest_directory.directory
    assert reread.submissions[CIK] == active.submissions[CIK]
    assert _lookup(updated, PREVIOUS_DAY, "a") == first


def test_same_session_reappearance_never_inherits_the_prior_roster_submissions():
    store = _Store()
    older = _proof(store, PREVIOUS_DAY, "a")
    missing_then_reappeared = _proof(store, DAY, "b")
    new_listing = _proof(store, DAY, "c", minute=20, submissions=False)
    late_retry_of_old_capture = _proof(store, DAY, "b", minute=15)
    initial = SecIntakeCurrent().with_observed_identity(older, as_of=_close(PREVIOUS_DAY))
    initial = initial.with_observed_identity(missing_then_reappeared, as_of=_close(DAY, hour=18))
    updated = initial.with_observed_identity(new_listing, as_of=_close(DAY, hour=18))

    assert _lookup(updated, DAY, "c", hour=18) == new_listing
    assert not _lookup(updated, DAY, "c", hour=18).submissions
    assert _lookup(updated, DAY, "b", hour=18) is None
    assert _lookup(updated, PREVIOUS_DAY, "a") == older
    assert (
        updated.with_observed_identity(late_retry_of_old_capture, as_of=_close(DAY, hour=18))
        is updated
    )


def test_late_issuer_stays_in_current_but_only_earlier_issuer_can_use_original_close():
    store = _Store()
    earlier = _proof(store, DAY, "a")
    close = _close(DAY, hour=18)
    late_cik = "0000789019"
    late_body = b'{ "cik": "0000789019" }'
    late = _receipt(f"https://data.sec.gov/submissions/CIK{late_cik}.json", late_body, sequence=240)
    write_sec_original(store, late, late_body)
    before = write_sec_intake_current(
        store, SecIntakeCurrent().with_observed_identity(earlier, as_of=close), previous=None
    )
    merged = before.checkpoint.with_observed_identity(
        earlier.model_copy(update={"submissions": {late_cik: late}}), as_of=late.received_at
    )
    saved = write_sec_intake_current(store, merged, previous=before)
    current = read_sec_intake_current(store).checkpoint
    complete = current.observed_identity(
        listing_session=DAY, listing_sha256=earlier.listing_sha256, as_of=late.received_at
    )
    assert complete is not None
    assert complete.directory.received_at <= close < late.received_at
    assert complete.submissions == {**earlier.submissions, late_cik: late}

    # The exact same shortened NY close still has one verified and one late issuer.
    proof = current.preclose_identity(
        listing_session=DAY,
        listing_sha256=earlier.listing_sha256,
        price_close_at=close,
        previous_session=PREVIOUS_DAY,
    )
    assert proof == earlier
    assert proof is not None
    assert (
        len(proof.submissions) == len(complete.submissions.keys() - proof.submissions.keys()) == 1
    )
    assert late_cik not in proof.submissions

    # A later close can use the retained exact roster only if it is actually selected again.
    monday = date(2026, 11, 30)
    newer = _proof(store, monday, "b")
    next_state = merged.with_observed_identity(newer, as_of=_close(monday))
    write_sec_intake_current(store, next_state, previous=saved)
    current = read_sec_intake_current(store).checkpoint
    assert (
        current.preclose_identity(
            listing_session=DAY,
            listing_sha256=earlier.listing_sha256,
            price_close_at=_close(monday),
            previous_session=DAY,
        )
        == complete
    )
    assert (
        current.preclose_identity(
            listing_session=DAY,
            listing_sha256=newer.listing_sha256,
            price_close_at=_close(monday),
            previous_session=DAY,
        )
        is None
    )
    assert read_sec_original(store, body_sha256=late.body_sha256) == late_body


def test_actual_submissions_clock_and_verified_close_are_required():
    store = _Store()
    earlier = _proof(store, DAY, "a")
    after_close = _proof(store, DAY, "a", hour=20)
    mixed = earlier.model_copy(update={"submissions": after_close.submissions})
    with pytest.raises(ValueError, match="after the observation cutoff"):
        SecIntakeCurrent().with_observed_identity(mixed, as_of=_close(DAY, hour=18))
    with pytest.raises(ValueError, match="actual NY roster date"):
        SecIntakeCurrent().with_observed_identity(earlier, as_of=_close(PREVIOUS_DAY))
    with pytest.raises(ValueError, match="actual NY roster date"):
        SecIntakeCurrent().with_observed_identity(
            earlier,
            as_of=datetime(2026, 11, 27, 18),  # noqa: DTZ001
        )
    assert _lookup(SecIntakeCurrent(identity=mixed), DAY, "a", hour=18) is None
    only_directory_is_late = earlier.model_copy(update={"directory": after_close.directory})
    assert _lookup(SecIntakeCurrent(identity=only_directory_is_late), DAY, "a", hour=18) is None


def test_direct_writes_cannot_drop_previous_or_regress_same_day_identity():
    store = _Store()
    friday = _proof(store, DAY, "a", minute=20)
    older = _proof(store, DAY, "a", minute=10)
    monday = _proof(store, date(2026, 11, 30), "b")
    first = write_sec_intake_current(store, SecIntakeCurrent(identity=friday), previous=None)

    with pytest.raises(ValueError, match="discard the previous"):
        write_sec_intake_current(store, SecIntakeCurrent(identity=monday), previous=first)
    with pytest.raises(ValueError, match="older evidence"):
        write_sec_intake_current(store, SecIntakeCurrent(identity=older), previous=first)
    assert read_sec_intake_current(store) == first

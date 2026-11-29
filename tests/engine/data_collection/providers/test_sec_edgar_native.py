from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from uuid import UUID

import pytest
from tests.helpers.r2_store import CheckedMemoryR2Store, VerifiedMemoryR2Store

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
from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError, R2Error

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

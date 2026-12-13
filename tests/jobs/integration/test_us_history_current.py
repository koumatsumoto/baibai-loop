from datetime import date
from decimal import Decimal
from hashlib import sha256
from unittest.mock import Mock

import pytest
from compression import zstd
from tests.helpers.r2_store import MemoryR2Store
from tests.jobs.integration.test_us_split_starter import capture as capture

from baibai_engine.storage.objects.r2 import RemoteObject
from baibai_jobs.integration import us_history_current
from baibai_jobs.integration.us_history_current import (
    CURRENT_US_SPLIT_HISTORY,
    open_current_us_split_archive,
    publish_current_us_split_prices,
)
from baibai_jobs.integration.us_history_projection import (
    ArchiveActivity,
    ArchiveMark,
    _write_projection,
)

_DAY = date(2026, 12, 2)


class _SavedArchive:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def head(self, key):
        self.calls.append(("head", key))
        if self.data is None:
            return None
        return RemoteObject(
            etag="current",
            size=len(self.data),
            content_type="application/zstd",
            metadata={"sha256": sha256(self.data).hexdigest()},
        )

    def download_file(self, key, path, *, expect_bytes, max_bytes, expect_etag):
        self.calls.append(("read", key))
        assert expect_etag == "current"
        assert expect_bytes == len(self.data) < max_bytes
        path.write_bytes(self.data)


def test_one_current_archive_download_serves_all_current_symbols(tmp_path):
    database = tmp_path / "prices.sqlite"
    _write_projection(
        database,
        [(2026, "abc", [("AFL", _DAY, Decimal("101.07"), ArchiveActivity.POSITIVE_VOLUME)])],
    )
    store = _SavedArchive(zstd.compress(database.read_bytes()))
    with open_current_us_split_archive(store) as read:
        assert read is not None
        assert read("AFL", _DAY, _DAY) == (
            ArchiveMark(_DAY, Decimal("101.07"), ArchiveActivity.POSITIVE_VOLUME),
        )
        assert read("KO", _DAY, _DAY) == ()
    assert store.calls == [
        ("head", CURRENT_US_SPLIT_HISTORY),
        ("read", CURRENT_US_SPLIT_HISTORY),
    ]


def test_no_current_archive_keeps_the_daily_window():
    store = _SavedArchive(None)
    with open_current_us_split_archive(store) as read:
        assert read is None
    assert store.calls == [("head", CURRENT_US_SPLIT_HISTORY)]


@pytest.mark.parametrize("expired", [False, True])
def test_optional_replay_needs_time_left_after_download(tmp_path, monkeypatch, capture, expired):
    class Store(_SavedArchive):
        def put_file(self, key, path, *, if_match, if_none_match, single_attempt, **kwargs):
            assert if_match == "current"
            assert not if_none_match
            assert single_attempt
            self.calls.append(("write", key))
            self.data = path.read_bytes()

    _, _, source, _, _ = capture
    database = tmp_path / "prices.sqlite"
    _write_projection(database, [(source.session.year, "abc", [])])
    original = zstd.compress(database.read_bytes())
    store = Store(original)
    key = CURRENT_US_SPLIT_HISTORY
    replay = Mock(wraps=us_history_current.advance_current_history)
    monkeypatch.setattr(us_history_current, "Boto3R2Store", Store)
    monkeypatch.setattr(us_history_current, "advance_current_history", replay)

    us_history_current.retain_current_us_split_prices(
        store, source, may_start=lambda: not expired or ("read", key) not in store.calls
    )

    assert replay.call_count == (0 if expired else 1)
    assert store.calls == [("head", key), ("read", key)] + ([] if expired else [("write", key)])
    if expired:
        assert store.data == original
    else:
        with open_current_us_split_archive(store) as read:
            assert read is not None
            marks = read("AAPL", date(source.session.year, 1, 1), source.session)
            assert len(marks) == 20
            assert marks[-1].session < source.session


def test_publish_checks_the_compressed_object_then_writes_conditionally(tmp_path, monkeypatch):
    class Store(MemoryR2Store):
        def put_file(self, key, path, *, single_attempt, **options):
            assert single_attempt
            conditions.append((options["if_match"], options["if_none_match"]))
            return super().put_file(key, path, **options)  # checks SHA-256 and Content-MD5

    store = Store()
    conditions = []
    database = tmp_path / "prices.sqlite"
    _write_projection(database, [(2026, "abc", [])])
    publish_current_us_split_prices(store, database)
    key = CURRENT_US_SPLIT_HISTORY
    original = store.head(key)
    assert original is not None
    assert zstd.decompress(store.get_bytes(key)) == database.read_bytes()

    publish_current_us_split_prices(store, database, expected=original)
    publish_current_us_split_prices(store, database, expected=original, may_start=lambda: False)
    monkeypatch.setattr(us_history_current, "_MAX_COMPRESSED", 1)
    with pytest.raises(ValueError, match="compressed current"):
        publish_current_us_split_prices(store, database, expected=original)
    assert conditions == [(None, True), (original.etag, False)]
    assert store.put_keys == [key, key]

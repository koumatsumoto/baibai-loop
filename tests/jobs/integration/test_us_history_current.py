from datetime import date
from decimal import Decimal
from hashlib import sha256

from compression import zstd

from baibai_engine.storage.objects.r2 import RemoteObject
from baibai_jobs.integration.us_history_current import (
    CURRENT_US_SPLIT_HISTORY,
    open_current_us_split_archive,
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

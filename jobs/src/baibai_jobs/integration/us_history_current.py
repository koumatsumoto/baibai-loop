"""Current split-price history is model input, independent of listing and report history."""

from __future__ import annotations

import logging
import sqlite3
from base64 import b64encode
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from functools import partial
from hashlib import file_digest, md5
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory

from compression import zstd

from baibai_engine.storage.objects.r2 import Boto3R2Store, LakePublishError, RemoteObject
from baibai_engine.storage.sqlite.read import connect_read_only
from baibai_jobs.integration.us_daily_plan import _verified_window
from baibai_jobs.integration.us_history_projection import (
    advance_current_history,
    read_archive_marks,
)
from baibai_jobs.integration.us_split_starter import USSplitStarterSource
from baibai_jobs.integration.us_technical_input import ReadUSSplitArchive

CURRENT_US_SPLIT_HISTORY = "l1/alpaca/current-split-prices.sqlite.zst"
_MAX_COMPRESSED = 96 * 1024 * 1024
_MAX_SQLITE = 384 * 1024 * 1024
_LOG = logging.getLogger(__name__)


def _expand(source: Path, destination: Path) -> None:
    written = 0
    with zstd.open(source, "rb") as stream, destination.open("wb") as output:
        while chunk := stream.read(1024 * 1024):
            written += len(chunk)
            if written > _MAX_SQLITE:
                raise ValueError("current split-price archive exceeds its size bound")
            output.write(chunk)


def _download(store: Boto3R2Store, directory: Path, present: RemoteObject) -> Path:
    body = directory / "prices.sqlite.zst"
    store.download_file(
        CURRENT_US_SPLIT_HISTORY,
        body,
        expect_bytes=present.size,
        max_bytes=_MAX_COMPRESSED,
        expect_etag=present.etag,
    )
    with body.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != present.metadata.get("sha256"):
            raise ValueError("invalid split-price archive")
    database = directory / "prices.sqlite"
    _expand(body, database)
    return database


def _open(store: Boto3R2Store, directory: Path) -> sqlite3.Connection | None:
    try:
        present = store.head(CURRENT_US_SPLIT_HISTORY)
        if present is None:
            return None
        database = _download(store, directory, present)
        db = connect_read_only(database)
        try:
            db.execute("SELECT symbol, session, close, activity FROM split_close LIMIT 0")
            db.execute("SELECT symbol, session FROM split_basis_start LIMIT 0")
        except sqlite3.Error:
            db.close()
            raise
        return db
    except (LakePublishError, OSError, ValueError, zstd.ZstdError, sqlite3.Error):
        _LOG.warning("current split-price archive unavailable; use the current daily window")
        return None


@contextmanager
def open_current_us_split_archive(store: Boto3R2Store) -> Iterator[ReadUSSplitArchive | None]:
    """Open one optional local index for the entire current model pass."""
    with TemporaryDirectory(prefix="baibai-sip-history-") as name:
        db = _open(store, Path(name))
        if db is None:
            yield None
        else:
            with closing(db):
                yield partial(read_archive_marks, db)


def retain_current_us_split_prices(
    store: object, source: USSplitStarterSource, *, may_start: Callable[[], bool]
) -> None:
    """Add settled daily marks to the current private archive if it is already initialized."""
    if not isinstance(store, Boto3R2Store) or not may_start():
        return
    try:
        present = store.head(CURRENT_US_SPLIT_HISTORY)
        if present is None or not may_start():
            return
        window = _verified_window(
            (reading for reading, _ in source.calendars),
            cutoff=source.cutoff_at,
            expected_price_session=source.session,
        )
        if window is None:
            return
        with TemporaryDirectory(prefix="baibai-sip-roll-") as name:
            directory = Path(name)
            database = _download(store, directory, present)
            changed = advance_current_history(
                database, captures=source.captures, calendar=window[0], cutoff_at=source.cutoff_at
            )
            if changed and may_start():
                publish_current_us_split_prices(
                    store, database, expected=present, may_start=may_start
                )
    except (LakePublishError, OSError, ValueError, zstd.ZstdError, sqlite3.Error):
        _LOG.warning(
            "could not extend the split-price archive; the current SIP input remains valid"
        )


def publish_current_us_split_prices(
    store: Boto3R2Store,
    database: Path,
    *,
    expected: RemoteObject | None = None,
    may_start: Callable[[], bool] | None = None,
) -> None:
    """Publish a current derived price table, not old proposal or roster state."""
    if not 0 < database.stat().st_size <= _MAX_SQLITE:
        raise ValueError("current split-price archive exceeds its size bound")
    with TemporaryDirectory(prefix="baibai-sip-compact-") as name:
        target = Path(name) / "prices.sqlite.zst"
        with database.open("rb") as source, zstd.open(target, "wb") as compressed:
            copyfileobj(source, compressed, length=1024 * 1024)
        if not 0 < target.stat().st_size <= _MAX_COMPRESSED:
            raise ValueError("compressed current split-price archive exceeds its size bound")
        with target.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        with target.open("rb") as stream:
            content_md5 = b64encode(
                file_digest(stream, lambda: md5(usedforsecurity=False)).digest()
            ).decode()
        if may_start is not None and not may_start():
            return
        store.put_file(
            CURRENT_US_SPLIT_HISTORY,
            target,
            sha256=digest,
            content_md5=content_md5,
            content_type="application/zstd",
            if_match=expected.etag if expected is not None else None,
            if_none_match=expected is None,
            single_attempt=True,
        )

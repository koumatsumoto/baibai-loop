"""任意のSQLite storeをread-onlyで開き、未作成だけを空読取にする。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from stat import S_ISREG
from typing import Protocol


class _Connector(Protocol):
    def __call__(self, path: Path) -> sqlite3.Connection: ...


def connect_read_only(path: Path) -> sqlite3.Connection:
    """Open an arbitrary SQLite store query-only; domain owners add schema checks."""

    resolved = path.resolve()
    connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection
    except BaseException:
        connection.close()
        raise


def written_schema_version(connection: sqlite3.Connection) -> int | None:
    """Only a version-zero store without a catalog or owner ID is unwritten."""
    version = int(connection.execute("PRAGMA user_version").fetchone()[0] or 0)
    # Read the catalog even for a recorded version: a valid header can hide a broken schema.
    catalog = connection.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
    if version != 0 or catalog is not None:
        return version
    application_id = int(connection.execute("PRAGMA application_id").fetchone()[0] or 0)
    return None if application_id == 0 else version


def is_missing_table_error(error: sqlite3.OperationalError) -> bool:
    """Classify a query error without claiming anything about the store state."""

    return "no such table" in str(error)


def is_unwritten_database(path: Path) -> bool:
    """Classify an existing store by the shared unwritten-state contract, read-only."""
    with closing(connect_read_only(path)) as connection:
        return written_schema_version(connection) is None


def is_unwritten_store(error: sqlite3.OperationalError, path: Path) -> bool:
    """Only a missing table in an unwritten store means unpublished."""
    return is_missing_table_error(error) and is_unwritten_database(path)


def _store_is_present(path: Path) -> bool:
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return False
    if not S_ISREG(mode):
        raise sqlite3.OperationalError("SQLite store path is not a regular file")
    return True


def read_rows(
    path: Path,
    sql: str,
    parameters: Sequence[object] = (),
    *,
    connector: _Connector = connect_read_only,
) -> list[sqlite3.Row]:
    """Run one query, reading an absent file or an unwritten table as no rows."""

    def query() -> list[sqlite3.Row]:
        with closing(connector(path)) as connection:
            return connection.execute(sql, tuple(parameters)).fetchall()

    rows = read_store_if_written(path, query)
    return [] if rows is None else rows


def read_store_if_written[T](path: Path, read: Callable[[], T]) -> T | None:
    """Absent/unwritten stores are optional; corrupt or partially missing stores raise."""
    if not _store_is_present(path):
        return None
    try:
        return read()
    except sqlite3.OperationalError as error:
        if not is_unwritten_store(error, path):
            raise
        return None

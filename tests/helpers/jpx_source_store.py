"""JPXのテストで保存順の原本を選び、派生データなしで別のストアへ移す。"""

import sqlite3
from contextlib import closing
from pathlib import Path

from baibai_engine.storage.sqlite.source_cache.schema import open_connection


def bundle_ids(connection: sqlite3.Connection) -> list[str]:
    return [
        row[0]
        for row in connection.execute("SELECT bundle_id FROM jpx_source_bundles ORDER BY rowid")
    ]


def copy_jpx_sources(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(source)) as src, closing(open_connection(target)) as dst, dst:
        for table in ("jpx_source_bundles", "jpx_source_responses"):
            rows = src.execute(f"SELECT * FROM {table}")
            fields = ",".join("?" for _ in rows.description)
            dst.executemany(f"INSERT INTO {table} VALUES ({fields})", rows)

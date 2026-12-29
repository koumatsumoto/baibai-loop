"""Exact read-only access to retained article L1 originals."""

from __future__ import annotations

import gzip
import hashlib
import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from baibai_engine.data_collection.receipts.articles.contracts import (
    ArticleReceipt,
    BodyRef,
)
from baibai_engine.data_collection.receipts.articles.storage_contracts import ARTICLE_RECEIPTS_DDL
from baibai_engine.storage.sqlite.read import connect_read_only as connect_sqlite_read_only


class ArticleStoreError(ValueError):
    """Missing closure, mismatched immutable identity, or invalid received envelope."""


@lru_cache(maxsize=1)
def _receipt_shape() -> tuple[tuple[object, ...], ...]:
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(ARTICLE_RECEIPTS_DDL)
        return tuple(
            tuple(row) for row in conn.execute("PRAGMA table_xinfo(article_source_receipts)")
        )


def validate_receipt_schema(conn: sqlite3.Connection) -> None:
    """Validate this L1 owner, independently of unrelated market-cache revisions."""
    kind = conn.execute(
        "SELECT type FROM sqlite_schema WHERE name='article_source_receipts'"
    ).fetchone()
    shape = tuple(tuple(row) for row in conn.execute("PRAGMA table_xinfo(article_source_receipts)"))
    if kind is None or kind[0] != "table" or shape != _receipt_shape():
        raise ArticleStoreError("article receipt table shape differs from its native contract")


def connect_read_only(path: Path) -> sqlite3.Connection:
    """Read retained article bytes without migrating their enclosing SQLite store."""
    conn = connect_sqlite_read_only(path)
    try:
        validate_receipt_schema(conn)
        return conn
    except BaseException:
        conn.close()
        raise


def read_receipt(
    conn: sqlite3.Connection, receipt_id: str, *, receipt_sha256: str | None = None
) -> ArticleReceipt:
    row = conn.execute(
        "SELECT receipt_sha256,receipt_json FROM article_source_receipts WHERE receipt_id=?",
        (receipt_id,),
    ).fetchone()
    if row is None:
        raise ArticleStoreError("article receipt is not retained")
    receipt = ArticleReceipt.model_validate_json(row[1])
    if receipt.receipt_id != receipt_id or receipt.sha256 != row[0]:
        raise ArticleStoreError("stored article receipt identity mismatch")
    if receipt_sha256 is not None and receipt.sha256 != receipt_sha256:
        raise ArticleStoreError("article receipt differs from exact reference")
    return receipt


def read_body(conn: sqlite3.Connection, ref: BodyRef) -> bytes:
    return _read_original_body(conn, read_receipt(conn, ref.receipt_id), ref)


def read_receipt_body(
    conn: sqlite3.Connection, receipt: ArticleReceipt
) -> tuple[ArticleReceipt, bytes]:
    """Read exact bytes and the receipt that owns them, even when replaying a 304."""
    ref = receipt.body_ref
    if ref is None:
        raise ArticleStoreError("article receipt has no original body")
    original = (
        receipt if ref.receipt_id == receipt.receipt_id else read_receipt(conn, ref.receipt_id)
    )
    return original, _read_original_body(conn, original, ref)


def _read_original_body(conn: sqlite3.Connection, receipt: ArticleReceipt, ref: BodyRef) -> bytes:
    if receipt.status != "ok" or receipt.receipt_id != ref.receipt_id or receipt.body_ref != ref:
        raise ArticleStoreError("body reference must name its original 200 receipt")
    row = conn.execute(
        "SELECT body_gzip FROM article_source_receipts WHERE receipt_id=?", (ref.receipt_id,)
    ).fetchone()
    if row is None or row[0] is None:
        raise ArticleStoreError("original article body is missing")
    body = gzip.decompress(row[0])
    if hashlib.sha256(body).hexdigest() != ref.sha256:
        raise ArticleStoreError("article body digest mismatch")
    return body

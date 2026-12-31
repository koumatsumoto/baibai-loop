"""市場データのMCP応答を取得時刻・要求内容とともに原本ストアへ保存する。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from mcp.types import CallToolResult

from baibai_engine.data_collection.providers.tradingview.market_models import (
    MARKET_GROUP,
    MARKET_SOURCE_ID,
    MarketToolCapture,
)
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.store import validate_current_schema

SOURCE_URL = "https://mcp.tradingview.com/mcp"


def retain_market_capture(conn: sqlite3.Connection, capture: MarketToolCapture) -> bool:
    """Commit one reception; a reused receipt ID must describe the exact same reception."""
    if conn.in_transaction:
        raise ValueError("market receipt requires no pending transaction")
    # Typed copies and mutable request metadata can invalidate a once-checked capture.
    capture = MarketToolCapture.model_validate(
        {
            **capture.model_dump(mode="python", exclude={"result"}),
            "result": capture.result,
        }
    )
    conn.execute("BEGIN IMMEDIATE")
    try:
        prior = conn.execute(
            "SELECT fetched_at FROM economic_source_documents WHERE source_id=? AND request_key=?",
            (MARKET_SOURCE_ID, capture.receipt_id),
        ).fetchall()
        received = capture.received_at_utc.astimezone(UTC).isoformat(timespec="microseconds")
        if prior and (len(prior) != 1 or prior[0][0] != received):
            raise ValueError("market receipt ID conflicts with an earlier reception")
        inserted = store_document(
            conn,
            SourceDocument(
                source_id=MARKET_SOURCE_ID,
                request_key=capture.receipt_id,
                fetched_at=capture.received_at_utc,
                source_url=SOURCE_URL,
                content_type="application/json",
                payload=capture.result_bytes(),
                metadata=capture.metadata(),
            ),
        )
        conn.commit()
        return inserted
    except BaseException:
        conn.rollback()
        raise


def read_market_capture(
    conn: sqlite3.Connection, receipt_id: str, *, expected_sha256: str
) -> MarketToolCapture:
    rows = conn.execute(
        "SELECT fetched_at,source_url,content_type,payload,metadata "
        "FROM economic_source_documents WHERE source_id=? AND request_key=?",
        (MARKET_SOURCE_ID, receipt_id),
    ).fetchall()
    if len(rows) != 1:
        raise ValueError("exact market receipt is missing or ambiguous")
    capture = decode_market_capture(receipt_id, *rows[0])
    if capture.digest() != expected_sha256:
        raise ValueError("exact market receipt digest differs")
    return capture


def decode_market_capture(
    receipt_id: str,
    fetched_at: str,
    url: str,
    content_type: str,
    payload: bytes,
    metadata_json: str,
) -> MarketToolCapture:
    """Decode one retained SDK response using the same source contract everywhere."""
    metadata = json.loads(metadata_json)
    if (
        not isinstance(metadata, dict)
        or metadata.pop("format", None) != "tradingview-market-receipt-v1"
        or url != SOURCE_URL
        or content_type != "application/json"
        or metadata.get("receipt_id") != receipt_id
    ):
        raise ValueError("market receipt source contract changed")
    return MarketToolCapture(
        **metadata,
        received_at_utc=datetime.fromisoformat(fetched_at),
        result=CallToolResult.model_validate_json(payload),
    )


def validate_market_handoff(directory: Path, *, canonical: Path | None = None) -> dict[str, object]:
    """Only the explicit finite documents belong in a manual market handoff."""
    report = json.loads((directory / "result.json").read_text())
    references = report["market_receipts"]
    if (
        report["group"] != MARKET_GROUP
        or not isinstance(references, list)
        or not 1 <= len(references) <= 3
        or [item["source_id"] for item in report["sources"]] != [MARKET_SOURCE_ID]
    ):
        raise ValueError("market capture handoff scope changed")
    expected = {ref["receipt_id"] for ref in references}
    if len(expected) != len(references):
        raise ValueError("market handoff repeats receipt identity")
    with closing(
        sqlite3.connect((directory / "receipts.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
    ) as conn:
        validate_current_schema(conn)
        for table in (
            "economic_source_records",
            "economic_source_runs",
            "economic_source_record_confirmations",
            "economic_source_collection_confirmations",
        ):
            if conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:  # nosec B608
                raise ValueError("market packet contains unrelated source rows")
        actual = set(conn.execute("SELECT source_id,request_key FROM economic_source_documents"))
        if actual != {(MARKET_SOURCE_ID, identity) for identity in expected}:
            raise ValueError("market handoff contains unrelated documents")
        for ref in references:
            read_market_capture(conn, ref["receipt_id"], expected_sha256=ref["sha256"])
    if canonical is not None:
        with closing(sqlite3.connect(canonical.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            for ref in references:
                if conn.execute(
                    "SELECT 1 FROM economic_source_documents WHERE source_id=? AND request_key=?",
                    (MARKET_SOURCE_ID, ref["receipt_id"]),
                ).fetchone():
                    # 別packで同じIDを別時刻へ再利用しても、旧引用を曖昧にしない。
                    read_market_capture(conn, ref["receipt_id"], expected_sha256=ref["sha256"])
    return cast("dict[str, object]", report)

"""Synthetic public-response identities for private handoff tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from baibai_engine.data_collection.receipts.public_pages.models import (
    EquityWebSourceResponse,
    Role,
    Source,
)
from baibai_engine.data_collection.receipts.public_pages.receipts import (
    snapshot_response_row,
    validate_response,
)


def response(
    source: Source,
    ticker: str,
    body: bytes,
    *,
    attempt_id: str | None = None,
    role: Role = "page",
    parent_receipt_id: str | None = None,
    url: str | None = None,
    received_at_utc: datetime = datetime(2026, 10, 11, tzinfo=UTC),
    encoding: str = "utf-8",
) -> EquityWebSourceResponse:
    return EquityWebSourceResponse(
        receipt_id=str(uuid.uuid4()),
        attempt_id=attempt_id or str(uuid.uuid4()),
        source=source,
        requested_ticker=ticker,
        role=role,
        parent_receipt_id=parent_receipt_id,
        requested_url=url or f"https://synthetic.invalid/{source}/{ticker}/{role}",
        received_at_utc=received_at_utc,
        selected_encoding=encoding,
        body=body,
    )


def seed_original_row(conn, original):
    """Seed a finite physical fixture, not the retired SQLite intake owner."""
    validate_response(original)
    conn.execute(
        "INSERT INTO equity_web_source_responses VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        snapshot_response_row(original),
    )


def seed_response(conn, **fields):
    original = EquityWebSourceResponse(receipt_id=str(uuid.uuid4()), **fields)
    with conn:
        seed_original_row(conn, original)
    return original.receipt_id

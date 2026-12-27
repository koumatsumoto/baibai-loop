"""Cutoff-bounded projection of one explicitly selected, retained Monex page."""

from __future__ import annotations

import hashlib
from contextlib import closing
from datetime import datetime
from pathlib import Path

from baibai_engine.data_collection.receipts.public_pages.models import EquityWebSourceResponse
from baibai_engine.data_collection.receipts.public_pages.receipt_set import (
    open_fixed_receipt_reader,
)
from baibai_engine.data_collection.receipts.public_pages.receipts import (
    validate_response,
)
from baibai_engine.primitives.stocks import normalize_ticker
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only

from .models import ModelValuationObservation, utc_datetime
from .models import MonexEPSReceipt as MonexEPSReceipt
from .normalization import monex
from .normalization.decode import response_html
from .normalization.monex_eps import reference_eps


def read_monex_eps(
    path: Path,
    *,
    receipt_id: str,
    ticker: str,
    cutoff: datetime,
    mirror: Path | None = None,
    bucket: str | None = None,
) -> MonexEPSReceipt:
    ticker, cutoff = normalize_ticker(ticker), utc_datetime(cutoff)
    with closing(connect_read_only(path)) as conn:
        conn.execute("BEGIN")
        with open_fixed_receipt_reader(conn, mirror=mirror, bucket=bucket) as reader:
            header = reader.header(receipt_id)
            received_at = (
                header.received_at_utc
                if header is not None
                and header.source == "monex"
                and header.requested_ticker == ticker
                and header.role == "page"
                else None
            )
            if received_at is None or utc_datetime(datetime.fromisoformat(received_at)) > cutoff:
                raise ValueError("no matching retained Monex receipt at this cutoff")
            (receipt,) = reader.read((receipt_id,))
    return project_monex_eps(receipt, ticker=ticker, cutoff=cutoff)


def project_monex_eps(
    receipt: EquityWebSourceResponse,
    *,
    ticker: str,
    cutoff: datetime,
    expected_prices: ModelValuationObservation | None = None,
) -> MonexEPSReceipt:
    """Project the exact object whose legacy observation the caller can independently verify."""
    validate_response(receipt)
    ticker, cutoff = normalize_ticker(ticker), utc_datetime(cutoff)
    if (
        receipt.source != "monex"
        or receipt.role != "page"
        or receipt.requested_ticker != ticker
        or receipt.received_at_utc > cutoff
    ):
        raise ValueError("no matching retained Monex receipt at this cutoff")
    page = monex.identified_page(
        response_html(receipt), ticker=ticker, source_url=receipt.requested_url
    )
    if (
        expected_prices is not None
        and monex.prices_from_identified_page(
            page,
            ticker=ticker,
            source_url=receipt.requested_url,
            fetched_at_utc=receipt.received_at_utc,
        )
        != expected_prices
    ):
        raise ValueError("retained Monex prices differ from the fixed observation")
    return MonexEPSReceipt(
        receipt_id=receipt.receipt_id,
        attempt_id=receipt.attempt_id,
        body_sha256=hashlib.sha256(receipt.body).hexdigest(),
        ticker=ticker,
        source_url=receipt.requested_url,
        received_at_utc=receipt.received_at_utc,
        reference_eps=reference_eps(page),
    )

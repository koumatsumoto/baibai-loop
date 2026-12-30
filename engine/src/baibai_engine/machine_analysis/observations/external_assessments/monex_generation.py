"""同一sealed市場の対象観測だけに、検証済みの参考EPS原本を結び付ける。"""

from __future__ import annotations

import sqlite3
import sys
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from gzip import BadGzipFile
from zlib import error as DeflateError

from baibai_engine.data_collection.receipts.public_pages.models import EquityWebSourceResponse
from baibai_engine.data_collection.receipts.public_pages.receipt_set import SelectedReceiptReader
from baibai_engine.data_collection.receipts.public_pages.receipts import (
    EquityWebReceiptError,
)

from .models import ModelValuationObservation, MonexEPSReceipt, utc_datetime
from .monex_receipt import project_monex_eps
from .normalization import monex

_HEADER_DAY_KEYS = """
    SELECT requested_ticker,received_at_utc,requested_url,receipt_id,attempt_id,
           body_sha256,object_key
    FROM equity_web_receipt_headers INDEXED BY idx_equity_web_receipt_headers_received_on
    WHERE received_on=? AND source='monex' AND role='page' AND parent_receipt_id IS NULL
"""


@dataclass(frozen=True, slots=True)
class MonexEPSSeed:
    """Projected EPS receipt of the prior verified model and its exact price operand."""

    prices: ModelValuationObservation
    receipt: MonexEPSReceipt


def _has_usable_eps(receipt: MonexEPSReceipt) -> bool:
    """An observed numeric EPS is usable, including zero and negative forecasts."""
    ref = receipt.reference_eps
    return ref is not None and any(
        period and period.eps_jpy_per_share is not None for period in (ref.current_fy, ref.next_fy)
    )


def read_generation_monex_eps(
    connection: sqlite3.Connection,
    *,
    latest: Mapping[str, ModelValuationObservation],
    cutoff: datetime,
    as_of: date,
    prior_observed: Mapping[str, MonexEPSSeed] | None = None,
    selected_receipts: SelectedReceiptReader | None = None,
) -> dict[str, MonexEPSReceipt]:
    """同一seal/transactionはcallerが保持。世代ごとに最新観測のUTC日だけを索引で一度ずつ読む。"""
    cutoff = utc_datetime(cutoff)
    if selected_receipts is not None and selected_receipts.connection is not connection:
        raise EquityWebReceiptError("Monex selection requires the verified receipt header view")
    wanted: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    for ticker, price in latest.items():
        if (
            price.distributor == "monex"
            and ticker == price.ticker
            and price.parser_version == monex.PARSER_VERSION
            and price.source_url == monex.public_url(ticker)
            and price.fetched_at_utc <= cutoff
            and price.snapshot_date <= as_of
        ):
            stamp = price.fetched_at_utc
            wanted[stamp.date().isoformat()].add(
                (ticker, stamp.isoformat(timespec="microseconds"), price.source_url)
            )
    found: dict[str, MonexEPSReceipt] = {}
    days = unique_reads = opened = raw_bytes = ambiguous = failed = 0
    reused_usable = reused_unresolved = 0

    def report() -> dict[str, MonexEPSReceipt]:
        # Aggregate counts only. Do not log receipt IDs, tickers, bodies or EPS values.
        accepted = sum(_has_usable_eps(receipt) for receipt in found.values())
        print(
            f"model inputs: phase=monex_fiscal_eps eligible={sum(map(len, wanted.values()))} "
            f"indexed_days={days} unique_body_reads={unique_reads} decoded_bodies={opened} "
            f"decoded_bytes={raw_bytes} ambiguous={ambiguous} failed={failed} "
            f"accepted={accepted} reused_usable={reused_usable} "
            f"unresolved={len(found) - accepted} reused_unresolved={reused_unresolved}",
            file=sys.stderr,
            flush=True,
        )
        return found

    if not wanted:
        return report()
    if selected_receipts is None:
        if connection.execute("SELECT 1 FROM equity_web_receipt_headers LIMIT 1").fetchone():
            raise EquityWebReceiptError("Monex selection requires the verified receipt header view")
        return report()
    chosen: dict[str, str] = {}
    for day, keys in wanted.items():
        days += 1
        unique: dict[str, tuple[str, str, str, str] | None] = {}
        for (
            ticker,
            stamp_text,
            url,
            receipt_id,
            attempt_id,
            body_sha,
            object_key,
        ) in connection.execute(_HEADER_DAY_KEYS, (day,)):
            if (ticker, stamp_text, url) in keys:
                unique[ticker] = (
                    None if ticker in unique else (receipt_id, attempt_id, body_sha, object_key)
                )
        # 日内の重複もすべて確定してから、選ばれた原本の圧縮本体だけを主キーで展開する。
        for ticker, identity in unique.items():
            if identity is None:
                ambiguous += 1
                continue
            receipt_id, attempt_id, body_sha, object_key = identity
            seed = prior_observed.get(ticker) if prior_observed is not None else None
            # The caller supplies seeds only for complete prior raw rows already
            # proven byte-identical in this seal. UUID/clock alone is not that proof.
            if (
                seed is not None
                and seed.prices == latest[ticker]
                and (seed.receipt.receipt_id, seed.receipt.attempt_id) == (receipt_id, attempt_id)
                and seed.receipt.ticker == ticker
                and seed.receipt.source_url == seed.prices.source_url
                and seed.receipt.received_at_utc == seed.prices.fetched_at_utc
                and object_key in selected_receipts.retained_originals
                and body_sha == seed.receipt.body_sha256
            ):
                found[ticker] = seed.receipt
                if _has_usable_eps(seed.receipt):
                    reused_usable += 1
                else:
                    reused_unresolved += 1
                continue
            unique_reads += 1
            chosen[receipt_id] = ticker

    def observe(receipt: EquityWebSourceResponse, ticker: str) -> None:
        nonlocal opened, raw_bytes, failed
        opened += 1
        raw_bytes += len(receipt.body)
        try:
            eps = project_monex_eps(
                receipt, ticker=ticker, cutoff=cutoff, expected_prices=latest[ticker]
            )
        except (ValueError, EOFError, BadGzipFile, DeflateError):
            # The selected original is valid; its actual HTML may be unparseable.
            failed += 1
            return
        # No confirmed numeric estimate is still the result of reading this exact page.
        found[ticker] = eps

    # All latest-date matches and ambiguities are fixed before any read or
    # seed. Exhaust the grouped stream, retaining only the typed EPS.
    # A selected missing/corrupt original is an integrity error.
    for receipt in selected_receipts.iter_read(tuple(chosen)):
        observe(receipt, chosen[receipt.receipt_id])
    return report()

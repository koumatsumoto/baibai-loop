"""Retain explicitly confirmed Nasdaq same-ticker reuse notices, without a new daily fetch."""

from __future__ import annotations

import argparse
import base64
import json
import os
from contextlib import closing
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from baibai_engine.data_collection.providers.alpaca_sip_native import (
    SavedAlpacaSIPDay,
    read_fixed_alpaca_sip_day,
)
from baibai_engine.data_collection.providers.nasdaq_symbol_reuse import (
    NoticeReceipt,
    SymbolReuse,
    parse_symbol_reuse,
    security_name_key,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
    decode_current_listing_market,
)
from baibai_engine.storage.json import canonical_json
from baibai_engine.storage.objects.json import MAX_PRIVATE_OBJECT_BYTES, put_private, read_private
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    ObjectStore,
)

BOUNDARY_SOURCE_KEY = "l1/nasdaq/symbol-history-boundaries/v1/current.json"
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class HistoryBoundary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dtn: NoticeReceipt
    eca: NoticeReceipt
    event: SymbolReuse
    mic: Literal["XNAS"] = "XNAS"  # This explicit Nasdaq listing notice form.
    asset_id: UUID
    raw_day_session: date
    raw_day_sha256: Digest
    raw_bar_receipt_sha256: Digest
    raw_bar_received_at: AwareDatetime
    listing_sha256: Digest
    listing_received_at: AwareDatetime
    listing_security_name: str

    @model_validator(mode="after")
    def verify(self) -> Self:
        if self.event != parse_symbol_reuse(self.dtn, self.eca):
            raise ValueError("source notice and symbol reuse interpretation differ")
        if security_name_key(self.listing_security_name) != security_name_key(
            self.event.new_security
        ):
            raise ValueError("current Alpaca listing name does not match the new ECA security")
        if self.raw_day_session < self.event.effective_session:
            raise ValueError("current asset binding predates the replacement security")
        return self

    @property
    def received_at(self) -> datetime:
        return max(
            self.dtn.received_at,
            self.eca.received_at,
            self.raw_bar_received_at,
            self.listing_received_at,
        )


def bind_notice(
    *, dtn: NoticeReceipt, eca: NoticeReceipt, raw: SavedAlpacaSIPDay, listing_bytes: bytes
) -> HistoryBoundary:
    event = parse_symbol_reuse(dtn, eca)
    rows = [bar for bar in raw.day.bars if (bar.mic, bar.symbol) == ("XNAS", event.symbol)]
    if len(rows) != 1:
        raise ValueError("exact current Nasdaq asset must have one retained SIP observation")
    row = rows[0]
    listing = decode_current_listing_market(listing_bytes, "US")
    if (
        listing is None
        or listing.source != ALPACA_ASSETS_SOURCE
        or listing.slice.session > raw.day.session
    ):
        raise ValueError(
            "current Nasdaq asset requires the fixed Alpaca listing receipt for its price"
        )
    native = next((item for item in listing.slice.rows if item.key == (row.mic, row.symbol)), None)
    if (
        native is None
        or native.instrument_id != row.instrument_id
        or native.listing_state != "listed"
        or native.security_name is None
        or security_name_key(native.security_name) != security_name_key(event.new_security)
    ):
        raise ValueError("current Alpaca listing does not match the new ECA security")
    return HistoryBoundary(
        dtn=dtn,
        eca=eca,
        event=event,
        asset_id=row.asset_id,
        raw_day_session=raw.day.session,
        raw_day_sha256=raw.sha256,
        raw_bar_receipt_sha256=row.receipt_sha256,
        raw_bar_received_at=row.received_at,
        listing_sha256=sha256(listing_bytes).hexdigest(),
        listing_received_at=listing.received_at,
        listing_security_name=native.security_name,
    )


class HistoryBoundaries(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    events: tuple[HistoryBoundary, ...]

    @model_validator(mode="after")
    def unique_events(self) -> Self:
        if not self.events or len(
            {(item.event.symbol, item.event.effective_session) for item in self.events}
        ) != len(self.events):
            raise ValueError(
                "history boundaries need one explicit receipt per symbol and effective session"
            )
        return self

    @property
    def received_at(self) -> datetime:
        return max(event.received_at for event in self.events)

    def payload(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))

    def floors(self, current: CurrentListingMarket, *, session: date) -> dict[str, date]:
        if current.source != ALPACA_ASSETS_SOURCE:
            return {}
        symbols = {row.key[1] for row in current.slice.rows if row.listing_state == "listed"}
        floors: dict[str, date] = {}
        for item in self.events:
            event = item.event
            if (
                event.effective_session <= session
                and item.raw_day_session <= session
                and event.symbol in symbols
            ):
                # A proven discontinuity in literal-ticker history cannot become continuous
                # merely because a later roster changes UUID, name or venue. This says nothing
                # about whether that later identity itself has continuous prices.
                floors[event.symbol] = max(
                    floors.get(event.symbol, date.min), event.effective_session
                )
        return floors


def read_history_boundaries(
    store: CheckedObjectMetadataReader, *, cutoff: datetime
) -> tuple[HistoryBoundaries, str] | None:
    found = (
        store.get_checked_object(
            BOUNDARY_SOURCE_KEY, max_bytes=MAX_PRIVATE_OBJECT_BYTES, single_attempt=True
        )
        if isinstance(store, Boto3R2Store)
        else store.get_checked_object(BOUNDARY_SOURCE_KEY, max_bytes=MAX_PRIVATE_OBJECT_BYTES)
    )
    if found is None:
        return None
    body, _ = found
    packet = HistoryBoundaries.model_validate_json(body)
    if packet.payload() != body or packet.received_at > cutoff:
        raise ValueError("history boundary snapshot is not a canonical known receipt")
    return packet, sha256(body).hexdigest()


def retain_boundary(store: ObjectStore, item: HistoryBoundary) -> str:
    """Append one verified notice pair by CAS; no mutation of received source bytes."""
    previous = read_private(store, BOUNDARY_SOURCE_KEY)
    events: tuple[HistoryBoundary, ...] = ()
    if previous is not None:
        packet = HistoryBoundaries.model_validate_json(previous.payload)
        if packet.payload() != previous.payload:
            raise ValueError("existing history boundary receipt is not canonical")
        events = packet.events
    for saved in events:
        if (saved.event.symbol, saved.event.effective_session) == (
            item.event.symbol,
            item.event.effective_session,
        ):
            if (
                saved.event == item.event
                and saved.asset_id == item.asset_id
                and saved.dtn.sha256 == item.dtn.sha256
                and saved.eca.sha256 == item.eca.sha256
            ):
                return sha256(HistoryBoundaries(events=events).payload()).hexdigest()
            raise ValueError("conflicting received history event; do not overwrite original")
    body = HistoryBoundaries(
        events=tuple(
            sorted((*events, item), key=lambda row: (row.event.symbol, row.event.effective_session))
        )
    ).payload()
    put_private(store, BOUNDARY_SOURCE_KEY, body, previous_etag=previous.etag if previous else None)
    return sha256(body).hexdigest()


def _read_receipt(manifest: Path, record: dict[str, object]) -> NoticeReceipt:
    file = manifest.parent / str(record["file"])
    with file.open("rb") as stream:
        body = stream.read(MAX_PRIVATE_OBJECT_BYTES + 1)
    if len(body) > MAX_PRIVATE_OBJECT_BYTES:
        raise ValueError("notice exceeds private object limit")
    return NoticeReceipt.model_validate(
        {
            "url": record["url"],
            "received_at": record["received_at"],
            "http_status": record["http_status"],
            "sha256": record["sha256"],
            "body_base64": base64.b64encode(body).decode(),
        }
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs us-history-boundary", description=__doc__)
    parser.add_argument(
        "--receipts", type=Path, required=True, help="actual ECA and DTN receipt records"
    )
    parser.add_argument(
        "--listing",
        type=Path,
        required=True,
        help="fixed Alpaca listing receipt matching the SIP day",
    )
    parser.add_argument("--listing-sha256", required=True)
    parser.add_argument("--raw-day", type=Path, required=True)
    parser.add_argument("--raw-session", type=date.fromisoformat, required=True)
    parser.add_argument("--raw-sha256", required=True)
    parser.add_argument(
        "--save", action="store_true", help="retain the verified private L1 receipt"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    manifest = json.loads(args.receipts.read_bytes())
    dtn, eca = (_read_receipt(args.receipts, manifest[key]) for key in ("dtn", "eca"))
    raw = read_fixed_alpaca_sip_day(
        args.raw_day, session=args.raw_session, expected_sha256=args.raw_sha256
    )
    listing_bytes = args.listing.read_bytes()
    if sha256(listing_bytes).hexdigest() != args.listing_sha256:
        raise ValueError("fixed Alpaca listing differs from the retained original bytes")
    item = bind_notice(dtn=dtn, eca=eca, raw=raw, listing_bytes=listing_bytes)
    if item.received_at > datetime.now(UTC):
        raise ValueError("receipt time is in the future")
    digest = None
    if args.save:
        with closing(
            Boto3R2Store(bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores")
        ) as store:
            digest = retain_boundary(store, item)
    print(
        json.dumps(
            {
                "event": item.event.model_dump(mode="json"),
                "asset_id": str(item.asset_id),
                "raw_day_sha256": item.raw_day_sha256,
                "received_at": item.received_at.isoformat(),
                "saved_sha256": digest,
            },
            sort_keys=True,
        )
    )
    return 0

"""Synthetic US listing and verified calendar receipts."""

from __future__ import annotations

import json
from datetime import date, datetime, time
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.alpaca_assets import AlpacaAssetsReceipt
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    ListingKey,
    ListingMasterRow,
    ListingSlice,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    NASDAQ_DIRECTORY_SOURCE,
    CurrentListingMarket,
    CurrentRakutenScope,
    NasdaqDirectoryVersion,
    RakutenBrokerRow,
    RakutenBrokerState,
    active_us_listing_sha256,
)

_NY = ZoneInfo("America/New_York")
_EXCHANGE = {
    "XNAS": "NASDAQ",
    "XNYS": "NYSE",
    "XASE": "AMEX",
    "ARCX": "ARCA",
    "BATS": "BATS",
    "TXSE": "TXSE",
}


def write_calendar_capture(
    path: Path,
    *,
    start: date,
    end: date,
    sessions: dict[date, str],
    received_at: datetime,
) -> Path:
    body = json.dumps(
        [
            {"date": day.isoformat(), "open": "09:30", "close": close}
            for day, close in sessions.items()
        ]
    )
    params = urlencode({"start": str(start), "end": str(end), "date_type": "TRADING"})
    url = f"https://paper-api.alpaca.markets/v2/calendar?{params}"
    path.write_text(
        json.dumps(
            {
                "start": str(start),
                "end": str(end),
                "request_url": url,
                "response_url": url,
                "status": 200,
                "received_at": received_at.isoformat(),
                "complete": True,
                "redirected": False,
                "body": body,
                "sha256": sha256(body.encode()).hexdigest(),
            }
        )
    )
    return path


def make_current_us(
    *,
    venue: str,
    ticker: str,
    day: date,
    identity_since: date,
    instrument_id: str = "synthetic-bound-instrument",
    source_identity: str | None = None,
    state: RakutenBrokerState = "catalog_target",
    issue_type: str = "not_flagged_fund",
) -> CurrentListingMarket:
    received = datetime.combine(day, time.min, tzinfo=_NY)
    key = (venue, ticker)
    broker_ticker = ticker.replace(".", " ") if venue == "XNYS" else ticker
    listing = ListingMasterRow(
        key, "Synthetic company", issue_type, "listed", instrument_id, identity_since
    )
    binding = CurrentRakutenScope(
        day,
        received,
        received,
        1,
        int(state != "catalog_target"),
        active_us_listing_sha256({key: instrument_id}),
        (RakutenBrokerRow(key, source_identity or instrument_id, broker_ticker, state),),
    )
    stamp = f"{day:%m%d%Y}00:00"
    return CurrentListingMarket(
        ListingSlice("US", day, (listing,)),
        NASDAQ_DIRECTORY_SOURCE,
        received,
        1,
        (
            NasdaqDirectoryVersion("nasdaqlisted.txt", stamp, "1" * 64),
            NasdaqDirectoryVersion("otherlisted.txt", stamp, "2" * 64),
        ),
        binding,
    )


def observe_alpaca_us(
    rows: tuple[tuple[ListingKey, int], ...],
    *,
    at: datetime,
    previous: CurrentListingMarket | None = None,
) -> CurrentListingMarket:
    body = json.dumps(
        [
            {
                "id": str(UUID(int=number)),
                "class": "us_equity",
                "status": "active",
                "exchange": _EXCHANGE[venue],
                "symbol": ticker,
                "name": f"{ticker} synthetic listing",
                "tradable": True,
            }
            for (venue, ticker), number in rows
        ]
    ).encode()
    return prepare_alpaca_research_inventory(
        AlpacaAssetsReceipt(at, body), previous=previous
    ).current

"""Synthetic provider fixtures and verified calendar receipts for the real US Research CLI."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID
from zoneinfo import ZoneInfo

from tools.experiments.us_research_report import main as run_cli

from baibai_engine.data_collection.providers.alpaca import (
    BarsCapture,
    BarsResponse,
    DailyBarsQuery,
    capture_daily_bars,
)
from baibai_engine.data_collection.providers.alpaca_assets import AlpacaAssetsReceipt
from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarReading,
    USRegularSession,
)
from baibai_engine.investment_judgment.us_proposal import (
    ReportDraft,
    ReviewedReport,
    USProposalDraft,
    prepare_us_proposal,
    save_us_proposal,
)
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


def write_sip_daily_price(
    path: Path,
    *,
    ticker: str,
    session_et: date,
    received_at: datetime,
    price: str,
) -> BarsCapture:
    """Put a synthetic single-page raw SIP receipt through the real transport codec."""
    query = DailyBarsQuery((ticker,), session_et, session_et, "-", "raw", feed="sip")
    timestamp = datetime.combine(session_et, time.min, tzinfo=_NY).astimezone(UTC).isoformat()
    body = (
        f'{{"bars":{{"{ticker}":[{{"t":"{timestamp}",'
        f'"o":{price},"h":{price},"l":{price},"c":{price},"v":2}}]}},'
        '"next_page_token":null}'
    ).encode()
    payload = path.with_suffix(".bars.json")
    payload.write_bytes(body)
    path.write_text(
        json.dumps(
            {
                "request_id": "synthetic-opinion-sip",
                "start": session_et.isoformat(),
                "end": session_et.isoformat(),
                "symbols": [ticker],
                "pages": [
                    {
                        "file": payload.name,
                        "sha256": sha256(body).hexdigest(),
                        "status": 200,
                        "received_at": received_at.isoformat(),
                        "request_url": query.url(),
                        "response_url": query.url(),
                        "complete": True,
                        "redirected": False,
                    }
                ],
            }
        )
    )
    return capture_daily_bars(
        query,
        request_id="synthetic-opinion-sip",
        transport=lambda _: BarsResponse(200, received_at, body),
    )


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


def calendar_flags(calendar: Path) -> list[str]:
    return ["--calendar-proof", str(calendar)]


def _synthetic_calendar(draft: ReportDraft, checked_at: datetime) -> AlpacaCalendarReading:
    day = draft.expected_session_et
    opened = datetime.combine(day, time(9, 30), tzinfo=_NY)
    return AlpacaCalendarReading(
        day,
        checked_at.astimezone(_NY).date(),
        (USRegularSession(day, opened, draft.session_close_at),),
        draft.cutoff_at,
    )


def prepare_with_synthetic_current(decision, analysis, *, sip_proof=None):
    now = decision.prepared_at
    return prepare_us_proposal(
        decision,
        analysis,
        current=_synthetic_calendar(analysis.draft, now),
        checked_at=now,
        sip_proof=sip_proof,
    )


def save_with_synthetic_current(path, decision, analysis, review, *, published_at, sip_proof=None):
    return save_us_proposal(
        path,
        decision,
        analysis,
        review,
        read_current=lambda: _synthetic_calendar(analysis.draft, published_at),
        clock=lambda: published_at,
        sip_proof=sip_proof,
    )


def run_with_synthetic_current(args: list[str]) -> int:
    """Exercise the real authoring CLI with the fixture calendar and clock."""
    research = args[0] in {"draft-digest", "save"}
    if not research and args[0] not in {"proposal-digest", "proposal-save"}:
        return run_cli(args)
    path = Path(args[1])
    try:
        if research:
            draft = ReportDraft.model_validate_json(path.read_bytes())
            # Save fixtures run after review, independently of the review file's clock.
            now = draft.prepared_at + timedelta(hours=2) if args[0] == "save" else draft.prepared_at
        else:
            draft = ReviewedReport.model_validate_json(path.read_bytes()).draft
            decision = USProposalDraft.model_validate_json(Path(args[2]).read_bytes())
            # Fixed relative to the fixture's authorship, not any supplied review time.
            now = decision.prepared_at + timedelta(hours=2)
    except (ValueError, OSError):
        return run_cli(args)
    reading = _synthetic_calendar(draft, now)
    calendar = write_calendar_capture(
        path.with_suffix(".calendar-fixture.json"),
        start=reading.start,
        end=reading.end,
        sessions={
            row.trading_date: row.close_at.astimezone(_NY).strftime("%H:%M")
            for row in reading.sessions
        },
        received_at=draft.cutoff_at,
    )
    return run_cli([*args, *calendar_flags(calendar)], now=now)

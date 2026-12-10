"""Market originals and ledger operations for a synthetic Japanese portfolio."""

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    JapanListingAttributes,
    ListingMasterRow,
    ListingSlice,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
    encode_current_listing_master,
    read_local_listing_master,
)
from baibai_engine.portfolio.ledger.events import PortfolioLedgerDocument
from tests.helpers.db_seed import seed_ledger
from tests.helpers.screening_sqlite import add_source_coverage, seed_daily_bars

PREPARED = datetime.fromisoformat("2026-10-14T16:10:00+09:00")


def write_jp_listing(
    path: Path,
    *,
    tickers=("1234",),
    received_at=PREPARED,
    session=None,
    market_segment="Prime",
    product_category="011",
    sector="情報・通信業",
) -> CurrentListingMarket:
    current = CurrentListingMarket(
        ListingSlice(
            "JP",
            session or received_at.date(),
            tuple(
                ListingMasterRow(
                    ("XTKS", f"{ticker}0"),
                    "合成企業",
                    "common_stock" if product_category == "011" else "etf",
                    "listed",
                    japan=JapanListingAttributes(product_category, market_segment, sector),
                )
                for ticker in tickers
            ),
        ),
        "jquants",
        received_at,
        max(1, len(tickers)),
    )
    path.write_bytes(encode_current_listing_master({"JP": current}))
    return current


def read_jp_listing(path: Path) -> CurrentListingMarket | None:
    try:
        return read_local_listing_master(path).get("JP")
    except FileNotFoundError:
        return None


def seed_portfolio_inputs(
    tmp_path: Path,
    *,
    holding=False,
    active_sell=False,
    cash_yen=300000,
    opening_at="2026-10-14T09:00:00+09:00",
    tickers=("1234",),
):
    app, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    events = [
        {
            "type": "opening_balance",
            "event_id": "synthetic-opening",
            "occurred_at": opening_at,
            "amount_yen": cash_yen,
        }
    ]
    if holding:
        events.extend(
            [
                {
                    "type": "reservation",
                    "event_id": "synthetic-initial-order",
                    "reservation_id": "synthetic-initial-reservation",
                    "order_id": "synthetic-initial-broker-order",
                    "occurred_at": "2026-10-14T09:01:00+09:00",
                    "ticker": "1234",
                    "side": "buy",
                    "sector": "情報・通信業",
                    "common_factors": ["domestic-demand"],
                    "decision_reference": "synthetic-retained-reference",
                    "quantity": 100,
                    "price_guard_yen": "900",
                    "expires_at": "2026-10-14T15:30:00+09:00",
                },
                {
                    "type": "execution",
                    "event_id": "synthetic-initial-fill",
                    "execution_id": "synthetic-initial-execution",
                    "occurred_at": "2026-10-14T09:02:00+09:00",
                    "ticker": "1234",
                    "side": "buy",
                    "reservation_id": "synthetic-initial-reservation",
                    "decision_reference": "synthetic-retained-reference",
                    "quantity": 100,
                    "price_yen": "900",
                },
            ]
        )
        if active_sell:
            events.append(
                {
                    "type": "reservation",
                    "event_id": "synthetic-sell-order",
                    "reservation_id": "synthetic-sell-reservation",
                    "order_id": "synthetic-sell-broker-order",
                    "occurred_at": "2026-10-14T09:03:00+09:00",
                    "ticker": "1234",
                    "side": "sell",
                    "sector": "情報・通信業",
                    "common_factors": ["domestic-demand"],
                    "decision_reference": None,
                    "quantity": 100,
                    "price_guard_yen": "800",
                    "expires_at": "2026-10-15T15:30:00+09:00",
                }
            )
    ledger = PortfolioLedgerDocument.model_validate(
        {
            "schema_version": 3,
            "portfolio_scope": "repository_only",
            "as_of": "2026-10-14T15:00:00+09:00",
            "events": events,
        }
    )
    seed_ledger(app, ledger)
    listing_path = tmp_path / "current-listings.json"
    write_jp_listing(listing_path, tickers=tickers)
    seed_daily_bars(market, [(ticker, "2026-10-14", 1100.0, 1.0) for ticker in tickers])
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.executemany(
            "INSERT INTO jquants_market_calendar(day,holiday_division) VALUES (?,?)",
            [
                (
                    (PREPARED.date() + timedelta(days=offset)).isoformat(),
                    int((PREPARED.date() + timedelta(days=offset)).weekday() < 5),
                )
                for offset in range(16)
            ],
        )
        add_source_coverage(
            connection,
            source="jquants_market_calendar",
            coverage_key="synthetic-proposal-calendar",
            min_date=PREPARED.date().isoformat(),
            max_date=(PREPARED.date() + timedelta(days=15)).isoformat(),
            record_count=16,
        )
    return SimpleNamespace(
        app=app,
        market=market,
        ledger=ledger,
        listing_path=listing_path,
        listing_reader=partial(read_jp_listing, listing_path),
    )

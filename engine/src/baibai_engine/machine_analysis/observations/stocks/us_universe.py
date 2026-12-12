"""Current Rakuten buyable ordinary shares joined to primary US listings."""

from __future__ import annotations

import csv
import io
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Literal, cast
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.alpaca import is_alpaca_symbol
from baibai_engine.data_collection.providers.nasdaq_symbols import USListing
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    ListingKey,
    ListingMasterRow,
)
from baibai_engine.primitives.stocks import PrimaryUSVenue

_NY = ZoneInfo("America/New_York")
_BUYABLE_VENUES: dict[str, PrimaryUSVenue] = {
    "NASDAQ": "XNAS",
    "NYSE": "XNYS",
    "NYSE American": "XASE",
    "NYSE Arca": "ARCX",
    "Cboe": "BATS",
}
RAKUTEN_LISTING_EXCHANGES = frozenset(_BUYABLE_VENUES)
# These spellings appear in the broker's separate restriction list.
_RAKUTEN_EXCHANGE_ALIASES = {"AMEX": "NYSE American", "CBOE": "Cboe"}
_BROKER_EXCHANGE_BY_MIC: dict[str, str] = {venue: name for name, venue in _BUYABLE_VENUES.items()}
# NYSE CQS .A/.B are regular classes; preferred and warrant suffixes are distinct.
# The primary native name is display text and can omit "Common Stock" (e.g. LEN.B).
_NYSE_BROKER_CLASS = re.compile(r"([A-Z]+) ([AB])")


@dataclass(frozen=True, slots=True)
class RakutenOrdinaryRow:
    """One ordinary-share screening input, not a promise of order acceptance."""

    ticker: str
    exchange: str
    buy_status: str


type RakutenRestriction = Literal["sell_only", "buy_suspended"]


@dataclass(frozen=True, slots=True)
class RakutenRestrictionRow:
    """The broker's negative observation, not a confirmed listing or security kind."""

    ticker: str
    exchange: str
    restriction: RakutenRestriction


@dataclass(frozen=True, slots=True)
class RakutenOrdinarySnapshot:
    catalog_mode: str
    effective_session: date
    catalog_received_at: datetime
    exclusions_received_at: datetime | None
    reported_count: int
    exclusions_reported_count: int | None
    rows: tuple[RakutenOrdinaryRow, ...]
    restriction_only: tuple[RakutenRestrictionRow, ...]


def rakuten_exchange_name(raw: str) -> str:
    return _RAKUTEN_EXCHANGE_ALIASES.get(raw, raw)


def reconcile_rakuten_catalog_venues(
    snapshot: RakutenOrdinarySnapshot, reported: Mapping[str, int]
) -> frozenset[str]:
    """Match independent broker totals and return supported venues not yet confirmed."""
    observed = Counter(row.exchange for row in snapshot.rows)
    totals = {rakuten_exchange_name(venue): count for venue, count in reported.items()}
    if len(totals) != len(reported):
        raise ValueError("repeated Rakuten venue count")
    if observed.keys() - totals.keys() or any(
        type(count) is not int or observed[venue] != count for venue, count in totals.items()
    ):
        raise ValueError("catalog rows do not match the independently reported venue totals")
    return RAKUTEN_LISTING_EXCHANGES.difference(totals)


def _received_on_session(stamp: object, effective_session: date) -> datetime:
    if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
        raise ValueError("Rakuten capture receipt time must include a UTC offset")
    if stamp.astimezone(_NY).date() != effective_session:
        raise ValueError("Rakuten capture receipt is outside its target NY session date")
    return stamp.astimezone(UTC)


def parse_rakuten_ordinary_snapshot(
    catalog_csv: str,
    *,
    catalog_mode: str,
    effective_session: date,
    catalog_received_at: datetime,
    reported_count: int,
    exclusions_csv: str | None = None,
    exclusions_received_at: datetime | None = None,
    exclusions_reported_count: int | None = None,
) -> RakutenOrdinarySnapshot:
    """Read normalized current Rakuten cash data, not the vendor's raw CSV layout.

    The acquisition caller supplies a confirmed target NY trading session and separately
    verified source scope, counts, and actual receipt times. The clocks must be on that
    date, but are not release or restriction-effective timestamps. A matching date does
    not make a partial view an authoritative catalog or permit backdating.

    Only a complete tradable ordinary catalog plus a complete restriction capture
    establishes positive screening scope. Keep restrictions outside the catalog without
    counting them as ordinary securities, inferring listing state, or requesting prices.
    """
    if catalog_mode not in ("cash_ordinary_tradable", "cash_ordinary_catalog"):
        raise ValueError("unsupported Rakuten ordinary snapshot mode")
    if type(effective_session) is not date:
        raise ValueError("Rakuten snapshot requires a target NY session date")
    if (
        (exclusions_csv is None) != (exclusions_reported_count is None)
        or (exclusions_csv is None) != (exclusions_received_at is None)
        or (catalog_mode == "cash_ordinary_tradable" and exclusions_csv is None)
    ):
        raise ValueError("incomplete Rakuten buy restriction capture")
    catalog_received_at = _received_on_session(catalog_received_at, effective_session)
    catalog = _read_rakuten_snapshot_csv(catalog_csv, ("ticker", "exchange"), reported_count)
    if not catalog:
        raise ValueError("empty Rakuten ordinary catalog")
    exclusions: dict[tuple[str, str], RakutenRestrictionRow] = {}
    if (
        exclusions_csv is not None
        and exclusions_reported_count is not None
        and exclusions_received_at is not None
    ):
        exclusions_received_at = _received_on_session(exclusions_received_at, effective_session)
        for ticker, exchange, restriction in _read_rakuten_snapshot_csv(
            exclusions_csv, ("ticker", "exchange", "restriction"), exclusions_reported_count
        ):
            if restriction not in ("sell_only", "buy_suspended"):
                raise ValueError("unknown Rakuten buy restriction")
            exclusions[_rakuten_broker_key(ticker, exchange)] = RakutenRestrictionRow(
                ticker, exchange, cast("RakutenRestriction", restriction)
            )
    remaining = "buyable" if catalog_mode == "cash_ordinary_tradable" else "unknown"
    catalog_keys: set[tuple[str, str]] = set()
    rows: list[RakutenOrdinaryRow] = []
    for ticker, exchange in catalog:
        key = _rakuten_broker_key(ticker, exchange)
        catalog_keys.add(key)
        exclusion = exclusions.get(key)
        rows.append(
            RakutenOrdinaryRow(ticker, exchange, exclusion.restriction if exclusion else remaining)
        )
    restriction_only = tuple(exclusions[key] for key in sorted(exclusions.keys() - catalog_keys))
    return RakutenOrdinarySnapshot(
        catalog_mode,
        effective_session,
        catalog_received_at,
        exclusions_received_at,
        reported_count,
        exclusions_reported_count,
        tuple(rows),
        restriction_only,
    )


def _read_rakuten_snapshot_csv(
    text: str, header: tuple[str, ...], reported_count: int
) -> tuple[tuple[str, ...], ...]:
    reader = csv.reader(io.StringIO(text.removeprefix("\ufeff"), newline=""), strict=True)
    try:
        if tuple(next(reader, ())) != header:
            raise ValueError("invalid Rakuten snapshot CSV header")
        rows = tuple(tuple(cell.strip() for cell in row) for row in reader)
    except csv.Error as exc:
        raise ValueError("invalid Rakuten snapshot CSV") from exc
    if type(reported_count) is not int or len(rows) != reported_count:
        raise ValueError("incomplete Rakuten snapshot CSV")
    if any(
        len(row) != len(header) or not all(cell and cell.isprintable() for cell in row)
        for row in rows
    ):
        raise ValueError("invalid Rakuten snapshot CSV row")
    rows = tuple(
        (ticker, rakuten_exchange_name(exchange), *rest) for ticker, exchange, *rest in rows
    )
    if len({_rakuten_broker_key(row[0], row[1]) for row in rows}) != len(rows):
        raise ValueError("duplicate Rakuten snapshot CSV row")
    return rows


def rakuten_listing_key(ticker: str, exchange: str) -> tuple[PrimaryUSVenue, str] | None:
    """Return the exact native listing lookup key, not proof of listing or eligibility."""
    venue = _BUYABLE_VENUES.get(rakuten_exchange_name(exchange))
    if venue is None:
        return None
    market_class = _NYSE_BROKER_CLASS.fullmatch(ticker) if venue == "XNYS" else None
    symbol = f"{market_class[1]}.{market_class[2]}" if market_class is not None else ticker
    return venue, symbol


def _rakuten_broker_key(ticker: str, exchange: str) -> tuple[str, str]:
    # Keep broker-only venues as native facts, never as an exchange listing key.
    listing_key = rakuten_listing_key(ticker, exchange)
    return exchange, listing_key[1] if listing_key is not None else ticker


def eligible_rakuten_listing_keys(
    targets: Iterable[tuple[ListingKey, str]],
    *,
    listings: Iterable[ListingMasterRow],
) -> tuple[ListingKey, ...]:
    """Return price-request keys for already-bound current broker catalog targets.

    Buy restrictions belong to the broker capture. Here a target still needs one
    matching native venue, an ordinary issue and an exact Alpaca request symbol.
    """
    by_symbol: dict[str, dict[str, USListing]] = {}
    for row in listings:
        venue, symbol = row.key
        if (
            row.listing_state == "listed"
            and venue in _BROKER_EXCHANGE_BY_MIC
            and row.issue_type in ("fund", "not_flagged_fund")
            and row.security_name is not None
        ):
            by_symbol.setdefault(symbol, {})[venue] = USListing(
                cast("PrimaryUSVenue", venue), symbol, row.security_name, row.issue_type == "fund"
            )

    seen: set[ListingKey] = set()
    eligible: list[ListingKey] = []
    for key, ticker in targets:
        venue, symbol = key
        exchange = _BROKER_EXCHANGE_BY_MIC.get(venue)
        if exchange is None or rakuten_listing_key(ticker, exchange) != key:
            raise ValueError("current Rakuten target must identify the exact exchange listing")
        if not ticker or not ticker.isprintable():
            raise ValueError("incomplete Rakuten ordinary-share row")
        if key in seen:
            raise ValueError("duplicate Rakuten ordinary-share row")
        seen.add(key)
        matches = by_symbol.get(symbol, {})
        listing = matches.get(venue)
        if (
            listing is not None
            and len(matches) == 1
            and is_alpaca_symbol(symbol)
            and not listing.fund_flag
            and not listing.declared_depositary
        ):
            eligible.append(key)
    return tuple(sorted(eligible))

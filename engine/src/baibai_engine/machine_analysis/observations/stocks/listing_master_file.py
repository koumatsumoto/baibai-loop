"""The one wire format for the current JP and US listings. No remote I/O."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, TypedDict
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import Field, TypeAdapter

from baibai_engine.data_collection.providers.alpaca_assets import AlpacaAsset
from baibai_engine.data_collection.providers.nasdaq_symbols import (
    NASDAQ_DIRECTORY_VENUES,
    US_PRIMARY_VENUES,
    DirectoryFile,
    directory_creation_minute,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    ListingKey,
    ListingMarket,
    ListingMasterRow,
    ListingSlice,
)
from baibai_engine.machine_analysis.observations.stocks.us_universe import RakutenRestriction
from baibai_engine.primitives.json import encode_json

NASDAQ_DIRECTORY_SOURCE = "nasdaq-trader"
ALPACA_ASSETS_SOURCE = "alpaca-assets"
# This one object contains both complete name lists, not a small marker.
LISTING_MASTER_MAX_BYTES = 8_000_000
RAKUTEN_SCOPE_ZONE = ZoneInfo("America/New_York")


type RakutenBrokerState = Literal["catalog_target"] | RakutenRestriction


@dataclass(frozen=True, slots=True)
class RakutenBrokerRow:
    listing_key: ListingKey
    instrument_id: str
    broker_symbol: str
    state: RakutenBrokerState


@dataclass(frozen=True, slots=True)
class CurrentRakutenScope:
    """Current broker facts only. Use the date/cutoff-aware read, not the raw attachment."""

    effective_session: date
    catalog_received_at: datetime
    exclusions_received_at: datetime
    catalog_count: int
    exclusions_count: int
    active_listing_sha256: str
    rows: tuple[RakutenBrokerRow, ...]

    def __post_init__(self) -> None:
        if (
            self.catalog_count < 1
            or self.exclusions_count < 0
            or re.fullmatch(r"[0-9a-f]{64}", self.active_listing_sha256) is None
            or any(
                clock.utcoffset() is None
                or clock.astimezone(RAKUTEN_SCOPE_ZONE).date() != self.effective_session
                for clock in self.clocks
            )
            or len({row.listing_key for row in self.rows}) != len(self.rows)
        ):
            raise ValueError("invalid current Rakuten scope")
        object.__setattr__(self, "catalog_received_at", self.catalog_received_at.astimezone(UTC))
        object.__setattr__(
            self, "exclusions_received_at", self.exclusions_received_at.astimezone(UTC)
        )

    @property
    def clocks(self) -> tuple[datetime, datetime]:
        return self.catalog_received_at, self.exclusions_received_at


@dataclass(frozen=True, slots=True)
class NasdaqDirectoryVersion:
    """Current provider wall minute plus exact received bytes identity, per file."""

    file: DirectoryFile
    creation_stamp: str
    sha256: str

    @property
    def native_minute(self) -> datetime:
        return directory_creation_minute(self.creation_stamp)


def checked_nasdaq_directory_versions(
    versions: tuple[NasdaqDirectoryVersion, ...] | None,
    *,
    market: ListingMarket,
    source: str,
    session: date,
) -> tuple[NasdaqDirectoryVersion, ...] | None:
    if market != "US":
        if versions is not None:
            raise ValueError("Nasdaq directory versions require the US market")
        return None
    if source == ALPACA_ASSETS_SOURCE:
        if versions is not None:
            raise ValueError("Alpaca listing scope cannot claim Nasdaq captures")
        return None
    if (
        source != NASDAQ_DIRECTORY_SOURCE
        or versions is None
        or len(versions) != 2
        or {version.file for version in versions} != {"nasdaqlisted.txt", "otherlisted.txt"}
    ):
        raise ValueError("US listing master requires native directory versions for both files")
    if any(version.native_minute.date() != session for version in versions):
        raise ValueError("US listing directory native creation date does not match the session")
    if any(re.fullmatch(r"[0-9a-f]{64}", version.sha256) is None for version in versions):
        raise ValueError("invalid Nasdaq directory SHA-256")
    return tuple(sorted(versions, key=lambda version: version.file))


@dataclass(frozen=True, slots=True)
class AlpacaListingDetails:
    """Provider fields not already represented by an eligible listing."""

    exchange: str
    tradable: bool
    attributes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AlpacaNativeInventory:
    # A price-eligible symbol is unique within this receipt.
    eligible: tuple[tuple[str, AlpacaListingDetails], ...]
    excluded: tuple[AlpacaAsset, ...]


@dataclass(frozen=True, slots=True)
class CurrentListingMarket:
    slice: ListingSlice
    source: str
    received_at: datetime
    received_count: int
    nasdaq_directories: Annotated[
        tuple[NasdaqDirectoryVersion, ...] | None, Field(exclude_if=lambda value: value is None)
    ] = None
    rakuten: Annotated[
        CurrentRakutenScope | None, Field(exclude_if=lambda scope: scope is None)
    ] = None
    alpaca_assets_sha256: Annotated[str | None, Field(exclude_if=lambda value: value is None)] = (
        None
    )
    # Absent means the response only saved its eligible projection, not zero exclusions.
    alpaca: Annotated[
        AlpacaNativeInventory | None, Field(exclude_if=lambda value: value is None)
    ] = None

    @property
    def alpaca_inventory(self) -> tuple[AlpacaAsset, ...] | None:
        """The normalized active-equity receipt, not the HTTP response bytes."""
        native = self.alpaca
        if native is None:
            return None
        by_symbol = dict(native.eligible)
        symbols = {row.key[1] for row in self.slice.rows}
        if (
            len(by_symbol) != len(native.eligible)
            or len(symbols) != len(self.slice.rows)
            or symbols != by_symbol.keys()
        ):
            raise ValueError("Alpaca inventory details must match the eligible symbols")
        eligible = tuple(
            _native_alpaca_asset(row, by_symbol[row.key[1]]) for row in self.slice.rows
        )
        return eligible + native.excluded

    def without_alpaca_inventory(self) -> CurrentListingMarket:
        """Keep the original eligible-roster contract for existing SIP and SEC pins."""
        return self if self.alpaca is None else replace(self, alpaca=None)

    def __post_init__(self) -> None:
        if (
            not self.source.strip()
            or self.received_at.utcoffset() is None
            or self.received_count < 1
        ):
            raise ValueError("invalid current listing master source, receipt or count")
        if self.rakuten is not None and self.slice.market != "US":
            raise ValueError("Rakuten scope belongs to US listings only")
        if self.source == ALPACA_ASSETS_SOURCE:
            if (
                self.slice.market != "US"
                or self.rakuten is not None
                or self.alpaca_assets_sha256 is None
                or re.fullmatch(r"[0-9a-f]{64}", self.alpaca_assets_sha256) is None
            ):
                raise ValueError("Alpaca scope requires one US asset receipt and no broker scope")
            for row in self.slice.rows:
                seen = row.identity_observed_at
                if (
                    seen is None
                    or seen.utcoffset() is None
                    or seen > self.received_at
                    or row.identity_since != seen.astimezone(RAKUTEN_SCOPE_ZONE).date()
                ):
                    raise ValueError("Alpaca listing requires an observed identity clock")
            if (assets := self.alpaca_inventory) is not None:
                if len(assets) != self.received_count or len({a.id for a in assets}) != len(assets):
                    raise ValueError("Alpaca inventory must account for every received UUID once")
                symbols = Counter(asset.symbol for asset in assets)
                if any(symbols[row.key[1]] != 1 for row in self.slice.rows):
                    raise ValueError("Alpaca inventory contains an ambiguous SIP projection")
        elif self.alpaca_assets_sha256 is not None or self.alpaca is not None:
            raise ValueError("Alpaca receipt requires the Alpaca source")
        object.__setattr__(self, "received_at", self.received_at.astimezone(UTC))
        object.__setattr__(
            self,
            "nasdaq_directories",
            checked_nasdaq_directory_versions(
                self.nasdaq_directories,
                market=self.slice.market,
                source=self.source,
                session=self.slice.session,
            ),
        )


def _native_alpaca_asset(row: ListingMasterRow, native: AlpacaListingDetails) -> AlpacaAsset:
    if row.instrument_id is None or row.listing_state != "listed":
        raise ValueError("missing native Alpaca asset in the SIP projection")
    asset_id = UUID(row.instrument_id.removeprefix("us:alpaca:"))
    if row.instrument_id != f"us:alpaca:{asset_id}":
        raise ValueError("SIP projection requires a canonical Alpaca UUID")
    return AlpacaAsset(
        asset_id,
        row.key[1],
        native.exchange,
        row.security_name,
        "active",
        native.tradable,
        native.attributes,
    )


def active_us_listing_ids(current: CurrentListingMarket) -> dict[ListingKey, str]:
    venues = (
        US_PRIMARY_VENUES if current.source == ALPACA_ASSETS_SOURCE else NASDAQ_DIRECTORY_VENUES
    )
    return {
        row.key: row.instrument_id
        for row in current.slice.rows
        if row.key[0] in venues and row.listing_state == "listed" and row.instrument_id is not None
    }


def active_us_listing_sha256(active: dict[ListingKey, str]) -> str:
    return sha256(encode_json(sorted(active.items())).encode()).hexdigest()


def read_bound_rakuten_scope(
    current: CurrentListingMarket | None, *, session: date, cutoff: datetime
) -> CurrentRakutenScope | None:
    """Read a matching broker attachment for a session the caller already proved."""
    if cutoff.utcoffset() is None:
        raise ValueError("Rakuten cutoff requires a timezone")
    if (
        current is None
        or current.slice.market != "US"
        or current.slice.session != session
        or session > cutoff.astimezone(RAKUTEN_SCOPE_ZONE).date()
        or current.received_at > cutoff
    ):
        return None
    scope = current.rakuten
    if scope is None or scope.effective_session != session or max(scope.clocks) > cutoff:
        return None
    active = active_us_listing_ids(current)
    if (
        len({row.key for row in current.slice.rows}) != len(current.slice.rows)
        or scope.active_listing_sha256 != active_us_listing_sha256(active)
        or any(active.get(row.listing_key) != row.instrument_id for row in scope.rows)
    ):
        return None
    return scope


class _Sections[J, U](TypedDict, total=False):
    JP: J
    US: U


_FILE = TypeAdapter(dict[ListingMarket, CurrentListingMarket])
_JP_VIEW = TypeAdapter(_Sections[CurrentListingMarket, object])
_US_VIEW = TypeAdapter(_Sections[object, CurrentListingMarket])
_ENVELOPE = TypeAdapter(dict[ListingMarket, object])


def _decode[T](schema: TypeAdapter[T], body: bytes) -> T:
    if len(body) > LISTING_MASTER_MAX_BYTES:
        raise ValueError("current listing master exceeds its byte limit")
    value = schema.validate_json(body, strict=True, extra="forbid")
    if not value:
        raise ValueError("current listing master does not match its market sections")
    return value


def check_listing_envelope(body: bytes) -> None:
    """A private pin copies the shared file; its consumers select their own market."""
    _decode(_ENVELOPE, body)


def decode_current_listing_market(
    body: bytes, market: ListingMarket
) -> CurrentListingMarket | None:
    """Read only the requested market's contract, never the peer's listing or broker rules."""
    current = (
        _decode(_JP_VIEW, body).get("JP") if market == "JP" else _decode(_US_VIEW, body).get("US")
    )
    if current is not None and current.slice.market != market:
        raise ValueError("current listing master does not match its market sections")
    return current


def _require_matching_sections(
    entries: Mapping[ListingMarket, CurrentListingMarket],
) -> None:
    if not entries or any(market != entry.slice.market for market, entry in entries.items()):
        raise ValueError("current listing master does not match its market sections")


def encode_current_listing_master(entries: Mapping[ListingMarket, CurrentListingMarket]) -> bytes:
    """Encode the current private object with market sections in canonical order."""
    _require_matching_sections(entries)
    return _FILE.dump_json(dict(sorted(entries.items())))


def decode_current_listing_master(body: bytes) -> dict[ListingMarket, CurrentListingMarket]:
    """Read the current object; unknown fields must not be lost by an older writer."""
    current = _decode(_FILE, body)
    _require_matching_sections(current)
    return current


def _read_pin(path: Path) -> bytes:
    with path.open("rb") as stream:
        return stream.read(LISTING_MASTER_MAX_BYTES + 1)


def read_local_listing_market(path: Path, market: ListingMarket) -> CurrentListingMarket | None:
    return decode_current_listing_market(_read_pin(path), market)


def read_local_listing_master(
    path: Path, *, expected_sha256: str | None = None
) -> dict[ListingMarket, CurrentListingMarket]:
    """Read one pin; optionally bind the decoded bytes to an acquisition receipt."""
    body = _read_pin(path)
    if expected_sha256 is not None and sha256(body).hexdigest() != expected_sha256:
        raise ValueError("listing master pin differs from the acquisition handoff")
    return decode_current_listing_master(body)

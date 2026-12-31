"""Shared listing wire and construction of the current JP slice."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import Field

type ListingMarket = Literal["JP", "US"]
type ListingKey = tuple[str, str]  # Primary listing MIC and exact venue-local symbol.
type ListingState = Literal["listed", "scheduled", "unverified"]


@dataclass(frozen=True, slots=True)
class JapanListingAttributes:
    """J-Quants product, market segment and Sector33 on this precise issue line."""

    product_category: str
    market_segment: str
    sector_33: str
    market_segment_code: str | None = None
    sector_33_code: str | None = None


@dataclass(frozen=True, slots=True)
class ObservedListing:
    key: ListingKey
    security_name: str
    issue_type: str | None
    japan: JapanListingAttributes | None = None


@dataclass(frozen=True, slots=True)
class ListingMasterRow:
    key: ListingKey
    security_name: str | None
    issue_type: str | None
    listing_state: ListingState
    instrument_id: str | None = None
    identity_since: date | None = None  # First assigned identity, not necessarily the IPO date.
    effective_session: date | None = (
        None  # Fixed current wire; native directories do not supply this date.
    )
    japan: JapanListingAttributes | None = None
    # 読み出した現用SEC入力のdigestを保つ列。Alpacaの新しい一覧には書かない。
    identity_observed_at: Annotated[
        datetime | None, Field(exclude_if=lambda value: value is None)
    ] = None


@dataclass(frozen=True, slots=True)
class ListingSlice:
    market: ListingMarket
    session: date
    rows: tuple[ListingMasterRow, ...]
    input_fingerprint: str | None = None


def build_jp_listing_slice(
    *, session: date, observations: Iterable[ObservedListing]
) -> ListingSlice:
    """Represent the rows of an already verified current JP capture."""
    rows = tuple(observations)
    native = {row.key: row for row in rows}
    if not rows or len(native) != len(rows):
        raise ValueError("JP listing slice requires nonempty unique observations")
    return ListingSlice(
        "JP",
        session,
        tuple(
            ListingMasterRow(key, row.security_name, row.issue_type, "listed", japan=row.japan)
            for key, row in sorted(native.items())
        ),
    )

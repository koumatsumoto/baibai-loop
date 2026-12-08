"""Shared reconciliation for one current listing-master market slice."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime
from hashlib import sha256
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5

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


def _current_listings(
    observations: Iterable[ObservedListing], *, complete: bool
) -> dict[ListingKey, ObservedListing]:
    rows = tuple(observations)
    result = {row.key: row for row in rows}
    if complete is not True or not rows or len(result) != len(rows):
        raise ValueError("current listing slice requires complete, unique observations")
    return result


def _input_fingerprint(observations: dict[ListingKey, ObservedListing]) -> str:
    # The directory wire fingerprints the row list followed by an empty array.
    rows = [(key, row.security_name, row.issue_type) for key, row in sorted(observations.items())]
    return sha256(
        json.dumps((rows, ()), ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _listed_row(
    native: ObservedListing, previous: ListingMasterRow | None, session: date
) -> ListingMasterRow:
    key = native.key
    identity = f"us:{key[0]}:{key[1]}:{session.isoformat()}"
    if previous is not None and previous.instrument_id is not None:
        if (
            previous.listing_state == "listed"
            and previous.security_name == native.security_name
            and previous.issue_type == native.issue_type
        ):
            return replace(
                previous,
                identity_since=previous.identity_since or session,
                identity_observed_at=None,
            )
        # A corrected directory must not inherit the displaced broker binding.
        identity += ":" + uuid5(NAMESPACE_URL, previous.instrument_id).hex
    return ListingMasterRow(
        key, native.security_name, native.issue_type, "listed", identity, session
    )


def refresh_listing_slice(
    previous: ListingSlice | None,
    *,
    market: ListingMarket,
    session: date,
    observations: Iterable[ObservedListing],
    complete: bool,
) -> ListingSlice:
    """Use an already verified, coherent capture for one local-market session.

    A partial or older capture cannot replace the current section. The JP list
    represents the current native rows only. The explicit Nasdaq/Rakuten path
    has a separate continuity contract for its existing broker bindings.
    """
    if previous is not None and (previous.market != market or session < previous.session):
        raise ValueError("other-market or older listing session cannot replace this slice")
    native = _current_listings(observations, complete=complete)
    if market != "JP" and any(listing.japan is not None for listing in native.values()):
        raise ValueError("Japan listing attributes require a JP slice")
    if market == "JP":
        rows = tuple(
            ListingMasterRow(key, row.security_name, row.issue_type, "listed", japan=row.japan)
            for key, row in sorted(native.items())
        )
        return ListingSlice(market, session, rows)
    fingerprint = _input_fingerprint(native)
    if (
        previous is not None
        and previous.session == session
        and previous.input_fingerprint == fingerprint
    ):
        return previous
    prior = {row.key: row for row in previous.rows} if previous is not None else {}
    symbol_counts = Counter(key[1] for key in native)
    current: list[ListingMasterRow] = []
    for key in sorted(native.keys() | prior.keys()):
        observation, former = native.get(key), prior.get(key)
        if observation is not None and symbol_counts[key[1]] == 1:
            current.append(_listed_row(observation, former, session))
        elif former is not None:
            current.append(replace(former, listing_state="unverified"))
        elif observation is not None:
            current.append(
                ListingMasterRow(
                    key, observation.security_name, observation.issue_type, "unverified"
                )
            )
    return ListingSlice(market, session, tuple(current), fingerprint)

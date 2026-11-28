"""Use one complete Alpaca active inventory as current US research identity."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.alpaca_assets import AlpacaAssetsReceipt
from baibai_engine.machine_analysis.observations.stocks.alpaca_asset_scope import (
    classify_alpaca_sip_asset,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    AlpacaListingAttributes,
    ListingKey,
    ListingMasterRow,
    ListingSlice,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
)

_NY = ZoneInfo("America/New_York")


@dataclass(frozen=True, slots=True)
class AlpacaResearchInventory:
    current: CurrentListingMarket
    observed_by_exchange: dict[str, int]
    excluded: dict[str, int]


def prepare_alpaca_research_inventory(
    receipt: AlpacaAssetsReceipt, *, previous: CurrentListingMarket | None = None
) -> AlpacaResearchInventory:
    """Keep native identity; do not infer product type, SIP success or order eligibility."""
    instant = receipt.received_at
    day = instant.astimezone(_NY).date()
    prior = {}
    if previous is not None and previous.source == ALPACA_ASSETS_SOURCE:
        if instant < previous.received_at:
            raise ValueError("Alpaca inventory receipt is older than the current scope")
        if instant == previous.received_at and receipt.body_sha256 != previous.alpaca_assets_sha256:
            raise ValueError("different Alpaca assets claim the same receipt clock")
        prior = {row.key: row for row in previous.slice.rows}

    by_exchange = Counter(row.exchange for row in receipt.assets)
    symbols = Counter(row.symbol for row in receipt.assets)
    excluded: Counter[str] = Counter()
    unpriced = []
    rows: list[ListingMasterRow] = []
    for asset in receipt.assets:
        venue, reason = classify_alpaca_sip_asset(asset, symbol_count=symbols[asset.symbol])
        if reason is not None:
            excluded[reason] += 1
            unpriced.append(asset)
        else:
            assert venue is not None
            key = (venue, asset.symbol)
            instrument_id = f"us:alpaca:{asset.id}"
            existing = prior.get(key)
            observed_at = (
                existing.identity_observed_at
                if existing is not None and existing.instrument_id == instrument_id
                else instant
            )
            assert observed_at is not None  # Validated by CurrentListingMarket.
            rows.append(
                ListingMasterRow(
                    key=key,
                    security_name=asset.name,
                    issue_type=None,  # us_equity covers products other than common stock.
                    listing_state="listed",
                    instrument_id=instrument_id,
                    identity_since=observed_at.astimezone(_NY).date(),
                    identity_observed_at=observed_at,
                    alpaca=AlpacaListingAttributes(
                        asset.exchange, asset.tradable, asset.attributes
                    ),
                )
            )
    return AlpacaResearchInventory(
        current=CurrentListingMarket(
            slice=ListingSlice("US", day, tuple(sorted(rows, key=lambda row: row.key))),
            source=ALPACA_ASSETS_SOURCE,
            received_at=instant,
            received_count=len(receipt.assets),
            alpaca_assets_sha256=receipt.body_sha256,
            alpaca_excluded_assets=tuple(sorted(unpriced, key=lambda asset: asset.id)),
        ),
        observed_by_exchange=dict(by_exchange),
        excluded=dict(excluded),
    )


def alpaca_research_ids_for_close(
    current: CurrentListingMarket | None,
    *,
    today_open: bool,
    price_session: date,
    price_close_at: datetime | None,
    cutoff: datetime,
) -> tuple[tuple[ListingKey, str], ...]:
    """Select exact current Alpaca identities proven by the verified close."""
    if cutoff.utcoffset() is None:
        raise ValueError("US price scope requires a timezone")
    today = cutoff.astimezone(_NY).date()
    if type(price_session) is not date or price_session > today:
        raise ValueError("price session cannot follow the current NY date")
    if (
        current is None
        or current.source != ALPACA_ASSETS_SOURCE
        or current.received_at > cutoff
        or current.slice.session not in ((today,) if today_open else (today, price_session))
        or price_close_at is None
        or price_close_at.utcoffset() is None
        or price_close_at > cutoff
        or price_close_at.astimezone(_NY).date() != price_session
    ):
        return ()
    return tuple(
        (row.key, row.instrument_id)
        for row in current.slice.rows
        if row.listing_state == "listed"
        and row.instrument_id is not None
        and row.identity_observed_at is not None
        and row.identity_observed_at <= price_close_at
    )

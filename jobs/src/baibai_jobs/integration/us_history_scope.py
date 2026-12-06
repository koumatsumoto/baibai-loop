"""Freeze the current US daily universe for the finite historical SIP backfill."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, model_validator

from baibai_engine.data_collection.providers.alpaca import is_alpaca_symbol
from baibai_engine.data_collection.providers.alpaca_sip_native import Digest
from baibai_engine.data_collection.providers.nasdaq_symbols import US_PRIMARY_VENUES
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingKey
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
    active_us_listing_ids,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.json import put_private, read_write_once_private
from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError, ObjectStore

US_HISTORY_PREFIX = "l1/alpaca/sip-history/v1/"
_FIRST_CAMPAIGN_ROSTER = US_HISTORY_PREFIX + "roster.json"
_NY = ZoneInfo("America/New_York")


def is_completed_history_date(day: date, *, at: datetime) -> bool:
    """An Alpaca day bar spans the NY date: extended trades can still change its volume."""
    return at.utcoffset() is not None and day < at.astimezone(_NY).date()


class USHistoryRoster(BaseModel):
    """A current roster, never evidence of historical listing identity."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source: Literal["alpaca-assets"]
    received_at: AwareDatetime
    source_sha256: Digest
    received_count: int
    targets: tuple[tuple[str, str, UUID], ...]

    @model_validator(mode="after")
    def _check_targets(self) -> USHistoryRoster:
        if (
            not 0 < len(self.targets) <= self.received_count
            or len({target[1] for target in self.targets}) != len(self.targets)
            or len({target[2] for target in self.targets}) != len(self.targets)
            or tuple(sorted(self.targets, key=lambda target: target[1])) != self.targets
            or any(
                mic not in US_PRIMARY_VENUES or not is_alpaca_symbol(symbol)
                for mic, symbol, _ in self.targets
            )
        ):
            raise ValueError("historical SIP roster is not a complete eligible scope")
        return self

    @property
    def listing_keys(self) -> tuple[ListingKey, ...]:
        return tuple((mic, symbol) for mic, symbol, _ in self.targets)

    @property
    def digest(self) -> str:
        return sha256(self.payload()).hexdigest()

    def payload(self) -> bytes:
        return canonical_json(self.model_dump(mode="json")).encode()


def make_us_history_roster(current: CurrentListingMarket) -> USHistoryRoster:
    if current.source != ALPACA_ASSETS_SOURCE or current.alpaca_assets_sha256 is None:
        raise ValueError("historical SIP requires an Alpaca Assets receipt")
    ids = active_us_listing_ids(current)
    return USHistoryRoster(
        source="alpaca-assets",
        received_at=current.received_at,
        source_sha256=current.alpaca_assets_sha256,
        received_count=current.received_count,
        targets=tuple(
            (mic, symbol, UUID(identity.removeprefix("us:alpaca:")))
            for (mic, symbol), identity in sorted(ids.items(), key=lambda item: item[0][1])
        ),
    )


def read_or_freeze_us_history_roster(
    store: ObjectStore,
    *,
    period_prefix: str,
    period_started: Callable[[], bool],
    fetch_roster: Callable[[], USHistoryRoster],
) -> USHistoryRoster:
    """Use current Assets for a new period; keep its original request on resume."""
    key = period_prefix + "roster.json"
    prior = read_write_once_private(store, key)
    if prior is not None:
        return USHistoryRoster.model_validate_json(prior.payload)

    if period_started():
        # First-campaign periods bound their calendar to one shared receipt.
        # Only an unfinished period can read it; load_history_calendar verifies its digest.
        original = read_write_once_private(store, _FIRST_CAMPAIGN_ROSTER)
        if original is None:
            raise LakePublishError("fixed historical SIP period roster is absent")
        return USHistoryRoster.model_validate_json(original.payload)

    roster = fetch_roster()
    payload = roster.payload()
    created = True
    try:
        put_private(store, key, payload, previous_etag=None, single_attempt=True)
    except LakeCASConflict:
        created = False  # A concurrent writer's frozen roster is authoritative.
    saved = read_write_once_private(store, key)
    if saved is None or (created and saved.payload != payload):
        raise LakePublishError("historical SIP roster could not be verified")
    return USHistoryRoster.model_validate_json(saved.payload)


def history_period_prefix(year: int, *, through: date | None = None) -> str:
    """Keep an explicit NY cutoff disjoint from the closed annual archive."""
    if type(year) is not int or not 2016 <= year <= 2029:
        raise ValueError("historical SIP requires an explicit supported New York year")
    prefix = f"{US_HISTORY_PREFIX}{year}/"
    if through is None:
        return prefix
    if type(through) is not date or through.year != year:
        raise ValueError("historical SIP through date must belong to its requested year")
    if through == date(year, 12, 31):
        raise ValueError("omit --through for a full New York calendar year")
    return f"{prefix}through-{through.isoformat()}/"

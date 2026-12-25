"""One private receipt per verified NY session: raw SIP USD daily aggregates."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from baibai_engine.storage.json import canonical_json
from baibai_engine.storage.objects.json import SavedObject, put_private, read_private
from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError, ObjectStore

PREFIX = "l1/alpaca/sip-daily/v1/"
_MAX_DAY_BYTES = 8 * 1024 * 1024
_NY = ZoneInfo("America/New_York")

type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class AlpacaSIPDayBar(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    asset_id: UUID
    mic: str
    symbol: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    received_at: AwareDatetime
    receipt_sha256: Digest

    @property
    def instrument_id(self) -> str:
        return f"us:alpaca:{self.asset_id}"


class AlpacaSIPDay(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    session: date
    closed_at: AwareDatetime
    scope_sha256: Digest
    bars: tuple[AlpacaSIPDayBar, ...]
    zero_volume: tuple[AlpacaSIPDayBar, ...] = ()
    missing: tuple[UUID, ...]
    unverified: tuple[UUID, ...]
    feed: Literal["sip"] = "sip"
    adjustment: Literal["raw"] = "raw"
    price_unit: Literal["USD_per_share"] = "USD_per_share"

    @model_validator(mode="after")
    def one_session(self) -> Self:
        observed = self.bars + self.zero_volume
        ids = (*[bar.asset_id for bar in observed], *self.missing, *self.unverified)
        if any(not bar.volume > 0 for bar in self.bars) or any(
            bar.volume != 0 for bar in self.zero_volume
        ):
            raise ValueError("SIP day separates traded and zero-volume bars")
        if not ids or len(set(ids)) != len(ids):
            raise ValueError("SIP day must account for each expected asset once")
        if self.closed_at.astimezone(_NY).date() != self.session or any(
            bar.received_at < self.closed_at for bar in observed
        ):
            raise ValueError("SIP day requires the verified NY session and post-close receipts")
        return self

    @property
    def expected(self) -> int:
        return len(self.bars) + len(self.zero_volume) + len(self.missing) + len(self.unverified)

    def require_scope(self, session: date, closed_at: datetime, expected: int, digest: str) -> None:
        if (self.session, self.closed_at, self.expected, self.scope_sha256) != (
            session,
            closed_at,
            expected,
            digest,
        ):
            raise ValueError("cannot replace a SIP session with a different close or asset scope")


class SavedAlpacaSIPDay(BaseModel):
    model_config = ConfigDict(frozen=True)

    day: AlpacaSIPDay
    sha256: Digest


def _key(session: date) -> str:
    return PREFIX + session.isoformat() + ".json"


def _decode_day(
    body: bytes, *, session: date, expected_sha256: str | None = None
) -> SavedAlpacaSIPDay:
    digest = sha256(body).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("retained SIP day differs from the fixed original bytes")
    day = AlpacaSIPDay.model_validate_json(body)
    if day.session != session:
        raise ValueError("saved SIP day differs from the requested NY session")
    return SavedAlpacaSIPDay(day=day, sha256=digest)


def _read_day(saved: SavedObject, *, session: date) -> SavedAlpacaSIPDay:
    return _decode_day(saved.payload, session=session)


def read_fixed_alpaca_sip_day(
    path: Path, *, session: date, expected_sha256: str
) -> SavedAlpacaSIPDay:
    """Read the exact already verified local native day without reopening R2."""
    with path.open("rb") as body_file:
        body = body_file.read(_MAX_DAY_BYTES + 1)
    if len(body) > _MAX_DAY_BYTES:
        raise ValueError("retained SIP day exceeds the native receipt limit")
    return _decode_day(body, session=session, expected_sha256=expected_sha256)


def read_alpaca_sip_day(store: ObjectStore, *, session: date) -> SavedAlpacaSIPDay | None:
    saved = read_private(store, _key(session), max_bytes=_MAX_DAY_BYTES)
    return _read_day(saved, session=session) if saved is not None else None


def merge_alpaca_sip_day(previous: AlpacaSIPDay, new: AlpacaSIPDay) -> AlpacaSIPDay:
    """Combine verified read attempts of the same day and scope."""
    bars = {bar.asset_id: bar for bar in previous.bars}
    for bar in new.bars:
        old = bars.get(bar.asset_id)
        if old is None or bar.received_at > old.received_at:
            bars[bar.asset_id] = bar
    # A repeated batch cannot erase a traded bar. Preserve the latest zero-volume
    # observation when neither attempt has a traded bar for that symbol.
    zero = {bar.asset_id: bar for bar in previous.zero_volume if bar.asset_id not in bars}
    for bar in new.zero_volume:
        old = zero.get(bar.asset_id)
        if bar.asset_id not in bars and (old is None or bar.received_at > old.received_at):
            zero[bar.asset_id] = bar
    observed = bars.keys() | zero.keys()
    missing = (set(previous.missing) | set(new.missing)) - observed
    unverified = (set(previous.unverified) | set(new.unverified)) - observed - missing
    return AlpacaSIPDay(
        session=new.session,
        closed_at=previous.closed_at,
        scope_sha256=previous.scope_sha256,
        bars=tuple(bars[key] for key in sorted(bars)),
        zero_volume=tuple(zero[key] for key in sorted(zero)),
        missing=tuple(sorted(missing)),
        unverified=tuple(sorted(unverified)),
    )


def save_alpaca_sip_day(
    store: ObjectStore, day: AlpacaSIPDay, *, replace_partial: str | None = None
) -> SavedAlpacaSIPDay | None:
    """Install one day conditionally; a retry does not replace already proved coverage."""
    key = _key(day.session)
    saved = read_private(store, key, max_bytes=_MAX_DAY_BYTES)
    previous = _read_day(saved, session=day.session) if saved is not None else None
    fresh = replace_partial is not None
    if fresh and (
        previous is None
        or previous.sha256 != replace_partial
        or not previous.day.unverified
        or previous.day.closed_at != day.closed_at
    ):
        raise LakePublishError("partial SIP receipt changed during the new capture")
    if fresh and previous is not None and saved is not None:
        if not day.bars and not day.zero_volume:
            return previous
        # Replacing the current result must not erase an already captured daily-price
        # original. Store its exact bytes once, without reading any previous listing,
        # enumerating versions, or using that original to decide which prices qualify.
        key_original = f"l1/alpaca/sip-captures/v1/{previous.sha256}.json"
        try:
            put_private(
                store,
                key_original,
                saved.payload,
                previous_etag=None,
                max_bytes=_MAX_DAY_BYTES,
                single_attempt=True,
            )
        except LakeCASConflict:
            existing = read_private(store, key_original, max_bytes=_MAX_DAY_BYTES)
            if existing is None or existing.payload != saved.payload:
                raise
    elif previous is not None:
        previous.day.require_scope(day.session, day.closed_at, day.expected, day.scope_sha256)
    if not day.bars and not day.zero_volume and not day.missing:
        return previous  # No valid response in this attempt; there is no new coverage.
    selected = (
        merge_alpaca_sip_day(previous.day, day) if previous is not None and not fresh else day
    )
    if previous is not None and selected == previous.day:
        return previous
    payload = canonical_json(
        selected.model_dump(mode="json", exclude=set() if selected.zero_volume else {"zero_volume"})
    )
    try:
        put_private(
            store,
            key,
            payload,
            previous_etag=None if saved is None else saved.etag,
            max_bytes=_MAX_DAY_BYTES,
        )
    except LakePublishError:
        # A committed request can lose its response. Do not overwrite a competitor.
        verified = read_private(store, key, max_bytes=_MAX_DAY_BYTES)
        if verified is None or verified.payload != payload:
            raise
    else:
        verified = read_private(store, key, max_bytes=_MAX_DAY_BYTES)
        if verified is None or verified.payload != payload:
            raise LakePublishError("SIP day write outcome is unconfirmed")
    # The checked read returned these exact canonical bytes, including after a lost acknowledgement.
    return SavedAlpacaSIPDay(day=selected, sha256=sha256(verified.payload).hexdigest())

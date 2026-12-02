"""Own exactly one rolling native split source in the existing private Alpaca L1."""

from __future__ import annotations

import base64
import logging
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from hashlib import md5, sha256
from pathlib import Path
from typing import Literal

from compression import zstd

from baibai_engine.data_collection.providers.alpaca_calendar import USRegularSession
from baibai_engine.data_collection.providers.alpaca_sip_native import SavedAlpacaSIPDay
from baibai_engine.machine_analysis.models.market_context.us_industry import (
    USIndustryMarketObservation,
)
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    matches_alpaca_listing_receipt,
    matches_alpaca_preclose_listing,
    matches_alpaca_previous_listing,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    LISTING_MASTER_MAX_BYTES,
    CurrentListingMarket,
    decode_current_listing_master,
    encode_current_listing_master,
)
from baibai_engine.machine_analysis.screening.us_financial_projection import (
    USFinancialPublicationInput,
)
from baibai_engine.primitives.time import JST
from baibai_engine.storage.objects.json import put_private
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    LakeCASConflict,
    LakePublishError,
    R2Error,
    RemoteObject,
)
from baibai_jobs.integration.listing_master_current import ListingMasterStore
from baibai_jobs.integration.us_daily_plan import plan_current_alpaca_research_prices
from baibai_jobs.integration.us_daily_prices import require_native_sip_scope
from baibai_jobs.integration.us_sec_daily import ReadUSSecFinancial, USSecDailyTarget
from baibai_jobs.integration.us_sec_prepared import read_prepared_us_pair
from baibai_jobs.integration.us_split_starter import (
    USSplitStarterSource,
    admit_us_split_starter,
    replay_us_split_starter,
)
from baibai_jobs.integration.us_split_wire import (
    WIRE_LIMIT,
    SplitWire,
    decode_wire,
    encode_source,
    retained_split_industry,
    source_from_wire,
    split_previous_session,
)
from baibai_jobs.integration.us_technical_input import ReadyUSSplit

SPLIT_CURRENT_KEY = "l1/alpaca/sip-split-window/v1/current.json.zst"
SPLIT_RETRY_LISTING_KEY = "l1/alpaca/sip-split-window/v1/retry-listing.json"
_LOG = logging.getLogger(__name__)
type RetryListingDisposition = Literal["preserved", "unchanged", "newer", "budget_exhausted"]
type SaveDisposition = Literal[
    "updated",
    "unchanged",
    "older",
    "conflict",
    "not_ready",
    "unavailable",
    "corrupt_current",
    "cutoff",
]


def _checked(
    store: CheckedObjectMetadataReader, key: str, *, max_bytes: int
) -> tuple[bytes, RemoteObject] | None:
    # Only the object observed in a single response matters, not whether it stays current.
    if isinstance(store, Boto3R2Store):
        return store.get_checked_object(key, max_bytes=max_bytes, single_attempt=True)
    return store.get_checked_object(key, max_bytes=max_bytes)


def _current(store: CheckedObjectMetadataReader) -> tuple[bytes, RemoteObject] | None:
    return _checked(store, SPLIT_CURRENT_KEY, max_bytes=WIRE_LIMIT)


def _retry_listing(body: bytes) -> CurrentListingMarket:
    markets = decode_current_listing_master(body)
    if markets.keys() != {"US"}:
        raise ValueError("US split retry pin must contain only its fixed US section")
    return markets["US"]


def _require_retry_scope(
    listing: CurrentListingMarket,
    session: USRegularSession,
    raw: SavedAlpacaSIPDay | None,
    *,
    cutoff: datetime,
    previous_session: date | None,
) -> None:
    plan = plan_current_alpaca_research_prices(
        listing,
        today_open=False,
        price_session=session.trading_date,
        price_close_at=session.close_at,
        cutoff=cutoff,
        adjustment="raw",
        closed_session_pin=True,
        previous_session=previous_session,
    )
    if plan is None:
        raise ValueError("US price retry requires the original eligible Alpaca listing")
    if raw is not None:
        require_native_sip_scope(raw.day, plan, closed_at=session.close_at)


def save_us_split_retry_listing(
    store: ListingMasterStore,
    *,
    listing: CurrentListingMarket,
    session: USRegularSession,
    raw: SavedAlpacaSIPDay | None,
    cutoff: datetime,
    before_write: Callable[[], bool],
    previous_session: date | None = None,
) -> RetryListingDisposition:
    """Retain the exact prior scope, or report why it did not get a write."""
    _require_retry_scope(listing, session, raw, cutoff=cutoff, previous_session=previous_session)
    body = encode_current_listing_master({"US": listing})
    limit = LISTING_MASTER_MAX_BYTES
    saved = _checked(store, SPLIT_RETRY_LISTING_KEY, max_bytes=limit)
    prior_etag = None
    if saved is not None:
        prior_body, metadata = saved
        prior = _retry_listing(prior_body)
        if prior_body == body:
            return "unchanged"
        if prior.slice.session > listing.slice.session:
            return "newer"
        if prior.slice.session == listing.slice.session:
            raise ValueError("US split retry already pins different listing bytes for this date")
        prior_etag = metadata.etag
    if not before_write():
        return "budget_exhausted"
    put_private(
        store,
        SPLIT_RETRY_LISTING_KEY,
        body,
        previous_etag=prior_etag,
        max_bytes=limit,
        single_attempt=True,
    )
    return "preserved"


def read_us_split_retry_listing(
    store: CheckedObjectMetadataReader,
    *,
    session: USRegularSession,
    raw: SavedAlpacaSIPDay | None,
    cutoff: datetime,
    previous_session: date | None = None,
) -> tuple[bytes, CurrentListingMarket] | None:
    """Reuse the genuine roster pin and bind it to existing native RAW when present."""
    saved = _checked(store, SPLIT_RETRY_LISTING_KEY, max_bytes=LISTING_MASTER_MAX_BYTES)
    if saved is None:
        return None
    body, _ = saved
    listing = _retry_listing(body)
    if not matches_alpaca_listing_receipt(listing, session=listing.slice.session):
        raise ValueError("US split retry pin must preserve its actual source receipt")
    if listing.received_at >= session.close_at or (
        previous_session is None and listing.slice.session != session.trading_date
    ):
        return None
    try:
        _require_retry_scope(
            listing, session, raw, cutoff=cutoff, previous_session=previous_session
        )
    except ValueError:
        # The rolling retry key is shared across price dates. A genuine fallback
        # roster that cannot attest this saved day does not disqualify other pins.
        if (
            raw is not None
            and previous_session is not None
            and listing.slice.session != previous_session
        ):
            return None
        raise
    return body, listing


def read_current_us_split_wire(
    store: CheckedObjectMetadataReader,
) -> tuple[SplitWire, str, bytes] | None:
    """Read the bounded exact native source and preserve its original compressed bytes."""
    found = _current(store)
    if found is None:
        return None
    body, meta = found
    return decode_wire(body), meta.metadata["sha256"], body


type CheckStatus = Literal["acquire", "covered", "newer", "corrupt_current", "unavailable"]


@dataclass(frozen=True, slots=True)
class SplitAcquisitionCheck:
    """Short-lived single publisher's observed conditional-write precondition; never persisted."""

    status: CheckStatus
    target: tuple[date, str, str]
    prior_etag: str | None = None
    prior_sha256: str | None = None
    prior_order: tuple[date, datetime] | None = None


def _is_covered_roster(wire: SplitWire, listing: CurrentListingMarket) -> bool:
    if wire.raw_unpriced_asset_ids is None:
        return False  # Not sufficient price proof for the current reader.
    if listing.slice.session == wire.session:
        return matches_alpaca_preclose_listing(
            listing, session=wire.session, close_at=wire.raw_closed_at
        )
    if listing.slice.session > wire.session:
        return False
    previous = split_previous_session(wire)
    return previous is not None and matches_alpaca_previous_listing(
        listing, session=wire.session, previous_session=previous, close_at=wire.raw_closed_at
    )


def split_acquisition_status(
    store: CheckedObjectMetadataReader,
    *,
    session: date,
    raw_sha256: str,
    listing_bytes: bytes,
) -> SplitAcquisitionCheck:
    """One conditional-write snapshot also avoids fetching 21 days again on duplicate sessions."""
    # Keep the entire new pin identity for the conditional write, not for duplicate detection.
    target = (session, raw_sha256, sha256(listing_bytes).hexdigest())
    try:
        current = _current(store)
        if current is None:
            return SplitAcquisitionCheck("acquire", target)
        data, metadata = current
        wire = decode_wire(data)
    except (OSError, R2Error):
        return SplitAcquisitionCheck("unavailable", target)
    except (ValueError, LakePublishError, zstd.ZstdError):
        return SplitAcquisitionCheck("corrupt_current", target)
    status: CheckStatus = "acquire"
    if wire.session > session:
        status = "newer"
    elif wire.session == session and wire.raw_sha256 == raw_sha256:
        # A JP-only refresh changes the whole file but does not change which US input was seen.
        requested_us = decode_current_listing_master(listing_bytes).get("US")
        try:
            prior_us = decode_current_listing_master(wire.listing.encode()).get("US")
            if (
                requested_us is not None
                and prior_us is not None
                and requested_us.without_alpaca_inventory() == prior_us.without_alpaca_inventory()
                and _is_covered_roster(wire, requested_us)
            ):
                status = "covered"
        except ValueError:
            return SplitAcquisitionCheck("corrupt_current", target)
    return SplitAcquisitionCheck(
        status,
        target,
        metadata.etag,
        metadata.metadata["sha256"],
        (wire.session, wire.cutoff),
    )


def save_current_us_split(
    store: ListingMasterStore,
    source: USSplitStarterSource,
    *,
    raw_day: SavedAlpacaSIPDay,
    preflight: SplitAcquisitionCheck | None = None,
    before_write: Callable[[], bool] | None = None,
) -> SaveDisposition:
    # Verify actual saved raw UUID/MIC membership and clocks before crossing processes.
    if admit_us_split_starter(source, raw_day=raw_day) is None:
        return "not_ready"
    data = encode_source(source, raw=raw_day)
    digest = sha256(data).hexdigest()
    pin_sha = sha256(source.listing_bytes).hexdigest()
    checked = preflight or split_acquisition_status(
        store,
        session=source.session,
        raw_sha256=source.raw_sha256,
        listing_bytes=source.listing_bytes,
    )
    if checked.target != (source.session, source.raw_sha256, pin_sha):
        raise ValueError("split publisher preflight and candidate refer to different inputs")
    if checked.status in ("unavailable", "corrupt_current"):
        return checked.status
    if checked.prior_sha256 == digest:
        return "unchanged"
    if checked.prior_order is not None and checked.prior_order >= (
        source.session,
        source.cutoff_at,
    ):
        return "older"
    with tempfile.TemporaryDirectory(prefix="alpaca-split-") as path:
        target = Path(path) / "current.json.zst"
        target.write_bytes(data)
        try:
            content_md5 = base64.b64encode(md5(data, usedforsecurity=False).digest()).decode()
            # Only gate the start of the optional PUT; never cancel a request already in flight.
            if before_write is not None and not before_write():
                return "cutoff"
            put = (
                partial(store.put_file, single_attempt=True)
                if isinstance(store, Boto3R2Store)
                else store.put_file
            )
            saved = put(
                SPLIT_CURRENT_KEY,
                target,
                sha256=digest,
                content_md5=content_md5,
                content_type="application/zstd",
                if_match=checked.prior_etag,
                if_none_match=checked.prior_etag is None,
            )
        except LakeCASConflict:
            return (
                "conflict"  # Never overwrite a newer publisher; next independent daily can advance.
            )
    if not saved.etag or saved.metadata.get("sha256") != digest or saved.size != len(data):
        raise LakePublishError("invalid current US split write receipt")
    return "updated"


def read_current_us_technical(
    store: CheckedObjectMetadataReader,
    *,
    cutoff: datetime,
    previous_sha256: str | None = None,
    previous_financial_reference: str | None = None,
    read_financial: ReadUSSecFinancial | None = None,
    use_prepared_financial: bool = False,
) -> ReadyUSSplit | None:
    if cutoff.utcoffset() is None:
        raise ValueError("US source read needs an explicit aware cutoff")
    if use_prepared_financial and read_financial is not None:
        raise ValueError("choose one SEC reader")
    try:
        if use_prepared_financial:
            prepared = read_prepared_us_pair(
                store,
                cutoff=cutoff,
                previous_sha256=previous_sha256,
                previous_financial_reference=previous_financial_reference,
            )
            if prepared is not None and (ready := _replay_split(*prepared)) is not None:
                return ready
            if previous_financial_reference is not None:
                return None  # Only carry an already admitted financial pair, never mix days.
        found = _current(store)
        if found is None:
            return None
        data, metadata = found
        same_split = metadata.metadata["sha256"] == previous_sha256
        # The saved input does not need a second 13k-model calculation unless another
        # fixed input can change the Selection.
        if same_split and read_financial is None:
            return None
        wire = decode_wire(data)
        if wire.cutoff > cutoff:
            return None
        financial = None
        if read_financial is not None:
            listing = decode_current_listing_master(wire.listing.encode()).get("US")
            if listing is not None:
                if listing.slice.session > wire.session:
                    return None
                previous_session = split_previous_session(wire)
                if previous_session is None and listing.slice.session != wire.session:
                    return None
                target = USSecDailyTarget(
                    listing, wire.raw_closed_at, previous_session=previous_session
                )
                # Provider traffic does not run during the fixed-input replay.
                try:
                    candidate = read_financial(
                        target,
                        cutoff=cutoff,
                        previous_reference=previous_financial_reference if same_split else None,
                    )
                    if candidate is not None:
                        if (
                            candidate.sec.price_session != wire.session
                            or candidate.sec.price_close_at != wire.raw_closed_at
                            or candidate.sec.cutoff != cutoff
                            or candidate.sec.listing_sha256 != target.listing_sha256
                        ):
                            raise ValueError("SEC replay differs from the sealed US input")
                        if candidate.sec.directory_sha256 is not None:
                            financial = candidate
                except Exception as error:
                    _LOG.warning("current US financial input unavailable: %s", type(error).__name__)
        if same_split and (
            financial is None or financial.reference == previous_financial_reference
        ):
            return None
        return _replay_split(wire, metadata.metadata["sha256"], financial)
    except (OSError, ValueError, LakePublishError, zstd.ZstdError):
        # Log no payload or credential; unavailable optional US evidence must not stop JP.
        _LOG.warning("current US split input could not be read or admitted")
        return None


def read_retained_us_industry(
    store: CheckedObjectMetadataReader, *, as_of: date, cutoff: datetime, admitted_sha256: str
) -> USIndustryMarketObservation | None:
    """Reuse the already published split on its Tokyo close date, without contacting Alpaca."""
    try:
        found = _current(store)
        if found is None:
            return None
        data, metadata = found
        if (
            metadata.metadata.get("sha256") != admitted_sha256
            or sha256(data).hexdigest() != admitted_sha256
        ):
            return None
        wire = decode_wire(data)
        if wire.raw_closed_at.astimezone(JST).date() != as_of or wire.cutoff > cutoff:
            return None
        return retained_split_industry(wire, admitted_sha256)
    except (OSError, ValueError, LakePublishError, zstd.ZstdError):
        _LOG.warning("retained US industry input could not be read or admitted")
        return None


def _replay_split(
    wire: SplitWire, digest: str, financial: USFinancialPublicationInput | None
) -> ReadyUSSplit | None:
    technical = replay_us_split_starter(
        source_from_wire(wire),
        raw_scope_sha256=wire.raw_scope_sha256,
        raw_closed_at=wire.raw_closed_at,
        raw_expected=wire.raw_expected,
        raw_unpriced_asset_ids=wire.raw_unpriced_asset_ids,
    )
    if technical is None:
        return None
    return ReadyUSSplit(
        technical,
        digest,
        wire.raw_sha256,
        financial,
        us_industry=technical.industry_observation(split_sha256=digest),
    )

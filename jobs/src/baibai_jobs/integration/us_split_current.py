"""Own exactly one rolling native split source in the existing private Alpaca L1."""

from __future__ import annotations

import base64
import logging
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from hashlib import md5, sha256
from pathlib import Path
from typing import Literal

from compression import zstd

from baibai_engine.data_collection.providers.alpaca_sip_native import (
    SavedAlpacaSIPDay,
    read_alpaca_sip_day,
)
from baibai_engine.machine_analysis.screening.us_financial_projection import (
    USFinancialPublicationInput,
)
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    LakeCASConflict,
    LakePublishError,
    R2Error,
    RemoteObject,
)
from baibai_jobs.acquisition.us_history_boundaries import HistoryBoundaries, read_history_boundaries
from baibai_jobs.integration.listing_master_current import ListingMasterStore
from baibai_jobs.integration.us_daily_plan import (
    TECHNICAL_STARTER_SESSIONS,
    _verified_window,
)
from baibai_jobs.integration.us_history_current import CurrentSplitArchive
from baibai_jobs.integration.us_sec_prepared import PreparedUSFinancialPin, read_prepared_us_pair
from baibai_jobs.integration.us_split_starter import (
    USSplitStarterSource,
    _usable_raw,
    admit_us_split_starter,
    replay_us_split_starter,
)
from baibai_jobs.integration.us_split_wire import (
    WIRE_LIMIT,
    SplitWire,
    _calendar,
    decode_wire,
    encode_source,
    source_from_wire,
)
from baibai_jobs.integration.us_technical_input import ReadUSSplitArchive, ReadyUSSplit

SPLIT_CURRENT_KEY = "l1/alpaca/sip-split-window/v2/current.json.zst"
_LOG = logging.getLogger(__name__)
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


def _current(
    store: CheckedObjectMetadataReader, *, admitted_sha256: str | None = None
) -> tuple[bytes, RemoteObject] | None:
    # Read a single generation; a known digest can exclude other bodies before transfer.
    if isinstance(store, Boto3R2Store):
        if admitted_sha256 is not None:
            try:
                return store.get_verified_object(
                    SPLIT_CURRENT_KEY,
                    sha256=admitted_sha256,
                    max_bytes=WIRE_LIMIT,
                    single_attempt=True,
                )
            except KeyError as error:
                # Both retained and unpinned current inputs are optional on incomplete headers.
                raise LakePublishError("current split response is missing metadata") from error
        return store.get_checked_object(
            SPLIT_CURRENT_KEY, max_bytes=WIRE_LIMIT, single_attempt=True
        )
    return store.get_checked_object(SPLIT_CURRENT_KEY, max_bytes=WIRE_LIMIT)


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
    target: tuple[date, str, str | None]
    prior_etag: str | None = None
    prior_sha256: str | None = None
    prior_order: tuple[date, datetime] | None = None
    r2_http_status: int | None = None


def _covers_split_window(wire: SplitWire) -> bool:
    window = _verified_window(
        (_calendar(row)[0] for row in wire.calendars),
        cutoff=wire.cutoff,
        expected_price_session=wire.session,
    )
    if window is None:
        return False
    calendar, closes, _, _ = window
    if calendar.as_of != wire.session or closes[-1] != wire.raw_closed_at:
        return False
    start = calendar.trading_dates[-TECHNICAL_STARTER_SESSIONS]
    # A valid receipt can return fewer bars (new listings/holidays).  The
    # requested sessions, not a mutable roster or bar count, prove this bound.
    return all(query[1:3] == (start, wire.session) for _, query, _, _ in wire.captures)


def read_saved_split_financial_pin(
    store: ListingMasterStore, *, cutoff: datetime
) -> PreparedUSFinancialPin | str:
    """Reopen the previously admitted split and its exact current raw day, without acquisition."""
    found = read_current_us_split_wire(store)
    if found is None:
        return "split_unavailable"
    split, digest, body = found
    if split.cutoff > cutoff or not _covers_split_window(split):
        return "split_mismatch"
    raw = read_alpaca_sip_day(store, session=split.session)
    if raw is None:
        return "raw_unavailable"
    if raw.sha256 != split.raw_sha256 or not _usable_raw(raw.day, cutoff=split.cutoff):
        return "split_mismatch"
    raw.day.require_scope(
        split.session, split.raw_closed_at, split.raw_expected, split.raw_scope_sha256
    )
    return PreparedUSFinancialPin.from_split(split, sha256=digest, body=body)


def split_acquisition_status(
    store: CheckedObjectMetadataReader,
    *,
    session: date,
    raw_sha256: str,
    listing_bytes: bytes | None,
) -> SplitAcquisitionCheck:
    """Check retained coverage before choosing any new source request or conditional write."""
    # Only a new write attempt requires the target roster; existing coverage does not.
    listing_sha = sha256(listing_bytes).hexdigest() if listing_bytes is not None else None
    target = (session, raw_sha256, listing_sha)
    try:
        current = _current(store)
        if current is None:
            return SplitAcquisitionCheck("acquire", target)
        data, metadata = current
        wire = decode_wire(data)
    except R2Error as error:
        return SplitAcquisitionCheck("unavailable", target, r2_http_status=error.http_status)
    except OSError:
        return SplitAcquisitionCheck("unavailable", target)
    except (ValueError, LakePublishError, zstd.ZstdError):
        return SplitAcquisitionCheck("corrupt_current", target)
    status: CheckStatus = "acquire"
    if wire.session > session:
        status = "newer"
    elif wire.session == session and wire.raw_sha256 == raw_sha256:
        try:
            if _covers_split_window(wire):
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
        except R2Error as error:
            if not error.transport_uncertain or (before_write is not None and not before_write()):
                raise
            # The conditional PUT may already be committed. Read the current object once;
            # never send the write again or mistake another writer's bytes for this source.
            recovered = None
            try:
                recovered = _current(store, admitted_sha256=digest)
            except R2Error as read_error:
                if read_error.http_status in {401, 403, 429}:
                    raise
            except (OSError, LakePublishError, ValueError):
                pass
            if recovered is None or recovered[0] != data or recovered[1].etag == checked.prior_etag:
                raise
            saved = recovered[1]
    if not saved.etag or saved.metadata.get("sha256") != digest or saved.size != len(data):
        raise LakePublishError("invalid current US split write receipt")
    return "updated"


def read_current_us_technical(
    store: CheckedObjectMetadataReader,
    *,
    cutoff: datetime,
    previous_sha256: str | None = None,
    previous_financial_reference: str | None = None,
    previous_financial_cutoff: datetime | None = None,
    previous_history_boundaries_sha256: str | None = None,
    read_prior_admitted_history: Callable[[str | None], str | None] | None = None,
    use_prepared_financial: bool = False,
    open_archive: Callable[[], AbstractContextManager[CurrentSplitArchive | None]] = nullcontext,
) -> ReadyUSSplit | None:
    if cutoff.utcoffset() is None:
        raise ValueError("US source read needs an explicit aware cutoff")

    def replay(
        wire: SplitWire, digest: str, financial: USFinancialPublicationInput | None
    ) -> ReadyUSSplit | None:
        if (
            digest == previous_sha256
            and boundary_changed
            and previous_financial_cutoff is not None
            and (financial is None or financial.sec.cutoff < previous_financial_cutoff)
        ):
            return (
                None  # Keep the actual admitted finance until a non-regressing pair is available.
            )
        with open_archive() as history:
            prior_history = None
            if history is None or not history.known_before_cutoff:
                if (
                    digest == previous_sha256
                    and not boundary_changed
                    and read_prior_admitted_history is not None
                ):
                    prior_history = read_prior_admitted_history(boundary_digest)
                # A temporary absence must not replace a proved same-split long
                # history with a daily-only pair that would subsequently be retained.
                if history is None and prior_history is not None:
                    _LOG.warning("current US split archive unavailable; retain admitted US pair")
                    return None
                if history is not None and prior_history is None:
                    _LOG.warning("current US split archive cannot establish history by the cutoff")
                    return None
            ready = _replay_split(
                wire,
                digest,
                financial,
                read_archive=history.read if history is not None else None,
                history_boundaries=boundaries,
            )
            if prior_history is not None:
                # The mutable archive may have overwritten old marks or moved a
                # basis floor after this common freeze. A prior accepted exact
                # split and boundary can prove identical admitted operands, not
                # an arbitrary newer archive or a silent daily-only downgrade.
                admitted = ready.technical.admitted_history_sha256 if ready is not None else None
                if admitted != prior_history:
                    _LOG.warning("current US split archive cannot establish history by the cutoff")
                    return None
            return ready

    try:
        boundaries = read_history_boundaries(store, cutoff=cutoff)
        boundary_digest = boundaries[1] if boundaries else None
        if previous_history_boundaries_sha256 is not None and boundaries is None:
            return None  # Do not replace a generation with its formerly displaced history.
        boundary_changed = boundary_digest != previous_history_boundaries_sha256
        prepared = read_prepared_us_pair(store, cutoff=cutoff) if use_prepared_financial else None

        def replay_prepared() -> ReadyUSSplit | None:
            if prepared is None or (
                prepared[1] == previous_sha256
                and prepared[2].reference == previous_financial_reference
                and not boundary_changed
            ):
                return None  # Already admitted; no need to build the same 13k models again.
            return replay(*prepared)

        found = _current(store)
        if found is None:
            return replay_prepared()
        data, metadata = found
        digest = metadata.metadata["sha256"]
        if prepared is not None and digest == prepared[1]:
            return replay_prepared()
        same_split = digest == previous_sha256
        # No repeat of a large calculation unless another fixed input can change the selection.
        if (
            same_split
            and prepared is None
            and (not boundary_changed or previous_financial_reference is not None)
        ):
            return None
        wire = decode_wire(data)
        if wire.cutoff > cutoff:
            return replay_prepared()
        financial = None
        if prepared is not None:
            paired_wire, _, paired_finance = prepared
            if (paired_wire.session, paired_wire.cutoff) > (wire.session, wire.cutoff):
                return replay_prepared()
            # Same-close SEC evidence can accompany the latest prices if its actual
            # evaluation includes the new split's receipt. Join ticker/CIK per row.
            sec = paired_finance.sec
            if (sec.price_session, sec.price_close_at) == (
                wire.session,
                wire.raw_closed_at,
            ) and sec.cutoff >= wire.cutoff:
                financial = paired_finance
        if (
            same_split
            and not boundary_changed
            and (financial is None or financial.reference == previous_financial_reference)
        ):
            return None
        if same_split and previous_financial_reference is not None and financial is None:
            return None  # A new boundary alone does not discard the admitted same-day financials.
        return replay(wire, digest, financial)
    except (OSError, ValueError, LakePublishError, zstd.ZstdError):
        # Log no payload or credential; unavailable optional US evidence must not stop JP.
        _LOG.warning("current US split input could not be read or admitted")
        return None


def _replay_split(
    wire: SplitWire,
    digest: str,
    financial: USFinancialPublicationInput | None,
    *,
    read_archive: ReadUSSplitArchive | None = None,
    history_boundaries: tuple[HistoryBoundaries, str] | None = None,
) -> ReadyUSSplit | None:
    technical = replay_us_split_starter(
        source_from_wire(wire),
        raw_closed_at=wire.raw_closed_at,
        raw_expected=wire.raw_expected,
        read_archive=read_archive,
        history_boundaries=history_boundaries[0] if history_boundaries is not None else None,
    )
    if technical is None:
        return None
    return ReadyUSSplit(
        technical,
        digest,
        wire.raw_sha256,
        financial,
        us_industry=technical.industry_observation(split_sha256=digest),
        history_boundaries_sha256=history_boundaries[1] if history_boundaries is not None else None,
        history_boundaries_received_at=history_boundaries[0].received_at
        if history_boundaries
        else None,
    )

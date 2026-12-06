"""Optional US-built financial evidence for the existing Machine input freeze."""

from base64 import b64encode
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from hashlib import md5, sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal, Protocol, Self

from compression import zstd
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    matches_alpaca_preclose_listing,
    matches_alpaca_previous_listing,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    decode_current_listing_master,
)
from baibai_engine.machine_analysis.screening.us_financial_projection import (
    USFinancialPublicationInput,
)
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
    R2Error,
    RemoteObject,
)
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget
from baibai_jobs.integration.us_sec_financial_read import (
    incomplete_sec_replay_base,
    would_downgrade_sec_replay,
)
from baibai_jobs.integration.us_split_wire import WIRE_LIMIT as SPLIT_WIRE_LIMIT
from baibai_jobs.integration.us_split_wire import SplitWire, decode_wire, split_previous_session

CURRENT_PREPARED_US_FINANCIAL_KEY = "l2/us/sec-financial/v1/current.bin"
_FINANCIAL_WIRE_LIMIT = 12 * 1024 * 1024
_PREFIX_BYTES = 4
WIRE_LIMIT = _PREFIX_BYTES + _FINANCIAL_WIRE_LIMIT + SPLIT_WIRE_LIMIT
EXPANDED_LIMIT = 64 * 1024 * 1024
type _Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class _PreparedStore(ObjectStore, CheckedObjectMetadataReader, Protocol): ...


@dataclass(frozen=True, slots=True)
class PreparedUSFinancialPin:
    split_sha256: str
    raw_day_sha256: str
    raw_scope_sha256: str
    split_cutoff: datetime
    target: USSecDailyTarget
    body: bytes

    @classmethod
    def from_split(cls, split: SplitWire, *, sha256: str, body: bytes) -> Self:
        listing = decode_current_listing_master(split.listing.encode()).get("US")
        if listing is None:
            raise ValueError("prepared SEC input needs the exact US split listing")
        previous = split_previous_session(split)
        matches = (
            matches_alpaca_preclose_listing(
                listing, session=split.session, close_at=split.raw_closed_at
            )
            if previous is None
            else matches_alpaca_previous_listing(
                listing,
                session=split.session,
                previous_session=previous,
                close_at=split.raw_closed_at,
            )
        )
        if not matches:
            raise ValueError("prepared SEC input needs the exact US split listing")
        target = USSecDailyTarget(listing, split.raw_closed_at, previous_session=previous)
        return cls(
            sha256,
            split.raw_sha256,
            split.raw_scope_sha256,
            split.cutoff,
            target,
            body,
        )


class PreparedUSFinancial(BaseModel):
    """One derived, private handoff, not a published Runs record or another SEC original."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    v: Literal[1] = 1
    split_sha256: _Digest
    raw_day_sha256: _Digest
    raw_scope_sha256: _Digest
    split_cutoff: AwareDatetime
    prepared_at: AwareDatetime
    financial: USFinancialPublicationInput

    @model_validator(mode="after")
    def _same_observation(self) -> Self:
        sec = self.financial.sec
        if any(stamp.utcoffset() is None for stamp in (sec.cutoff, sec.price_close_at)):
            raise ValueError("prepared SEC clocks must have offsets")
        if (
            not self.financial.reference.strip()
            or sec.directory_sha256 is None
            or not sec.price_close_at <= self.split_cutoff <= sec.cutoff <= self.prepared_at
        ):
            raise ValueError("prepared SEC data must identify the frozen observation")
        return self

    def matches(self, pin: PreparedUSFinancialPin, *, cutoff: datetime) -> bool:
        sec = self.financial.sec
        return (
            self.split_sha256 == pin.split_sha256
            and self.raw_day_sha256 == pin.raw_day_sha256
            and self.raw_scope_sha256 == pin.raw_scope_sha256
            and sec.price_session == pin.target.price_session
            and sec.price_close_at == pin.target.price_close_at
            and sec.listing_sha256 == pin.target.listing_sha256
            and self.split_cutoff == pin.split_cutoff
            and self.prepared_at <= cutoff
        )


@dataclass(frozen=True, slots=True)
class PreparedUSFinancialPair:
    packet: PreparedUSFinancial
    split_body: bytes


def prepare_us_financial(
    pin: PreparedUSFinancialPin, financial: USFinancialPublicationInput, *, prepared_at: datetime
) -> PreparedUSFinancialPair:
    packet = PreparedUSFinancial(
        split_sha256=pin.split_sha256,
        raw_day_sha256=pin.raw_day_sha256,
        raw_scope_sha256=pin.raw_scope_sha256,
        split_cutoff=pin.split_cutoff,
        prepared_at=prepared_at,
        financial=financial,
    )
    if not packet.matches(pin, cutoff=prepared_at):
        raise ValueError("SEC publication input does not match the prepared US split")
    return PreparedUSFinancialPair(packet, pin.body)


def _encode(pair: PreparedUSFinancialPair) -> bytes:
    _check_split_bytes(pair)
    plain = pair.packet.model_dump_json().encode()
    if not 0 < len(plain) <= EXPANDED_LIMIT:
        raise ValueError("expanded prepared US financial data exceeds its limit")
    result = zstd.compress(plain, level=3)
    if not 0 < len(result) <= _FINANCIAL_WIRE_LIMIT:
        raise ValueError("compressed prepared US financial data exceeds its limit")
    return len(result).to_bytes(_PREFIX_BYTES, "big") + result + pair.split_body


def _check_split_bytes(pair: PreparedUSFinancialPair) -> None:
    if (
        not 0 < len(pair.split_body) <= SPLIT_WIRE_LIMIT
        or sha256(pair.split_body).hexdigest() != pair.packet.split_sha256
    ):
        raise ValueError("embedded US split does not match its admitted bytes")


def _decode(data: bytes) -> PreparedUSFinancialPair:
    if not _PREFIX_BYTES < len(data) <= WIRE_LIMIT:
        raise ValueError("invalid prepared US pair size")
    size = int.from_bytes(data[:_PREFIX_BYTES], "big")
    boundary = _PREFIX_BYTES + size
    if not 0 < size <= _FINANCIAL_WIRE_LIMIT or not 0 < len(data) - boundary <= SPLIT_WIRE_LIMIT:
        raise ValueError("invalid prepared US financial/split boundaries")
    decoder = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 23})
    plain = decoder.decompress(data[_PREFIX_BYTES:boundary], EXPANDED_LIMIT + 1)
    if not 0 < len(plain) <= EXPANDED_LIMIT or not decoder.eof or decoder.unused_data:
        raise ValueError("invalid bounded prepared US financial frame")
    packet = PreparedUSFinancial.model_validate_json(plain, strict=True)
    pair = PreparedUSFinancialPair(packet, data[boundary:])
    _check_split_bytes(pair)
    return pair


def _checked_current(store: CheckedObjectMetadataReader) -> tuple[bytes, RemoteObject] | None:
    if isinstance(store, Boto3R2Store):
        return store.get_checked_object(
            CURRENT_PREPARED_US_FINANCIAL_KEY, max_bytes=WIRE_LIMIT, single_attempt=True
        )
    return store.get_checked_object(CURRENT_PREPARED_US_FINANCIAL_KEY, max_bytes=WIRE_LIMIT)


def _current(
    store: CheckedObjectMetadataReader,
) -> tuple[PreparedUSFinancialPair, RemoteObject] | None:
    found = _checked_current(store)
    return (_decode(found[0]), found[1]) if found is not None else None


def _matches_receipt(receipt: RemoteObject, *, size: int, digest: str) -> bool:
    return bool(receipt.etag) and receipt.size == size and receipt.metadata.get("sha256") == digest


def read_prepared_us_pair(
    store: CheckedObjectMetadataReader,
    *,
    cutoff: datetime,
    previous_sha256: str | None = None,
    previous_financial_reference: str | None = None,
) -> tuple[SplitWire, str, USFinancialPublicationInput] | None:
    """Read one complete pair, independent of the next rolling split or SEC raw reads."""
    if cutoff.utcoffset() is None:
        raise ValueError("the Machine input freeze must have an offset")
    try:
        found = _current(store)
        if found is None:
            return None
        pair, _ = found
        packet = pair.packet
        if packet.prepared_at > cutoff or (
            packet.split_sha256 == previous_sha256
            and packet.financial.reference == previous_financial_reference
        ):
            return None
        wire = decode_wire(pair.split_body)
        pin = PreparedUSFinancialPin.from_split(
            wire, sha256=packet.split_sha256, body=pair.split_body
        )
        if not packet.matches(pin, cutoff=cutoff):
            return None
        return wire, packet.split_sha256, packet.financial
    except (OSError, ValueError, LakePublishError, zstd.ZstdError):
        return None  # R2OperationStopped is not optional evidence loss.


def save_prepared_us_financial(
    store: _PreparedStore, pair: PreparedUSFinancialPair, *, before_write: Callable[[], bool]
) -> Literal["updated", "partial", "unchanged", "older", "conflict", "cutoff"]:
    """Do not replace a newer sealed packet; a conflict never retries against a new base."""
    if not before_write():
        return "cutoff"
    packet = pair.packet
    reference = packet.financial.reference
    incomplete_base = incomplete_sec_replay_base(reference)
    previous = _current(store)
    if previous is not None:
        old = previous[0].packet
        if would_downgrade_sec_replay(incomplete_base, old.financial.reference) or (
            old.split_sha256 == packet.split_sha256 and reference == old.financial.reference
        ):
            return "unchanged"
        new_sec, old_sec = packet.financial.sec, old.financial.sec
        new_order = (new_sec.price_session, packet.split_cutoff, new_sec.cutoff)
        old_order = (old_sec.price_session, old.split_cutoff, old_sec.cutoff)
        if new_order <= old_order:
            return "older" if new_order < old_order else "conflict"
    data = _encode(pair)
    digest = sha256(data).hexdigest()
    previous_etag = previous[1].etag if previous is not None else None
    with TemporaryDirectory(prefix="prepared-us-financial-") as directory:
        path = Path(directory) / "current.json.zst"
        path.write_bytes(data)
        if not before_write():
            return "cutoff"
        put = (
            partial(store.put_file, single_attempt=True)
            if isinstance(store, Boto3R2Store)
            else store.put_file
        )
        try:
            result = put(
                CURRENT_PREPARED_US_FINANCIAL_KEY,
                path,
                sha256=digest,
                content_md5=b64encode(md5(data, usedforsecurity=False).digest()).decode(),
                content_type="application/octet-stream",
                if_match=previous_etag,
                if_none_match=previous is None,
            )
        except LakeCASConflict:
            return "conflict"
        except R2Error as error:
            if not error.transport_uncertain or not before_write():
                raise
            # A known transport failure can hide a committed PUT. Check the same
            # bounded snapshot that publication reads; never send another PUT.
            recovered = None
            with suppress(LakePublishError, OSError, KeyError, ValueError):
                recovered = _checked_current(store)
            if recovered is None:
                raise
            body, receipt = recovered
            if (
                body != data
                or receipt.etag == previous_etag
                or not _matches_receipt(receipt, size=len(data), digest=digest)
            ):
                raise
        else:
            if not _matches_receipt(result, size=len(data), digest=digest):
                raise LakePublishError("prepared US financial receipt differs from the candidate")
    return "partial" if incomplete_base is not None else "updated"

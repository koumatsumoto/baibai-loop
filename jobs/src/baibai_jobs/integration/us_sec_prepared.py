"""Optional US-built financial evidence for the existing Machine input freeze."""

from base64 import b64encode
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from hashlib import md5, sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal, Protocol, Self

from compression import zstd
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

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
    RemoteObject,
)
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget
from baibai_jobs.integration.us_split_wire import SplitWire

CURRENT_PREPARED_US_FINANCIAL_KEY = "l2/us/sec-financial/v1/current.json.zst"
WIRE_LIMIT = 12 * 1024 * 1024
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

    @classmethod
    def from_split(cls, split: SplitWire, *, sha256: str) -> Self:
        listing = decode_current_listing_master(split.listing.encode()).get("US")
        if listing is None or listing.slice.session != split.session:
            raise ValueError("prepared SEC input needs the exact US split listing")
        return cls(
            sha256,
            split.raw_sha256,
            split.raw_scope_sha256,
            split.cutoff,
            USSecDailyTarget(listing, split.raw_closed_at),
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
            and sec.price_session == pin.target.listing.slice.session
            and sec.price_close_at == pin.target.price_close_at
            and sec.listing_sha256 == pin.target.listing_sha256
            and self.split_cutoff == pin.split_cutoff
            and self.prepared_at <= cutoff
        )


def prepare_us_financial(
    pin: PreparedUSFinancialPin, financial: USFinancialPublicationInput, *, prepared_at: datetime
) -> PreparedUSFinancial:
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
    return packet


def _encode(packet: PreparedUSFinancial) -> bytes:
    plain = packet.model_dump_json().encode()
    if not 0 < len(plain) <= EXPANDED_LIMIT:
        raise ValueError("expanded prepared US financial data exceeds its limit")
    result = zstd.compress(plain, level=3)
    if not 0 < len(result) <= WIRE_LIMIT:
        raise ValueError("compressed prepared US financial data exceeds its limit")
    return result


def _decode(data: bytes) -> PreparedUSFinancial:
    if not 0 < len(data) <= WIRE_LIMIT:
        raise ValueError("invalid compressed prepared US financial size")
    decoder = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 23})
    plain = decoder.decompress(data, EXPANDED_LIMIT + 1)
    if not 0 < len(plain) <= EXPANDED_LIMIT or not decoder.eof or decoder.unused_data:
        raise ValueError("invalid bounded prepared US financial frame")
    return PreparedUSFinancial.model_validate_json(plain, strict=True)


def _current(store: CheckedObjectMetadataReader) -> tuple[PreparedUSFinancial, RemoteObject] | None:
    if isinstance(store, Boto3R2Store):
        found = store.get_checked_object(
            CURRENT_PREPARED_US_FINANCIAL_KEY, max_bytes=WIRE_LIMIT, single_attempt=True
        )
    else:
        found = store.get_checked_object(CURRENT_PREPARED_US_FINANCIAL_KEY, max_bytes=WIRE_LIMIT)
    return (_decode(found[0]), found[1]) if found is not None else None


def read_prepared_us_financial(
    store: CheckedObjectMetadataReader, pin: PreparedUSFinancialPin, *, cutoff: datetime
) -> USFinancialPublicationInput | None:
    """One bounded same-response GET; no issuer reads, and explicit R2 stops propagate."""
    if cutoff.utcoffset() is None:
        raise ValueError("the Machine input freeze must have an offset")
    try:
        found = _current(store)
    except (OSError, ValueError, LakePublishError, zstd.ZstdError):
        return None
    if found is None or not found[0].matches(pin, cutoff=cutoff):
        return None
    return found[0].financial  # Its earlier observation cutoff is deliberately unchanged.


def save_prepared_us_financial(
    store: _PreparedStore, packet: PreparedUSFinancial, *, before_write: Callable[[], bool]
) -> Literal["updated", "unchanged", "older", "conflict", "cutoff"]:
    """Do not replace a newer sealed packet; a conflict never retries against a new base."""
    if not before_write():
        return "cutoff"
    previous = _current(store)
    if previous is not None:
        old, _ = previous
        if old.split_sha256 == packet.split_sha256 and old.financial.reference == (
            packet.financial.reference
        ):
            return "unchanged"
        new_sec, old_sec = packet.financial.sec, old.financial.sec
        new_order = (new_sec.price_session, packet.split_cutoff, new_sec.cutoff)
        old_order = (old_sec.price_session, old.split_cutoff, old_sec.cutoff)
        if new_order <= old_order:
            return "older" if new_order < old_order else "conflict"
    data = _encode(packet)
    digest = sha256(data).hexdigest()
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
                content_type="application/zstd",
                if_match=previous[1].etag if previous is not None else None,
                if_none_match=previous is None,
            )
        except LakeCASConflict:
            return "conflict"
    if not result.etag or result.size != len(data) or result.metadata.get("sha256") != digest:
        raise LakePublishError("prepared US financial receipt differs from the candidate")
    return "updated"

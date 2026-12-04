"""Keep SEC originals and one resumable acquisition checkpoint in the private L1."""

import base64
import re
import tempfile
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import md5, sha256
from pathlib import Path
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID
from zoneinfo import ZoneInfo

from compression import zstd
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from baibai_engine.storage.json import canonical_json
from baibai_engine.storage.objects.json import read_private
from baibai_engine.storage.objects.r2 import (
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
    R2Error,
    RemoteObject,
    VerifiedObjectMetadataReader,
)

_PREFIX = "l1/sec/edgar/v1/"
SEC_INTAKE_CURRENT_KEY = _PREFIX + "current.json.zst"
SEC_ORIGINAL_OBJECT_PREFIX = _PREFIX + "objects/"
_MAX_CURRENT_BYTES = 16 * 1024 * 1024
_MAX_EXPANDED_BYTES = 64 * 1024 * 1024
_MAX_ORIGINAL_BYTES = 64 * 1024 * 1024
_DIGEST = r"^[0-9a-f]{64}$"
_NY = ZoneInfo("America/New_York")
_REPRESENTATION_HEADERS = {
    "content-type",
    "content-length",
    "content-encoding",
    "content-range",
    "transfer-encoding",
}

type _Sha256 = Annotated[str, Field(pattern=_DIGEST)]
type _Cik = Annotated[str, Field(min_length=10, max_length=10, pattern=r"^[0-9]*[1-9][0-9]*$")]
type _Accession = Annotated[str, Field(pattern=r"^[0-9]{10}-[0-9]{2}-[0-9]{6}$")]
type _SecUrl = Annotated[str, Field(pattern=r"^https://(www|data)\.sec\.gov/[^\s?#]+$")]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class SecRawReceipt(_Record):
    """The actual clock and identity of a provider-validated, complete original."""

    url: _SecUrl
    received_at: AwareDatetime
    status_code: Literal[200]
    body_sha256: _Sha256
    size: Annotated[int, Field(gt=0, le=_MAX_ORIGINAL_BYTES)]
    attempt_id: UUID | None = None
    receipt_id: str | None = None
    headers: tuple[tuple[str, str], ...] = ()

    @field_validator("headers")
    @classmethod
    def _representation_headers(
        cls, headers: tuple[tuple[str, str], ...]
    ) -> tuple[tuple[str, str], ...]:
        return tuple(pair for pair in headers if pair[0].lower() in _REPRESENTATION_HEADERS)


class SecPrecloseIdentity(_Record):
    listing_session: date
    listing_sha256: _Sha256
    directory: SecRawReceipt
    submissions: dict[_Cik, SecRawReceipt] = Field(default_factory=dict)

    def refs(self) -> Iterator[SecRawReceipt]:
        yield self.directory
        yield from self.submissions.values()


def _check_close(
    session: date, price_close_at: datetime, *, previous_session: date | None = None
) -> None:
    if price_close_at.utcoffset() is not None:
        priced = price_close_at.astimezone(_NY).date()
        if (previous_session is None and session == priced) or (
            previous_session is not None and previous_session < priced and session <= priced
        ):
            return
    raise ValueError("SEC identity needs the correct roster for the verified close")


def _newer_receipt(old: SecRawReceipt, incoming: SecRawReceipt) -> SecRawReceipt:
    if old.received_at == incoming.received_at and old.body_sha256 != incoming.body_sha256:
        raise ValueError("different SEC originals claim the same identity receipt time")
    return incoming if incoming.received_at > old.received_at else old


def _same_day_identity(
    old: SecPrecloseIdentity, incoming: SecPrecloseIdentity
) -> SecPrecloseIdentity:
    if old.listing_sha256 != incoming.listing_sha256:
        # New listing instance: old submissions cannot be carried across a different roster.
        return incoming if incoming.directory.received_at > old.directory.received_at else old
    submissions = dict(old.submissions)
    for cik, ref in incoming.submissions.items():
        prior = submissions.get(cik)
        submissions[cik] = ref if prior is None else _newer_receipt(prior, ref)
    return SecPrecloseIdentity(
        listing_session=old.listing_session,
        listing_sha256=old.listing_sha256,
        directory=_newer_receipt(old.directory, incoming.directory),
        submissions=submissions,
    )


class SecFilingReceipts(_Record):
    index: SecRawReceipt | None = None
    cover: SecRawReceipt | None = None
    acquisition: Literal["ready", "amendment_originals"] | None = None

    @model_validator(mode="after")
    def _completed_originals(self) -> Self:
        if self.acquisition is not None and (self.index is None or self.cover is None):
            raise ValueError("completed SEC acquisition needs both verified archive originals")
        return self


class SecIssuerReceipts(_Record):
    submissions: SecRawReceipt | None = None
    companyfacts: SecRawReceipt | None = None
    filings: dict[_Accession, SecFilingReceipts] = Field(default_factory=dict)


class SecIntakeCurrent(_Record):
    """One live checkpoint, with only the receipts used by the current acquisition."""

    scanned_through: date | None = None
    pending: tuple[tuple[_Cik, _Accession], ...] = ()
    last_daily_index: SecRawReceipt | None = None
    identity: SecPrecloseIdentity | None = None
    previous_identity: SecPrecloseIdentity | None = None
    # R prepares the next session while D may still retry with P. Nothing older is needed.
    settling_identity: SecPrecloseIdentity | None = None
    issuers: dict[_Cik, SecIssuerReceipts] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _ordered_identity(self) -> Self:
        if self.previous_identity is not None and (
            self.identity is None
            or self.previous_identity.listing_session >= self.identity.listing_session
        ):
            raise ValueError("previous SEC identity must be from an earlier listing session")
        if self.settling_identity is not None and (
            self.previous_identity is None
            or self.settling_identity.listing_session >= self.previous_identity.listing_session
        ):
            raise ValueError("settling SEC identity must precede the previous listing session")
        return self

    def identity_receipts(self) -> Iterator[SecPrecloseIdentity]:
        """At most three exact pins: latest, preceding, and the one still settling."""
        return (p for p in (self.identity, self.previous_identity, self.settling_identity) if p)

    def preclose_identity(
        self,
        *,
        listing_session: date,
        listing_sha256: str,
        price_close_at: datetime,
        previous_session: date | None = None,
    ) -> SecPrecloseIdentity | None:
        """Use only originals for the exact selected roster observed by D's close."""
        _check_close(listing_session, price_close_at, previous_session=previous_session)
        for proof in self.identity_receipts():
            if (proof.listing_session, proof.listing_sha256) != (
                listing_session,
                listing_sha256,
            ) or proof.directory.received_at > price_close_at:
                continue
            submissions = {
                cik: receipt
                for cik, receipt in proof.submissions.items()
                if receipt.received_at <= price_close_at
            }
            if len(submissions) == len(proof.submissions):
                return proof
            if submissions:
                return proof.model_copy(update={"submissions": submissions})
            return None
        return None

    def observed_identity(
        self, *, listing_session: date, listing_sha256: str, as_of: datetime
    ) -> SecPrecloseIdentity | None:
        """Locate genuine receipts for this exact roster at the caller's explicit cutoff."""
        if as_of.utcoffset() is None:
            raise ValueError("SEC identity needs an aware observation clock")
        for proof in self.identity_receipts():
            if (proof.listing_session, proof.listing_sha256) == (
                listing_session,
                listing_sha256,
            ) and all(ref.received_at <= as_of for ref in proof.refs()):
                return proof
        return None

    def with_observed_identity(self, proof: SecPrecloseIdentity, *, as_of: datetime) -> Self:
        """Retain at most the three distinct roster pins (R, D, P) for in-flight retries."""
        if as_of.utcoffset() is None or as_of.astimezone(_NY).date() != proof.listing_session:
            raise ValueError("SEC capture needs the actual NY roster date and observation clock")
        if any(ref.received_at > as_of for ref in proof.refs()):
            raise ValueError("SEC listing identity was received after the observation cutoff")
        old = self.identity
        if old is None:
            return self.model_copy(update={"identity": proof})
        if proof.listing_session < old.listing_session:
            return self  # An old retry cannot replace either of the already published pins.
        if proof.listing_session == old.listing_session:
            winner = _same_day_identity(old, proof)
            if any(ref.received_at > as_of for ref in winner.refs()):
                raise ValueError("SEC same-session identity proof exceeds the observation cutoff")
            return self if winner == old else self.model_copy(update={"identity": winner})
        return self.model_copy(
            update={
                "identity": proof,
                "previous_identity": old,
                "settling_identity": self.previous_identity,
            }
        )


@dataclass(frozen=True, slots=True)
class SavedSecIntakeCurrent:
    checkpoint: SecIntakeCurrent
    etag: str


class SecOriginalStore(ObjectStore, VerifiedObjectMetadataReader, Protocol):
    """Private store with digest-pinned, bounded reads."""


def _body_key(digest: str) -> str:
    if re.fullmatch(_DIGEST, digest) is None:
        raise ValueError("invalid SEC original SHA-256")
    return SEC_ORIGINAL_OBJECT_PREFIX + digest


def read_sec_original(
    store: VerifiedObjectMetadataReader, *, body_sha256: str, size: int | None = None
) -> bytes:
    """Reopen a fixed original even after the current checkpoint has advanced."""
    if size is not None and (type(size) is not int or not 0 < size <= _MAX_ORIGINAL_BYTES):
        raise ValueError("invalid SEC original size")
    found = store.get_verified_object(
        _body_key(body_sha256), sha256=body_sha256, max_bytes=size or _MAX_ORIGINAL_BYTES
    )
    if found is None or (size is not None and len(found[0]) != size):
        raise LakePublishError("SEC original is missing or has the wrong size")
    return found[0]


def _require_object(found: RemoteObject | None, digest: str, size: int) -> None:
    if (
        found is None
        or not found.etag
        or found.metadata.get("sha256") != digest
        or found.size != size
    ):
        raise LakePublishError("SEC original is missing or differs from its receipt")


def _put(
    store: ObjectStore,
    key: str,
    body: bytes,
    *,
    digest: str,
    content_type: str,
    previous_etag: str | None = None,
) -> RemoteObject:
    with tempfile.TemporaryDirectory(prefix="baibai-sec-") as directory:
        path = Path(directory) / "payload"
        path.write_bytes(body)
        return store.put_file(
            key,
            path,
            sha256=digest,
            content_md5=base64.b64encode(md5(body, usedforsecurity=False).digest()).decode(),
            content_type=content_type,
            if_match=previous_etag,
            if_none_match=previous_etag is None,
        )


def write_sec_original(store: SecOriginalStore, receipt: SecRawReceipt, body: bytes) -> None:
    """Install exact bytes once; another capture of the same body can reuse this key."""
    digest = receipt.body_sha256
    if type(body) is not bytes or len(body) != receipt.size or sha256(body).hexdigest() != digest:
        raise ValueError("SEC original bytes differ from the captured receipt")
    key = _body_key(digest)
    existing = store.head(key)
    if existing is not None:
        _require_object(existing, digest, receipt.size)
        return
    try:
        saved = _put(store, key, body, digest=digest, content_type="application/octet-stream")
    except LakeCASConflict:
        # A competing create may satisfy the same immutable digest; never replace it.
        read_sec_original(store, body_sha256=digest, size=receipt.size)
        return
    except R2Error as error:
        if error.transport_uncertain or error.http_status in {500, 502, 503, 504}:
            # The conditional create may have committed before its failed acknowledgement.
            with suppress(LakePublishError, OSError, KeyError, ValueError):
                if read_sec_original(store, body_sha256=digest, size=receipt.size) == body:
                    return
        raise
    _require_object(saved, digest, receipt.size)


def _receipts(checkpoint: SecIntakeCurrent) -> Iterator[SecRawReceipt]:
    if checkpoint.last_daily_index is not None:
        yield checkpoint.last_daily_index
    for proof in checkpoint.identity_receipts():
        yield from proof.refs()
    for issuer in checkpoint.issuers.values():
        if issuer.submissions is not None:
            yield issuer.submissions
        if issuer.companyfacts is not None:
            yield issuer.companyfacts
        for filing in issuer.filings.values():
            if filing.index is not None:
                yield filing.index
            if filing.cover is not None:
                yield filing.cover


def _body_sizes(checkpoint: SecIntakeCurrent) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for receipt in _receipts(checkpoint):
        if sizes.setdefault(receipt.body_sha256, receipt.size) != receipt.size:
            raise ValueError("SEC receipts disagree on the same original's size")
    return sizes


def read_sec_intake_current(store: ObjectStore) -> SavedSecIntakeCurrent | None:
    saved = read_private(store, SEC_INTAKE_CURRENT_KEY, max_bytes=_MAX_CURRENT_BYTES)
    if saved is None:
        return None
    dec = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 23})
    try:
        payload = dec.decompress(saved.payload, _MAX_EXPANDED_BYTES + 1)
    except zstd.ZstdError as error:
        raise LakePublishError("SEC intake checkpoint is not a zstd frame") from error
    if len(payload) > _MAX_EXPANDED_BYTES or not dec.eof or dec.unused_data:
        raise LakePublishError("SEC intake checkpoint is not a complete bounded frame")
    checkpoint = SecIntakeCurrent.model_validate_json(payload)
    _body_sizes(checkpoint)
    return SavedSecIntakeCurrent(checkpoint, saved.etag)


def _require_identity_progress(old: SecIntakeCurrent, new: SecIntakeCurrent) -> None:
    current = old.identity
    if current is None:
        return
    incoming = new.identity
    if incoming is None or incoming.listing_session < current.listing_session:
        raise ValueError("cannot move the current SEC listing identity backwards")
    if incoming.listing_session == current.listing_session:
        expected_previous = old.previous_identity
        expected_settling = old.settling_identity
        if incoming != _same_day_identity(current, incoming):
            raise ValueError("cannot replace a current SEC identity with older evidence")
    else:
        expected_previous = current
        expected_settling = old.previous_identity
    if (new.previous_identity, new.settling_identity) != (expected_previous, expected_settling):
        raise ValueError("cannot discard the previous eligible SEC identity proof")


def write_sec_intake_current(
    store: ObjectStore,
    checkpoint: SecIntakeCurrent,
    *,
    previous: SavedSecIntakeCurrent | None,
) -> SavedSecIntakeCurrent:
    """Advance the index date and remaining work together, only after saving new originals."""
    if previous is not None:
        if checkpoint == previous.checkpoint:
            return previous
        prior_day = previous.checkpoint.scanned_through
        if prior_day is not None and (
            checkpoint.scanned_through is None or checkpoint.scanned_through < prior_day
        ):
            raise ValueError("cannot move the SEC index cursor backwards")
        _require_identity_progress(previous.checkpoint, checkpoint)

    # No original checks are needed for a checkpoint that cannot be saved.
    plain = canonical_json(checkpoint.model_dump(mode="json", exclude_defaults=True))
    if len(plain) > _MAX_EXPANDED_BYTES:
        raise ValueError("SEC intake checkpoint exceeds its expanded size bound")
    payload = zstd.compress(plain, level=3)
    if len(payload) > _MAX_CURRENT_BYTES:
        raise ValueError("SEC intake checkpoint exceeds its compressed size bound")
    retained = _body_sizes(previous.checkpoint) if previous is not None else {}
    for digest, size in _body_sizes(checkpoint).items():
        if digest not in retained:
            _require_object(store.head(_body_key(digest)), digest, size)
        elif retained[digest] != size:
            raise ValueError("SEC receipts disagree on the same original's size")

    digest = sha256(payload).hexdigest()
    previous_etag = previous.etag if previous is not None else None
    try:
        saved = _put(
            store,
            SEC_INTAKE_CURRENT_KEY,
            payload,
            digest=digest,
            content_type="application/zstd",
            previous_etag=previous_etag,
        )
    except R2Error as error:
        if error.transport_uncertain:
            # The conditional write may have committed. Never send it again.
            with suppress(LakePublishError, OSError, KeyError, ValueError):
                current = read_private(store, SEC_INTAKE_CURRENT_KEY, max_bytes=_MAX_CURRENT_BYTES)
                if (
                    current is not None
                    and current.payload == payload
                    and current.etag != previous_etag
                ):
                    return SavedSecIntakeCurrent(checkpoint, current.etag)
        raise
    if not saved.etag or saved.size != len(payload) or saved.metadata.get("sha256") != digest:
        raise LakePublishError("SEC intake checkpoint write is unconfirmed")
    return SavedSecIntakeCurrent(checkpoint, saved.etag)

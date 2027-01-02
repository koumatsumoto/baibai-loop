"""Keep SEC originals and one resumable acquisition checkpoint in the private L1."""

import base64
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import md5, sha256
from pathlib import Path
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID
from zoneinfo import ZoneInfo

from compression import zstd
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from baibai_engine.data_collection.provider_contracts import SEC_ORIGINAL_MAX_BYTES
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
    size: Annotated[int, Field(gt=0, le=SEC_ORIGINAL_MAX_BYTES)]
    attempt_id: UUID | None = None
    receipt_id: str | None = None
    headers: tuple[tuple[str, str], ...] = ()

    @field_validator("headers")
    @classmethod
    def _representation_headers(
        cls, headers: tuple[tuple[str, str], ...]
    ) -> tuple[tuple[str, str], ...]:
        return tuple(pair for pair in headers if pair[0].lower() in _REPRESENTATION_HEADERS)


class SecCurrentIdentity(_Record):
    listing_session: date
    listing_sha256: _Sha256
    directory: SecRawReceipt
    submissions: dict[_Cik, SecRawReceipt] = Field(default_factory=dict)

    def refs(self) -> Iterator[SecRawReceipt]:
        yield self.directory
        yield from self.submissions.values()


def _newer_receipt(old: SecRawReceipt, incoming: SecRawReceipt) -> SecRawReceipt:
    if old.received_at == incoming.received_at and old.body_sha256 != incoming.body_sha256:
        raise ValueError("different SEC originals claim the same identity receipt time")
    return incoming if incoming.received_at > old.received_at else old


def _same_day_identity(old: SecCurrentIdentity, incoming: SecCurrentIdentity) -> SecCurrentIdentity:
    if old.listing_sha256 != incoming.listing_sha256:
        # New listing instance: old submissions cannot be carried across a different roster.
        return incoming if incoming.directory.received_at > old.directory.received_at else old
    submissions = dict(old.submissions)
    for cik, ref in incoming.submissions.items():
        prior = submissions.get(cik)
        submissions[cik] = ref if prior is None else _newer_receipt(prior, ref)
    return SecCurrentIdentity(
        listing_session=old.listing_session,
        listing_sha256=old.listing_sha256,
        directory=_newer_receipt(old.directory, incoming.directory),
        submissions=submissions,
    )


class SecYearEndReleaseReceipts(_Record):
    """The SEC index and exactly one captured Exhibit 99.1 under an annual filing."""

    index: SecRawReceipt
    exhibit: SecRawReceipt


class SecFilingReceipts(_Record):
    index: SecRawReceipt | None = None
    cover: SecRawReceipt | None = None
    year_end_release: SecYearEndReleaseReceipts | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    acquisition: Literal["ready", "amendment_originals"] | None = None

    @model_validator(mode="after")
    def _completed_originals(self) -> Self:
        if self.acquisition is not None and (self.index is None or self.cover is None):
            raise ValueError("completed SEC acquisition needs both verified archive originals")
        if self.year_end_release is not None and self.acquisition != "ready":
            raise ValueError("SEC release evidence requires a completed annual filing")
        return self


class SecIssuerReceipts(_Record):
    submissions: SecRawReceipt | None = None
    companyfacts: SecRawReceipt | None = None
    filings: dict[_Accession, SecFilingReceipts] = Field(default_factory=dict)


class SecIntakeCurrent(_Record):
    """One live checkpoint, with only the receipts used by the current acquisition."""

    # Unowned JSON fields do not belong to the current checkpoint projection.
    # The typed originals and active cursor still use strict field validation.
    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)

    scanned_through: date | None = None
    pending: tuple[tuple[_Cik, _Accession], ...] = ()
    last_daily_index: SecRawReceipt | None = None
    identity: SecCurrentIdentity | None = None
    issuers: dict[_Cik, SecIssuerReceipts] = Field(default_factory=dict)

    def with_observed_identity(self, proof: SecCurrentIdentity, *, as_of: datetime) -> Self:
        """Advance the one current SEC observation without discarding issuer work."""
        if as_of.utcoffset() is None or proof.listing_session > as_of.astimezone(_NY).date():
            raise ValueError("SEC capture needs an actual NY roster date at or before observation")
        if any(ref.received_at > as_of for ref in proof.refs()):
            raise ValueError("SEC listing identity was received after the observation cutoff")
        old = self.identity
        if old is None:
            return self.model_copy(update={"identity": proof})
        if proof.listing_session < old.listing_session:
            return self  # An older observation cannot replace the current source.
        if proof.listing_session == old.listing_session:
            winner = _same_day_identity(old, proof)
            if any(ref.received_at > as_of for ref in winner.refs()):
                raise ValueError("SEC same-session identity proof exceeds the observation cutoff")
            return self if winner == old else self.model_copy(update={"identity": winner})
        return self.model_copy(update={"identity": proof})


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
    if size is not None and (type(size) is not int or not 0 < size <= SEC_ORIGINAL_MAX_BYTES):
        raise ValueError("invalid SEC original size")
    found = store.get_verified_object(
        _body_key(body_sha256), sha256=body_sha256, max_bytes=size or SEC_ORIGINAL_MAX_BYTES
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
            try:
                if read_sec_original(store, body_sha256=digest, size=receipt.size) == body:
                    return
            except R2Error as read_error:
                # Report the explicit refusal so the owner stops further storage operations.
                if read_error.http_status in {401, 403, 429}:
                    raise
            except (LakePublishError, OSError, KeyError, ValueError):
                pass
        raise
    _require_object(saved, digest, receipt.size)


def _receipts(checkpoint: SecIntakeCurrent) -> Iterator[SecRawReceipt]:
    if checkpoint.last_daily_index is not None:
        yield checkpoint.last_daily_index
    if checkpoint.identity is not None:
        yield from checkpoint.identity.refs()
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
            if filing.year_end_release is not None:
                yield filing.year_end_release.index
                yield filing.year_end_release.exhibit


def _body_sizes(checkpoint: SecIntakeCurrent) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for receipt in _receipts(checkpoint):
        if sizes.setdefault(receipt.body_sha256, receipt.size) != receipt.size:
            raise ValueError("SEC receipts disagree on the same original's size")
    return sizes


def _decode_intake_checkpoint(body: bytes) -> SecIntakeCurrent:
    dec = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 23})
    try:
        payload = dec.decompress(body, _MAX_EXPANDED_BYTES + 1)
    except zstd.ZstdError as error:
        raise LakePublishError("SEC intake checkpoint is not a zstd frame") from error
    if len(payload) > _MAX_EXPANDED_BYTES or not dec.eof or dec.unused_data:
        raise LakePublishError("SEC intake checkpoint is not a complete bounded frame")
    checkpoint = SecIntakeCurrent.model_validate_json(payload)
    _body_sizes(checkpoint)
    return checkpoint


def read_sec_intake_current(store: ObjectStore) -> SavedSecIntakeCurrent | None:
    saved = read_private(store, SEC_INTAKE_CURRENT_KEY, max_bytes=_MAX_CURRENT_BYTES)
    if saved is None:
        return None
    return SavedSecIntakeCurrent(_decode_intake_checkpoint(saved.payload), saved.etag)


def _read_local_sec_bytes(
    root: Path,
    key: str,
    *,
    digest: str,
    max_bytes: int,
    exact_size: int | None = None,
) -> bytes:
    # Local reads use an independently fixed digest, not synthesized S3 metadata.
    if re.fullmatch(_DIGEST, digest) is None:
        raise ValueError("invalid local SEC object SHA-256")
    try:
        root = root.resolve()
        path = (root / key).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise LakePublishError("local SEC object is unavailable")
        with path.open("rb") as stream:
            body = stream.read(max_bytes + 1)
    except OSError as error:
        raise LakePublishError("local SEC object is unavailable") from error
    if (
        not 0 < len(body) <= max_bytes
        or (exact_size is not None and len(body) != exact_size)
        or sha256(body).hexdigest() != digest
    ):
        raise LakePublishError("local SEC object failed integrity")
    return body


def read_local_sec_intake(root: Path, *, checkpoint_sha256: str) -> SecIntakeCurrent:
    """Read the independently fixed bytes of one retained SEC intake checkpoint."""
    return _decode_intake_checkpoint(
        _read_local_sec_bytes(
            root,
            SEC_INTAKE_CURRENT_KEY,
            digest=checkpoint_sha256,
            max_bytes=_MAX_CURRENT_BYTES,
        )
    )


def read_local_sec_original(root: Path, receipt: SecRawReceipt) -> bytes:
    return _read_local_sec_bytes(
        root,
        _body_key(receipt.body_sha256),
        digest=receipt.body_sha256,
        max_bytes=receipt.size,
        exact_size=receipt.size,
    )


def _require_identity_progress(old: SecIntakeCurrent, new: SecIntakeCurrent) -> None:
    current = old.identity
    if current is None:
        return
    incoming = new.identity
    if incoming is None or incoming.listing_session < current.listing_session:
        raise ValueError("cannot move the current SEC listing identity backwards")
    if incoming.listing_session == current.listing_session and incoming != _same_day_identity(
        current, incoming
    ):
        raise ValueError("cannot replace a current SEC identity with older evidence")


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
            try:
                current = read_private(store, SEC_INTAKE_CURRENT_KEY, max_bytes=_MAX_CURRENT_BYTES)
            except R2Error as read_error:
                if read_error.http_status in {401, 403, 429}:
                    raise
            except (LakePublishError, OSError, KeyError, ValueError):
                pass
            else:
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

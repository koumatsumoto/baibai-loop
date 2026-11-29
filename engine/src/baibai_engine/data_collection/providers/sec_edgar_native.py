"""Keep SEC originals and one resumable acquisition checkpoint in the private L1."""

import base64
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from hashlib import md5, sha256
from pathlib import Path
from typing import Annotated, Literal, Protocol
from uuid import UUID

from compression import zstd
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from baibai_engine.storage.json import canonical_json
from baibai_engine.storage.objects.json import read_private
from baibai_engine.storage.objects.r2 import (
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
    RemoteObject,
    VerifiedObjectMetadataReader,
)

_PREFIX = "l1/sec/edgar/v1/"
SEC_INTAKE_CURRENT_KEY = _PREFIX + "current.json.zst"
_MAX_CURRENT_BYTES = 16 * 1024 * 1024
_MAX_EXPANDED_BYTES = 64 * 1024 * 1024
_MAX_ORIGINAL_BYTES = 64 * 1024 * 1024
_DIGEST = r"^[0-9a-f]{64}$"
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


class SecFilingReceipts(_Record):
    index: SecRawReceipt | None = None
    cover: SecRawReceipt | None = None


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
    issuers: dict[_Cik, SecIssuerReceipts] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SavedSecIntakeCurrent:
    checkpoint: SecIntakeCurrent
    etag: str


class SecOriginalStore(ObjectStore, VerifiedObjectMetadataReader, Protocol):
    """Private store with digest-pinned, bounded reads."""


def _body_key(digest: str) -> str:
    if re.fullmatch(_DIGEST, digest) is None:
        raise ValueError("invalid SEC original SHA-256")
    return _PREFIX + "objects/" + digest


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
    _require_object(saved, digest, receipt.size)


def _receipts(checkpoint: SecIntakeCurrent) -> Iterator[SecRawReceipt]:
    if checkpoint.last_daily_index is not None:
        yield checkpoint.last_daily_index
    if checkpoint.identity is not None:
        yield checkpoint.identity.directory
        yield from checkpoint.identity.submissions.values()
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


def write_sec_intake_current(
    store: ObjectStore,
    checkpoint: SecIntakeCurrent,
    *,
    previous: SavedSecIntakeCurrent | None,
) -> SavedSecIntakeCurrent:
    """Advance the index date and remaining work together, only after saving new originals."""
    retained: dict[str, int] = {}
    if previous is not None:
        if checkpoint == previous.checkpoint:
            return previous
        prior_day = previous.checkpoint.scanned_through
        if prior_day is not None and (
            checkpoint.scanned_through is None or checkpoint.scanned_through < prior_day
        ):
            raise ValueError("cannot move the SEC index cursor backwards")
        retained = _body_sizes(previous.checkpoint)

    for digest, size in _body_sizes(checkpoint).items():
        if digest not in retained:
            _require_object(store.head(_body_key(digest)), digest, size)
        elif retained[digest] != size:
            raise ValueError("SEC receipts disagree on the same original's size")

    plain = canonical_json(checkpoint.model_dump(mode="json", exclude_defaults=True))
    if len(plain) > _MAX_EXPANDED_BYTES:
        raise ValueError("SEC intake checkpoint exceeds its expanded size bound")
    payload = zstd.compress(plain, level=3)
    if len(payload) > _MAX_CURRENT_BYTES:
        raise ValueError("SEC intake checkpoint exceeds its compressed size bound")
    digest = sha256(payload).hexdigest()
    saved = _put(
        store,
        SEC_INTAKE_CURRENT_KEY,
        payload,
        digest=digest,
        content_type="application/zstd",
        previous_etag=previous.etag if previous is not None else None,
    )
    if not saved.etag or saved.size != len(payload) or saved.metadata.get("sha256") != digest:
        raise LakePublishError("SEC intake checkpoint write is unconfirmed")
    return SavedSecIntakeCurrent(checkpoint, saved.etag)

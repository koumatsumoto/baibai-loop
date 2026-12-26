"""Ephemeral exact row identity for an already verified immutable L1 load."""

from __future__ import annotations

import hashlib
import marshal
from collections.abc import Callable, Iterable, Sequence
from datetime import date
from pathlib import Path
from typing import Annotated, cast

from pydantic import BaseModel, ConfigDict, Field

from baibai_engine.storage.filesystem import write_bytes_atomic

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


def update_row_digest(row: Sequence[object], update: Callable[[bytes], object]) -> None:
    # Frame binary values separately: a tuple is not a SQLite scalar value.
    framed = tuple(
        (len(v),) if isinstance(v, bytes) else cast(str | int | float | None, v) for v in row
    )
    update(marshal.dumps(framed, 2))
    for value in row:
        if isinstance(value, bytes):
            update(value)


class RowSetDigest:
    """Exact content and multiplicity, independent of immutable object layout/order.

    Hold fixed-sized digests, never source bodies or a second Parquet object.
    """

    def __init__(self) -> None:
        self._rows: list[bytes] = []
        # Only the verified hydrate can establish an appendable boundary layout.
        self.last_partition_daily = False

    def add(self, rows: Iterable[Sequence[object]]) -> None:
        for row in rows:
            digest = hashlib.sha256()
            update_row_digest(row, digest.update)
            self._rows.append(digest.digest())

    def result(self) -> tuple[int, str]:
        digest = hashlib.sha256()
        for row in sorted(self._rows):
            digest.update(row)
        return len(self._rows), digest.hexdigest()


class RetainedRowsProof(BaseModel):
    """One local load observation, not an authority independent of the fixed release."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    release_sha256: Digest
    dataset_manifest_sha256: Digest
    dataset: str
    rows: Annotated[int, Field(gt=0)]
    row_sha256: Digest
    observed_as_of: date
    last_partition_daily: bool


def proof_path(mirror: Path, release_sha256: str) -> Path:
    # Called only with an identity from a fixed release. Staging owns its lifetime.
    return mirror / "lake" / "staging" / f"row-proof-{release_sha256}.json"


def save_proof(mirror: Path, proof: RetainedRowsProof) -> None:
    write_bytes_atomic(proof_path(mirror, proof.release_sha256), proof.model_dump_json().encode())


def take_proof(mirror: Path, release_sha256: str) -> RetainedRowsProof | None:
    path = proof_path(mirror, release_sha256)
    try:
        payload = path.read_bytes()
        path.unlink()
        return RetainedRowsProof.model_validate_json(payload)
    except (OSError, ValueError):
        return None

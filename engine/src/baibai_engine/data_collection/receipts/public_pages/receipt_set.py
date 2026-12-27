"""Body-free membership and strict selected public-page original reads."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple, cast

from baibai_engine.data_collection.receipts.public_pages.models import EquityWebSourceResponse
from baibai_engine.data_collection.receipts.public_pages.receipts import (
    EquityWebReceiptError,
    _uuid_text,
    response_digest,
    response_from_snapshot_row,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as HEADER,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW,
)
from baibai_engine.storage.snapshots.duck import LakeSession
from baibai_engine.storage.snapshots.models import (
    DatasetManifest,
    LakeObject,
    PartitionManifest,
    parquet_source_kind,
)
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource, open_lake
from baibai_engine.storage.snapshots.reader import (
    FixedRelease,
    accepted_dataset,
    iter_partition_rows,
    resolve_release,
    verify_object,
)
from baibai_engine.storage.snapshots.retained_rows import (
    RetainedRowsProof,
    RowSetDigest,
    proof_path,
)
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    read_lake_store_origin_from_connection,
)

_NAMES = ", ".join(column.name for column in HEADER.columns)
_TABLE = HEADER.sqlite_table
_INSERT = f"INSERT INTO {_TABLE} ({_NAMES}) VALUES ({','.join('?' for _ in HEADER.columns)})"  # nosec B608


class ReceiptHeader(NamedTuple):
    receipt_id: str
    attempt_id: str
    source: str
    requested_ticker: str
    role: str
    parent_receipt_id: str | None
    requested_url: str
    received_at_utc: str
    received_on: str
    selected_encoding: str
    response_digest: str
    body_sha256: str
    object_key: str

    @classmethod
    def from_response_row(
        cls, row: Sequence[object], original: EquityWebSourceResponse, object_key: str
    ) -> ReceiptHeader:
        # Preserve the physical timestamp text as well as the canonical receipt
        # digest (ACKs use the latter, not the Parquet gzip encoding).
        return cls(
            original.receipt_id,
            original.attempt_id,
            original.source,
            original.requested_ticker,
            original.role,
            original.parent_receipt_id,
            original.requested_url,
            cast(str, row[7]),
            cast(str, row[8]),
            original.selected_encoding,
            response_digest(original),
            hashlib.sha256(original.body).hexdigest(),
            object_key,
        )


def require_receipt_origin(connection: sqlite3.Connection, release: FixedRelease) -> None:
    if read_lake_store_origin_from_connection(connection) != LakeStoreOrigin(
        release.release_id, release.manifest_sha256
    ):
        raise EquityWebReceiptError("receipt headers do not belong to the fixed Market release")


def receipt_objects(
    manifest: DatasetManifest | None,
) -> dict[str, tuple[PartitionManifest, LakeObject]]:
    return (
        {}
        if manifest is None
        else {obj.key: (part, obj) for part in manifest.partitions for obj in part.objects}
    )


def fixed_receipt_set(release: FixedRelease) -> DatasetManifest | None:
    """An actual native pair or no original set at all; never a half-cutover."""
    raw = release.dataset_manifests.get(RAW.name)
    header = release.dataset_manifests.get(HEADER.name)
    if raw is None and header is None:
        return None
    if raw is None or header is None or raw.receipt_object_set_source() is None:
        raise EquityWebReceiptError("fixed Market does not have the native receipt/header pair")
    accepted_dataset(release, RAW)
    accepted_dataset(release, HEADER)
    return raw


def require_receipt_membership(connection: sqlite3.Connection, raw: DatasetManifest) -> None:
    """Check the finite metadata membership, not an all-body readback."""
    objects = receipt_objects(raw)
    rows = connection.execute(
        f"SELECT object_key,count(*),min(receipt_id),max(receipt_id),"  # nosec B608
        f"min(received_on),max(received_on) FROM {_TABLE} GROUP BY object_key"
    )
    seen: set[str] = set()
    for key, count, minimum, maximum, start, end in rows:
        if key not in objects:
            raise EquityWebReceiptError("receipt header points outside the fixed original set")
        part, obj = objects[key]
        prefix = f"{int(part.values['year']):04}-{int(part.values['month']):02d}-"
        if (
            count != obj.rows
            or (minimum,) != obj.min_key
            or (maximum,) != obj.max_key
            or not start.startswith(prefix)
            or not end.startswith(prefix)
        ):
            raise EquityWebReceiptError(
                "receipt header membership differs from the original object"
            )
        seen.add(key)
    if seen != objects.keys():
        raise EquityWebReceiptError("receipt header membership omits an original object")
    invalid_parent = connection.execute(
        f"SELECT 1 FROM {_TABLE} child LEFT JOIN {_TABLE} parent "  # nosec B608
        "ON child.parent_receipt_id=parent.receipt_id WHERE child.role='iframe' "
        "AND (parent.receipt_id IS NULL OR parent.role!='page' "
        "OR parent.attempt_id!=child.attempt_id OR parent.source!=child.source "
        "OR parent.requested_ticker!=child.requested_ticker) LIMIT 1"
    ).fetchone()
    if invalid_parent is not None:
        raise EquityWebReceiptError("iframe parent must be the same attempt's page")


def insert_receipt_header(connection: sqlite3.Connection, header: ReceiptHeader) -> None:
    """Retain one original-derived header in the caller's transaction."""
    connection.execute(_INSERT, header)


def receipt_header_identity(connection: sqlite3.Connection) -> tuple[int, str]:
    identity = RowSetDigest()
    identity.add(connection.execute(f"SELECT {_NAMES} FROM {_TABLE}"))  # nosec B608
    return identity.result()


def require_fixed_header_proof(reader: FixedReceiptReader, proof: RetainedRowsProof | None) -> None:
    fixed = reader.release
    if reader.raw is None:
        if proof is not None or receipt_header_identity(reader.connection)[0] != 0:
            raise EquityWebReceiptError("empty fixed receipt set cannot have hydrated headers")
        return
    header = fixed.dataset_manifest(HEADER.name)
    if (
        proof is None
        or proof.release_sha256 != fixed.manifest_sha256
        or proof.dataset_manifest_sha256 != fixed.dataset_manifest_sha256[HEADER.name]
        or proof.dataset != HEADER.name
        or proof.rows != header.totals.rows
        or proof.observed_as_of != header.data_as_of
        or receipt_header_identity(reader.connection) != (proof.rows, proof.row_sha256)
    ):
        raise EquityWebReceiptError("receipt headers differ from the verified fixed hydration")


def iter_receipt_object_rows(
    session: LakeSession,
    cache: LakeObjectCache,
    part: PartitionManifest,
    obj: LakeObject,
    *,
    require_local: bool = False,
) -> Iterator[tuple[object, ...]]:
    path = cache.materialize_local(obj) if require_local else cache.materialize(obj)
    verify_object(path, RAW, obj, source_kind=parquet_source_kind(part.sources))
    for batch in iter_partition_rows(session, dataset=RAW, paths=(path,)):
        yield from batch


def iter_selected_originals(
    session: LakeSession,
    cache: LakeObjectCache,
    *,
    objects: Mapping[str, tuple[PartitionManifest, LakeObject]],
    headers: Mapping[str, ReceiptHeader],
    local_originals: frozenset[str] = frozenset(),
) -> Iterator[EquityWebSourceResponse]:
    """Read exact original groups from a caller-verified header projection."""
    groups: dict[str, dict[str, ReceiptHeader]] = {}
    for receipt_id, header in headers.items():
        if receipt_id != header.receipt_id or header.object_key not in objects:
            raise EquityWebReceiptError("selected receipt points outside the fixed original set")
        groups.setdefault(header.object_key, {})[receipt_id] = header
    found: set[str] = set()
    for key, wanted in groups.items():
        part, obj = objects[key]
        for row in iter_receipt_object_rows(
            session, cache, part, obj, require_local=key in local_originals
        ):
            receipt_id = cast(str, row[0])
            if receipt_id not in wanted:
                continue
            original = response_from_snapshot_row(row)
            if (
                receipt_id in found
                or ReceiptHeader.from_response_row(row, original, key) != wanted[receipt_id]
            ):
                raise EquityWebReceiptError("selected receipt differs from its fixed header")
            found.add(receipt_id)
            yield original
    if found != headers.keys():
        raise EquityWebReceiptError("selected receipt is missing from its original object")


class SelectedReceiptReader:
    """Read selected bodies from one caller-verified original set and header view."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        session: LakeSession,
        cache: LakeObjectCache,
        raw: DatasetManifest | None,
        local_originals: frozenset[str] = frozenset(),
        retained_originals: frozenset[str] = frozenset(),
    ) -> None:
        if raw is not None and raw.receipt_object_set_source() is None:
            raise EquityWebReceiptError("selected receipt reader requires a native object set")
        if raw is None and receipt_header_identity(connection)[0] != 0:
            raise EquityWebReceiptError("empty receipt set cannot carry original headers")
        self.connection = connection
        self.session = session
        self.cache = cache
        self.raw = raw
        self.objects = receipt_objects(raw)
        self.local_originals = local_originals
        self.retained_originals = retained_originals
        if (local_originals | retained_originals) - self.objects.keys() or (
            local_originals & retained_originals
        ):
            raise EquityWebReceiptError("prepared original membership differs from the exact set")

    def header(self, receipt_id: str) -> ReceiptHeader | None:
        _uuid_text(receipt_id, "receipt_id")
        # SQL identifiers are fixed by HEADER; the requested UUID is bound.
        row = self.connection.execute(
            f"SELECT {_NAMES} FROM {_TABLE} WHERE receipt_id=?",  # nosec B608
            (receipt_id,),
        ).fetchone()
        return None if row is None else ReceiptHeader(*row)

    def iter_read(self, receipt_ids: Sequence[str]) -> Iterator[EquityWebSourceResponse]:
        """Visit each selected object once, yielding only exact originals.

        The caller must exhaust this stream to prove every selected ID. The
        object-group order lets model generation retain only parsed values.
        """
        if not isinstance(cast(object, receipt_ids), Sequence) or isinstance(
            cast(object, receipt_ids), (str, bytes)
        ):
            raise EquityWebReceiptError("receipt IDs must be a sequence")
        for receipt_id in receipt_ids:
            _uuid_text(receipt_id, "receipt_id")
        headers: dict[str, ReceiptHeader] = {}
        for receipt_id in dict.fromkeys(receipt_ids):
            header = self.header(receipt_id)
            if header is None:
                raise EquityWebReceiptError("selected receipt is not retained")
            headers[receipt_id] = header
        yield from iter_selected_originals(
            self.session,
            self.cache,
            objects=self.objects,
            headers=headers,
            local_originals=self.local_originals,
        )

    def read(self, receipt_ids: Sequence[str]) -> tuple[EquityWebSourceResponse, ...]:
        """Bounded explicit read, retaining the caller's ID order and multiplicity."""
        found = {original.receipt_id: original for original in self.iter_read(receipt_ids)}
        return tuple(found[receipt_id] for receipt_id in receipt_ids)


class FixedReceiptReader(SelectedReceiptReader):
    """Resolve selected original bodies by their fixed receipt header locators."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        session: LakeSession,
        cache: LakeObjectCache,
        release: FixedRelease,
    ) -> None:
        require_receipt_origin(connection, release)
        self.release = release
        super().__init__(connection, session=session, cache=cache, raw=fixed_receipt_set(release))


@contextmanager
def open_fixed_receipt_reader(
    connection: sqlite3.Connection, *, mirror: Path | None, bucket: str | None
) -> Iterator[FixedReceiptReader]:
    """Use the caller's fixed, fully hydrated header view for explicit original reads.

    The proof and release graph are the ones retained by hydration. The current
    pointer is irrelevant. Read-only evidence and targeted L2 repair do not
    consume this proof, since neither changes the header membership.
    """
    if not connection.in_transaction:
        raise EquityWebReceiptError("fixed receipt lookup requires a transaction")
    if mirror is None:
        raise EquityWebReceiptError("native receipt lookup requires the hydrated --mirror")
    origin = read_lake_store_origin_from_connection(connection)
    if origin is None:
        raise EquityWebReceiptError("native receipt lookup requires a fixed Market origin")
    fixed = resolve_release(
        LocalMirrorSource(mirror), origin.release_id, manifest_sha256=origin.release_manifest_sha256
    )
    with open_lake(mirror=mirror, bucket=bucket) as (session, cache):
        reader = FixedReceiptReader(connection, session=session, cache=cache, release=fixed)
        proof = None
        if reader.raw is not None:
            try:
                proof = RetainedRowsProof.model_validate_json(
                    proof_path(mirror, fixed.manifest_sha256).read_bytes()
                )
            except (OSError, ValueError):
                raise EquityWebReceiptError(
                    "native receipt lookup requires the fixed header proof"
                ) from None
        require_fixed_header_proof(reader, proof)
        yield reader

"""Compose the existing immutable Lake writer for public-page receipt membership.

The receipt owner validates the physical originals and body-free rows. This
module composes a private working transaction and existing graph writer; it
never activates a pointer or creates a second original store.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from baibai_engine.data_collection.receipts.public_pages.contract import (
    EQUITY_WEB_SOURCE_RESPONSES_DDL,
)
from baibai_engine.data_collection.receipts.public_pages.models import EquityWebSourceResponse
from baibai_engine.data_collection.receipts.public_pages.receipt_set import (
    FixedReceiptReader,
    ReceiptHeader,
    SelectedReceiptReader,
    fixed_receipt_set,
    insert_receipt_header,
    iter_receipt_object_rows,
    receipt_header_identity,
    receipt_objects,
    require_fixed_header_proof,
    require_receipt_membership,
    require_receipt_origin,
)
from baibai_engine.data_collection.receipts.public_pages.receipts import (
    EquityWebReceiptError,
    read_responses,
    response_from_snapshot_row,
    snapshot_response_row,
    validate_response,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as HEADER,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW,
)
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import LakeSession
from baibai_engine.storage.snapshots.keys import dataset_manifest_key, validate_identifier
from baibai_engine.storage.snapshots.models import (
    DatasetManifest,
    L1DatasetSourceRef,
    ManifestTotals,
    PartitionManifest,
    ReceiptObjectSetSourceRef,
    canonical_lake_model_bytes,
    load_lake_model_json,
    parquet_source_kind,
)
from baibai_engine.storage.snapshots.objects import LakeObjectCache, mirror_path
from baibai_engine.storage.snapshots.reader import FixedRelease, accepted_dataset, verify_object
from baibai_engine.storage.snapshots.retained_rows import RetainedRowsProof
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    read_lake_store_origin_from_connection,
)
from baibai_jobs.publication.snapshot_release import _retained_prior_keys


@contextmanager
def _write_headers(connection: sqlite3.Connection) -> Iterator[None]:
    if connection.in_transaction:
        raise EquityWebReceiptError("receipt header update requires its own transaction")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.commit()
    except sqlite3.IntegrityError as error:
        connection.rollback()
        raise EquityWebReceiptError("conflicting immutable receipt membership") from error
    except BaseException:
        connection.rollback()
        raise


@dataclass(frozen=True, slots=True)
class ReceiptSetBuild:
    """One operation's raw manifest and its exact body-free projection identity."""

    raw: writer.LakeBuildReport
    header_identity: tuple[int, str]
    origin: LakeStoreOrigin
    retained_header: writer.LakeBuildReport | None = None
    local_originals: frozenset[str] = frozenset()
    retained_originals: frozenset[str] = frozenset()


class ReceiptSetHandoff(BaseModel):
    """Exact prepared membership in the existing private applied.json report."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    format: Literal["receipt-set-applied-v1"]
    prior_release_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    prior_release_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    raw_build_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    raw_manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    header_rows: int = Field(gt=0)
    header_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @classmethod
    def from_build(cls, prepared: ReceiptSetBuild) -> ReceiptSetHandoff:
        return cls(
            format="receipt-set-applied-v1",
            prior_release_id=prepared.origin.release_id,
            prior_release_sha256=prepared.origin.release_manifest_sha256,
            raw_build_id=prepared.raw.manifest.build_id,
            raw_manifest_sha256=hashlib.sha256(
                canonical_lake_model_bytes(prepared.raw.manifest)
            ).hexdigest(),
            header_rows=prepared.header_identity[0],
            header_sha256=prepared.header_identity[1],
        )


def _local_manifest(
    mirror: Path, *, dataset: str, build_id: str, sha256: str
) -> tuple[Path, DatasetManifest]:
    path = mirror_path(mirror, dataset_manifest_key(dataset=dataset, build_id=build_id))
    try:
        payload = path.read_bytes()
    except OSError:
        raise EquityWebReceiptError("prepared receipt manifest is unavailable locally") from None
    if hashlib.sha256(payload).hexdigest() != sha256:
        raise EquityWebReceiptError("prepared receipt manifest differs")
    manifest = load_lake_model_json(payload, DatasetManifest)
    if (manifest.dataset, manifest.build_id) != (dataset, build_id):
        raise EquityWebReceiptError("prepared receipt manifest identity differs")
    return path, manifest


def restore_receipt_set(
    handoff: ReceiptSetHandoff, *, prior: FixedRelease, mirror: Path, producer_git_commit: str
) -> ReceiptSetBuild:
    """Restore the prepared original set after the apply process has exited.

    All old objects remain the fixed prior graph. Each new object must already
    exist in the same private mirror with its verified bytes, not be fetched
    from a different release or from the provider.
    """
    origin = LakeStoreOrigin(handoff.prior_release_id, handoff.prior_release_sha256)
    if origin != LakeStoreOrigin(prior.release_id, prior.manifest_sha256):
        raise EquityWebReceiptError("prepared receipt set belongs to a different fixed release")
    original = fixed_receipt_set(prior)
    path, manifest = _local_manifest(
        mirror,
        dataset=RAW.name,
        build_id=handoff.raw_build_id,
        sha256=handoff.raw_manifest_sha256,
    )
    if (
        manifest.receipt_object_set_source() is None
        or handoff.header_rows != manifest.totals.rows
        or (old_keys := receipt_previous_keys(original, manifest)) is None
    ):
        raise EquityWebReceiptError("prepared receipt set does not retain the fixed originals")
    new_objects = manifest.totals.objects - len(old_keys)
    retained_header = None
    if not new_objects:
        if handoff.raw_manifest_sha256 != prior.dataset_manifest_sha256[RAW.name]:
            raise EquityWebReceiptError("unchanged receipt set changed its fixed manifest")
        header = prior.dataset_manifest(HEADER.name)
        header_path, exact_header = _local_manifest(
            mirror,
            dataset=HEADER.name,
            build_id=header.build_id,
            sha256=prior.dataset_manifest_sha256[HEADER.name],
        )
        retained_header = writer.LakeBuildReport(
            manifest_path=header_path,
            manifest=exact_header,
            partitions=len(exact_header.partitions),
            new_objects=0,
        )
    else:
        if manifest.producer_git_commit != producer_git_commit:
            raise EquityWebReceiptError("prepared receipt set belongs to a different producer")
        for part in manifest.partitions:
            for obj in part.objects:
                if obj.key in old_keys:
                    continue
                local = mirror_path(mirror, obj.key)
                if (
                    not local.is_file()
                    or local.stat().st_size != obj.bytes
                    or sha256_file(local) != obj.sha256
                ):
                    raise EquityWebReceiptError("new prepared original is missing or changed")
                verify_object(local, RAW, obj, source_kind=parquet_source_kind(part.sources))
    return ReceiptSetBuild(
        raw=writer.LakeBuildReport(
            manifest_path=path,
            manifest=manifest,
            partitions=len(manifest.partitions),
            new_objects=new_objects,
        ),
        header_identity=(handoff.header_rows, handoff.header_sha256),
        origin=origin,
        retained_header=retained_header,
        local_originals=frozenset(
            obj.key
            for part in manifest.partitions
            for obj in part.objects
            if obj.key not in old_keys
        ),
        retained_originals=old_keys,
    )


def receipt_previous_keys(
    original: DatasetManifest | None, manifest: DatasetManifest
) -> frozenset[str] | None:
    if manifest.receipt_object_set_source() is None:
        return None
    if original is None:
        # The first actual originals declare only what is held. No synthetic
        # empty source manifest or invented earlier coverage exists.
        if (
            manifest.coverage_status == "partial"
            and manifest.population_count is None
            and not manifest.unavailable_dates
        ):
            return frozenset()
        return None
    if (
        original.receipt_object_set_source() is None
        or manifest.coverage_status != original.coverage_status
        or manifest.population_count != original.population_count
        or manifest.unavailable_dates != original.unavailable_dates
    ):
        return None
    return _retained_prior_keys(original, manifest)


def _receipt_manifest(
    original: DatasetManifest | None,
    parts: Iterable[PartitionManifest],
    *,
    build_id: str,
    producer_git_commit: str,
    created_at: datetime,
    days: Iterable[date] = (),
) -> DatasetManifest:
    ordered = tuple(parts)
    source = ReceiptObjectSetSourceRef.from_partitions(ordered)
    dates = (*days,) if original is None else (original.coverage_start, original.data_as_of, *days)
    identity = {
        "build_id": build_id,
        "producer_git_commit": producer_git_commit,
        "created_at": created_at,
        "coverage_start": min(dates),
        "data_as_of": max(dates),
        "partitions": tuple(part.model_copy(update={"sources": (source,)}) for part in ordered),
        "totals": ManifestTotals(
            objects=sum(len(part.objects) for part in ordered),
            rows=sum(obj.rows for part in ordered for obj in part.objects),
            bytes=sum(obj.bytes for part in ordered for obj in part.objects),
        ),
    }
    if original is None:
        return DatasetManifest.model_validate(
            {
                **identity,
                "manifest_version": 2,
                "dataset": RAW.name,
                "layer": RAW.layer,
                "contract_version": RAW.contract_version,
                "partition_by": RAW.partition_by,
                "sources": (),
                "coverage_status": "partial",
            }
        )
    return DatasetManifest.model_validate_json(
        canonical_lake_model_bytes(original.model_copy(update=identity))
    )


def _save_manifest(mirror: Path, manifest: DatasetManifest) -> Path:
    path = mirror / dataset_manifest_key(dataset=manifest.dataset, build_id=manifest.build_id)
    writer._write_immutable(path, canonical_lake_model_bytes(manifest))
    return path


def build_receipt_set(
    connection: sqlite3.Connection,
    *,
    session: LakeSession,
    cache: LakeObjectCache,
    release: FixedRelease,
    build_id: str,
    producer_git_commit: str,
    created_at: datetime | None = None,
) -> ReceiptSetBuild:
    """Prove the initial membership from every original in one fixed release.

    The caller owns an empty header table in a private working copy. Old object
    bytes remain exactly where the Lake owns them. This is initial derivation,
    not daily hydration.
    """
    validate_identifier(build_id, label="build_id")
    accepted_dataset(release, RAW)
    raw = release.dataset_manifest(RAW.name)
    now = created_at or datetime.now(UTC)
    with _write_headers(connection):
        require_receipt_origin(connection, release)
        if connection.execute(f"SELECT 1 FROM {HEADER.sqlite_table} LIMIT 1").fetchone():  # nosec B608
            raise EquityWebReceiptError("initial receipt header projection must be empty")
        for part in raw.partitions:
            for obj in part.objects:
                for row in iter_receipt_object_rows(session, cache, part, obj):
                    original = response_from_snapshot_row(row)
                    insert_receipt_header(
                        connection, ReceiptHeader.from_response_row(row, original, obj.key)
                    )
        require_receipt_membership(connection, raw)
        manifest = _receipt_manifest(
            raw,
            raw.partitions,
            build_id=build_id,
            producer_git_commit=producer_git_commit,
            created_at=now,
        )
        path = _save_manifest(cache.root, manifest)
        identity = receipt_header_identity(connection)
    return ReceiptSetBuild(
        raw=writer.LakeBuildReport(
            manifest_path=path,
            manifest=manifest,
            partitions=len(manifest.partitions),
            new_objects=0,
        ),
        header_identity=identity,
        origin=LakeStoreOrigin(release.release_id, release.manifest_sha256),
        retained_originals=frozenset(receipt_objects(raw)),
    )


def _require_prepared_header(
    connection: sqlite3.Connection, prepared: ReceiptSetBuild
) -> DatasetManifest:
    manifest = prepared.raw.manifest
    if (
        manifest.receipt_object_set_source() is None
        or prepared.raw.manifest_path.read_bytes() != canonical_lake_model_bytes(manifest)
        or read_lake_store_origin_from_connection(connection) != prepared.origin
        or receipt_header_identity(connection) != prepared.header_identity
    ):
        raise EquityWebReceiptError("sealed receipt headers differ from the original projection")
    return manifest


@contextmanager
def prepared_receipt_reader(
    *,
    source_snapshot: writer.SealedSQLiteSnapshot,
    prepared: ReceiptSetBuild | None,
    session: LakeSession,
    cache: LakeObjectCache,
) -> Iterator[SelectedReceiptReader]:
    """Read the exact prepared set before publication, without forging a new origin."""
    with writer._open_immutable(source_snapshot.path) as connection:
        connection.execute("BEGIN")
        if prepared is None:
            yield SelectedReceiptReader(connection, session=session, cache=cache, raw=None)
            return
        manifest = _require_prepared_header(connection, prepared)
        yield SelectedReceiptReader(
            connection,
            session=session,
            cache=cache,
            raw=manifest,
            local_originals=prepared.local_originals,
            retained_originals=prepared.retained_originals,
        )


def export_receipt_headers(
    *,
    source_snapshot: writer.SealedSQLiteSnapshot,
    prepared: ReceiptSetBuild,
    mirror_root: Path,
    producer_git_commit: str,
    build_id: str,
    created_at: datetime | None = None,
) -> writer.LakeBuildReport:
    """Use the existing derived dataset writer, pinning the exact raw set."""
    raw = prepared.raw
    manifest = raw.manifest
    payload = canonical_lake_model_bytes(manifest)
    digest = hashlib.sha256(payload).hexdigest()
    with writer._open_immutable(source_snapshot.path) as connection:
        _require_prepared_header(connection, prepared)
    if prepared.retained_header is not None:
        retained = prepared.retained_header
        if retained.manifest_path.read_bytes() != canonical_lake_model_bytes(retained.manifest):
            raise EquityWebReceiptError("retained receipt header manifest changed before export")
        return retained
    return writer.export_dataset_snapshot(
        dataset=HEADER,
        source_snapshot=source_snapshot,
        mirror_root=mirror_root,
        producer_git_commit=producer_git_commit,
        build_id=build_id,
        created_at=created_at,
        native_source=L1DatasetSourceRef(
            kind="l1_dataset",
            source_id=f"l1-{digest[:24]}",
            sha256=digest,
            dataset=manifest.dataset,
            build_id=manifest.build_id,
            key=dataset_manifest_key(dataset=manifest.dataset, build_id=manifest.build_id),
        ),
        native_coverage_status=manifest.coverage_status,
        unavailable_dates=manifest.unavailable_dates,
    )


def _retained(reader: FixedReceiptReader, name: str) -> writer.LakeBuildReport:
    fixed = reader.release
    manifest = fixed.dataset_manifest(name)
    path = reader.cache.retain_metadata(
        dataset_manifest_key(dataset=name, build_id=manifest.build_id),
        manifest,
        sha256=fixed.dataset_manifest_sha256[name],
    )
    return writer.LakeBuildReport(
        manifest_path=path,
        manifest=manifest,
        partitions=len(manifest.partitions),
        new_objects=0,
    )


# RAW defines the fixed table and columns; all receipt values are parameters.
_RAW_NAMES = ", ".join(column.name for column in RAW.columns)
_RAW_INSERT = (
    f"INSERT INTO {RAW.sqlite_table} ({_RAW_NAMES}) VALUES ({','.join('?' for _ in RAW.columns)})"  # nosec B608
)


class ReceiptIntake:
    """New originals only, in one operation's temporary disk-backed SQL stage."""

    def __init__(
        self,
        reader: FixedReceiptReader,
        incoming: sqlite3.Connection,
        proof: RetainedRowsProof | None,
    ) -> None:
        self.reader = reader
        self.incoming = incoming
        self.proof = proof
        self.finished = False

    @property
    def connection(self) -> sqlite3.Connection:
        return self.reader.connection

    def _require_open(self) -> None:
        if self.finished or not self.connection.in_transaction:
            raise EquityWebReceiptError("receipt intake must own the current header transaction")

    def _new(self, receipt_id: str) -> bool:
        return (
            self.incoming.execute(
                "SELECT 1 FROM equity_web_source_responses WHERE receipt_id=?", (receipt_id,)
            ).fetchone()
            is not None
        )

    def read(self, receipt_ids: Sequence[str]) -> tuple[EquityWebSourceResponse, ...]:
        """Read a bounded attempt or acknowledged bundle across old and new originals."""
        self._require_open()
        fresh: list[str] = []
        fixed: list[str] = []
        for receipt_id in dict.fromkeys(receipt_ids):
            (fresh if self._new(receipt_id) else fixed).append(receipt_id)
        originals = {
            item.receipt_id: item
            for item in (*read_responses(self.incoming, fresh), *self.reader.read(fixed))
        }
        return tuple(originals[receipt_id] for receipt_id in receipt_ids)

    def _require_new_membership(self, response: EquityWebSourceResponse) -> None:
        if response.parent_receipt_id is not None:
            parent = self.incoming.execute(
                "SELECT attempt_id,source,requested_ticker,role "
                "FROM equity_web_source_responses WHERE receipt_id=?",
                (response.parent_receipt_id,),
            ).fetchone()
            if (
                parent is None
                and (header := self.reader.header(response.parent_receipt_id)) is not None
            ):
                parent = (header.attempt_id, header.source, header.requested_ticker, header.role)
            if parent != (response.attempt_id, response.source, response.requested_ticker, "page"):
                raise EquityWebReceiptError("iframe parent must be the same attempt's page")
        # An earlier page may live in the fixed original set rather than this
        # operation's stage. Enforce the same attempt/source/role across both.
        for rows in (
            self.incoming.execute(
                "SELECT source,requested_ticker,role "
                "FROM equity_web_source_responses WHERE attempt_id=?",
                (response.attempt_id,),
            ),
            self.connection.execute(
                "SELECT source,requested_ticker,role "
                "FROM equity_web_receipt_headers WHERE attempt_id=?",
                (response.attempt_id,),
            ),
        ):
            for source, ticker, role in rows:
                if (source, ticker) != (response.source, response.requested_ticker) or (
                    role == response.role
                ):
                    raise EquityWebReceiptError("conflicting immutable receipt membership")

    def retain(self, responses: Sequence[EquityWebSourceResponse]) -> int:
        """Commit one bundle; a later interpretation failure does not remove it."""
        self._require_open()
        for response in responses:
            validate_response(response)
        old = {
            item.receipt_id: item
            for item in self.reader.read(
                tuple(
                    response.receipt_id
                    for response in responses
                    if self.reader.header(response.receipt_id) is not None
                )
            )
        }
        inserted = 0
        try:
            with self.incoming:
                for response in sorted(responses, key=lambda response: response.role == "iframe"):
                    receipt_id = response.receipt_id
                    existing = old.get(receipt_id)
                    if existing is None and self._new(receipt_id):
                        existing = read_responses(self.incoming, (receipt_id,))[0]
                    if existing is not None:
                        if existing != response:
                            raise EquityWebReceiptError("conflicting immutable equity web receipt")
                        continue
                    self._require_new_membership(response)
                    self.incoming.execute(_RAW_INSERT, snapshot_response_row(response))
                    inserted += 1
        except sqlite3.IntegrityError as error:
            raise EquityWebReceiptError("conflicting immutable receipt membership") from error
        return inserted

    def finish(
        self,
        *,
        build_id: str,
        producer_git_commit: str,
        created_at: datetime | None = None,
    ) -> ReceiptSetBuild | None:
        """Stream all newly retained days once, then finalize their exact headers."""
        self._require_open()
        reader = self.reader
        connection, prior, mirror = reader.connection, reader.raw, reader.cache.root
        origin = LakeStoreOrigin(reader.release.release_id, reader.release.manifest_sha256)
        validate_identifier(build_id, label="build_id")
        days = tuple(
            date.fromisoformat(row[0])
            for row in self.incoming.execute(
                "SELECT DISTINCT received_on FROM equity_web_source_responses ORDER BY received_on"
            )
        )
        if not days:
            if prior is None:
                self.finished = True
                return None
            assert self.proof is not None
            prepared = ReceiptSetBuild(
                raw=_retained(reader, RAW.name),
                header_identity=(self.proof.rows, self.proof.row_sha256),
                origin=origin,
                retained_header=_retained(reader, HEADER.name),
                retained_originals=frozenset(receipt_objects(prior)),
            )
            self.finished = True
            return prepared
        parts = {
            (int(part.values["year"]), int(part.values["month"])): part
            for part in (() if prior is None else prior.partitions)
        }
        stage = writer._workspace_path(mirror, "staging", build_id)
        built = writer._build_receipt_days(
            connection=self.incoming,
            dataset=RAW,
            staging_root=stage,
            sources=() if prior is None else (prior.partitions[0].sources[0],),
            days=days,
        )
        for day, item in zip(days, built, strict=True):
            period = (day.year, day.month)
            obj = item.manifest.objects[0]
            for row in writer._period_rows(self.incoming, RAW, period, on=day.isoformat()):
                original = response_from_snapshot_row(row)
                insert_receipt_header(
                    connection, ReceiptHeader.from_response_row(row, original, obj.key)
                )
            if (prior_part := parts.get(period)) is None:
                parts[period] = item.manifest
            else:
                parts[period] = prior_part.model_copy(
                    update={"objects": (*prior_part.objects, obj)}
                )
        manifest = _receipt_manifest(
            prior,
            (part for _, part in sorted(parts.items())),
            build_id=build_id,
            producer_git_commit=producer_git_commit,
            created_at=created_at or datetime.now(UTC),
            days=days,
        )
        require_receipt_membership(connection, manifest)
        writer._promote_partitions(mirror, built)
        shutil.rmtree(stage)
        path = _save_manifest(mirror, manifest)
        identity = receipt_header_identity(connection)
        prepared = ReceiptSetBuild(
            raw=writer.LakeBuildReport(
                manifest_path=path,
                manifest=manifest,
                partitions=len(manifest.partitions),
                new_objects=len(built),
            ),
            header_identity=identity,
            origin=origin,
            local_originals=frozenset(item.manifest.objects[0].key for item in built),
            retained_originals=frozenset(receipt_objects(prior)),
        )
        self.finished = True
        return prepared


@contextmanager
def receipt_intake(
    reader: FixedReceiptReader, *, proof: RetainedRowsProof | None
) -> Iterator[ReceiptIntake]:
    """Hold one verified header transaction through all plans and one final stream.

    The temporary database is not another original store: it contains only
    this operation's uncommitted-to-Lake new originals and is deleted on close.
    Plan interpretation must use the same Market transaction. The existing
    received bundles remain the recovery source until publication/ACK.
    """
    with (
        tempfile.TemporaryDirectory(prefix=".receipt-intake-", dir=reader.cache.root) as private,
        closing(sqlite3.connect(Path(private) / "incoming.sqlite")) as incoming,
        _write_headers(reader.connection),
    ):
        require_receipt_origin(reader.connection, reader.release)
        require_fixed_header_proof(reader, proof)
        # Parent membership can cross into the fixed graph, so the temporary
        # table's local FK cannot express it. retain() checks both exact scopes.
        incoming.execute("PRAGMA foreign_keys=OFF")
        incoming.executescript(EQUITY_WEB_SOURCE_RESPONSES_DDL)
        intake = ReceiptIntake(reader, incoming, proof)
        yield intake
        if not intake.finished:
            raise EquityWebReceiptError("receipt intake was not finalized")

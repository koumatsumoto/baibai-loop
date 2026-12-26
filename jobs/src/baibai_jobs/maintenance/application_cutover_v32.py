"""One-time App v31 to v32 cutover after the exact immutable archive was read back."""

from __future__ import annotations

import argparse
import gzip
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from baibai_engine.storage.filesystem import paths_refer_to_same_file
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakeCASConflict,
    LakePublishError,
    PinnedDownloadStore,
    RemoteObject,
)
from baibai_engine.storage.snapshots.identity import source_repo_root
from baibai_engine.storage.snapshots.immutable import ImmutableInstallError, install_immutable_file
from baibai_engine.storage.snapshots.sources import sha256_file, upload_checksums
from baibai_engine.storage.sqlite.application.schema import APPLICATION_SCHEMA_VERSION
from baibai_engine.storage.sqlite.application.write import connect_existing, initialize_database
from baibai_engine.storage.sqlite.snapshot import (
    backup_to_new_file,
    validate_snapshot,
)


def _tables(connection: sqlite3.Connection, schema: str) -> set[str]:
    return {
        row[0]
        for row in connection.execute(
            f"SELECT name FROM {schema}.sqlite_schema "  # nosec B608
            "WHERE type='table' AND name NOT GLOB 'sqlite_*'"
        )
    }


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _copy_active(candidate: Path, source: Path) -> tuple[dict[str, int], dict[str, int]]:
    with closing(connect_existing(candidate)) as connection:
        connection.execute(
            "ATTACH DATABASE ? AS original", (source.resolve().as_uri() + "?mode=ro&immutable=1",)
        )
        try:
            current = _tables(connection, "main")
            original = _tables(connection, "original")
            if not current <= original:
                raise ValueError("the archived v31 generation is missing current App tables")
            # Old proposal identities remain exact external archive references; the
            # active table no longer needs a live proposal owner or a local FK.
            if connection.execute(
                "SELECT 1 FROM original.position_decision_reference r "
                "LEFT JOIN original.investment_proposal p ON p.proposal_id=r.proposal_id "
                "WHERE r.origin='proposal' AND p.proposal_id IS NULL LIMIT 1"
            ).fetchone():
                raise ValueError("archived proposal decision reference has no original")
            copied: dict[str, int] = {}
            archived: dict[str, int] = {}
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("PRAGMA defer_foreign_keys=ON")
                for name in sorted(original):
                    table = _quote(name)
                    count = int(
                        connection.execute(
                            f"SELECT count(*) FROM original.{table}"  # nosec B608
                        ).fetchone()[0]
                    )
                    if name not in current:
                        archived[name] = count
                        continue
                    columns = connection.execute(f"PRAGMA main.table_info({table})").fetchall()
                    old_columns = connection.execute(
                        f"PRAGMA original.table_info({table})"
                    ).fetchall()
                    if columns != old_columns:
                        raise ValueError(f"App column contract changed in {name}")
                    connection.execute(
                        f"INSERT INTO main.{table} SELECT * FROM original.{table}"  # nosec B608
                    )
                    if (
                        connection.execute(
                            f"SELECT count(*) FROM main.{table}"  # nosec B608
                        ).fetchone()[0]
                        != count
                        or connection.execute(
                            f"SELECT * FROM main.{table} EXCEPT SELECT * FROM original.{table} "  # nosec B608
                            "LIMIT 1"
                        ).fetchone()
                        or connection.execute(
                            f"SELECT * FROM original.{table} EXCEPT SELECT * FROM main.{table} "  # nosec B608
                            "LIMIT 1"
                        ).fetchone()
                    ):
                        raise ValueError(
                            f"active App rows differ from the archived original: {name}"
                        )
                    copied[name] = count
                if connection.execute("PRAGMA main.foreign_key_check").fetchone():
                    raise sqlite3.IntegrityError("cutover foreign_key_check failed")
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            return copied, archived
        finally:
            connection.execute("DETACH DATABASE original")


def convert(
    source: Path, archive_readback: Path, output: Path, *, source_sha256: str
) -> dict[str, object]:
    """Build a new v32 candidate; never publish or modify the v31 files."""
    if APPLICATION_SCHEMA_VERSION != 32:
        raise ValueError("this one-time cutover only produces App v32")
    if paths_refer_to_same_file(source, archive_readback):
        raise ValueError("archive readback must be distinct from the source")
    for path in (source, archive_readback):
        _require_sealed_source(path, source_sha256=source_sha256)
    if output.exists() or output.is_symlink():
        raise FileExistsError("App cutover output must be a new path")
    if validate_snapshot(archive_readback, full_integrity=True) != 31:
        raise ValueError("App cutover requires v31 archive readback")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".app-v32-", dir=output.parent) as directory:
        candidate = Path(directory) / "app.sqlite"
        initialize_database(candidate)
        copied, archived = _copy_active(candidate, archive_readback)
        if any(sha256_file(path) != source_sha256 for path in (source, archive_readback)):
            raise ValueError("App source or archive readback changed during cutover")
        backup_to_new_file(candidate, output, full_integrity=True)
    return {
        "source_schema": 31,
        "archive_sha256": source_sha256,
        "candidate_schema": 32,
        "candidate_sha256": sha256_file(output),
        "active_rows": copied,
        "archived_rows": archived,
    }


def _head(store: PinnedDownloadStore, key: str) -> RemoteObject | None:
    if isinstance(store, Boto3R2Store):
        return store.head(key, require_http_404=True)
    return store.head(key)


def _require_sealed_source(path: Path, *, source_sha256: str) -> None:
    if not path.is_file() or any(
        path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-journal", "-shm")
    ):
        raise ValueError("App cutover requires the exact sealed v31 files without sidecars")
    if sha256_file(path) != source_sha256:
        raise ValueError("App source and immutable archive readback must match the fixed SHA")


def _private_archive_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_uid != os.getuid()
    ):
        raise ValueError(
            "App archive directory must be owned by the caller, mode 0700, and not a symlink"
        )


def _verify_local_archive(path: Path, *, expected_sha256: str) -> None:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.getuid()
    ):
        raise ValueError(
            "App archive file must be owned by the caller, mode 0600, and not a symlink"
        )
    if sha256_file(path) != expected_sha256:
        raise ValueError("local App archive already differs from the verified R2 bytes")


def _retain_local_archive(readback: Path, target: Path, *, expected_sha256: str) -> None:
    if target.exists() or target.is_symlink():
        _verify_local_archive(target, expected_sha256=expected_sha256)
        return
    with tempfile.TemporaryDirectory(prefix=".app-archive-", dir=target.parent) as directory:
        captured = Path(directory) / target.name
        shutil.copyfile(readback, captured)
        captured.chmod(0o600)
        install_immutable_file(target, captured, expected_sha256=expected_sha256)
    _verify_local_archive(target, expected_sha256=expected_sha256)


def archive_and_convert(
    store: PinnedDownloadStore,
    output: Path,
    *,
    local_archive_dir: Path,
    source_etag: str | None = None,
) -> dict[str, object]:
    """Retain the fixed current original, then build a local candidate. Never replace current."""
    if output.exists() or output.is_symlink():
        raise FileExistsError("App cutover output must be a new path")
    _private_archive_directory(local_archive_dir)
    current = _head(store, "baibai.sqlite")
    if (
        current is None
        or not current.etag
        or (source_etag is not None and current.etag != source_etag)
    ):
        raise LakeCASConflict("the requested App generation is not current")
    source_size = current.size
    source_etag = current.etag

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".app-archive-", dir=output.parent) as directory:
        work = Path(directory)
        # Archive only the pinned current response; a separately supplied local
        # file could differ from that generation even at the same byte length.
        source = work / "original.sqlite"
        store.download_file(
            "baibai.sqlite", source, expect_bytes=source_size, expect_etag=source_etag
        )
        source.chmod(0o600)
        source_sha256 = sha256_file(source)
        if (expected_sha256 := current.metadata.get("sha256")) and source_sha256 != expected_sha256:
            raise LakePublishError("current App bytes differ from their metadata")
        if validate_snapshot(source) != 31:
            raise ValueError("App cutover requires the v31 source")
        key = f"app-archive/v31/{source_sha256}.sqlite.gz"
        remote = _head(store, key)
        if remote is None:
            packed = work / "original.sqlite.gz"
            with (
                source.open("rb") as original,
                packed.open("xb") as destination,
                gzip.GzipFile(
                    filename="", mode="wb", fileobj=destination, mtime=0, compresslevel=6
                ) as out,
            ):
                shutil.copyfileobj(original, out)
            packed.chmod(0o600)
            digest, md5, size = upload_checksums(packed)
            if sha256_file(source) != source_sha256:
                raise ValueError("App source changed during archive compression")
            try:
                remote = store.put_file(
                    key,
                    packed,
                    sha256=digest,
                    content_md5=md5,
                    content_type="application/gzip",
                    if_none_match=True,
                )
                if remote.size != size or remote.metadata.get("sha256") != digest:
                    raise LakePublishError(
                        "App archive acknowledgement differs from submitted bytes"
                    )
            except LakeCASConflict:
                # An interrupted or concurrent attempt may already have created this key.
                # Read and verify it instead of ever overwriting or guessing success.
                remote = _head(store, key)
                if remote is None:
                    raise
        if not remote.etag or remote.content_type != "application/gzip":
            raise LakePublishError("App archive metadata is not the expected immutable gzip")
        readback = work / "readback.sqlite.gz"
        store.download_file(key, readback, expect_bytes=remote.size, expect_etag=remote.etag)
        digest, md5, size = upload_checksums(readback)
        if (
            size != remote.size
            or remote.metadata.get("sha256") != digest
            or remote.metadata.get("content-md5") != md5
        ):
            raise LakePublishError(
                "App archive compressed bytes differ from their readback metadata"
            )
        restored = work / "readback.sqlite"
        with gzip.open(readback, "rb") as compressed, restored.open("xb") as original:
            remaining = source_size
            while chunk := compressed.read(min(1024 * 1024, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("App archive expands beyond the original size")
                original.write(chunk)
            if remaining:
                raise ValueError("App archive is shorter than the original size")
        restored.chmod(0o600)
        if sha256_file(restored) != source_sha256:
            raise ValueError("App source and immutable archive readback must match the fixed SHA")
        local_archive = local_archive_dir / f"{source_sha256}.sqlite.gz"
        _retain_local_archive(readback, local_archive, expected_sha256=digest)
        result = convert(source, restored, output, source_sha256=source_sha256)
        result.update(
            source_etag=source_etag,
            archive_key=key,
            archive_etag=remote.etag,
            archive_gzip_sha256=digest,
            local_archive_path=str(local_archive.resolve()),
            archive_bytes=size,
            candidate_bytes=output.stat().st_size,
            source_bytes=source_size,
        )
        return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="baibai-jobs application-cutover-v32", description=__doc__
    )
    parser.add_argument("--source-etag", help="optional expected current ETag")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--local-archive-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        archive_path = args.local_archive_dir.resolve()
        cwd = Path.cwd().resolve()
        checkout = next((path for path in (cwd, *cwd.parents) if (path / ".git").exists()), None)
        forbidden: tuple[Path, ...] = (
            source_repo_root(),
            Path(tempfile.gettempdir()).resolve(),
            # Reject the system temp even when TMPDIR is redirected.
            Path("/tmp").resolve(),  # nosec B108
        )
        if checkout is not None:
            forbidden += (checkout,)
        if any(archive_path.is_relative_to(root) for root in forbidden):
            raise ValueError(
                "local App archive must be outside the working checkout and temporary directories"
            )
        with closing(Boto3R2Store(bucket="baibai-stores", verify_put_with_head=False)) as store:
            result = archive_and_convert(
                store,
                args.output,
                local_archive_dir=args.local_archive_dir,
                source_etag=args.source_etag,
            )
    except (
        OSError,
        EOFError,
        ValueError,
        sqlite3.Error,
        LakePublishError,
        ImmutableInstallError,
    ) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0

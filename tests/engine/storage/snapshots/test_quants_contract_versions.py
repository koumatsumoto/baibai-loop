"""現行quantsは受領した有無と履歴を保持し、旧wireの値を補わない。"""

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.lake_policy import narrow_release_policy

from baibai_engine.machine_analysis.observations.external_assessments.contract import (
    QUANTS_SCORE_COLUMNS,
    QUANTS_SCORE_TABLE,
    _ddl,
)
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    QuantsScoreObservation,
)
from baibai_engine.machine_analysis.observations.external_assessments.reader import (
    read_observations,
)
from baibai_engine.machine_analysis.observations.external_assessments.rows import observation_row
from baibai_engine.machine_analysis.observations.external_assessments.snapshot_contracts import (
    EXTERNAL_ASSESSMENT_QUANTS_SCORE_OBSERVATIONS as CURRENT,
)
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.hydrate import hydrate_market_store
from baibai_engine.storage.snapshots.keys import current_release_pointer_key
from baibai_engine.storage.snapshots.models import (
    SQLiteSnapshotSourceRef,
    canonical_lake_model_bytes,
)
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
from baibai_engine.storage.snapshots.reader import (
    LakeReadError,
    accepted_dataset,
    resolve_current_release,
    resolve_release,
)
from baibai_engine.storage.snapshots.release import LakeReleasePointer, create_release
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.publication.external_assessment_verification import (
    history_digests,
    verify_release_history,
)
from baibai_jobs.publication.policy import release_policy_for_profile

NOW = datetime(2026, 10, 10, tzinfo=UTC)


@pytest.fixture(params=[1, 2], ids=["obsolete", "current"])
def published(request, tmp_path, monkeypatch):
    version = request.param
    narrow_release_policy(monkeypatch, datasets=(CURRENT.name,))
    source = tmp_path / "source.sqlite"
    available = QuantsScoreObservation(
        ticker="660A",
        fetched_at_utc=NOW,
        source_url="https://example.invalid/synthetic",
        parser_version="kabumap-quants-3",
        score_as_of_date=date(2026, 10, 9),
        growth_score=7,
    )
    older = available.model_copy(
        update={
            "fetched_at_utc": NOW - timedelta(days=30),
            "snapshot_date": date(2026, 9, 10),
            "score_as_of_date": date(2026, 9, 9),
            "growth_score": 6,
        }
    )
    missing = QuantsScoreObservation(
        ticker="660A",
        fetched_at_utc=NOW + timedelta(days=1),
        source_url="https://example.invalid/synthetic",
        parser_version="kabumap-quants-4",
        availability="not_computed",
        score_as_of_date=None,
    )
    mirror = tmp_path / "mirror"
    if version == 1:
        # Old physical bytes in a test only: no default or runtime old read contract.
        descriptor = replace(
            CURRENT,
            contract_version=1,
            columns=tuple(
                replace(column, nullable=False) if column.name == "score_as_of_date" else column
                for column in CURRENT.columns
                if column.name != "availability"
            ),
        )
        columns = tuple(
            (name, kind, False if name == "score_as_of_date" else nullable, pk)
            for name, kind, nullable, pk in QUANTS_SCORE_COLUMNS
            if name != "availability"
        )
        names = tuple(column[0] for column in columns)
        with closing(sqlite3.connect(source)) as connection, connection:
            connection.executescript(_ddl(QUANTS_SCORE_TABLE, columns))
            connection.execute("PRAGMA user_version=50")
            for item in (older, available):
                value = item.model_dump(mode="json")
                value["fetched_at_utc"] = item.fetched_at_utc.isoformat(timespec="microseconds")
                connection.execute(
                    f"INSERT INTO {QUANTS_SCORE_TABLE} VALUES ({','.join('?' for _ in names)})",
                    tuple(value[name] for name in names),
                )
        snapshot = writer.SealedSQLiteSnapshot(
            path=source,
            sealed_at=NOW,
            ref=SQLiteSnapshotSourceRef(
                kind="sqlite_snapshot",
                source_id=f"market-v50-{'a' * 24}",
                sha256="a" * 64,
                schema_version=50,
                captured_at=NOW,
            ),
        )
        with monkeypatch.context() as old:
            old.setattr(writer, "SQLITE_SCHEMA_VERSION", 50)
            report = writer.export_dataset_snapshot(
                dataset=descriptor,
                source_snapshot=snapshot,
                mirror_root=mirror,
                producer_git_commit="a" * 40,
                created_at=NOW,
            )
    else:
        descriptor = CURRENT
        with closing(open_connection(source)) as connection, connection:
            for item in (older, available, missing):
                table, names, values = observation_row(item)
                connection.execute(
                    f"INSERT INTO {table}({','.join(names)}) VALUES ({','.join('?' for _ in names)})",
                    values,
                )
        with writer.sealed_sqlite_snapshot(sqlite_path=source, mirror_root=mirror) as snapshot:
            report = writer.export_dataset_snapshot(
                dataset=descriptor,
                source_snapshot=snapshot,
                mirror_root=mirror,
                producer_git_commit="a" * 40,
                created_at=NOW,
            )
    policy = release_policy_for_profile("production")
    manifest_path, release = create_release(
        catalog={descriptor.name: descriptor},
        policy=policy,
        dataset_manifest_paths=[report.manifest_path],
        mirror_root=mirror,
        created_at=NOW,
        release_id=f"quants-v{version}",
    )
    pointer = LakeReleasePointer(
        release_id=release.release_id,
        manifest_key=manifest_path.relative_to(mirror).as_posix(),
        manifest_sha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
    )
    pointer_path = mirror / current_release_pointer_key()
    pointer_path.parent.mkdir(parents=True, exist_ok=True)
    pointer_path.write_bytes(canonical_lake_model_bytes(pointer))
    cache = LakeObjectCache(root=tmp_path / "cache", source=LocalMirrorSource(mirror))
    return version, source, cache, pointer, report, available, missing, mirror, policy


def test_quants_current_admission_and_received_history(tmp_path, published):
    version, source, cache, pointer, report, available, missing, mirror, policy = published
    catalog = {CURRENT.name: CURRENT}
    old_keys = {obj.key: obj.sha256 for part in report.manifest.partitions for obj in part.objects}
    if version == 1:
        with pytest.raises(LakeReadError, match="accepts only v2"):
            resolve_current_release(cache.source, catalog=catalog, policy=policy)
        fixed = resolve_release(
            cache.source, pointer.release_id, manifest_sha256=pointer.manifest_sha256
        )
        with pytest.raises(LakeReadError, match="accepts only v2"):
            accepted_dataset(fixed, CURRENT)
        with lake_session() as session, pytest.raises(LakeReadError, match="accepts only v2"):
            verify_release_history(
                session, release=fixed, cache=cache, expected_history={}, observations=()
            )
        with pytest.raises(ValueError, match="accepts only v2"):
            create_release(
                catalog=catalog,
                policy=policy,
                dataset_manifest_paths=[report.manifest_path],
                mirror_root=mirror,
                created_at=NOW,
                release_id="must-not-publish-v1",
            )
    else:
        release = resolve_current_release(cache.source, catalog=catalog, policy=policy)
        assert accepted_dataset(release, CURRENT) == CURRENT
        assert report.manifest.totals.rows == 3
        destination = tmp_path / "hydrated.sqlite"
        with closing(open_connection(destination)):
            pass
        with lake_session() as session:
            hydrate_market_store(
                session,
                catalog=catalog,
                release=release,
                cache=cache,
                store=destination,
                dataset_names=(CURRENT.name,),
            )
            verify_release_history(
                session,
                release=release,
                cache=cache,
                expected_history=history_digests(source),
                observations=(available, missing),
            )
        assert history_digests(destination) == history_digests(source)
        pair = read_observations(destination, "660A", NOW + timedelta(days=1)).quants_scores[0]
        assert pair.latest == missing
        assert pair.previous == available
    assert {key: sha256_file(mirror / key) for key in old_keys} == old_keys
    assert sha256_file(mirror / pointer.manifest_key) == pointer.manifest_sha256

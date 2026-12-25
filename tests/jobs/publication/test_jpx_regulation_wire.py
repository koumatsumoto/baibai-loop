"""Historical JPX flag releases remain readable, never live condition evidence."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import market_store
from tests.helpers.screening_sqlite import add_source_coverage

from baibai_engine.machine_analysis.observations.disclosures.snapshot_contracts import (
    JPX_REGULATION_FLAGS,
    JPX_REGULATION_FLAGS_V1,
)
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.keys import current_release_pointer_key
from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
from baibai_engine.storage.snapshots.objects import LocalMirrorSource
from baibai_engine.storage.snapshots.release import LakeReleasePointer, create_release
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    write_lake_store_origin,
)
from baibai_engine.storage.sqlite.source_cache.schema import SQLITE_SCHEMA_VERSION, open_connection
from baibai_jobs.publication import machine_pull, snapshot_write_cli
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile

AT = datetime(2026, 12, 25, tzinfo=UTC)
DAY = "2026-12-25"
KEY = JPX_REGULATION_FLAGS.name
OLD_ROW = (DAY, "整理銘柄", "1301", "整理銘柄", AT.isoformat())


@pytest.fixture
def v1_archive(tmp_path, monkeypatch):
    datasets = ("jquants.daily_bars", "jquants.market_calendar", "edinet.metrics", KEY)
    narrow_release_policy(monkeypatch, datasets=datasets)
    source = market_store(
        tmp_path / "source.sqlite", daily_bars=(("1301", DAY, 100, 1000),), short_sale_reports=()
    )
    catalog = {name: LAKE_DATASETS[name] for name in datasets}
    catalog[KEY] = JPX_REGULATION_FLAGS_V1
    with closing(sqlite3.connect(source)) as db, db:
        db.execute(
            "INSERT INTO edinet_metrics(asof_date,ticker,fcf_ttm) VALUES(?,'1301',7)", (DAY,)
        )
        db.execute("INSERT INTO jquants_market_calendar VALUES(?,'1')", (DAY,))
        add_source_coverage(
            db,
            source="jquants_market_calendar",
            coverage_key="complete-calendar",
            min_date=DAY,
            max_date=DAY,
            record_count=1,
        )
        old_names = {column.name for column in JPX_REGULATION_FLAGS_V1.columns}
        for column in JPX_REGULATION_FLAGS.columns:
            if column.name not in old_names:
                db.execute(f'ALTER TABLE jpx_regulation_flags DROP COLUMN "{column.name}"')
        db.execute("INSERT INTO jpx_regulation_flags VALUES(?,?,?,?,?)", OLD_ROW)
        db.execute("PRAGMA user_version=55")
    mirror = tmp_path / "mirror"
    with monkeypatch.context() as exporter:
        exporter.setattr(writer, "SQLITE_SCHEMA_VERSION", 55)
        with writer.sealed_sqlite_snapshot(sqlite_path=source, mirror_root=mirror) as sealed:
            manifests = {
                name: writer.export_dataset_snapshot(
                    dataset=dataset,
                    source_snapshot=sealed,
                    mirror_root=mirror,
                    producer_git_commit="a" * 40,
                    created_at=AT,
                )
                for name, dataset in catalog.items()
            }
    path, release = create_release(
        catalog=catalog,
        policy=release_policy_for_profile("production"),
        dataset_manifest_paths=[report.manifest_path for report in manifests.values()],
        mirror_root=mirror,
        created_at=AT,
        release_id="jpx-regulation-v1",
    )
    pointer = LakeReleasePointer(
        release_id=release.release_id,
        manifest_key=path.relative_to(mirror).as_posix(),
        manifest_sha256=sha256_file(path),
    )
    pointer_path = mirror / current_release_pointer_key()
    pointer_path.parent.mkdir(parents=True, exist_ok=True)
    pointer_path.write_bytes(canonical_lake_model_bytes(pointer))
    return mirror, pointer, manifests[KEY].manifest


def test_current_full_market_refuses_v1_but_portfolio_can_read_unchanged_datasets(
    tmp_path, capsys, v1_archive
):
    mirror, pointer, _ = v1_archive
    source = LocalMirrorSource(mirror)
    with pytest.raises(LakePublishError, match="current JPX regulation contract"):
        machine_pull.resolve_machine_lake(source, pointer)
    assert (
        machine_pull.resolve_machine_lake(source, pointer, portfolio_only=True).release_id
        == pointer.release_id
    )
    market = tmp_path / "market.sqlite"
    assert (
        snapshot_write_cli.main(["hydrate", "--mirror", str(mirror), "--store", str(market)]) == 1
    )
    assert "current JPX regulation contract" in capsys.readouterr().err
    assert not market.exists()
    with closing(open_connection(market)) as db, db:
        write_lake_store_origin(db, LakeStoreOrigin(pointer.release_id, pointer.manifest_sha256))
    assert (
        snapshot_write_cli.main(
            ["hydrate-portfolio", "--mirror", str(mirror), "--store", str(market)]
        )
        == 0
    )
    with closing(open_connection(market)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SQLITE_SCHEMA_VERSION == 56
        assert db.execute("SELECT * FROM jpx_regulation_flags").fetchall() == []
        assert db.execute("SELECT COUNT(*) FROM jquants_daily_bars").fetchone()[0] == 1


def test_explicit_v1_archive_hydrates_unknown_reason_and_new_wire_keeps_old_bytes(
    tmp_path, v1_archive
):
    mirror, pointer, old = v1_archive
    market = tmp_path / "historical.sqlite"
    with closing(open_connection(market)) as db, db:
        write_lake_store_origin(db, LakeStoreOrigin(pointer.release_id, pointer.manifest_sha256))
    old_keys = {obj.key: obj.sha256 for part in old.partitions for obj in part.objects}
    assert (
        snapshot_write_cli.main(
            [
                "hydrate",
                "--mirror",
                str(mirror),
                "--store",
                str(market),
                "--release",
                pointer.release_id,
                "--manifest-sha256",
                pointer.manifest_sha256,
            ]
        )
        == 0
    )
    with closing(open_connection(market)) as db:
        assert db.execute("SELECT * FROM jpx_regulation_flags").fetchall() == [
            (*OLD_ROW, None, None, None, None, None, None)
        ]
        assert db.execute("SELECT ticker,fcf_ttm FROM edinet_metrics").fetchall() == [("1301", 7)]
    with writer.sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as sealed:
        new = writer.export_dataset_snapshot(
            dataset=JPX_REGULATION_FLAGS,
            source_snapshot=sealed,
            mirror_root=mirror,
            producer_git_commit="b" * 40,
            created_at=AT,
            previous=old,
        )
    assert new.manifest.contract_version == 2
    assert new.manifest.totals.rows == old.totals.rows == 1
    new_keys = {obj.key for part in new.manifest.partitions for obj in part.objects}
    assert set(old_keys).isdisjoint(new_keys)
    assert {key: sha256_file(mirror / key) for key in old_keys} == old_keys
    assert sha256_file(mirror / pointer.manifest_key) == pointer.manifest_sha256

"""The current JPX wire admits one exact shape across Machine and snapshot readers."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import market_store
from tests.helpers.screening_sqlite import add_source_coverage

from baibai_engine.machine_analysis.observations.disclosures.snapshot_contracts import (
    JPX_REGULATION_FLAGS,
)
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.keys import current_release_pointer_key
from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
from baibai_engine.storage.snapshots.objects import LocalMirrorSource
from baibai_engine.storage.snapshots.reader import LakeReadError
from baibai_engine.storage.snapshots.release import LakeReleasePointer, create_release
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    write_lake_store_origin,
)
from baibai_engine.storage.sqlite.source_cache.schema import SQLITE_SCHEMA_VERSION, open_connection
from baibai_jobs.publication import snapshot_release, snapshot_write_cli
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile

AT = datetime(2026, 12, 25, tzinfo=UTC)
DAY = "2026-12-25"
KEY = JPX_REGULATION_FLAGS.name
OLD_ROW = (DAY, "整理銘柄", "1301", "整理銘柄", AT.isoformat())
CURRENT_ROW = (*OLD_ROW, DAY, "delisting", "bundle-list", "list", "bundle-reason", "reason")


@pytest.fixture(params=[1, 2], ids=["obsolete", "current"])
def published(request, tmp_path, monkeypatch):
    version = request.param
    datasets = ("jquants.daily_bars", "jquants.market_calendar", "edinet.metrics", KEY)
    narrow_release_policy(monkeypatch, datasets=datasets)
    source = market_store(
        tmp_path / "source.sqlite", daily_bars=(("1301", DAY, 100, 1000),), short_sale_reports=()
    )
    catalog = {name: LAKE_DATASETS[name] for name in datasets}
    if version == 1:
        # Authentic obsolete shape is test data, never a runtime projection contract.
        catalog[KEY] = replace(
            JPX_REGULATION_FLAGS, contract_version=1, columns=JPX_REGULATION_FLAGS.columns[:5]
        )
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
        if version == 1:
            for column in JPX_REGULATION_FLAGS.columns[5:]:
                db.execute(f'ALTER TABLE jpx_regulation_flags DROP COLUMN "{column.name}"')
            db.execute("INSERT INTO jpx_regulation_flags VALUES(?,?,?,?,?)", OLD_ROW)
            db.execute("PRAGMA user_version=55")
        else:
            db.execute(
                "INSERT INTO jpx_regulation_flags VALUES(?,?,?,?,?,?,?,?,?,?,?)", CURRENT_ROW
            )
    mirror = tmp_path / "mirror"
    with monkeypatch.context() as exporter:
        if version == 1:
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
        release_id=f"jpx-regulation-v{version}",
    )
    pointer = LakeReleasePointer(
        release_id=release.release_id,
        manifest_key=path.relative_to(mirror).as_posix(),
        manifest_sha256=sha256_file(path),
    )
    pointer_path = mirror / current_release_pointer_key()
    pointer_path.parent.mkdir(parents=True, exist_ok=True)
    pointer_path.write_bytes(canonical_lake_model_bytes(pointer))
    return version, mirror, pointer, manifests[KEY].manifest


def test_machine_and_snapshot_admit_only_current_jpx_wire(tmp_path, capsys, published):
    version, mirror, pointer, dataset = published
    source = LocalMirrorSource(mirror)
    if version == 1:
        with pytest.raises(LakeReadError, match=r"jpx\.regulation_flags.*accepts only v2"):
            snapshot_release.resolve_machine_lake(source, pointer)
    else:
        assert (
            snapshot_release.resolve_machine_lake(source, pointer).release_id == pointer.release_id
        )
    old_keys = {obj.key: obj.sha256 for part in dataset.partitions for obj in part.objects}
    for command, pinned in [("hydrate", False), ("hydrate", True), ("hydrate-portfolio", False)]:
        market = tmp_path / f"{command}-{pinned}.sqlite"
        with closing(open_connection(market)) as db, db:
            write_lake_store_origin(
                db, LakeStoreOrigin(pointer.release_id, pointer.manifest_sha256)
            )
        before = market.read_bytes()
        args = [command, "--mirror", str(mirror), "--store", str(market)]
        if pinned:
            args += ["--release", pointer.release_id, "--manifest-sha256", pointer.manifest_sha256]
        assert snapshot_write_cli.main(args) == (1 if version == 1 else 0)
        if version == 1:
            assert "accepts only v2" in capsys.readouterr().err
            assert market.read_bytes() == before
        else:
            with closing(open_connection(market)) as db:
                assert db.execute("PRAGMA user_version").fetchone()[0] == SQLITE_SCHEMA_VERSION
                expected = [CURRENT_ROW] if command == "hydrate" else []
                assert db.execute("SELECT * FROM jpx_regulation_flags").fetchall() == expected
                assert db.execute("SELECT COUNT(*) FROM jquants_daily_bars").fetchone()[0] == 1
    assert {key: sha256_file(mirror / key) for key in old_keys} == old_keys
    assert sha256_file(mirror / pointer.manifest_key) == pointer.manifest_sha256

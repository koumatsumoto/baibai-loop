"""Historical v2/v3/v4 bytes keep their contracts; hydration adds only NULL details."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest
from tests.helpers.lake_policy import narrow_release_policy

from baibai_engine.machine_analysis.observations.financials.edinet_decode import (
    decode_ordinary_share_basis,
)
from baibai_engine.machine_analysis.observations.financials.snapshot_contracts import (
    EDINET_METRICS as CURRENT,
)
from baibai_engine.machine_analysis.observations.financials.snapshot_contracts import (
    EDINET_METRICS_V2,
    EDINET_METRICS_V3,
    EDINET_METRICS_V4,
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
from baibai_engine.storage.snapshots.reader import accepted_dataset, resolve_current_release
from baibai_engine.storage.snapshots.release import LakeReleasePointer, create_release
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.publication.policy import release_policy_for_profile

NOW = datetime(2026, 11, 16, tzinfo=UTC)
SHARE_EVIDENCE = {
    "issued_shares": 1000,
    "reported_filing_date_shares": 1000,
    "archive_sha256": "e" * 64,
    "treasury_shares": 0,
    "source_context": "CurrentYearDuration_NonConsolidatedMember",
    "method": "annual_note_no_treasury",
}


@pytest.fixture(params=[(EDINET_METRICS_V2, 51), (EDINET_METRICS_V3, 53), (EDINET_METRICS_V4, 54)])
def old_release(tmp_path, monkeypatch, request):
    LEGACY, schema_version = request.param
    narrow_release_policy(monkeypatch, datasets=(CURRENT.name,))
    source = tmp_path / "v2.sqlite"
    with closing(sqlite3.connect(source)) as c, c:
        columns = ",".join(
            f"{column.name} {column.sqlite_type}" + ("" if column.nullable else " NOT NULL")
            for column in LEGACY.columns
        )
        c.execute(f"CREATE TABLE edinet_metrics({columns}, PRIMARY KEY(asof_date,ticker))")
        c.execute(f"PRAGMA user_version={schema_version}")
        c.executemany(
            "INSERT INTO edinet_metrics(asof_date,ticker,fcf_ttm) VALUES (?,?,?)",
            [("2026-10-01", "0000", 70), ("2026-11-16", "0000", 80)],
        )
        if LEGACY.contract_version >= 3:
            c.execute(
                "UPDATE edinet_metrics SET financing_lease_repayments_cash_effect=-3, "
                "financing_noncontrolling_dividends_cash_effect=-5"
            )
        if LEGACY is EDINET_METRICS_V4:
            c.execute(
                "UPDATE edinet_metrics SET reported_ordinary_share_basis=?",
                (json.dumps(SHARE_EVIDENCE),),
            )
    mirror = tmp_path / "mirror"
    snapshot = writer.SealedSQLiteSnapshot(
        path=source,
        sealed_at=NOW,
        ref=SQLiteSnapshotSourceRef(
            kind="sqlite_snapshot",
            source_id=f"market-v{schema_version}-" + "a" * 24,
            sha256="a" * 64,
            schema_version=schema_version,
            captured_at=NOW,
        ),
    )
    with monkeypatch.context() as old:
        old.setattr(writer, "SQLITE_SCHEMA_VERSION", schema_version)
        exported = writer.export_dataset_snapshot(
            dataset=LEGACY,
            source_snapshot=snapshot,
            mirror_root=mirror,
            producer_git_commit="a" * 40,
            created_at=NOW,
            build_id="old-edinet",
        )
    policy = release_policy_for_profile("production")
    path, release = create_release(
        catalog={LEGACY.name: LEGACY},
        policy=policy,
        dataset_manifest_paths=[exported.manifest_path],
        mirror_root=mirror,
        created_at=NOW,
        release_id="old-edinet-release",
    )
    pointer = LakeReleasePointer(
        release_id=release.release_id,
        manifest_key=path.relative_to(mirror).as_posix(),
        manifest_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    pointer_path = mirror / current_release_pointer_key()
    pointer_path.parent.mkdir(parents=True, exist_ok=True)
    pointer_path.write_bytes(canonical_lake_model_bytes(pointer))
    cache = LakeObjectCache(root=tmp_path / "cache", source=LocalMirrorSource(mirror))
    fixed = resolve_current_release(cache.source, catalog={CURRENT.name: CURRENT}, policy=policy)
    return cache, fixed, exported, mirror, policy, LEGACY


def test_legacy_hydrates_nulls_and_new_publication_is_v5(old_release, tmp_path):
    cache, fixed, old, mirror, policy, LEGACY = old_release
    assert accepted_dataset(fixed, CURRENT) == LEGACY
    with pytest.raises(ValueError, match="accepts only v5"):
        create_release(
            catalog={CURRENT.name: CURRENT},
            policy=policy,
            dataset_manifest_paths=[old.manifest_path],
            mirror_root=mirror,
            created_at=NOW,
            release_id="must-not-publish-v2",
        )
    out = tmp_path / "current.sqlite"
    with closing(open_connection(out)):
        pass
    with lake_session() as session:
        hydrate_market_store(
            session,
            catalog={CURRENT.name: CURRENT},
            release=fixed,
            cache=cache,
            store=out,
            dataset_names=(CURRENT.name,),
        )
    lease, dividend = (-3, -5) if LEGACY.contract_version >= 3 else (None, None)
    old_evidence = json.dumps(SHARE_EVIDENCE) if LEGACY is EDINET_METRICS_V4 else None
    with closing(sqlite3.connect(out)) as c:
        assert c.execute(
            "SELECT asof_date,fcf_ttm,financing_lease_repayments_cash_effect,financing_noncontrolling_dividends_cash_effect,reported_ordinary_share_basis,ocf_unearned_revenue_cash_effect FROM edinet_metrics ORDER BY asof_date"
        ).fetchall() == [
            ("2026-10-01", 70, lease, dividend, old_evidence, None),
            ("2026-11-16", 80, lease, dividend, old_evidence, None),
        ]
    with closing(sqlite3.connect(out)) as c, c:
        c.execute(
            "UPDATE edinet_metrics SET reported_ordinary_share_basis=?, ocf_unearned_revenue_cash_effect=? WHERE asof_date=?",
            (json.dumps(SHARE_EVIDENCE), -32, "2026-11-16"),
        )
    with writer.sealed_sqlite_snapshot(sqlite_path=out, mirror_root=mirror) as snapshot:
        new = writer.export_dataset_snapshot(
            dataset=CURRENT,
            source_snapshot=snapshot,
            mirror_root=mirror,
            producer_git_commit="b" * 40,
            created_at=NOW,
            build_id="new-edinet",
            previous=old.manifest,
        )
    assert new.manifest.contract_version == 5
    assert new.manifest.totals.rows == 2
    old_keys = {obj.key for part in old.manifest.partitions for obj in part.objects}
    new_keys = {obj.key for part in new.manifest.partitions for obj in part.objects}
    assert not old_keys.intersection(new_keys)
    assert all((mirror / key).is_file() for key in old_keys | new_keys)
    assert (
        accepted_dataset(
            resolve_current_release(cache.source, catalog={CURRENT.name: CURRENT}, policy=policy),
            CURRENT,
        )
        == LEGACY
    )

    new_path, new_release = create_release(
        catalog={CURRENT.name: CURRENT},
        policy=policy,
        dataset_manifest_paths=[new.manifest_path],
        mirror_root=mirror,
        created_at=NOW,
        release_id="new-edinet-release",
    )
    pointer = LakeReleasePointer(
        release_id=new_release.release_id,
        manifest_key=new_path.relative_to(mirror).as_posix(),
        manifest_sha256=hashlib.sha256(new_path.read_bytes()).hexdigest(),
    )
    (mirror / current_release_pointer_key()).write_bytes(canonical_lake_model_bytes(pointer))
    fresh = resolve_current_release(cache.source, catalog={CURRENT.name: CURRENT}, policy=policy)
    assert accepted_dataset(fresh, CURRENT) == CURRENT
    hydrated = tmp_path / "v5-hydrated.sqlite"
    with closing(open_connection(hydrated)):
        pass
    with lake_session() as session:
        hydrate_market_store(
            session,
            catalog={CURRENT.name: CURRENT},
            release=fresh,
            cache=cache,
            store=hydrated,
            dataset_names=(CURRENT.name,),
        )
    with closing(sqlite3.connect(hydrated)) as c:
        rows = c.execute(
            "SELECT financing_lease_repayments_cash_effect,"
            "financing_noncontrolling_dividends_cash_effect,reported_ordinary_share_basis,ocf_unearned_revenue_cash_effect "
            "FROM edinet_metrics ORDER BY asof_date"
        ).fetchall()
    assert rows[0] == (lease, dividend, old_evidence, None)
    assert rows[1][:2] == (lease, dividend)
    assert decode_ordinary_share_basis(rows[1][2]) == decode_ordinary_share_basis(SHARE_EVIDENCE)
    assert rows[1][3] == -32

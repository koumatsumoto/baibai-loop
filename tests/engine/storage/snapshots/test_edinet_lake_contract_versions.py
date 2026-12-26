"""Current EDINET Lake wire preserves the reported signed evidence without aliases."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

from tests.helpers.lake_policy import narrow_release_policy

from baibai_engine.machine_analysis.observations.financials.edinet_decode import (
    decode_ordinary_share_basis,
)
from baibai_engine.machine_analysis.observations.financials.snapshot_contracts import EDINET_METRICS
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.hydrate import hydrate_market_store
from baibai_engine.storage.snapshots.keys import current_release_pointer_key
from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
from baibai_engine.storage.snapshots.reader import accepted_dataset, resolve_current_release
from baibai_engine.storage.snapshots.release import LakeReleasePointer, create_release
from baibai_engine.storage.snapshots.sources import sha256_file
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


def test_current_v6_roundtrip_keeps_each_reported_cf_detail(tmp_path, monkeypatch):
    dataset = EDINET_METRICS
    assert dataset.contract_version == 6
    assert not dataset.legacy_read_contracts
    narrow_release_policy(monkeypatch, datasets=(dataset.name,))
    policy = release_policy_for_profile("production")
    source = tmp_path / "current.sqlite"
    with closing(open_connection(source)) as connection, connection:
        connection.execute(
            "INSERT INTO edinet_metrics(asof_date,ticker,fcf_ttm,"
            "financing_lease_repayments_cash_effect,financing_noncontrolling_dividends_cash_effect,"
            "reported_ordinary_share_basis,ocf_unearned_revenue_cash_effect,ocf_construction_advances_cash_effect) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("2026-11-16", "1826", 80, -3, -5, json.dumps(SHARE_EVIDENCE), -12, -32),
        )
    mirror = tmp_path / "mirror"
    with writer.sealed_sqlite_snapshot(sqlite_path=source, mirror_root=mirror) as sealed:
        exported = writer.export_dataset_snapshot(
            dataset=dataset,
            source_snapshot=sealed,
            mirror_root=mirror,
            producer_git_commit="b" * 40,
            created_at=NOW,
            build_id="current-edinet",
        )
    assert exported.manifest.contract_version == 6
    path, release = create_release(
        catalog={dataset.name: dataset},
        policy=policy,
        dataset_manifest_paths=[exported.manifest_path],
        mirror_root=mirror,
        created_at=NOW,
        release_id="current-edinet-release",
    )
    pointer = LakeReleasePointer(
        release_id=release.release_id,
        manifest_key=path.relative_to(mirror).as_posix(),
        manifest_sha256=sha256_file(path),
    )
    pointer_path = mirror / current_release_pointer_key()
    pointer_path.parent.mkdir(parents=True, exist_ok=True)
    pointer_path.write_bytes(canonical_lake_model_bytes(pointer))
    cache = LakeObjectCache(root=tmp_path / "cache", source=LocalMirrorSource(mirror))
    fixed = resolve_current_release(cache.source, catalog={dataset.name: dataset}, policy=policy)
    assert accepted_dataset(fixed, dataset) == dataset
    hydrated = tmp_path / "hydrated.sqlite"
    with closing(open_connection(hydrated)):
        pass
    with lake_session() as session:
        hydrate_market_store(
            session,
            catalog={dataset.name: dataset},
            release=fixed,
            cache=cache,
            store=hydrated,
            dataset_names=(dataset.name,),
        )
    with closing(sqlite3.connect(hydrated)) as connection:
        (row,) = connection.execute(
            "SELECT fcf_ttm,financing_lease_repayments_cash_effect,"
            "financing_noncontrolling_dividends_cash_effect,reported_ordinary_share_basis,"
            "ocf_unearned_revenue_cash_effect,ocf_construction_advances_cash_effect FROM edinet_metrics"
        ).fetchall()
    assert row[:3] == (80, -3, -5)
    assert decode_ordinary_share_basis(row[3]) == decode_ordinary_share_basis(SHARE_EVIDENCE)
    assert row[4:] == (-12, -32)

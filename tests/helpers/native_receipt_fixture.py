"""Seed finite native original/header fixtures with a real immutable graph and header proof."""

from contextlib import closing
from datetime import UTC, datetime

from baibai_engine.data_collection.receipts.public_pages.receipt_set import FixedReceiptReader
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as HEADER,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW,
)
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.hydrate import hydrate_market_store
from baibai_engine.storage.snapshots.models import ReleaseDatasetPolicy, ReleasePolicy
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
from baibai_engine.storage.snapshots.reader import resolve_release
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.snapshots.retained_rows import save_proof
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    write_lake_store_origin,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.receipt_set import export_receipt_headers, receipt_intake

NOW = datetime(2026, 5, 7, 15, 0, 0, 384, tzinfo=UTC)


def seed_native_receipts(path, responses, *, created_at=NOW):
    """Use the real selected original/header owner, no raw body table in Market."""
    mirror = path.parent / (path.stem + "-native-receipts")
    mirror.mkdir()
    with closing(open_connection(path)) as conn:
        names = [
            name
            for name in (
                "external_assessment.model_valuation_observations",
                "external_assessment.analyst_rating_observations",
                "external_assessment.analyst_forecast_observations",
                "external_assessment.quants_score_observations",
                "jquants.daily_bars",
                "jquants.short_sale_reports",
                "jquants.market_calendar",
            )
            if conn.execute(f"SELECT 1 FROM {LAKE_DATASETS[name].sqlite_table} LIMIT 1").fetchone()
        ]
    with writer.sealed_sqlite_snapshot(sqlite_path=path, mirror_root=mirror) as snap:
        ordinary = [
            writer.export_dataset_snapshot(
                dataset=LAKE_DATASETS[name],
                mirror_root=mirror,
                source_snapshot=snap,
                producer_git_commit="a" * 40,
                created_at=created_at,
            ).manifest_path
            for name in names
        ]

    def fixed(manifests, dataset_names, release_id):
        release_path, _ = create_release(
            dataset_manifest_paths=manifests,
            mirror_root=mirror,
            release_id=release_id,
            catalog={name: LAKE_DATASETS[name] for name in dataset_names},
            policy=ReleasePolicy(
                profile="production",
                policy_version=1,
                datasets=tuple(
                    ReleaseDatasetPolicy(
                        dataset=name, required=True, require_complete_coverage=False
                    )
                    for name in dataset_names
                ),
                native_receipt_owner=True,
                max_manifest_bytes=16 * 1024**2,
                max_objects=10_000,
            ),
            created_at=created_at,
        )
        release = resolve_release(
            LocalMirrorSource(mirror), release_id, manifest_sha256=sha256_file(release_path)
        )
        with closing(open_connection(path)) as conn, conn:
            write_lake_store_origin(
                conn, LakeStoreOrigin(release.release_id, release.manifest_sha256)
            )
        return release

    base = fixed(ordinary, names, "fixture-before-receipts")
    cache = LakeObjectCache(root=mirror, source=LocalMirrorSource(mirror))
    with closing(open_connection(path)) as conn, lake_session() as session:
        reader = FixedReceiptReader(conn, session=session, cache=cache, release=base)
        with receipt_intake(reader, proof=None) as intake:
            intake.retain(responses)
            prepared = intake.finish(
                build_id="fixture-originals", producer_git_commit="a" * 40, created_at=created_at
            )
        assert prepared is not None
    with writer.sealed_sqlite_snapshot(sqlite_path=path, mirror_root=mirror) as snap:
        headers = export_receipt_headers(
            source_snapshot=snap,
            prepared=prepared,
            mirror_root=mirror,
            producer_git_commit="a" * 40,
            build_id="fixture-headers",
            created_at=created_at,
        )
    release = fixed(
        [*ordinary, prepared.raw.manifest_path, headers.manifest_path],
        [*names, RAW.name, HEADER.name],
        "fixture-native-receipts",
    )
    with lake_session() as session:
        proof = hydrate_market_store(
            session,
            catalog={HEADER.name: HEADER},
            release=release,
            cache=cache,
            store=path,
            dataset_names=(HEADER.name,),
            prove_retained_dataset=HEADER.name,
        ).retained_rows
        assert proof is not None
        save_proof(mirror, proof)
    return mirror, release

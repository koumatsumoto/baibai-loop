"""Seed historical Lake-only pointers in MemoryR2, using the real graph staging owner.

These helpers are fixtures, not an alternative current Machine publication protocol.
The production writer owns conditional Machine activation and retirement.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from baibai_engine.storage.snapshots.keys import current_release_pointer_key
from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
from baibai_jobs.publication import snapshot_publication
from baibai_jobs.publication.snapshot_release import (
    StagedLake,
    read_pointer_snapshot,
    stage_release,
)
from tests.helpers.r2_store import MemoryR2Store

if TYPE_CHECKING:
    from baibai_engine.machine_analysis.generation.contracts import InputSnapshot


def _seed_pointer(store: MemoryR2Store, staged: StagedLake) -> None:
    assert isinstance(store, MemoryR2Store)
    assert staged.base.pointer is None or staged.base.pointer.machine is None
    store.store_object(current_release_pointer_key(), canonical_lake_model_bytes(staged.pointer))


def seed_lake_release_fixture(
    *,
    mirror_root: Path,
    release_manifest_path: Path,
    store: MemoryR2Store,
    expected_release_sha256: str | None = None,
) -> StagedLake:
    assert isinstance(store, MemoryR2Store)
    staged = stage_release(
        mirror_root=mirror_root,
        release_manifest_path=release_manifest_path,
        store=store,
        base=read_pointer_snapshot(store),
        expected_release_sha256=expected_release_sha256,
    )
    _seed_pointer(store, staged)
    return staged


def seed_prepared_market_lake_fixture(
    prepared: snapshot_publication.PreparedMarketLake, *, store: MemoryR2Store
) -> snapshot_publication.MarketLakePublishReport:
    assert isinstance(store, MemoryR2Store)
    staged, report = snapshot_publication.stage_prepared_market_lake(prepared, store=store)
    _seed_pointer(store, staged)
    return report


def seed_market_lake_fixture(
    *,
    sqlite_path: Path,
    mirror_root: Path,
    store: MemoryR2Store,
    release_id: str | None = None,
    edinet_input: InputSnapshot | None = None,
) -> snapshot_publication.MarketLakePublishReport:
    assert isinstance(store, MemoryR2Store)
    with snapshot_publication.prepare_market_lake(
        sqlite_path=sqlite_path,
        mirror_root=mirror_root,
        store=store,
        release_id=release_id,
        edinet_input=edinet_input,
    ) as prepared:
        return seed_prepared_market_lake_fixture(prepared, store=store)

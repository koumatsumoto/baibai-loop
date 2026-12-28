from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest
from tests.helpers.edinet_research_sources import facts_at_test_clock, source_zip
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import lake as lake

from baibai_engine.machine_analysis.observations.financials.edinet_facts.extract import (
    extract_facts,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.models import (
    filing_identity,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.store import store_facts
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.hydrate import hydrate_market_store
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
from baibai_engine.storage.snapshots.reader import (
    LakeReadError,
    accepted_dataset,
    materialize_partitions,
    resolve_release,
    selected_partitions,
)
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.snapshots.writer import export_dataset_snapshot, sealed_sqlite_snapshot
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile
from baibai_jobs.publication.snapshot_cli import main as snapshot_main


def test_facts_export_fixed_read_and_hydrate(tmp_path, monkeypatch):
    names = ("edinet.segment_facts", "edinet.debt_schedule")
    narrow_release_policy(monkeypatch, datasets=names)
    db = tmp_path / "source.sqlite"
    store_facts(
        db,
        identity=filing_identity("1873", "S100YR5P", "2026-07-22 10:00"),
        facts=facts_at_test_clock(),
    )
    mirror = tmp_path / "mirror"
    stamp = datetime(2026, 9, 19, tzinfo=UTC)
    with sealed_sqlite_snapshot(
        sqlite_path=db, mirror_root=mirror, snapshot_id="facts"
    ) as snapshot:
        exports = [
            export_dataset_snapshot(
                dataset=LAKE_DATASETS[name],
                mirror_root=mirror,
                source_snapshot=snapshot,
                producer_git_commit="a" * 40,
                build_id=name.replace(".", "-"),
                created_at=stamp,
            )
            for name in names
        ]
    for exported in exports:
        assert exported.manifest.layer == "l2_processed"
        assert all(
            item.key.startswith("lake/l2/processed/")
            for partition in exported.manifest.partitions
            for item in partition.objects
        )
    path, release = create_release(
        dataset_manifest_paths=[exported.manifest_path for exported in exports],
        mirror_root=mirror,
        release_id="facts-release",
        created_at=stamp,
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    assert all(release.datasets[name].layer == "l2_processed" for name in names)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    source = LocalMirrorSource(mirror)
    fixed = resolve_release(source, release.release_id, manifest_sha256=digest)
    cache = LakeObjectCache(root=mirror, source=source)
    with lake_session() as session:
        for name, alias in zip(names, ("segments", "debt"), strict=True):
            paths = materialize_partitions(
                cache,
                dataset=accepted_dataset(fixed, LAKE_DATASETS[name]),
                partitions=selected_partitions(fixed, name),
            )
            session.connection.read_parquet([str(path) for path in paths]).create_view(alias)
        result = session.connection.execute(
            "SELECT debt_category, sum(principal) AS principal FROM debt "
            "WHERE source_doc_id=$doc AND disclosed_on=$day AND due_from_months=12 "
            "GROUP BY debt_category ORDER BY debt_category",
            {"doc": "S100YR5P", "day": "2026-07-22"},
        ).fetchall()
        assert result == [("bonds", 130000000.0), ("long_term_borrowings", 1282000000.0)]
        before = session.connection.execute(
            "SELECT count(*) FROM segments WHERE disclosed_on BETWEEN $start AND $cutoff",
            {"start": "2025-01-01", "cutoff": "2026-07-21"},
        ).fetchone()
        assert before == (0,)  # comparative values are available on submission, not period_end
    target = tmp_path / "target.sqlite"
    open_connection(target).close()
    with lake_session() as session:
        report = hydrate_market_store(
            session,
            release=fixed,
            cache=cache,
            store=target,
            dataset_names=names,
            catalog=LAKE_DATASETS,
        )
    assert report.rows == {"edinet.segment_facts": 40, "edinet.debt_schedule": 11}
    with closing(sqlite3.connect(target)) as conn, conn:
        assert (
            conn.execute(
                "select count(*) from edinet_segment_facts where value is null"
            ).fetchone()[0]
            == 2
        )
        assert (
            conn.execute(
                "select sum(principal) from edinet_debt_schedule where due_from_months=12"
            ).fetchone()[0]
            == 1412000000
        )


@pytest.mark.parametrize("kind", ["segments", "debt"])
def test_selected_fact_read_uses_only_the_requested_filing_month(
    tmp_path, monkeypatch, capsys, kind
):
    names = ("edinet.segment_facts", "edinet.debt_schedule")
    dataset_name = names[0] if kind == "segments" else names[1]
    command = "edinet-segments" if kind == "segments" else "edinet-debt-schedule"
    narrow_release_policy(monkeypatch, datasets=names)
    db = tmp_path / "original.sqlite"
    sources = [
        ("1873", "S100YR5P", "2026-07-22 10:00"),
        ("2501", "S100XTM0", "2026-03-27 10:00")
        if kind == "segments"
        else ("1811", "S100YJ24", "2026-06-24 14:00"),
    ]
    if kind == "debt":
        # Synthetic dash for the null-vs-zero boundary; the real source rows above stay intact.
        sources.append(("1873", "S100NILL", "2026-05-22 10:00"))
    expected = {}
    for ticker, doc, stamp in sources:
        # Original-derived contexts/units/amounts; the filing clocks in
        # this fixture are test clocks, not verified publication timestamps.
        content = (
            source_zip("S100YR5P", replace={"&gt;1,282&lt;": "&gt;－&lt;"})
            if doc == "S100NILL"
            else source_zip(doc)
        )
        facts = extract_facts(content=content, ticker=ticker, doc_id=doc, submitted=stamp)
        expected[doc] = [
            row.model_dump(mode="json")
            for row in (facts.segments if kind == "segments" else facts.debt)
        ]
        store_facts(db, identity=filing_identity(ticker, doc, stamp), facts=facts)
    mirror = tmp_path / "mirror"
    fixed_at = datetime(2026, 9, 19, tzinfo=UTC)
    with sealed_sqlite_snapshot(
        sqlite_path=db, mirror_root=mirror, snapshot_id="segments"
    ) as snapshot:
        exports = [
            export_dataset_snapshot(
                dataset=LAKE_DATASETS[name],
                mirror_root=mirror,
                source_snapshot=snapshot,
                producer_git_commit="a" * 40,
                build_id=name.replace(".", "-"),
                created_at=fixed_at,
            )
            for name in names
        ]
    path, release = create_release(
        dataset_manifest_paths=[exported.manifest_path for exported in exports],
        mirror_root=mirror,
        release_id="segments-release",
        created_at=fixed_at,
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    fixed = resolve_release(LocalMirrorSource(mirror), release.release_id, manifest_sha256=digest)
    before = db.read_bytes()
    mirror_before = {
        item.relative_to(mirror): item.read_bytes() for item in mirror.rglob("*") if item.is_file()
    }
    reads = []
    materialize = LakeObjectCache.materialize

    def track(self, obj):
        reads.append(obj.key)
        return materialize(self, obj)

    monkeypatch.setattr(LakeObjectCache, "materialize", track)
    base = [
        command,
        "--mirror",
        str(mirror),
        "--release",
        release.release_id,
        "--manifest-sha256",
        digest,
    ]

    def args(ticker, doc, stamp):
        return [*base, "--ticker", ticker, "--doc-id", doc, "--submitted-at", stamp]

    for ticker, doc, stamp in sources:
        reads.clear()
        assert snapshot_main(args(ticker, doc, stamp)) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["release_id"] == release.release_id
        assert out["release_manifest_sha256"] == digest
        assert out["dataset"] == dataset_name
        assert out["dataset_manifest_sha256"] == fixed.dataset_manifest_sha256[dataset_name]
        assert (
            out["dataset_data_as_of"]
            == fixed.dataset_manifests[dataset_name].data_as_of.isoformat()
        )
        assert out["coverage_status"] == fixed.dataset_manifests[dataset_name].coverage_status
        assert out["read_semantics"] == (
            "reported_annual_segment_rows_not_complete_or_current_exposure"
            if kind == "segments"
            else "reported_annual_debt_schedule_rows_not_complete_or_current_liabilities"
        )
        assert out["requested_filing"] == filing_identity(ticker, doc, stamp).model_dump(
            mode="json"
        )
        assert out["facts"] == expected[doc]
        assert "unavailable_reason" not in out
        month = int(stamp[5:7])
        parts = selected_partitions(fixed, dataset_name, periods=((2026, month),))
        assert reads == [obj.key for part in parts for obj in part.objects]

    # The actual issuer labels and absent facts (including nil) are not recoded.
    if kind == "segments":
        current = [
            row
            for row in expected["S100YR5P"]
            if row["segment_name"] == "住宅事業" and row["period_end"] == "2026-04-30"
        ]
        assert {row["metric"]: row["value"] for row in current}["external_sales"] == 25_316_000_000
        assert any(row["value"] is None for row in expected["S100XTM0"])
        assert any(row["segment_kind"] == "reconciliation" for row in expected["S100XTM0"])
    else:
        debt = expected["S100YR5P"]
        assert len(debt) == 11
        assert {row["balance_sheet_date"] for row in debt} == {"2026-04-30"}
        assert all(row["currency"] == "JPY" and "/table[" in row["source_locator"] for row in debt)
        assert {
            (row["debt_category"], row["due_from_months"], row["due_to_months"]): row["principal"]
            for row in debt
            if row["due_from_months"] == 12
        } == {("bonds", 12, 24): 130_000_000, ("long_term_borrowings", 12, 24): 1_282_000_000}
        assert {row["debt_category"] for row in expected["S100YJ24"]} == {
            "short_term_borrowings",
            "long_term_borrowings",
        }
        assert any(row["principal"] is None for row in expected["S100NILL"])

    for ticker, stamp in (("2501", sources[0][2]), ("1873", "2026-07-22 11:00")):
        assert snapshot_main(args(ticker, "S100YR5P", stamp)) == 1
        assert "differ from the requested filing" in capsys.readouterr().err
    for doc, stamp, reason in (
        ("S100YR5P", "2026-08-22 10:00", "submission_month_not_published"),
        ("S100ZZZZ", sources[0][2], "document_not_in_published_facts"),
    ):
        reads.clear()
        assert snapshot_main(args("1873", doc, stamp)) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["facts"] == []
        assert out["unavailable_reason"] == reason
        if reason == "submission_month_not_published":
            assert reads == []
    reads.clear()
    invalid = args(*sources[0])
    invalid[invalid.index(digest)] = "f" * 64
    assert snapshot_main(invalid) == 1
    capsys.readouterr()
    assert reads == []
    assert db.read_bytes() == before
    assert mirror_before == {
        item.relative_to(mirror): item.read_bytes() for item in mirror.rglob("*") if item.is_file()
    }


@pytest.mark.parametrize("command", ["edinet-segments", "edinet-debt-schedule"])
def test_old_fixed_release_without_optional_facts_remains_readable(lake, capsys, command):
    mirror, pointer = lake
    source = LocalMirrorSource(mirror)
    fixed = resolve_release(source, pointer.release_id, manifest_sha256=pointer.manifest_sha256)
    assert fixed.release_id == pointer.release_id
    dataset_name = (
        "edinet.segment_facts" if command == "edinet-segments" else "edinet.debt_schedule"
    )
    assert dataset_name not in fixed.dataset_names()
    with pytest.raises(LakeReadError, match="does not contain dataset"):
        accepted_dataset(fixed, LAKE_DATASETS[dataset_name])
    assert (
        snapshot_main(
            [
                command,
                "--mirror",
                str(mirror),
                "--release",
                pointer.release_id,
                "--manifest-sha256",
                pointer.manifest_sha256,
                "--ticker",
                "1873",
                "--doc-id",
                "S100YR5P",
                "--submitted-at",
                "2016-01-01 10:00",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["facts"] == []
    assert result["unavailable_reason"] == "dataset_not_published"
    cache = LakeObjectCache(root=mirror, source=source)
    paths = materialize_partitions(
        cache,
        dataset=accepted_dataset(fixed, LAKE_DATASETS["jquants.daily_bars"]),
        partitions=selected_partitions(fixed, "jquants.daily_bars"),
    )
    with lake_session() as session:
        assert session.connection.read_parquet([str(path) for path in paths]).count(
            "*"
        ).fetchone() == (4,)

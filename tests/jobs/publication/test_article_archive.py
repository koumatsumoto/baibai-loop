"""Retiring articles from daily delivery does not retire fixed article evidence."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from tests.helpers.archived_trend import SURVEY, saved_artifact
from tests.helpers.jquants_receipts import receive
from tests.helpers.lake_fixture_publication import (
    seed_lake_release_fixture,
    seed_prepared_market_lake_fixture,
)
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import export_market_fixture, market_store
from tests.helpers.master_calendar_native import seed_calendar
from tests.helpers.price_native import seed_prices
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.cli.articles import main as article_cli
from baibai_engine.data_collection.receipts.articles.contracts import (
    ArticleEvidenceRef,
    ArticleReceipt,
    BodyRef,
)
from baibai_engine.data_collection.receipts.articles.store import retain_receipt
from baibai_engine.machine_analysis.observations.articles.projection import project_receipt
from baibai_engine.machine_analysis.observations.articles.reader import FixedArticleReader
from baibai_engine.machine_analysis.observations.articles.store import save_artifact
from baibai_engine.machine_analysis.observations.trends.validation import decode_artifact
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.hydrate import dehydrate_market_store
from baibai_engine.storage.snapshots.objects import LakeObjectCache
from baibai_engine.storage.snapshots.reader import resolve_current_release, resolve_release
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    write_lake_store_origin,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.publication import snapshot_publication as publication
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile
from baibai_jobs.publication.snapshot_write_cli import hydrate_release

ARCHIVE = {
    "articles.source_receipts",
    "articles.projection_runs",
    "articles.observations",
    "articles.extraction_artifacts",
}
ACTIVE = "jquants.source_pages"
DAY = date(2026, 11, 2)
AT = datetime(2026, 11, 2, tzinfo=UTC)


def test_daily_retires_article_payloads_but_fixed_evidence_stays_readable(
    tmp_path, monkeypatch, capsys
):
    catalog = {name: LAKE_DATASETS[name] for name in sorted(ARCHIVE | {ACTIVE})}
    narrow_release_policy(monkeypatch, datasets=catalog)
    monkeypatch.setattr(publication, "LAKE_DATASETS", catalog)
    monkeypatch.setattr(publication, "lake_verified_git_commit", lambda: "a" * 40)

    remote = MemoryR2Store()
    source = SimpleNamespace(read_bytes=remote.get_bytes)
    mirror = tmp_path / "publish"
    market = market_store(
        tmp_path / "market.sqlite",
        daily_bars=(("1301", DAY.isoformat(), 100.0, 1000.0),),
        short_sale_reports=(),
    )
    seed_prices(remote, market, tmp_path / "price-source")
    seed_calendar(remote, market, tmp_path / "calendar-source", as_of=DAY)
    request = receive(market, "margin_alerts", {}, b'{"data":[]}', AT)
    body = f'<div class="entry"><h1>合成・医薬品調査</h1><p>{SURVEY}</p></div>'.encode()
    body_ref = BodyRef(receipt_id="retained-original", sha256=hashlib.sha256(body).hexdigest())
    receipt = ArticleReceipt(
        receipt_id=body_ref.receipt_id,
        source="tsr_data",
        requested_url="https://example.invalid/synthetic-pharma-survey",
        received_at=AT,
        status="ok",
        http_status=200,
        encoding="utf-8",
        body_ref=body_ref,
    )
    with closing(sqlite3.connect(market)) as connection, connection:
        retain_receipt(connection, receipt, body=body)
        _, (observation,) = project_receipt(
            connection, receipt.receipt_id, kind="document", generated_at=AT
        )
        artifact = saved_artifact(receipt, observation)
        save_artifact(connection, artifact)
    export = export_market_fixture(
        sqlite_path=market,
        mirror_root=mirror,
        producer_git_commit="a" * 40,
        catalog=catalog,
        expected_store_origin=None,
        created_at=AT,
    )
    assert set(export.datasets) == ARCHIVE | {ACTIVE}
    old_path, _ = create_release(
        dataset_manifest_paths=[item.manifest_path for item in export.datasets.values()],
        mirror_root=mirror,
        release_id="with-articles",
        catalog=catalog,
        policy=release_policy_for_profile("production"),
    )
    seed_lake_release_fixture(mirror_root=mirror, release_manifest_path=old_path, store=remote)
    old = resolve_current_release(
        source, catalog=catalog, policy=release_policy_for_profile("production")
    )
    article_keys = {
        item.key
        for name in ARCHIVE
        for part in old.dataset_manifests[name].partitions
        for item in part.objects
    }
    assert len(article_keys) == len(ARCHIVE)
    old_article_bodies = {key: remote.values[key].body for key in article_keys}
    with closing(sqlite3.connect(market)) as connection, connection:
        write_lake_store_origin(connection, LakeStoreOrigin(old.release_id, old.manifest_sha256))
    dehydrate_market_store(market, catalog=catalog, release=old)

    remote.get_keys.clear()
    cache = LakeObjectCache(tmp_path / "daily-fetch", source)
    with lake_session() as session:
        daily = hydrate_release(
            session, cache, store=market, release=old, bucket=None, mode="daily"
        )
    assert daily.rows == {ACTIVE: 1}
    assert article_keys.isdisjoint(remote.get_keys)
    with closing(sqlite3.connect(market)) as connection:
        for name in ARCHIVE:
            assert connection.execute(
                f"SELECT COUNT(*) FROM {catalog[name].sqlite_table}"  # nosec B608
            ).fetchone() == (0,)
        assert connection.execute("SELECT request_id FROM jquants_source_pages").fetchone() == (
            request,
        )

    remote.put_keys.clear()
    with publication.prepare_market_lake(
        sqlite_path=market, mirror_root=mirror, store=remote, as_of=DAY, release_id="current"
    ) as prepared:
        assert set(prepared.release.datasets) == set(prepared.export.datasets) == {ACTIVE}
        seed_prepared_market_lake_fixture(prepared, store=remote)
    assert article_keys.isdisjoint(remote.get_keys + remote.put_keys)
    assert remote.delete_keys == []
    assert old_article_bodies == {key: remote.values[key].body for key in article_keys}

    current = resolve_current_release(
        source, catalog=catalog, policy=release_policy_for_profile("production")
    )
    assert current.release_id == "current"
    dehydrate_market_store(market, catalog=catalog, release=current)
    with lake_session() as session:
        tomorrow = hydrate_release(
            session, cache, store=market, release=current, bucket=None, mode="daily"
        )
    assert tomorrow.rows == {ACTIVE: 1}
    assert article_keys.isdisjoint(remote.get_keys)

    # The same archived graphs still resolve by their explicit old ID and digest.
    archived = resolve_release(source, old.release_id, manifest_sha256=old.manifest_sha256)
    historical = tmp_path / "historical.sqlite"
    open_connection(historical).close()
    with lake_session() as session:
        full = hydrate_release(
            session, cache, store=historical, release=archived, bucket=None, mode="full"
        )
    assert full.rows == dict.fromkeys(ARCHIVE | {ACTIVE}, 1)
    reference = ArticleEvidenceRef(
        lineage_release_id=old.release_id,
        lineage_manifest_sha256=old.manifest_sha256,
        receipt_id=receipt.receipt_id,
        receipt_sha256=receipt.sha256,
        body_ref=body_ref,
        original_url=receipt.requested_url,
        observation_id=observation.observation_id,
        observation_sha256=observation.sha256,
        artifact_id=artifact.artifact_id,
        artifact_sha256=artifact.sha256,
    )
    evidence = FixedArticleReader(archived, cache).exact_evidence(reference)
    assert evidence.body == body
    assert evidence.artifact == artifact
    source_file = tmp_path / "reference.json"
    source_file.write_text(reference.model_dump_json())
    evidence_dir = tmp_path / "exact-evidence"
    assert (
        article_cli(
            [
                "exact-evidence",
                "--release",
                old.release_id,
                "--manifest-sha256",
                old.manifest_sha256,
                "--mirror",
                str(mirror),
                "--cache",
                str(tmp_path / "cli-cache"),
                "--reference-file",
                str(source_file),
                "--output-dir",
                str(evidence_dir),
            ]
        )
        == 0
    )
    assert '"semantic_validation": "trend-claims-v1"' in capsys.readouterr().out
    assert (evidence_dir / "body.bin").read_bytes() == body
    assert json.loads((evidence_dir / "evidence.json").read_text())[
        "artifact"
    ] == artifact.model_dump(mode="json")

    # A well-shaped semantic envelope still has to match the exact saved
    # observation and its original receipt, not just its IDs and schema name.
    decoded = decode_artifact(artifact, observation, receipt=receipt)
    (claim,) = decoded.claims
    (span,) = claim.spans
    assert observation.text[span.start : span.end] == "78.1"
    for field, value in (("source", "mof"), ("received_at", "2026-11-03T00:00:00+00:00")):
        payload = json.loads(artifact.model_dump_json())["payload"]
        payload["evidence"][field] = value
        with pytest.raises(ValueError, match="semantic evidence differs"):
            decode_artifact(
                artifact.model_copy(update={"payload": payload}), observation, receipt=receipt
            )
    payload = json.loads(artifact.model_dump_json())["payload"]
    payload["claims"][0]["spans"][0]["end"] = len(observation.text) + 1
    with pytest.raises(ValueError, match="claim span is outside"):
        decode_artifact(
            artifact.model_copy(update={"payload": payload}), observation, receipt=receipt
        )

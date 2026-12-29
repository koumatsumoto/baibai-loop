"""Build exact saved article packets without the retired acquisition code."""

import gzip
import hashlib
import json
from datetime import UTC, datetime

from baibai_engine.data_collection.receipts.articles.contracts import ArticleReceipt, BodyRef
from baibai_engine.machine_analysis.observations.articles.contracts import (
    ArticleExtractionArtifact,
    ArticleObservation,
    ArticleProjectionRun,
    ArticleTime,
)

SLOT = datetime(2026, 10, 29, 13, 13, tzinfo=UTC)


def make_packet(tmp_path, source="boj_news"):
    from baibai_engine.storage.sqlite.source_cache.schema import open_connection

    directory = tmp_path / source
    directory.mkdir()
    open_connection(directory / "receipts.sqlite").close()
    (directory / "result.json").write_text(
        json.dumps(
            {"source": source, "started_at": SLOT.isoformat(), "asof": SLOT.date().isoformat()}
        )
    )
    return directory


def receipt(identity="original", body=b"synthetic"):
    return ArticleReceipt(
        receipt_id=identity,
        source="mof_news",
        requested_url="https://www.mof.go.jp/insideLink/example.html",
        received_at=datetime(2026, 11, 1, tzinfo=UTC),
        status="ok",
        http_status=200,
        encoding="utf-8",
        body_ref=BodyRef(receipt_id=identity, sha256=hashlib.sha256(body).hexdigest()),
    )


def seed_receipt(conn, original, *, body=None):
    """Materialize an explicit archived wire row, without invoking a retired writer."""
    conn.execute(
        "INSERT INTO article_source_receipts VALUES (?,?,?,?,?,?)",
        (
            original.receipt_id,
            original.source,
            original.received_at.astimezone(UTC).date().isoformat(),
            original.sha256,
            original.model_dump_json(),
            gzip.compress(body, mtime=0) if body is not None else None,
        ),
    )


def seed_observation(
    conn,
    original,
    *,
    title,
    text,
    original_url=None,
    published=None,
    content_scope="summary",
    missing_parts=(),
):
    """Fixture-only stored observation/run; no source-specific parsing or inference."""
    assert original.body_ref is not None
    url = original_url or original.requested_url
    observation = ArticleObservation(
        article_id=f"fixture:{original.source}:{url}",
        source=original.source,
        receipt_id=original.receipt_id,
        receipt_sha256=original.sha256,
        body_ref=original.body_ref,
        native_locator="/fixture/item",
        original_url=url,
        title=title,
        text=text,
        published=published if published is not None else ArticleTime(),
        content_scope=content_scope,
        missing_parts=missing_parts,
        parser_revision="synthetic-retained-v1",
        text_revision="article-text-v1",
    )
    day = original.received_at.astimezone(UTC).date().isoformat()
    conn.execute(
        "INSERT INTO article_observations VALUES (?,?,?,?,?,?)",
        (
            observation.observation_id,
            observation.article_id,
            observation.receipt_id,
            day,
            observation.sha256,
            observation.model_dump_json(),
        ),
    )
    run = ArticleProjectionRun(
        receipt_id=original.receipt_id,
        receipt_sha256=original.sha256,
        parser_revision=observation.parser_revision,
        generated_at=original.received_at,
        status="parsed",
        observation_ids=(observation.observation_id,),
    )
    conn.execute(
        "INSERT INTO article_projection_runs VALUES (?,?,?,?)",
        (run.run_id, run.receipt_id, day, run.model_dump_json()),
    )
    return observation


def seed_artifact(conn, artifact: ArticleExtractionArtifact):
    """Store the exact fixture envelope so the active reader verifies it."""
    conn.execute(
        "INSERT INTO article_extraction_artifacts VALUES (?,?,?,?,?)",
        (
            artifact.artifact_id,
            artifact.observation_id,
            artifact.generated_at.astimezone(UTC).date().isoformat(),
            artifact.sha256,
            artifact.model_dump_json(),
        ),
    )

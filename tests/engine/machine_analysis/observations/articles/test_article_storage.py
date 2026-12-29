"""Synthetic originals only: receipt closure, immutable artifacts and retained exact evidence."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from tests.helpers.article_evidence import seed_artifact, seed_observation, seed_receipt

from baibai_engine.cli.articles import _semantic_validation, main
from baibai_engine.data_collection.receipts.articles.contracts import (
    ArticleEvidenceRef,
    ArticleReceipt,
    BodyRef,
    digest_json,
)
from baibai_engine.data_collection.receipts.articles.snapshot_contracts import ARTICLE_RECEIPTS
from baibai_engine.data_collection.receipts.articles.store import (
    ArticleStoreError,
    read_receipt,
    read_receipt_body,
)
from baibai_engine.machine_analysis.observations.articles.contracts import (
    ArticleExtractionArtifact,
    ArticleTime,
)
from baibai_engine.machine_analysis.observations.articles.reader import FixedArticleReader
from baibai_engine.machine_analysis.observations.articles.snapshot_contracts import (
    ARTICLE_EXTRACTION_ARTIFACTS,
    ARTICLE_OBSERVATIONS,
    ARTICLE_PROJECTION_RUNS,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.snapshots.models import ReleaseDatasetPolicy, ReleasePolicy
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
from baibai_engine.storage.snapshots.reader import LakeReadError, resolve_release
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.snapshots.writer import export_dataset_snapshot, sealed_sqlite_snapshot
from baibai_engine.storage.sqlite.source_cache import schema

AT = datetime(2026, 10, 1, tzinfo=UTC)
URL = "https://www.tsr-net.co.jp/data/json/search-2.json"
CATALOG = {
    d.name: d
    for d in (
        ARTICLE_RECEIPTS,
        ARTICLE_OBSERVATIONS,
        ARTICLE_PROJECTION_RUNS,
        ARTICLE_EXTRACTION_ARTIFACTS,
    )
}


def test_article_digest_reuses_canonical_json_without_changing_json_value_hashes():
    value = {"z": [True, None, 3.25], "a": {"日本語": "合成"}}
    original = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    assert canonical_json(value).encode("utf-8") == original
    assert digest_json(value) == hashlib.sha256(original).hexdigest()


def test_cli_semantic_seam_rejects_malformed_known_payload_without_claiming_unknown_valid(tmp_path):
    body = payload()
    with closing(schema.open_connection(tmp_path / "market.sqlite")) as conn, conn:
        original = receipt("semantic", body)
        seed_receipt(conn, original, body=body)
        observation = seed_tsr_observation(conn, original)
        unknown = artifact(observation)
        assert _semantic_validation(unknown, observation) == "raw_integrity_only"
        with pytest.raises(ValidationError):
            _semantic_validation(
                unknown.model_copy(update={"payload": {"schema": "trend-claims-v1"}}),
                observation,
            )


@pytest.mark.parametrize("command", ["save-receipt", "save-artifact", "project"])
def test_retired_article_writers_are_not_cli_commands(command, tmp_path):
    store = tmp_path / "retired-article-writer.sqlite"
    with pytest.raises(SystemExit) as error:
        main([command, "--sqlite-path", str(store)])
    assert error.value.code == 2
    assert not store.exists()


def test_exact_304_body_owner_can_be_in_an_earlier_month(tmp_path, monkeypatch):
    first_at = datetime(2026, 9, 30, 23, 59, tzinfo=UTC)
    second_at = datetime(2026, 10, 1, 0, 1, tzinfo=UTC)
    raw = payload()
    first = receipt("september", raw, at=first_at).model_copy(update={"encoding": "utf-8"})
    unchanged = ArticleReceipt(
        receipt_id="october-304",
        source="tsr_data",
        requested_url=URL,
        received_at=second_at,
        encoding="cp932",
        status="not_modified",
        http_status=304,
        body_ref=first.body_ref,
    )
    path = tmp_path / "market.sqlite"
    with closing(schema.open_connection(path)) as conn, conn:
        seed_receipt(conn, first, body=raw)
        seed_receipt(conn, unchanged)
        seed_tsr_observation(conn, unchanged)
    reader = publish(path, tmp_path / "mirror", "cross-month", second_at)
    listing = reader.list(month="2026-10")
    reference = ArticleEvidenceRef.model_validate(listing["items"][0]["reference"])
    assert reference.receipt_month == reference.observation_month == "2026-10"
    assert reference.body_month is None
    from baibai_engine.machine_analysis.observations.articles import reader as article_reader

    materialize = article_reader.materialize_partitions
    selections = []

    def record(cache, *, dataset, partitions):
        selections.append((dataset.name, tuple(part.values["month"] for part in partitions)))
        return materialize(cache, dataset=dataset, partitions=partitions)

    monkeypatch.setattr(article_reader, "materialize_partitions", record)
    assert reader.get(reference).body == raw
    without_receipt_month = ArticleEvidenceRef.model_validate(
        reference.model_dump(exclude={"receipt_month"})
    )
    evidence = reader.get(without_receipt_month)
    assert evidence.receipt == unchanged
    assert evidence.body == raw
    assert evidence.observation is not None
    assert evidence.observation.receipt_id == unchanged.receipt_id
    receipt_reads = [months for name, months in selections if name == ARTICLE_RECEIPTS.name]
    assert receipt_reads[-1] == (9,)

    source = tmp_path / "reference.json"
    source.write_text(reference.model_dump_json())
    for command in ("get", "exact-evidence"):
        output = tmp_path / command
        args = [
            command,
            "--release",
            reader.release.release_id,
            "--manifest-sha256",
            reader.release.manifest_sha256,
            "--mirror",
            str(tmp_path / "mirror"),
            "--cache",
            str(tmp_path / "cli-cache"),
            "--reference-file",
            str(source),
            "--output-dir",
            str(output),
        ]
        assert main(args) == 0
        saved = json.loads((output / "evidence.json").read_bytes())
        assert saved["receipt"] == unchanged.model_dump(mode="json")
        assert (output / "body.bin").read_bytes().decode(saved["body_encoding"]) == raw.decode()


def receipt(identity, body, *, at=AT):
    return ArticleReceipt(
        receipt_id=identity,
        source="tsr_data",
        requested_url=URL,
        received_at=at,
        status="ok",
        http_status=200,
        etag='"synthetic"',
        body_ref=BodyRef(receipt_id=identity, sha256=hashlib.sha256(body).hexdigest()),
    )


def payload(summary="合成調査の対象は12社。", *, title="合成業界調査"):
    return json.dumps(
        [
            {
                "url": "/data/detail/synthetic.html",
                "title": title,
                "list_text": summary,
                "viewing_start_ymd": "2026-09-30 15:00:00",
            }
        ],
        ensure_ascii=False,
    ).encode()


def seed_tsr_observation(conn, original, *, text="合成調査の対象は12社。", title="合成業界調査"):
    # Explicit retained publication clock; no parser under test here.
    return seed_observation(
        conn,
        original,
        title=title,
        text=text,
        original_url="https://www.tsr-net.co.jp/data/detail/synthetic.html",
        published=ArticleTime(
            raw="2026-09-30 15:00:00",
            value="2026-09-30T15:00:00+09:00",
            precision="second",
            timezone_origin="provider_japan_local_time",
        ),
    )


def artifact(observation, *, revision="synthetic-v1", status="extracted"):
    return ArticleExtractionArtifact(
        observation_id=observation.observation_id,
        observation_sha256=observation.sha256,
        text_sha256=observation.text_sha256,
        text_revision=observation.text_revision,
        generated_at=AT,
        method="parser",
        extractor_revision=revision,
        status=status,
        payload={"claims": [{"kind": "reported_fact", "value": 12, "unit": "companies"}]},
    )


def publish(path, mirror, name, at):
    with sealed_sqlite_snapshot(sqlite_path=path, mirror_root=mirror) as snapshot:
        with closing(sqlite3.connect(snapshot.path)) as conn:
            datasets = [
                d
                for d in CATALOG.values()
                if conn.execute(f"SELECT 1 FROM {d.sqlite_table} LIMIT 1").fetchone()
            ]
        manifests = [
            export_dataset_snapshot(
                dataset=d,
                mirror_root=mirror,
                producer_git_commit="a" * 40,
                source_snapshot=snapshot,
                created_at=at,
            ).manifest_path
            for d in datasets
        ]
    # Require the datasets this fixture actually exported; production's optional
    # article datasets and its nonempty required-inventory validation stay intact.
    policy = ReleasePolicy(
        policy_version=1,
        profile="production",
        datasets=tuple(
            ReleaseDatasetPolicy(
                dataset=dataset.name,
                required=True,
                require_complete_coverage=False,
            )
            for dataset in datasets
        ),
        max_manifest_bytes=16 * 1024 * 1024,
        max_objects=10000,
    )
    manifest, _ = create_release(
        catalog=CATALOG,
        policy=policy,
        dataset_manifest_paths=manifests,
        mirror_root=mirror,
        release_id=name,
        created_at=at,
    )
    source = LocalMirrorSource(mirror)
    release = resolve_release(
        source, name, manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest()
    )
    return FixedArticleReader(release, LakeObjectCache(mirror.parent / "cache", source))


def test_304_selects_exact_200_and_fixed_reader_rejects_other_representation(tmp_path):
    body = payload()
    first = receipt("first", body)
    second = receipt("equal", body, at=AT + timedelta(hours=1))
    unchanged = ArticleReceipt(
        receipt_id="304",
        source="tsr_data",
        requested_url=URL,
        received_at=AT + timedelta(hours=2),
        status="not_modified",
        http_status=304,
        body_ref=first.body_ref,
    )
    wrong = unchanged.model_copy(
        update={"receipt_id": "wrong", "requested_url": URL + "?different=1"}
    )
    path = tmp_path / "source.sqlite"
    with closing(schema.open_connection(path)) as source, source:
        seed_receipt(source, first, body=body)
        seed_receipt(source, second, body=body)
        seed_receipt(source, unchanged)
        seed_receipt(source, wrong)
        initial = seed_tsr_observation(source, first)
        later = seed_tsr_observation(source, unchanged)
        invalid = seed_tsr_observation(source, wrong)
        assert initial.observation_id != later.observation_id
        assert initial.article_version_id == later.article_version_id
        saved = read_receipt(source, "304", receipt_sha256=unchanged.sha256)
        assert read_receipt_body(source, saved) == (first, body)
    reader = publish(path, tmp_path / "mirror", "representations", AT + timedelta(hours=2))
    refs = {
        item["reference"]["observation_id"]: ArticleEvidenceRef.model_validate(item["reference"])
        for item in reader.list()["items"]
    }
    exact = reader.get(refs[later.observation_id])
    assert exact.body == body
    assert exact.reference.original_url == "https://www.tsr-net.co.jp/data/detail/synthetic.html"
    assert exact.receipt.requested_url != exact.reference.original_url
    with pytest.raises(ArticleStoreError, match="different representation"):
        reader.get(refs[invalid.observation_id])


def test_fixed_artifacts_preserve_revision_and_validate_text_coordinate_binding(tmp_path):
    path = tmp_path / "market.sqlite"
    with closing(schema.open_connection(path)) as conn, conn:
        body = payload()
        original = receipt("one", body)
        seed_receipt(conn, original, body=body)
        observation = seed_tsr_observation(conn, original)
        first = artifact(observation)
        second = artifact(observation, revision="synthetic-v2", status="failed")
        wrong = first.model_copy(update={"text_sha256": "0" * 64})
        for item in (first, second, wrong):
            seed_artifact(conn, item)
    reader = publish(path, tmp_path / "mirror", "artifact-versions", AT)
    reference = ArticleEvidenceRef.model_validate(reader.list()["items"][0]["reference"])

    def with_artifact(item):
        return reference.model_copy(
            update={"artifact_id": item.artifact_id, "artifact_sha256": item.sha256}
        )

    for item in (first, second):
        evidence = reader.get(with_artifact(item))
        assert evidence.artifact == item
        assert evidence.observation == observation
    with pytest.raises(ArticleStoreError, match="exact extraction artifact"):
        reader.get(with_artifact(wrong))


def test_new_release_retains_old_exact_quote_without_claiming_old_release_available(tmp_path):
    path = tmp_path / "market.sqlite"
    with closing(schema.open_connection(path)) as conn, conn:
        original = payload()
        original_receipt = receipt("old", original)
        seed_receipt(conn, original_receipt, body=original)
        observation = seed_tsr_observation(conn, original_receipt)
        first = artifact(observation)
        seed_artifact(conn, first)
    old = publish(path, tmp_path / "mirror", "old-release", AT)
    listing = old.list(limit=1)
    assert listing["month"] == "2026-10"
    reference = ArticleEvidenceRef.model_validate(listing["items"][0]["reference"]).model_copy(
        update={"artifact_id": first.artifact_id, "artifact_sha256": first.sha256}
    )
    assert old.get(reference).body == original
    assert reference.receipt_month == "2026-10"
    assert reference.body_month == "2026-10"
    with pytest.raises(
        LakeReadError, match=r"does not publish articles\.source_receipts for 2026-09"
    ):
        old.get(reference.model_copy(update={"receipt_month": "2026-09"}))
    with closing(schema.open_connection(path)) as conn, conn:
        newer = payload("合成調査は14社へ訂正。")
        newer_receipt = receipt("new", newer, at=AT + timedelta(days=1))
        seed_receipt(conn, newer_receipt, body=newer)
        seed_tsr_observation(conn, newer_receipt, text="合成調査は14社へ訂正。")
    current = publish(path, tmp_path / "mirror", "new-release", AT + timedelta(days=1))
    with pytest.raises(ArticleStoreError, match="original fixed release"):
        current.get(reference)
    exact = current.exact_evidence(reference)
    assert exact.body == original
    assert exact.artifact == first
    assert exact.reference.lineage_release_id == "old-release"
    assert exact.lookup_release_id == "new-release"
    with pytest.raises(ArticleStoreError, match="descriptor"):
        current.exact_evidence(reference.model_copy(update={"artifact_sha256": "0" * 64}))
    first_page = current.list(limit=1)
    second_page = current.list(limit=1, after=first_page["next_after"])
    assert first_page["has_more"]
    assert not second_page["has_more"]
    assert first_page["items"] != second_page["items"]


def test_assistant_extraction_requires_fixed_model_prompt_and_config(tmp_path):
    from pydantic import ValidationError

    path = tmp_path / "market.sqlite"
    with closing(schema.open_connection(path)) as conn, conn:
        body = payload()
        original = receipt("one", body)
        seed_receipt(conn, original, body=body)
        observation = seed_tsr_observation(conn, original)
        draft = artifact(observation).model_dump(mode="json")
        draft["method"] = "assistant"
        with pytest.raises(ValidationError, match="fixed model"):
            ArticleExtractionArtifact.model_validate(draft)
        candidate = ArticleExtractionArtifact.model_validate(
            {
                **draft,
                "model_id": "synthetic-model",
                "prompt_sha256": "a" * 64,
                "config_sha256": "b" * 64,
            }
        )
        seed_artifact(conn, candidate)
    reader = publish(path, tmp_path / "mirror", "assistant-artifact", AT)
    reference = ArticleEvidenceRef.model_validate(reader.list()["items"][0]["reference"])
    assert (
        reader.get(
            reference.model_copy(
                update={"artifact_id": candidate.artifact_id, "artifact_sha256": candidate.sha256}
            )
        ).artifact
        == candidate
    )


def test_private_discovery_filters_before_pagination_and_preserves_exact_refs(tmp_path, capsys):
    path = tmp_path / "market.sqlite"
    with closing(schema.open_connection(path)) as conn, conn:
        dates = (
            ArticleTime(
                raw="2026-09-30 15:00:00",
                value="2026-09-30T15:00:00+09:00",
                precision="second",
                timezone_origin="provider_japan_local_time",
            ),
            ArticleTime(
                raw="2026-10-01 09:00:00",
                value="2026-10-01T09:00:00+09:00",
                precision="second",
                timezone_origin="provider_japan_local_time",
            ),
            ArticleTime(),
            ArticleTime(raw="2026-09-30", value="2026-09-30", precision="date"),
        )
        for i, published in enumerate(dates):
            title = f"Synthetic private title {i}"
            rows = json.loads(payload(title=title))
            rows[0]["viewing_start_ymd"] = published.raw
            body = json.dumps(rows).encode()
            original = receipt(f"discovery-{i}", body)
            seed_receipt(conn, original, body=body)
            seed_observation(
                conn,
                original,
                title=title,
                text="合成調査の対象は12社。",
                original_url="https://www.tsr-net.co.jp/data/detail/synthetic.html",
                published=published,
            )
    reader = publish(path, tmp_path / "mirror", "discovery-release", AT)
    since = datetime(2026, 9, 30, 6, tzinfo=UTC)
    before = datetime(2026, 10, 1, 0, tzinfo=UTC)
    result = reader.list(
        sources=("tsr_data",),
        published_since=since,
        published_before=before,
        limit=1,
        include_titles=True,
    )
    assert len(result["items"]) == 1
    assert not result["has_more"]
    first = reader.list(sources=("tsr_data",), published_since=since, limit=1)
    second = reader.list(
        sources=("tsr_data",), published_since=since, limit=1, after=first["next_after"]
    )
    assert first["has_more"]
    assert not second["has_more"]
    assert first["items"] != second["items"]
    assert len(reader.list()["items"]) == 4  # Unknown date retained, not fabricated.
    item = result["items"][0]
    assert item["title"] == "Synthetic private title 0"
    evidence = reader.get(ArticleEvidenceRef.model_validate(item["reference"]))
    assert evidence.observation.title == item["title"]
    assert reader.list(sources=("unknown' OR TRUE --",))["items"] == []
    assert all("title" not in row for row in reader.list()["items"])
    with pytest.raises(ValueError, match="timezone"):
        reader.list(published_since=datetime(2026, 10, 1))  # noqa: DTZ001 -- rejects naive bound
    with pytest.raises(ValueError, match="nonempty"):
        reader.list(published_since=before, published_before=since)
    output = tmp_path / "private-index"
    args = [
        "list",
        "--release",
        reader.release.release_id,
        "--manifest-sha256",
        reader.release.manifest_sha256,
        "--mirror",
        str(tmp_path / "mirror"),
        "--cache",
        str(tmp_path / "cli-cache"),
        "--source",
        "tsr_data",
        "--published-since",
        since.isoformat(),
        "--published-before",
        before.isoformat(),
        "--output-dir",
        str(output),
    ]
    assert main(args) == 0
    stdout = capsys.readouterr().out
    assert "Synthetic private title" not in stdout
    assert json.loads(stdout)["item_count"] == 1
    assert json.loads((output / "index.json").read_text())["items"] == result["items"]
    original = (output / "index.json").read_bytes()
    assert main(args) == 1
    assert (output / "index.json").read_bytes() == original

    # The still-supported evidence reader must not disclose private input on validation failure.
    capsys.readouterr()
    private = tmp_path / "invalid-reference.json"
    private.write_text('{"private_original":"DO_NOT_PRINT_SYNTHETIC_SECRET"}')
    rejected_output = tmp_path / "invalid-private-evidence"
    result = main(
        [
            "exact-evidence",
            "--release",
            reader.release.release_id,
            "--manifest-sha256",
            reader.release.manifest_sha256,
            "--mirror",
            str(tmp_path / "mirror"),
            "--cache",
            str(tmp_path / "cli-cache"),
            "--reference-file",
            str(private),
            "--output-dir",
            str(rejected_output),
        ]
    )
    captured = capsys.readouterr()
    assert result == 1
    assert "ValidationError" in captured.err
    assert "DO_NOT_PRINT_SYNTHETIC_SECRET" not in captured.err + captured.out
    assert not rejected_output.exists()

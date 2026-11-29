"""Small synthetic packets in the retired trend wire format; never reparse them."""

from __future__ import annotations

from datetime import date
from typing import cast

from pydantic import JsonValue

from baibai_engine.data_collection.receipts.articles.contracts import (
    ArticleEvidenceRef,
    ArticleReceipt,
)
from baibai_engine.machine_analysis.observations.articles.contracts import (
    ArticleExtractionArtifact,
    ArticleObservation,
)

SURVEY = "合成調査。医薬品・医療用品卸売業512社の黒字企業割合は78.1％。"
POLICY = "合成の政策決定。2026年10月14日に発表し、10月15日から1.75％の目標を適用予定。"
INDUSTRY_SCOPE = "jp-pharmaceutical-wholesale"


def saved_artifact(
    receipt: ArticleReceipt, observation: ArticleObservation, *, corrected: bool = False
) -> ArticleExtractionArtifact:
    """Record explicit fixture claims and original text coordinates, not extraction logic."""
    is_industry = receipt.source == "tsr_data"
    value = ("70.1" if corrected else "78.1") if is_industry else ("1.90" if corrected else "1.75")
    start = observation.text.index(value)
    claim = {
        "claim_id": "profitable_share_2025" if is_industry else "overnight_call_rate_schedule",
        "domain": "industry" if is_industry else "social",
        "kind": "reported_fact" if is_industry else "announced_plan",
        "predicate": "profitable_company_share" if is_industry else "overnight_call_rate_target",
        "scope": (
            {
                "scope_id": INDUSTRY_SCOPE,
                "taxonomy_revision": "industry-scopes-v1",
                "label": "医薬品・医療用品卸売業",
                "population_size": 512,
                "period": "FY2025",
                "period_end": "2026-03-31",
            }
            if is_industry
            else {
                "scope_id": "jp-monetary-policy",
                "taxonomy_revision": "social-scopes-v1",
                "label": "日本銀行の金融市場調節方針",
                "target": "uncollateralized_overnight_call_rate",
                "period_end": None,
            }
        ),
        "attribution": "東京商工リサーチ" if is_industry else "日本銀行",
        "spans": [{"start": start, "end": start + len(value)}],
        "quantity": {
            "value": value,
            "unit": "percent",
            "basis": "companies_with_positive_reported_profit" if is_industry else "target",
        },
        "status": "reported" if is_industry else "scheduled",
        "occurred_on": None if is_industry else "2026-10-14",
        "scheduled_for": None if is_industry else "2026-10-15",
        "negated": False,
    }
    published = observation.published
    evidence = {
        "article_id": observation.article_id,
        "receipt_id": receipt.receipt_id,
        "source": "tsr" if is_industry else "boj",
        "source_url": observation.original_url,
        "raw_sha256": receipt.body_ref.sha256,
        "receipt_sha256": receipt.sha256,
        "body_receipt_id": receipt.body_ref.receipt_id,
        "observation_id": observation.observation_id,
        "observation_sha256": observation.sha256,
        "text_sha256": observation.text_sha256,
        "text_revision": observation.text_revision,
        "published_at": published.value if published.precision in ("minute", "second") else None,
        "published_date": date.fromisoformat(published.value).isoformat()
        if published.precision == "date" and published.value is not None
        else None,
        "published_raw": published.raw,
        "published_precision": published.precision,
        "received_at": receipt.received_at.isoformat(),
        "content_scope": observation.content_scope,
    }
    return ArticleExtractionArtifact(
        observation_id=observation.observation_id,
        observation_sha256=observation.sha256,
        text_sha256=observation.text_sha256,
        text_revision=observation.text_revision,
        generated_at=receipt.received_at,
        method="parser",
        extractor_revision="tsr-performance-v4" if is_industry else "boj-policy-decision-v2",
        status="extracted",
        payload=cast(
            dict[str, JsonValue],
            {
                "schema": "trend-claims-v1",
                "article_version_id": observation.article_version_id,
                "published": observation.published.model_dump(mode="json"),
                "updated": observation.updated.model_dump(mode="json"),
                "evidence": evidence,
                "family": "tsr_performance" if is_industry else "boj_policy_decision",
                "claims": [claim],
            },
        ),
    )


def saved_row(
    receipt: ArticleReceipt,
    observation: ArticleObservation,
    artifact: ArticleExtractionArtifact,
    *,
    release_id: str,
    release_sha256: str,
) -> dict[str, object]:
    reference = ArticleEvidenceRef(
        lineage_release_id=release_id,
        lineage_manifest_sha256=release_sha256,
        receipt_id=receipt.receipt_id,
        receipt_sha256=receipt.sha256,
        body_ref=receipt.body_ref,
        original_url=receipt.requested_url,
        observation_id=observation.observation_id,
        observation_sha256=observation.sha256,
        artifact_id=artifact.artifact_id,
        artifact_sha256=artifact.sha256,
    )
    claims = artifact.payload["claims"]
    assert isinstance(claims, list)
    assert len(claims) == 1
    return {
        "claim": claims[0],
        "evidence": artifact.payload["evidence"],
        "exact_evidence": reference.model_dump(mode="json"),
    }

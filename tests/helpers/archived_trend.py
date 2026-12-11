"""Small synthetic packets in the retired trend wire format; never reparse them."""

from __future__ import annotations

from datetime import date
from typing import cast

from pydantic import JsonValue

from baibai_engine.data_collection.receipts.articles.contracts import ArticleReceipt
from baibai_engine.machine_analysis.observations.articles.contracts import (
    ArticleExtractionArtifact,
    ArticleObservation,
)

SURVEY = "合成調査。医薬品・医療用品卸売業512社の黒字企業割合は78.1％。"
INDUSTRY_SCOPE = "jp-pharmaceutical-wholesale"


def saved_artifact(
    receipt: ArticleReceipt, observation: ArticleObservation
) -> ArticleExtractionArtifact:
    """Record explicit fixture claims and original text coordinates, not extraction logic."""
    value = "78.1"
    start = observation.text.index(value)
    claim = {
        "claim_id": "profitable_share_2025",
        "domain": "industry",
        "kind": "reported_fact",
        "predicate": "profitable_company_share",
        "scope": {
            "scope_id": INDUSTRY_SCOPE,
            "taxonomy_revision": "industry-scopes-v1",
            "label": "医薬品・医療用品卸売業",
            "population_size": 512,
            "period": "FY2025",
            "period_end": "2026-03-31",
        },
        "attribution": "東京商工リサーチ",
        "spans": [{"start": start, "end": start + len(value)}],
        "quantity": {
            "value": value,
            "unit": "percent",
            "basis": "companies_with_positive_reported_profit",
        },
        "status": "reported",
        "occurred_on": None,
        "scheduled_for": None,
        "negated": False,
    }
    published = observation.published
    evidence = {
        "article_id": observation.article_id,
        "receipt_id": receipt.receipt_id,
        "source": "tsr",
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
        extractor_revision="tsr-performance-v4",
        status="extracted",
        payload=cast(
            dict[str, JsonValue],
            {
                "schema": "trend-claims-v1",
                "article_version_id": observation.article_version_id,
                "published": observation.published.model_dump(mode="json"),
                "updated": observation.updated.model_dump(mode="json"),
                "evidence": evidence,
                "family": "tsr_performance",
                "claims": [claim],
            },
        ),
    )

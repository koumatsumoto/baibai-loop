"""ETF publication has one immutable reviewed source and one independent current view."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import Mock

import pytest
from botocore.exceptions import ReadTimeoutError
from tests.helpers.r2_store import CheckedMemoryR2Store, VerifiedMemoryR2Store

from baibai_engine.opportunities.funds import (
    FundArtifact,
    FundAssessment,
    ReviewedFund,
    artifact_bytes,
    decode_fund_artifact,
    decode_fund_view,
)
from baibai_engine.opportunities.model import OpportunityReview
from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError, R2Error
from baibai_jobs.publication.funds import FUND_VIEW_KEY, main, publish_artifact

NOW = datetime(2026, 1, 2, tzinfo=UTC)
KNOWN = NOW - timedelta(hours=1)


def _artifact(rationale: str = "不足する観測を確認する") -> FundArtifact:
    assessment = FundAssessment.model_validate(
        {
            "exposure_country": "IN",
            "market": "JP",
            "ticker": "9999",
            "name": "Synthetic Fund",
            "mic": "XTKS",
            "instrument_id": "synthetic-fund",
            "listing_currency": "JPY",
            "fund_currency": "JPY",
            "underlying_currency": "INR",
            "benchmark": {
                "name": "Synthetic index",
                "currency": "JPY",
                "return_basis": "unknown",
                "source_ids": ["primary"],
            },
            "structure": "unknown",
            "hedge": "unknown",
            "product_source_ids": ["primary"],
            "fee": None,
            "broker": {
                "status": "unverified",
                "checked_on": KNOWN.date(),
                "detail": "broker not checked",
                "source_ids": [],
            },
            "quote": None,
            "nav": None,
            "lot_size": None,
            "index_valuation": None,
            "as_of": KNOWN.date(),
            "known_at": KNOWN,
            "horizon_end": NOW.date() + timedelta(days=365),
            "conclusion": "undetermined",
            "rationale": rationale,
            "countercase": "市場が変化する可能性",
            "revisit_when": "価格と費用を確認する",
            "risks": ["指数と市場価格の違い"],
            "author": "synthetic-author",
            "sources": [
                {
                    "id": "primary",
                    "label": "Synthetic official document",
                    "public_url": "https://www.jpx.co.jp/equities/products/etfs/issues/01.html",
                    "checked_on": KNOWN.date(),
                    "observed_on": KNOWN.date(),
                    "received_at": KNOWN,
                    "sha256": "a" * 64,
                    "reference": "private/synthetic/source",
                }
            ],
            "comparison": None,
        }
    )
    review = OpportunityReview(
        assessment_sha256=assessment.digest(), reviewer="synthetic-reviewer", reviewed_at=NOW
    )
    return FundArtifact(
        schema_version=1, records=(ReviewedFund(assessment=assessment, review=review),)
    )


def _publish(artifact, private, serving, *, expected="absent", now=NOW):
    return publish_artifact(
        artifact_bytes(artifact),
        expected_current_wire_sha256=expected,
        private=private,
        serving=serving,
        now=now,
    )


def test_reviewed_fund_archive_and_current_are_independent_and_retry_is_exact():
    private, serving = VerifiedMemoryR2Store(), CheckedMemoryR2Store()
    old_key = "opportunities/jp.json"
    serving.store_object(old_key, b'{"unrelated":"stock"}')
    artifact = _artifact()
    result = _publish(artifact, private, serving)
    assert result.changed
    assert result.archive_key == f"funds/artifacts/{artifact.generation}.json"
    assert sha256(result.archive.payload).hexdigest() == artifact.generation
    assert decode_fund_artifact(result.archive.payload) == artifact
    view = decode_fund_view(result.serving.payload)
    assert view.generation == result.generation
    assert view.artifact_generation == artifact.generation
    assert view.published_at == NOW
    assert len(view.items) == 1
    assert b"synthetic-author" not in result.serving.payload
    assert b"synthetic-reviewer" not in result.serving.payload
    assert b"private/synthetic/source" not in result.serving.payload

    retry = _publish(artifact, private, serving, now=NOW + timedelta(days=1))
    assert not retry.changed
    assert retry.serving == result.serving
    assert private.put_keys == [result.archive_key]
    assert serving.put_keys == [FUND_VIEW_KEY]
    assert serving.values[old_key].body == b'{"unrelated":"stock"}'


def test_replacement_requires_wire_pin_and_preserves_private_review_on_cas_conflict(monkeypatch):
    private, serving = VerifiedMemoryR2Store(), CheckedMemoryR2Store()
    before = _publish(_artifact(), private, serving)
    changed = _artifact("異なる査読済み判断")
    with pytest.raises(LakeCASConflict, match="current wire SHA differs"):
        _publish(changed, private, serving)
    assert private.put_keys == [before.archive_key]
    second = _publish(
        changed,
        private,
        serving,
        expected=sha256(before.serving.payload).hexdigest(),
    )
    assert second.changed
    assert decode_fund_view(second.serving.payload).artifact_generation == changed.generation
    assert private.values[before.archive_key].body == before.archive.payload
    changed = _artifact("次の査読済み判断")
    original = serving.put_file

    def concurrent_writer(key, path, **kwargs):
        serving.store_object(key, b'{"synthetic":"concurrent change"}')
        return original(key, path, **kwargs)

    monkeypatch.setattr(serving, "put_file", concurrent_writer)
    with pytest.raises(LakeCASConflict):
        _publish(
            changed,
            private,
            serving,
            expected=sha256(second.serving.payload).hexdigest(),
        )
    assert len(private.put_keys) == 3
    assert private.values[f"funds/artifacts/{changed.generation}.json"].body == artifact_bytes(
        changed
    )
    assert serving.values[FUND_VIEW_KEY].body == b'{"synthetic":"concurrent change"}'


def test_future_review_and_wrong_immutable_archive_do_not_publish():
    private, serving = VerifiedMemoryR2Store(), CheckedMemoryR2Store()
    artifact = _artifact()
    with pytest.raises(ValueError, match="publication precedes"):
        _publish(artifact, private, serving, now=KNOWN)
    assert not serving.get_keys
    assert not private.get_keys

    key = f"funds/artifacts/{artifact.generation}.json"
    private.store_object(key, b'{"synthetic":"wrong archive"}')
    with pytest.raises(LakePublishError):
        _publish(artifact, private, serving)
    assert not private.put_keys
    assert not serving.put_keys


def test_lost_acknowledgment_is_resolved_without_repeating_the_write(monkeypatch):
    private, serving = VerifiedMemoryR2Store(), CheckedMemoryR2Store()
    original = serving.put_file

    def lost_ack(*args, **kwargs):
        original(*args, **kwargs)
        raise R2Error("lost acknowledgement") from ReadTimeoutError(endpoint_url="test")

    monkeypatch.setattr(serving, "put_file", lost_ack)
    result = _publish(_artifact(), private, serving)
    assert result.changed
    assert decode_fund_view(result.serving.payload).generation == result.generation
    assert serving.put_keys == [FUND_VIEW_KEY]


def test_cli_keeps_the_artifact_and_verified_receipt_private(tmp_path, monkeypatch, capsys):
    from baibai_jobs.publication import funds

    private, serving = VerifiedMemoryR2Store(), CheckedMemoryR2Store()
    artifact = _artifact()
    payload = artifact_bytes(artifact)
    path = tmp_path / "artifact.json"
    path.write_bytes(payload)
    path.chmod(0o600)
    source = Mock(
        side_effect=lambda *, bucket, verify_put_with_head: {
            "baibai-stores": private,
            "baibai-serving": serving,
        }[bucket]
    )
    monkeypatch.setattr(funds, "Boto3R2Store", source)
    args = [
        "--artifact",
        str(path),
        "--artifact-sha256",
        sha256(payload).hexdigest(),
        "--expected-current-wire-sha256",
        "absent",
        "--receipt-dir",
        str(tmp_path / "receipt"),
    ]
    assert main(args) == 0
    assert capsys.readouterr().out == "fund publication verified; private receipt saved\n"
    receipt = tmp_path / "receipt"
    assert receipt.stat().st_mode & 0o777 == 0o700
    assert (receipt / "view.json").stat().st_mode & 0o777 == 0o600
    assert (receipt / "receipt.json").stat().st_mode & 0o777 == 0o600
    assert (receipt / "view.json").read_bytes() == serving.values[FUND_VIEW_KEY].body
    assert main(args) == 1
    assert source.call_count == 2
    assert serving.put_keys == [FUND_VIEW_KEY]

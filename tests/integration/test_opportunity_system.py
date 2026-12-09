"""Exercise authoring through the real CLI and serving projection without an App database."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal

import pytest
from tests.helpers.r2_store import CheckedMemoryR2Store

from baibai_engine.cli.app import main as engine_main
from baibai_engine.opportunities.model import (
    OpportunityAssessment,
    OpportunityReview,
    ReviewedOpportunity,
)
from baibai_jobs.cli import main as jobs_main
from baibai_jobs.publication.opportunities import publish_current
from baibai_web.readmodel.opportunities import OpportunityView


def _write(path: Path, value: dict[str, object]) -> Path:
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _save(
    root: Path,
    capsys: pytest.CaptureFixture[str],
    db: Path,
    *,
    market: Literal["JP", "US"],
    ticker: str,
    day: str,
    price: str,
) -> str:
    assessment = _write(
        root / f"{ticker}-assessment.json",
        {
            "market": market,
            "ticker": ticker,
            "share_class": "common",
            "currency": "JPY" if market == "JP" else "USD",
            "as_of": day,
            "quote_date": day,
            "quote_price": price,
            "horizon_end": "2027-12-10",
            "conclusion": "supported",
            "rationale": "Operating cash recovery supports the valuation.",
            "countercase": "Margin recovery may not follow demand.",
            "revisit_when": "Review the next filing.",
            "evidence": [{"label": "Public issuer filing"}],
            "author": "fixture-author",
            "scenarios": [
                {
                    "label": "Example upside",
                    "terminal_value": "130",
                    "distributions": "0",
                },
                {
                    "label": "Example downside",
                    "terminal_value": "80",
                    "distributions": "0",
                },
            ],
        },
    )
    assert engine_main(["opportunity", "digest", "--assessment", str(assessment)]) == 0
    digest = capsys.readouterr().out.strip()
    review = _write(
        root / f"{ticker}-review.json",
        {
            "assessment_sha256": digest,
            "reviewer": "fixture-independent-reviewer",
            "reviewed_at": f"{day}T22:15:00+00:00",
        },
    )
    assert (
        engine_main(
            [
                "opportunity",
                "save",
                "--db",
                str(db),
                "--assessment",
                str(assessment),
                "--review",
                str(review),
            ]
        )
        == 0
    )
    capsys.readouterr()
    return digest


def test_cli_to_serving_both_markets_without_any_app_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "only-opportunities.sqlite"
    jp_id = _save(tmp_path, capsys, db, market="JP", ticker="1001", day="2026-12-09", price="100")
    us_id = _save(tmp_path, capsys, db, market="US", ticker="EXM", day="2026-12-09", price="100")
    serving = CheckedMemoryR2Store()
    clock = datetime(2026, 12, 11, tzinfo=UTC)

    assert jobs_main(["publish-opportunities", "--store", str(db), "--market", "JP"]) == 0
    preview = json.loads(capsys.readouterr().out)
    checked_preview = OpportunityView.model_validate(preview)
    assert checked_preview.model_dump(mode="json")["items"] == preview["items"]
    assert [item["assessment_id"] for item in preview["items"]] == [jp_id]
    assert preview["items"][0]["expected_return"] is None
    assert not serving.values

    jp_generation = publish_current(
        db, "JP", serving=serving, expected_version="absent", published_at=clock
    )
    publish_current(db, "US", serving=serving, expected_version="absent", published_at=clock)
    jp_key, us_key = "opportunities/jp.json", "opportunities/us.json"
    us_before = serving.values[us_key].body
    assert OpportunityView.model_validate_json(us_before).market == "US"
    assert [item["assessment_id"] for item in json.loads(us_before)["items"]] == [us_id]
    assert b"fixture-author" not in us_before
    assert b"fixture-independent-reviewer" not in us_before

    assert (
        publish_current(db, "JP", serving=serving, expected_version="absent", published_at=clock)
        == jp_generation
    )
    revised = _save(tmp_path, capsys, db, market="JP", ticker="1001", day="2026-12-10", price="105")
    publish_current(db, "JP", serving=serving, expected_version=jp_generation, published_at=clock)
    assert [item["assessment_id"] for item in json.loads(serving.values[jp_key].body)["items"]] == [
        revised
    ]
    assert serving.values[us_key].body == us_before
    assert list(tmp_path.glob("*.sqlite")) == [db]


def test_equivalent_split_basis_preserves_rates_without_reusing_old_review() -> None:
    # Synthetic economic equivalents, not a price prediction or a company-specific rule.
    def view(multiplier: Decimal, day: str) -> dict[str, object]:
        assessment = OpportunityAssessment.model_validate(
            {
                "market": "JP",
                "ticker": "1001",
                "share_class": "common",
                "currency": "JPY",
                "as_of": day,
                "quote_date": day,
                "quote_price": str(Decimal(100) * multiplier),
                "current_value_per_share": str(Decimal(115) * multiplier),
                "horizon_end": "2027-12-10",
                "conclusion": "supported",
                "rationale": "Same underlying rights in the equivalent units.",
                "countercase": "Operating results may be weaker than anticipated.",
                "revisit_when": "Confirm the next issuer report.",
                "evidence": [{"label": "Synthetic two-for-one split disclosure"}],
                "author": "fixture-author",
                "scenarios": [
                    {
                        "label": label,
                        "terminal_value": str(Decimal(value) * multiplier),
                        "distributions": str(Decimal(4) * multiplier),
                        "probability": probability,
                    }
                    for label, value, probability in [("up", 130, "0.6"), ("down", 80, "0.4")]
                ],
                "probability_kind": "subjective",
                "probability_basis": "Fixed illustrative scenario weights for unit invariance.",
            }
        )
        return ReviewedOpportunity(
            assessment=assessment,
            review=OpportunityReview(
                assessment_sha256=assessment.digest(),
                reviewer="fixture-reviewer",
                reviewed_at=datetime(2026, 12, 11, tzinfo=UTC),
            ),
        ).public_view()

    before = view(Decimal(1), "2026-12-09")
    after = view(Decimal("0.5"), "2026-12-10")
    assert before["assessment_id"] != after["assessment_id"]
    assert before["expected_profit_per_share"] == "14"
    assert after["expected_profit_per_share"] == "7"
    for metric in ("value_discount", "value_upside", "expected_return", "probability_of_gain"):
        assert before[metric] == after[metric]

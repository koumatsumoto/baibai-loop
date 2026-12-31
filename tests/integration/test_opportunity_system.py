"""Exercise authoring through the real CLI and serving projection without an App database."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal, get_args
from unittest.mock import Mock

import pytest
from tests.helpers.r2_store import CheckedMemoryR2Store

from baibai_engine.cli.app import main as engine_main
from baibai_engine.opportunities.model import (
    OpportunityAssessment,
    OpportunityReview,
    ReviewedOpportunity,
)
from baibai_engine.opportunities.public_view import OpportunityView
from baibai_engine.primitives.perspectives import PerspectiveModel
from baibai_jobs.cli import main as jobs_main
from baibai_jobs.publication import opportunities

_PERSPECTIVES: list[dict[str, object]] = [
    {"model_id": model, "strength": strength, "confidence": confidence, "summary": summary}
    for model, strength, confidence, summary in [
        ("company_financials", 2, "high", "営業キャッシュフローが回復した。"),
        ("company_growth", 1, "low", "増収は追い風だが、継続受注は未確認。"),
        ("market_context", -1, "medium", "金利上昇で調達費用が増す。"),
        ("external_assessment", 0, "medium", "市場の予想利益は横ばい。"),
        ("technical_analysis", -2, "high", "直近安値を更新した。"),
        ("industry_trends", 1, "medium", "同業の受注が回復している。"),
        ("social_trends", -1, "low", "人手不足で納期が延びる可能性がある。"),
    ]
]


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
    perspectives: list[dict[str, object]],
    valuation: dict[str, object],
) -> tuple[str, dict[str, object]]:
    assessment = _write(
        root / f"{ticker}-assessment.json",
        {
            "market": market,
            "ticker": ticker,
            "company_name": "架空精機" if market == "JP" else "Example, Inc.",
            "sector": "精密機器" if market == "JP" else "7372 Services-Prepackaged Software",
            **({"primary_mic": "XNAS"} if market == "US" else {}),
            "share_class": "common",
            "currency": "JPY" if market == "JP" else "USD",
            "as_of": day,
            "quote_date": day,
            "quote_price": price,
            "horizon_end": "2027-12-10",
            "report_context": {
                "company_overview": "Supplies components to domestic manufacturers.",
                "finance_and_growth": "Renewal revenue lifted the operating margin.",
            },
            "revisit_when": "Review the next filing.",
            **valuation,
            "evidence": [
                {
                    "label": "Public issuer filing",
                    "public_url": "https://www.sec.gov/Archives/edgar/data/123/filing.htm",
                },
                {
                    "label": "Secondary material",
                    "public_url": "https://example.org/material",
                },
            ],
            "ex_distribution_comparison": valuation.get(
                "ex_distribution_comparison",
                {
                    "excluded_eligible_distribution_pv_per_share": "20"
                    if ticker == "1001"
                    else "0",
                    "evidence_label": "Public issuer filing",
                },
            ),
            "author": "fixture-author",
            "model_assessments": perspectives,
        },
    )
    submitted_bytes = assessment.read_bytes()
    files_before = set(root.iterdir())
    assert (
        engine_main(["opportunity", "draft", "--public-view", "--assessment", str(assessment)]) == 0
    )
    output = capsys.readouterr()
    assert output.err == ""
    unsigned = json.loads(output.out)
    assert list(unsigned) == ["draft_public_view"]
    draft_view = unsigned["draft_public_view"]
    assert set(root.iterdir()) == files_before
    assert assessment.read_bytes() == submitted_bytes
    assert "author" not in draft_view
    assert "reviewer" not in draft_view
    assert [entry["public_url"] for entry in draft_view["evidence"]] == [
        "https://www.sec.gov/Archives/edgar/data/123/filing.htm",
        None,
    ]
    assert (
        engine_main(["opportunity", "digest", "--for-review", "--assessment", str(assessment)]) == 0
    )
    digest = capsys.readouterr().out.strip()
    assert draft_view["assessment_id"] == digest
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
    return digest, draft_view


@pytest.mark.parametrize("us_comparison_known", [True, False])
def test_cli_to_serving_both_markets_without_any_app_database(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    us_comparison_known: bool,
) -> None:
    # Pin the publication receipt independently of the machine running the test.
    monkeypatch.setattr(
        opportunities,
        "datetime",
        Mock(wraps=datetime, now=lambda _: datetime(2026, 12, 11, tzinfo=UTC)),
    )
    assert {row["model_id"] for row in _PERSPECTIVES} == set(get_args(PerspectiveModel))
    db = tmp_path / "only-opportunities.sqlite"
    downside = {"label": "Example downside", "terminal_value": "80", "distributions": "0"}
    unweighted: dict[str, object] = {
        "conclusion": "supported",
        "current_value_per_share": "125",
        "rationale": "Operating cash recovery supports the valuation.",
        "countercase": "Margin recovery may not follow demand.",
        "scenarios": [
            {"label": "Example upside", "terminal_value": "130", "distributions": "25"},
            downside,
        ],
    }
    jp_id, jp_draft_view = _save(
        tmp_path,
        capsys,
        db,
        market="JP",
        ticker="1001",
        day="2026-12-09",
        price="100",
        perspectives=_PERSPECTIVES,
        valuation=unweighted,
    )
    us_id, us_draft_view = _save(
        tmp_path,
        capsys,
        db,
        market="US",
        ticker="EXM",
        day="2026-12-09",
        price="100",
        perspectives=_PERSPECTIVES,
        valuation={
            "quote_date": "2026-12-08",
            "horizon_end": "2028-12-09",
            "conclusion": "not_supported",
            "current_value_per_share": "80",
            **({} if us_comparison_known else {"ex_distribution_comparison": None}),
            "rationale": (
                "A large refinancing loss outweighs the likely gain."
                if us_comparison_known
                else "A large refinancing loss outweighs the likely gain; distribution PV is unknown."
            ),
            "countercase": "A new facility could limit the downside.",
            "probability_kind": "subjective",
            "probability_basis": "Synthetic refinancing cases.",
            "scenarios": [
                {
                    "label": "Roll",
                    "terminal_value": "104",
                    "distributions": "1",
                    "probability": "0.8",
                },
                {
                    "label": "Loss",
                    "terminal_value": "70",
                    "distributions": "0",
                    "probability": "0.2",
                },
            ],
        },
    )
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    monkeypatch.delenv("R2_STORES_BUCKET", raising=False)
    monkeypatch.delenv("R2_SERVING_BUCKET", raising=False)
    monkeypatch.setattr(
        opportunities,
        "Boto3R2Store",
        lambda *, bucket: {"baibai-stores": private, "baibai-serving": serving}[bucket],
    )

    def stage(market: str) -> str:
        assert (
            jobs_main(
                [
                    "publish-opportunities",
                    "--store",
                    str(db),
                    "--market",
                    market,
                    "--stage-reviewed",
                ]
            )
            == 0
        )
        return capsys.readouterr().out.strip()

    def release(market: str, digest: str) -> str:
        assert (
            jobs_main(["publish-opportunities", "--market", market, "--source-sha256", digest]) == 0
        )
        return capsys.readouterr().out.strip()

    assert jobs_main(["publish-opportunities", "--store", str(db), "--market", "JP"]) == 0
    preview = json.loads(capsys.readouterr().out)
    checked_preview = OpportunityView.model_validate(preview)
    assert checked_preview.model_dump(mode="json")["items"] == preview["items"]
    assert [item["assessment_id"] for item in preview["items"]] == [jp_id]
    assert preview["items"] == [jp_draft_view]
    assert preview["items"][0]["expected_return"] is None
    assert preview["items"][0]["probability_of_gain"] is None
    assert preview["items"][0]["model_assessments"] == _PERSPECTIVES
    assert not serving.values

    jp_source, us_source = stage("JP"), stage("US")
    assert not serving.values
    jp_generation = release("JP", jp_source)
    us_generation = release("US", us_source)
    jp_key, us_key = "opportunities/jp.json", "opportunities/us.json"
    us_before = serving.values[us_key].body
    us_view = OpportunityView.model_validate_json(us_before)
    assert us_view.market == "US"
    assert checked_preview.items[0].company_name == "架空精機"
    assert checked_preview.items[0].sector == "精密機器"
    jp_view = OpportunityView.model_validate_json(serving.values[jp_key].body)
    assert jp_view.generation == jp_generation
    assert us_view.generation == us_generation
    assert json.loads(serving.values[jp_key].body)["items"] == preview["items"]
    [jp] = jp_view.items
    assert jp.conclusion == "supported"
    assert jp.current_value_per_share == "125"
    assert (jp.quote_price, jp.comparison_quote_price) == ("100", "80")
    assert (jp.value_discount, jp.value_upside) == ("0.36", "0.5625")
    assert [case.return_fraction for case in jp.scenarios] == ["0.55", "-0.2"]
    [us] = us_view.items
    assert us.quote_date == date(2026, 12, 8)
    assert us.as_of == date(2026, 12, 9)
    assert us_view.published_at == datetime(2026, 12, 11, tzinfo=UTC)
    assert us.horizon_end == date(2028, 12, 9)
    assert us.company_name == "Example, Inc."
    assert us.primary_mic == "XNAS"
    assert us.sector == "7372 Services-Prepackaged Software"
    assert (
        us_view.model_dump(mode="json")["items"]
        == json.loads(us_before)["items"]
        == [us_draft_view]
    )
    # Both markets have identical confidence marks. Only authored weights yield a gain
    # probability, and even 80% can mean a loss: 0.8 * (104 + 1 - 100) + 0.2 * (70 - 100).
    assert [row.model_dump() for row in us.model_assessments] == _PERSPECTIVES
    assert us.current_value_per_share == "80"
    if us_comparison_known:
        assert (us.value_discount, us.value_upside) == ("-0.25", "-0.2")
    else:
        assert us.comparison_quote_price is us.value_discount is us.value_upside is None
    assert us.quote_price == "100"
    assert us.probability_kind == "subjective"
    assert us.probability_basis == "Synthetic refinancing cases."
    assert us.probability_of_gain == "0.8"
    assert us.expected_profit_per_share == "-2"
    assert us.expected_return == "-0.02"  # Cumulative over two years, not annualized.
    assert us.conclusion == "not_supported"
    assert us.assessment_id == us_id
    assert b"fixture-author" not in us_before
    assert b"fixture-independent-reviewer" not in us_before

    assert release("JP", jp_source) == jp_generation
    # A new review may mark one perspective neutral and leave the others unrated.
    # Never fill the gaps from an earlier review or turn them into neutral marks.
    neutral_only = [row for row in _PERSPECTIVES if row["strength"] == 0]
    countercase = "新規受注で利益が上振れする余地はあるが、採算は未開示。"
    revisit = "次の四半期決算で粗利率が回復すれば、減益の見通しを見直す。"
    revised, revised_draft_view = _save(
        tmp_path,
        capsys,
        db,
        market="JP",
        ticker="1001",
        day="2026-12-10",
        price="105",
        perspectives=neutral_only,
        valuation={
            "conclusion": "not_supported",
            "current_value_per_share": "100",
            "rationale": "既存事業の減益を織り込むと、一株価値は基準価格を下回る。",
            "countercase": countercase,
            "revisit_when": revisit,
            "scenarios": [downside],
        },
    )
    release("JP", stage("JP"))
    [updated] = json.loads(serving.values[jp_key].body)["items"]
    assert updated["report_context"]["company_overview"] == (
        "Supplies components to domestic manufacturers."
    )
    assert updated == revised_draft_view
    assert updated["assessment_id"] == revised
    assert updated["model_assessments"] == neutral_only
    assert updated["conclusion"] == "not_supported"
    assert updated["current_value_per_share"] == "100"
    assert (updated["countercase"], updated["revisit_when"]) == (countercase, revisit)
    assert [case["profit_per_share"] for case in updated["scenarios"]] == ["-25"]
    assert updated["expected_return"] is None
    assert updated["probability_of_gain"] is None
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
                "ex_distribution_comparison": {
                    "excluded_eligible_distribution_pv_per_share": str(Decimal(4) * multiplier),
                    "evidence_label": "Synthetic two-for-one split disclosure",
                },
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
        return (
            ReviewedOpportunity(
                assessment=assessment,
                review=OpportunityReview(
                    assessment_sha256=assessment.digest(),
                    reviewer="fixture-reviewer",
                    reviewed_at=datetime(2026, 12, 11, tzinfo=UTC),
                ),
            )
            .public_view()
            .model_dump(mode="json")
        )

    before = view(Decimal(1), "2026-12-09")
    after = view(Decimal("0.5"), "2026-12-10")
    assert before["assessment_id"] != after["assessment_id"]
    assert before["expected_profit_per_share"] == "14"
    assert after["expected_profit_per_share"] == "7"
    for metric in ("value_discount", "value_upside", "expected_return", "probability_of_gain"):
        assert before[metric] == after[metric]

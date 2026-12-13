"""CLIごとの責務: 固定L2観測、明示価格の原稿、査読と公開用の読戻し。"""

import json

import pytest
from tests.helpers.model_generation import generation, publish_generation

from baibai_engine.cli.app import main
from baibai_engine.machine_analysis.generation.contracts import GenerationSubject


@pytest.mark.parametrize(
    ("market", "subject"),
    [("JP", "1234"), ("JP", "285A"), ("US", "us:alpaca:00000000-0000-4000-a000-000000000001")],
)
def test_selected_l2_observation_is_not_an_assessment_or_an_execution_quote(
    market, subject, tmp_path, capsys
):
    fixed = generation()
    observation = fixed.result("technical_analysis", "1234").model_copy(
        update={
            "subject": subject,
            "payload": {"price_basis": "price_adjusted_close", "rsi": None},
        }
    )
    fixed = fixed.model_copy(
        update={
            "market": market,
            "models": (observation,),
            "schema_version": 2,
            "subject_plan": {
                subject: GenerationSubject(scope="stock", model_ids=(observation.model_id,))
            },
        }
    )
    runs = tmp_path / "runs.sqlite"
    publish_generation(fixed, path=runs)
    args = [
        "opportunity",
        "evidence",
        "--runs-path",
        str(runs),
        "--generation-id",
        fixed.generation_id,
        "--subject",
        subject.lower() if market == "JP" else subject,
        "--market",
    ]
    assert main([*args, market]) == 0
    packet = json.loads(capsys.readouterr().out)
    assert packet["subject"] == subject
    assert packet["models"] == [observation.model_dump(mode="json")]
    assert main([*args, market, "--model", observation.model_id]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["market"] == market
    assert saved["as_of"] == fixed.as_of.isoformat()
    assert saved["observation"] == observation.model_dump(mode="json")
    assert "quote_price" not in saved
    assert "conclusion" not in saved
    assert main([*args, "US" if market == "JP" else "JP", "--model", observation.model_id]) == 1
    assert "generation not found" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("market", "ticker", "currency"), [("JP", "1234", "JPY"), ("US", "EX.A", "USD")]
)
def test_author_can_keep_an_older_dated_quote_without_turning_it_into_todays_close(
    market, ticker, currency, tmp_path, capsys
):
    assessment = tmp_path / "assessment.json"
    draft = {
        "market": market,
        "ticker": ticker,
        "share_class": "class-a",
        "currency": currency,
        "as_of": "2026-12-09",
        "quote_date": "2026-12-08",
        "quote_price": "100.00",
        "horizon_end": "2027-12-09",
        "conclusion": "undetermined",
        "author": "researcher",
        "rationale": "A newer traded close is not established.",
        "countercase": "Margin recovery.",
        "revisit_when": "Next verified trade.",
        "evidence": [{"label": "Synthetic Dec 8 unadjusted close for this share class"}],
    }
    assessment.write_text(json.dumps(draft))
    assert main(["opportunity", "draft", "--assessment", str(assessment)]) == 0
    validated = json.loads(capsys.readouterr().out)
    assert validated["quote_date"] == "2026-12-08"
    assert validated["quote_price"] == "100"
    assert main(["opportunity", "digest", "--assessment", str(assessment)]) == 0
    digest = capsys.readouterr().out.strip()
    review = tmp_path / "review.json"
    review.write_text(
        json.dumps(
            {
                "assessment_sha256": digest,
                "reviewer": "independent",
                "reviewed_at": "2026-12-09T10:00:00Z",
            }
        )
    )
    db = tmp_path / "opportunity.sqlite"
    save = [
        "opportunity",
        "save",
        "--assessment",
        str(assessment),
        "--review",
        str(review),
        "--db",
        str(db),
    ]
    assert main(save) == 0
    assert capsys.readouterr().out.strip() == digest
    # A corrected quote cannot use the old review, even if the original field was left in.
    for edited in (
        json.dumps({**draft, "quote_price": "101"}),
        '{"quote_price":"101",' + json.dumps(draft)[1:],
    ):
        assessment.write_text(edited)
        assert main(save) == 1
        assert capsys.readouterr().out == ""
    assert main(["opportunity", "list", "--db", str(db), "--market", market]) == 0
    [current] = json.loads(capsys.readouterr().out)
    assert (current["ticker"], current["quote_date"], current["quote_price"]) == (
        ticker,
        "2026-12-08",
        "100",
    )
    assert current["assessment_id"] == digest
    assert current["conclusion"] == "undetermined"
    assert "author" not in current
    assert "reviewer" not in current

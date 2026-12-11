"""市場判断の情報締切を、発行/選定時計へ置き換えず執筆入力へ渡す。"""

from datetime import datetime, timedelta

import pytest
import yaml
from pydantic import ValidationError
from tests.helpers.assessment_history import historical_context_payload, publish_at_declared_time
from tests.helpers.research_selection import seed_research_index

from baibai_engine.investment_judgment.market_assessment.models import (
    MarketContextAssessment,
    StoredAssessment,
)
from baibai_engine.investment_judgment.market_assessment.projection import assessment_projection
from baibai_engine.investment_judgment.market_assessment.query import assessment_by_id

NOW = datetime.fromisoformat("2026-10-14T18:00:00+09:00")


def _document():
    return MarketContextAssessment.model_validate(
        {
            "context_id": "market-context-assessment-2026-10-14-cutoff",
            "as_of": "2026-10-14",
            "known_at": (NOW - timedelta(hours=3)).isoformat(),
            "published_at": (NOW - timedelta(hours=1)).isoformat(),
            "summary": "合成：金利変化が借換費用へ届く経路を個社で調べる。",
            "inputs": [
                {
                    "input_id": "rates",
                    "reference": "https://example.invalid/synthetic-rates",
                    "layer": "primary_source",
                    "observation_as_of": "2026-10-13",
                    "available_at": (NOW - timedelta(hours=4)).isoformat(),
                }
            ],
            "uncertainties": [{"summary": "締切後の新情報を確認済みとはしない。"}],
            "implications": [
                {
                    "summary": "借入の変動/固定と借換時点を確認し、価格下落だけで価値を増やさない。",
                    "source_ids": ["rates"],
                }
            ],
        }
    )


def _read_context(runs, app, known, generation_id):
    from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
    from baibai_engine.investment_judgment.workflow.selection_query import (
        load_generated_selection_context,
    )

    return load_generated_selection_context(
        request=ResearchRequest(
            text="指定企業の調査", scope="specified_stocks", requested_tickers=("1234",)
        ),
        generation_id=generation_id,
        screening_selection_id=None,
        research_as_of=known.date(),
        known_at=known,
        runs_path=runs,
        db_path=app,
    )["saved_market_context_assessment"]


def test_market_cutoff_is_distinct_from_publication_and_query_time(tmp_path):
    app, runs = tmp_path / "app", tmp_path / "runs"
    prior = _document()
    publish_at_declared_time(app, prior, expected_head=None)
    gen, _ = seed_research_index(runs, NOW, tickers=("1234",))
    projected = _read_context(runs, app, NOW, gen)
    assert projected["known_at"] == prior.known_at.isoformat()
    assert projected["known_at"] not in (projected["published_at"], NOW.isoformat())
    assert projected["sources"] == prior.payload()["inputs"]
    assert projected["implications"] == prior.payload()["implications"]
    assert projected["uncertainties"] == prior.payload()["uncertainties"]
    before = app.read_bytes()
    assert publish_at_declared_time(app, prior, expected_head=None) == prior
    assert app.read_bytes() == before


@pytest.mark.parametrize("version", [4, 5, 6])
def test_historical_cutoff_is_not_inferred_from_publication_or_sources(version):
    payload = historical_context_payload() if version == 4 else _document().payload()
    payload["schema_version"] = version
    if version == 5:
        payload.pop("known_at")
    before = str(payload)
    projected = assessment_projection(StoredAssessment.from_payload(payload), as_of=NOW.date())
    assert projected["known_at"] == payload.get("known_at")
    assert projected["published_at"] == payload["published_at"]
    assert str(payload) == before


def test_source_after_market_cutoff_is_still_rejected():
    payload = _document().payload()
    payload["inputs"][0]["available_at"] = (
        _document().known_at + timedelta(microseconds=1)
    ).isoformat()
    with pytest.raises(ValidationError, match="unavailable at known_at"):
        MarketContextAssessment.model_validate(payload)


def test_missing_judgment_does_not_invent_a_cutoff():
    assert assessment_projection(None, as_of=NOW.date())["known_at"] is None


def test_later_publication_is_not_included_at_the_selection_cutoff(tmp_path):
    app, runs = tmp_path / "app.sqlite", tmp_path / "runs.sqlite"
    later = _document().model_copy(update={"published_at": NOW + timedelta(minutes=1)})
    publish_at_declared_time(app, later, expected_head=None)
    gen, _ = seed_research_index(runs, NOW, tickers=("1234",))
    assert _read_context(runs, app, NOW, gen) is None
    assert assessment_by_id(app, context_id=later.context_id).document == later.payload()


@pytest.mark.parametrize("delta_us", [-1, 0, 1, 120_000_000])
def test_v1_freezes_market_receipt_not_author_or_check_time(tmp_path, delta_us):
    from baibai_engine.cli.market_assessment import main

    app, runs = tmp_path / "app", tmp_path / "runs"
    draft_path = tmp_path / "market.yaml"
    command = ["--db", str(app), "publish", str(draft_path)]
    prior = _document()
    draft_path.write_text(yaml.safe_dump(prior.payload()))
    assert main(command, now=prior.published_at) == 0
    late = prior.model_copy(
        update={
            "context_id": f"market-context-assessment-{NOW.date()}-later",
            "published_at": NOW - timedelta(microseconds=2),
        }
    )
    draft_path.write_text(yaml.safe_dump(late.payload()))
    assert main([*command, "--check"], now=late.published_at) == 0
    gen, _ = seed_research_index(runs, NOW, tickers=("1234",))
    receipt = NOW + timedelta(microseconds=delta_us)
    assert main([*command, "--expected-head", prior.context_id], now=receipt) == 0
    saved = _read_context(runs, app, NOW, gen)
    expected = late if delta_us <= 0 else prior
    assert saved["context_id"] == expected.context_id
    stored = assessment_by_id(app, context_id=late.context_id)
    assert stored.recorded_at == receipt
    assert stored.document == late.payload()

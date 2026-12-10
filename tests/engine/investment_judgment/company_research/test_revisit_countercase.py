"""過去の採否と最強反証を分けて固定し、再訪で支持だけを引き継がない。"""

from datetime import datetime, timedelta

import pytest
from tests.helpers.assessment_v1 import assessment_id, pair_payload, update_review_hash
from tests.helpers.research_selection import seed_research_index

from baibai_engine.investment_judgment.company_research.context import (
    CompanyContext,
    NotFound,
    Unreadable,
    company_context_brief,
)
from baibai_engine.investment_judgment.company_research.query import (
    read_company_contexts,
    research_catalog,
)
from baibai_engine.investment_judgment.stock_assessment.store import AssessmentStoreService
from baibai_engine.investment_judgment.workflow.selection import (
    ResearchRequest,
)
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)

NOW = datetime.fromisoformat("2026-10-14T18:00:00+09:00")
COUNTERCASE = "営業回復の観測だけでは投資後 cash と普通株価値を裏付けない。借換と希薄化が反対経路。"


def _save(
    path,
    countercase=COUNTERCASE,
    *,
    stance="supported",
    number=1,
    now=NOW,
    supersedes=None,
    conditions=None,
):
    document, review = pair_payload(review_number=number + 10)
    document["conclusion"].update(stance=stance, strongest_countercase=countercase)
    document["investment_case"]["status"] = {
        "supported": "intact",
        "uncertain": "uncertain",
        "unsupported": "broken",
    }[stance]
    # The required conclusion is not required to be copied into these separate sections.
    document["findings"]["hypotheses"] = []
    document["findings"]["unresolved_questions"] = []
    if conditions is not None:
        document["investment_case"]["invalidation_conditions"] = conditions
    review["strongest_countercase"] = f"独立Review {number} の確認範囲に限る反証"
    update_review_hash(document, review)
    return AssessmentStoreService(path, clock=lambda: now).publish_reviewed_assessment(
        assessment_id(number), document, review, supersedes_id=supersedes
    )


def _context(path):
    return read_company_contexts(path, tickers=("1234",), as_of=NOW.date(), known_at=NOW)["1234"]


@pytest.mark.parametrize("stance", ["supported", "uncertain", "unsupported"])
def test_countercase_follows_exact_assessment_to_catalog_and_candidate_context(tmp_path, stance):
    app, runs = tmp_path / "app", tmp_path / "runs"
    pair = _save(app, stance=stance)
    gen_id, selection_id = seed_research_index(runs, NOW)
    before = app.read_bytes(), runs.read_bytes()
    context = _context(app)
    assert (
        context.assessment.invalidation_conditions
        == pair.document.investment_case.invalidation_conditions
    )
    assert context.assessment.strongest_countercase == COUNTERCASE
    brief = research_catalog(app, as_of=NOW.date(), known_at=NOW)["items"][0]["assessment"]
    assert brief["strongest_countercase"] == COUNTERCASE
    assert brief["strongest_countercase_truncated"] is False
    assert brief["stance"] == stance
    assert brief["reference"]["core_sha256"] == pair.core_sha256
    assert brief["role"] == "historical_reviewed_assessment_not_current_readiness"
    assert brief["as_of"] == pair.document.input_snapshot.as_of.isoformat()
    assert brief["published_at"] == pair.published_at.isoformat()
    discovered = load_generated_selection_context(
        request=ResearchRequest(text="個別の証拠を比較する", scope="discover_new"),
        generation_id=gen_id,
        screening_selection_id=selection_id,
        research_as_of=NOW.date(),
        known_at=NOW,
        runs_path=runs,
        db_path=app,
        comparison_tickers=("1234",),
    )
    assert discovered["saved_company_context"]["1234"]["assessment"] == brief
    assert "candidate_tickers" not in discovered
    assert (
        research_catalog(app, as_of=NOW.date(), known_at=NOW - timedelta(seconds=1))["items"] == []
    )
    assert (app.read_bytes(), runs.read_bytes()) == before


def test_long_countercase_is_bounded_only_in_brief(tmp_path):
    text = "利益回復を価値へ直結させない。" * 80
    _save(tmp_path / "app", text)
    context = _context(tmp_path / "app")
    original = context.model_dump_json()
    brief = company_context_brief(context)["assessment"]
    assert brief["strongest_countercase"] == text[:400]
    assert brief["strongest_countercase_truncated"] is True
    brief["strongest_countercase"] = "returned copy only"
    assert context.assessment.strongest_countercase == text
    assert context.model_dump_json() == original


def test_review_countercase_reads_the_signed_pair_at_the_requested_cutoff(tmp_path):
    app = tmp_path / "app"
    pair = _save(app)
    saved = _context(app).assessment
    assert saved.invalidation_conditions == pair.document.investment_case.invalidation_conditions
    assert saved.historical_price_case.case == pair.document.price_value_case
    assert (
        saved.historical_price_case.market_price_fact_id
        == pair.document.valuation.market_price_fact_id
    )
    assert saved.valuation_context.status == pair.document.valuation.status
    assert saved.independent_review.strongest_countercase == pair.review.strongest_countercase
    assert saved.strongest_countercase == COUNTERCASE
    assert saved.reference.core_sha256 == pair.core_sha256

    later = NOW + timedelta(seconds=1)
    later_case = "後発の反証を前時点の根拠へ混入しない。"
    updated = _save(app, later_case, number=2, now=later, supersedes=pair.assessment_id)
    before = app.read_bytes()
    assert _context(app).assessment == saved
    current = read_company_contexts(app, tickers=("1234",), as_of=NOW.date(), known_at=later)
    assert current["1234"].assessment.reference.core_sha256 == updated.core_sha256
    assert current["1234"].assessment.strongest_countercase == later_case
    assert app.read_bytes() == before


@pytest.mark.parametrize(
    "assessment", [NotFound(), Unreadable(record_id="broken", reason="unreadable")]
)
def test_absent_or_unreadable_context_does_not_invent_a_countercase(assessment):
    context = CompanyContext(research=NotFound(), assessment=assessment)
    assert "strongest_countercase" not in company_context_brief(context)["assessment"]


def test_invalidation_conditions_remain_authored_historical_conditions(tmp_path):
    conditions = [
        "主力増分が継続全社費用を吸収できない。",
        "投資後cashが残らない。",
        "長い条件" * 140,
        "追加条件",
    ]
    pair = _save(tmp_path / "app", conditions=conditions)
    context = _context(tmp_path / "app")
    before = context.model_dump_json()
    brief = company_context_brief(context)["assessment"]
    assert context.assessment.invalidation_conditions == tuple(conditions)
    assert brief["invalidation_conditions"] == [
        {"text": text[:400], "text_truncated": len(text) > 400} for text in conditions[:3]
    ]
    assert brief["invalidation_conditions_omitted"] == 1
    assert brief["reference"]["core_sha256"] == pair.core_sha256
    assert brief["stance"] == "supported"
    brief["invalidation_conditions"][0]["text"] = "not a new judgment"
    assert context.model_dump_json() == before

"""保存された提案を再読したとき、投資理由・独立レビュー・仮説・価値前提の出典を混ぜない。"""

from copy import deepcopy
from datetime import timedelta

import pytest
from tests.helpers.assessment_v1 import assessment_id, pair_payload, update_review_hash
from tests.helpers.proposal import PREPARED, PUBLISHED, backend_case, reviewed_proposal
from tests.helpers.serving import read_latest_proposal

from baibai_engine.investment_judgment.stock_assessment.store import AssessmentStoreService
from baibai_engine.investment_judgment.trade_proposal.service import TradeProposalService


def _saved_assessment(case, action, document, review, later_document, later_review):
    """後発評価を公開しても、保存した提案が元の評価を参照し続けることを照合する。"""
    update_review_hash(document, review)
    saved = AssessmentStoreService(case.app, clock=lambda: PREPARED).publish_reviewed_assessment(
        assessment_id(10), document, review, supersedes_id=case.pair.assessment_id
    )
    case.pair = saved
    case.operations.record_assessment(
        case.operation.operation_id, saved.assessment_id, now=PREPARED
    )
    draft = reviewed_proposal(case, action=action)
    service = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED,
    )
    published = service.publish(draft)
    update_review_hash(later_document, later_review)
    AssessmentStoreService(
        case.app, clock=lambda: PUBLISHED + timedelta(minutes=1)
    ).publish_reviewed_assessment(
        assessment_id(20), later_document, later_review, supersedes_id=saved.assessment_id
    )

    before = case.app.read_bytes()
    view = read_latest_proposal(case.app).proposal
    assert view.items[0].action == action
    assert service.publish(draft) == published
    assert case.app.read_bytes() == before
    case.market.rename(case.market.with_name("detached-test-market.sqlite"))
    assert read_latest_proposal(case.app).proposal == view
    assert case.app.read_bytes() == before
    return saved, view.items[0].assessment


@pytest.mark.parametrize("action", ["buy", "no_action", "defer"])
def test_normal_saved_case_keeps_dedicated_sources_and_clocks_without_current_replacement(
    tmp_path, action
):
    case = backend_case(tmp_path)
    document, review = pair_payload(review_number=11)
    annual = next(s for s in document["input_snapshot"]["sources"] if s["source_id"] == "annual")
    dedicated = deepcopy(annual)
    dedicated.update(
        source_id="case-only",
        as_of="2026-10-10",
        retrieved_at="2026-10-11T12:34:56+09:00",
        ref="https://example.com/synthetic-investment-case.pdf",
        used_for="合成の投資理由・反証条件を検討。引用だけでは仮説維持を保証しない。",
    )
    document["input_snapshot"]["sources"].append(dedicated)
    document["investment_case"]["source_ids"] = ["case-only", "annual"]
    review["checked_source_ids"].append("case-only")
    later_document, later_review = pair_payload(review_number=21)
    later_document["investment_case"]["source_ids"] = ["price"]
    saved, assessment = _saved_assessment(
        case, action, document, review, later_document, later_review
    )
    raw = assessment.model_dump(mode="json")
    assert raw.get("investment_case_source_ids") == ["case-only", "annual"]
    assert raw.get("investment_case_sources") == [
        {
            key: source[key]
            for key in (
                "source_id",
                "source_tier",
                "ref",
                "provider",
                "dataset",
                "as_of",
                "retrieved_at",
                "used_for",
            )
        }
        for source in document["input_snapshot"]["sources"]
        if source["source_id"] in {"annual", "case-only"}
    ]
    assert assessment.core_sha256 == saved.core_sha256
    assert assessment.investment_case_explanation == saved.document.investment_case.explanation
    assert assessment.invalidation_conditions == list(
        saved.document.investment_case.invalidation_conditions
    )
    assert assessment.review.primary_source_check == saved.review.primary_source_check
    assert "case-only" not in assessment.value_gap.findings_source_ids
    assert "case-only" not in assessment.valuation.base.source_ids


@pytest.mark.parametrize("action", ["buy", "no_action", "defer"])
def test_saved_review_keeps_its_checked_sources_not_all_snapshot_or_later_pair(tmp_path, action):
    case = backend_case(tmp_path)
    document, review = pair_payload(review_number=11)
    annual = next(s for s in document["input_snapshot"]["sources"] if s["source_id"] == "annual")
    dedicated = deepcopy(annual)
    dedicated.update(
        source_id="review-only",
        source_tier="secondary",
        as_of="2026-10-10",
        retrieved_at="2026-10-11T12:34:56+09:00",
        ref="https://example.com/synthetic-review-check.html",
        used_for="合成の独立検証で反対論を照合。本文全体や将来の確認済みを意味しない。",
    )
    unchecked = deepcopy(dedicated)
    unchecked.update(source_id="not-reviewed", ref="https://example.com/not-checked.html")
    document["input_snapshot"]["sources"].extend([dedicated, unchecked])
    review["checked_source_ids"] = ["review-only", *review["checked_source_ids"]]
    review["review_scope"] = "記載の確認対象だけを照合。資料の全事実・未開示条件は未確認。"
    later_document, later_review = pair_payload(review_number=21)
    later_review["review_scope"] = "後発の別の検証。旧表示へ差し替えない。"
    saved, assessment = _saved_assessment(
        case, action, document, review, later_document, later_review
    )
    raw = assessment.review.model_dump(mode="json")
    assert raw.get("checked_source_ids") == review["checked_source_ids"]
    assert raw.get("checked_sources") == [
        {
            key: source[key]
            for key in (
                "source_id",
                "source_tier",
                "ref",
                "provider",
                "dataset",
                "as_of",
                "retrieved_at",
                "used_for",
            )
        }
        for source in document["input_snapshot"]["sources"]
        if source["source_id"] in review["checked_source_ids"]
    ]
    assert "not-reviewed" not in str(raw)
    assert assessment.review.review_scope == review["review_scope"]
    assert assessment.review.primary_source_check == review["primary_source_check"]
    assert assessment.review.reviewed_at == saved.review.reviewed_at
    assert assessment.review_id == saved.review.review_id
    assert assessment.core_sha256 == saved.core_sha256
    assert "review-only" not in assessment.investment_case_source_ids
    assert "review-only" not in assessment.value_gap.findings_source_ids


@pytest.mark.parametrize("action", ["buy", "no_action", "defer"])
def test_normal_saved_proposal_keeps_each_hypothesis_result_reason_and_dedicated_source(
    tmp_path, action
):
    case = backend_case(tmp_path)
    document, review = pair_payload(review_number=11)
    dedicated = deepcopy(document["input_snapshot"]["sources"][0])
    dedicated.update(
        source_id="hypothesis-only",
        as_of="2026-10-10",
        retrieved_at="2026-10-11T12:34:56+09:00",
        ref="https://example.com/synthetic-hypothesis.pdf",
        used_for="合成の個別仮説の反証。全体の採否や現在の事実を認定しない。",
    )
    document["input_snapshot"]["sources"].append(dedicated)
    hypotheses = [
        {
            "statement": "ユーザーの仮説：売上増加なら利益率も改善する。",
            "origin": "user",
            "result": "refuted",
            "reason": "合成の同期間比較では営業利益率が低下。" * 30 + "\n末尾の反証留保。",
            "source_ids": ["hypothesis-only"],
        },
        {
            "statement": "当該資料の売上は増加している。",
            "origin": "research",
            "result": "supported",
            "reason": "当該期間の観測だけであり、持続利益の確認ではない。",
            "source_ids": ["annual", "hypothesis-only"],
        },
        {
            "statement": "将来の現金回収が改善するか。",
            "origin": "research",
            "result": "unresolved",
            "reason": "回収の時期・金額は未確認。",
            "source_ids": [],
        },
    ]
    document["findings"]["hypotheses"] = hypotheses
    review["checked_source_ids"].append("hypothesis-only")
    later_document, later_review = pair_payload(review_number=21)
    later_document["findings"]["hypotheses"] = []
    saved, assessment = _saved_assessment(
        case, action, document, review, later_document, later_review
    )
    raw = assessment.model_dump(mode="json")
    assert raw.get("hypothesis_checks") == hypotheses
    expected_sources = [
        source.model_dump(mode="json", exclude={"ticker"})
        for source in saved.document.input_snapshot.sources
        if source.source_id in {"annual", "hypothesis-only"}
    ]
    assert raw.get("hypothesis_sources") == expected_sources
    assert assessment.core_sha256 == saved.core_sha256
    assert assessment.stance == saved.document.conclusion.stance
    assert assessment.review.primary_source_check == saved.review.primary_source_check
    assert "hypothesis-only" not in assessment.value_gap.findings_source_ids
    assert "hypothesis-only" not in assessment.investment_case_source_ids


@pytest.mark.parametrize("action", ["buy", "no_action", "defer"])
def test_scenario_citations_survive_normal_save_and_exact_read(tmp_path, action):
    case = backend_case(tmp_path)
    document, review = pair_payload(review_number=11)
    annual = next(s for s in document["input_snapshot"]["sources"] if s["source_id"] == "annual")
    dedicated = []
    for name, day in (("base", 10), ("downside", 11)):
        source = deepcopy(annual)
        source.update(
            source_id=f"{name}-only",
            as_of=f"2026-10-{day}",
            retrieved_at=f"2026-10-{day + 1}T12:34:56+09:00",
            ref=f"https://example.com/synthetic-{name}-input.pdf",
            used_for=f"合成{name}の前提確認。将来の金額を保証しない。",
        )
        dedicated.append(source)
    document["input_snapshot"]["sources"].extend(dedicated)
    document["valuation"]["base"]["source_ids"] = ["base-only", "annual"]
    document["valuation"]["downside"]["source_ids"] = ["downside-only"]
    review["checked_source_ids"].extend(s["source_id"] for s in dedicated)
    later_document, later_review = pair_payload(review_number=21)
    later_document["valuation"]["base"]["source_ids"] = ["price"]
    saved, assessment = _saved_assessment(
        case, action, document, review, later_document, later_review
    )
    assert assessment.core_sha256 == saved.core_sha256
    assert assessment.valuation.price_yen == "1100"
    for name in ("base", "downside"):
        original = getattr(saved.document.valuation, name)
        projected = getattr(assessment.valuation, name)
        assert projected.source_ids == list(original.source_ids)
        assert [s.model_dump(mode="json") for s in projected.sources] == [
            s.model_dump(mode="json", include=set(type(projected.sources[0]).model_fields))
            for s in saved.document.input_snapshot.sources
            if s.source_id in original.source_ids
        ]
        assert projected.calculation == original.calculation
        assert projected.terminal_value_per_share_yen == str(original.terminal_value_per_share_yen)
    assert "base-only" not in assessment.valuation.downside.source_ids
    assert "downside-only" not in assessment.valuation.base.source_ids

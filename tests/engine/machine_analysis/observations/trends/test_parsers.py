"""実記事をコピーせず、異なる文型・紛らわしい非採用値を固定する。"""

from decimal import Decimal

import pytest
from tests.helpers.trends import BOJ, INFORMATION, NOW, PHARMA, document

from baibai_engine.machine_analysis.observations.trends.contracts import (
    DocumentText,
    ExtractionArtifact,
    Span,
)
from baibai_engine.machine_analysis.observations.trends.parsers import (
    extract_boj_decision,
    extract_supported_family,
    extract_tsr_performance,
)


def test_synthetic_document_preserves_whole_text_projection_and_original_clocks():
    projected = document(" \nＡ e\u0301 ㍍\t")
    assert projected.text == "Aéメートル"
    assert projected.text[1:2] == "é"
    assert projected.evidence.text_revision == "nfkc-no-whitespace-v1"
    assert projected.evidence.coordinate_system == "unicode_codepoint_half_open"
    assert (
        projected.evidence.raw_sha256
        == "4dc968f0145c07278f81249dba4964b69399a74cad0163d3a291791abb3f7662"
    )
    assert (
        projected.evidence.text_sha256
        == "cca8132b8066498e369fb3f8c09bbc323610ece841b09736abba82d2170d989e"
    )
    assert projected.evidence.published_at == NOW
    assert projected.evidence.received_at == NOW


def test_tsr_survey_population_not_calendar_bankruptcies_or_profit_margin():
    projected = document(PHARMA)
    result = extract_tsr_performance(projected, created_at=NOW)
    assert result.status == "extracted"
    claims = {c.claim_id: c for c in result.claims}
    assert claims["revenue"].quantity.value == Decimal("2340000000000")
    assert claims["revenue"].quantity.resolution == Decimal("100000000")
    assert {c.scope.population_size for c in result.claims} == {512}
    assert {c.scope.period_basis for c in result.claims} == {"fiscal_year_end_months"}
    current = claims["profitable_share_2025"]
    previous = claims["profitable_share_2024"]
    assert current.quantity.value == Decimal("78.1")
    assert previous.quantity.value == Decimal("80.1")
    assert current.quantity.basis == "companies_with_positive_reported_profit"
    assert all(
        c.predicate not in ("profit_margin", "bankruptcies", "net_income") for c in result.claims
    )
    concentration = claims["revenue_concentration_revenue"]
    assert concentration.quantity.value == Decimal("42.7")
    assert "超" in concentration.scope.target
    result.verify_text(projected)
    assert ExtractionArtifact.model_validate_json(result.model_dump_json()).ref == result.ref


def test_tsr_second_sentence_family_and_precision_are_not_article_id_specific():
    result = extract_tsr_performance(document(INFORMATION, article_id="another-id"), created_at=NOW)
    claims = {c.claim_id: c for c in result.claims}
    assert result.status == "extracted"
    assert claims["revenue"].quantity.value == Decimal("10234500000000")
    assert claims["net_income"].quantity.value == Decimal("1234500000000")
    assert claims["net_income"].quantity.basis == "net_income"
    assert all(c.scope.population_size == 2222 for c in result.claims)
    assert claims["revenue_concentration_employees"].quantity.value == Decimal("82.3")


@pytest.mark.parametrize(
    ("text", "percentage", "independent"),
    [
        (PHARMA, "42.7％", {"revenue", "profitable_company_share"}),
        (INFORMATION, "82.3％", {"revenue", "net_income"}),
    ],
)
def test_tsr_bad_concentration_keeps_independent_values(text, percentage, independent):
    damaged = text.replace(percentage, "42.7.1％")
    assert damaged != text
    result = extract_tsr_performance(document(damaged), created_at=NOW)
    assert result.status == "extracted"
    assert {claim.predicate for claim in result.claims} == independent


def test_tsr_pharmaceutical_survey_preserves_explicit_population_exclusion():
    text = "医薬品・医療用品卸売業の調査は医療機器を除く。" + PHARMA
    projected = document(text, article_id="another-pharmaceutical-survey")
    result = extract_tsr_performance(projected, created_at=NOW)
    assert result.status == "extracted"
    assert result.claims
    for claim in result.claims:
        assert "医療機器を除く" in claim.scope.population
        assert any(
            "医療機器を除く" in projected.text[span.start : span.end] for span in claim.spans
        )
    result.verify_text(projected)


def test_tsr_missing_method_or_unrecognised_scope_does_not_guess():
    for text in ("ある産業の売上は12兆円。", INFORMATION.replace("情報サービス業", "未知産業")):
        result = extract_tsr_performance(document(text), created_at=NOW)
        assert result.status == "unsupported"
        assert result.claims == ()


def test_boj_main_decision_and_linked_note_exclude_dissent_and_other_facilities():
    result = extract_boj_decision(document(BOJ, source="boj"), created_at=NOW)
    assert result.status == "extracted"
    decision, schedule = result.claims
    assert decision.quantity.value == Decimal("1.75")
    assert decision.quantity.approximate is True
    assert decision.quantity.resolution == Decimal("0.01")
    assert decision.status == "decided"
    assert schedule.status == "scheduled"
    assert schedule.kind == "announced_plan"
    assert schedule.scheduled_for.isoformat() == "2026-09-24"
    assert {c.attribution for c in result.claims} == {"日本銀行"}
    assert {c.quantity.value for c in result.claims} == {Decimal("1.75")}


def test_boj_no_decision_note_cannot_borrow_a_facility_date():
    without_note = BOJ.replace("促す1。", "促す。")
    result = extract_boj_decision(document(without_note, source="boj"), created_at=NOW)
    assert len(result.claims) == 1
    assert result.claims[0].scheduled_for is None
    unresolved = BOJ.replace("1 新たな金融市場調節方針", "3 新たな金融市場調節方針")
    result = extract_boj_decision(document(unresolved, source="boj"), created_at=NOW)
    assert len(result.claims) == 1
    assert "decision_footnote_not_resolved" in result.limitations


def test_headline_receipt_and_dissent_only_are_not_extracted_decisions():
    headline = extract_supported_family(
        document(BOJ, source="boj", content_scope="headline"), created_at=NOW
    )
    assert headline.status == "unsupported"
    dissent = BOJ[BOJ.index("ある委員") :]
    assert extract_boj_decision(document(dissent, source="boj"), created_at=NOW).claims == ()
    assert (
        extract_supported_family(document(BOJ, source="other"), created_at=NOW).status
        == "unsupported"
    )


def test_artifact_identity_and_span_validation_fail_closed():
    projected = document(PHARMA)
    raw = projected.model_dump()
    raw["text"] += "変更"
    with pytest.raises(ValueError, match="projection digest"):
        DocumentText.model_validate(raw)
    artifact = extract_tsr_performance(projected, created_at=NOW)
    changed = artifact.model_copy(update={"method_revision": "next"})
    assert changed.ref != artifact.ref
    bad = artifact.model_copy(
        update={
            "claims": (
                artifact.claims[0].model_copy(
                    update={
                        "spans": (Span(start=0, end=len(projected.text) + 1),),
                    }
                ),
            )
        }
    )
    with pytest.raises(ValueError, match="outside"):
        bad.verify_text(projected)


@pytest.mark.parametrize("amount", ["円", "1,,2円", "12,34円", "1,234,円"])
def test_tsr_missing_or_malformed_money_is_not_a_zero_or_joined_number(amount):
    text = PHARMA.replace("2兆3,400億円", amount)
    result = extract_tsr_performance(document(text), created_at=NOW)
    assert all(claim.predicate != "revenue" for claim in result.claims)
    assert result.method_revision == "tsr-performance-v4"


@pytest.mark.parametrize(
    ("amount", "expected"),
    [("0円", "0"), ("1,234円", "1234"), ("1.25億円", "125000000")],
)
def test_tsr_explicit_zero_grouped_and_decimal_money_are_preserved(amount, expected):
    result = extract_tsr_performance(
        document(PHARMA.replace("2兆3,400億円", amount)), created_at=NOW
    )
    revenue = next(claim for claim in result.claims if claim.predicate == "revenue")
    assert revenue.quantity.value == Decimal(expected)


def test_tsr_final_profit_without_sentence_stop_keeps_last_currency_character():
    method = INFORMATION[INFORMATION.index("日本産業分類") : INFORMATION.index("売上高も")]
    final = "2,222社の2025年度の売上高は10億円、当期利益は2億円"
    result = extract_tsr_performance(document(method + final), created_at=NOW)
    profit = next(claim for claim in result.claims if claim.predicate == "net_income")
    assert profit.quantity.value == Decimal("200000000")


@pytest.mark.parametrize("other_size", ["1512", "1,512", "5120", "5,120", "512.512"])
def test_tsr_different_population_with_matching_suffix_is_not_the_survey(other_size):
    text = PHARMA.replace("業512社の", f"業{other_size}社の")
    projected = document(text)
    result = extract_tsr_performance(projected, created_at=NOW)
    assert result.status == "failed"
    assert result.claims == ()
    result.verify_text(projected)


def test_tsr_exact_population_after_other_population_keeps_its_own_values():
    other = (
        "1,512社の2025年度の売上高は9億円。"
        "1,512社の2025年度の損益別は、黒字が900社"
        "（前年度910社）で59.5％（前年度60.2％）。"
    )
    projected = document(other + PHARMA)
    result = extract_tsr_performance(projected, created_at=NOW)
    assert result.evidence == projected.evidence
    result.verify_text(projected)
    claims = {claim.claim_id: claim for claim in result.claims}
    assert claims["revenue"].quantity.value == Decimal("2340000000000")
    assert claims["profitable_share_2025"].quantity.value == Decimal("78.1")
    assert claims["profitable_share_2024"].quantity.value == Decimal("80.1")
    assert all(
        "1,512社" not in projected.text[span.start : span.end]
        for claim in result.claims
        for span in claim.spans
    )


@pytest.mark.parametrize(("marker", "footnote"), [("1", "11"), ("1", "12"), ("11", "1")])
def test_boj_note_marker_matches_the_entire_number(marker, footnote):
    text = BOJ.replace("促す1。", f"促す{marker}。").replace(
        "1 新たな金融市場調節方針", f"{footnote} 新たな金融市場調節方針"
    )
    result = extract_boj_decision(document(text, source="boj"), created_at=NOW)
    assert len(result.claims) == 1
    assert "decision_footnote_not_resolved" in result.limitations


def test_boj_claim_dates_have_heading_coordinates():
    projected = document(BOJ, source="boj")
    result = extract_boj_decision(projected, created_at=NOW)
    for claim in result.claims:
        assert claim.occurred_on.isoformat() == "2026-09-18"
        assert any(projected.text[span.start : span.end] == "2026年9月18日" for span in claim.spans)
    result.verify_text(projected)


def test_boj_missing_heading_does_not_borrow_publication_or_receipt_date():
    projected = document(BOJ.replace("2026年9月18日", ""), source="boj")
    result = extract_boj_decision(projected, created_at=NOW)
    assert len(result.claims) == 1
    assert result.claims[0].occurred_on is None
    assert result.claims[0].scheduled_for is None
    assert "decision_footnote_not_resolved" in result.limitations


@pytest.mark.parametrize("rate", ["1.5～1.75", "１．７５％とはせず２．０"])
def test_boj_unmatched_range_or_negation_is_not_a_point_rate(rate):
    result = extract_boj_decision(
        document(BOJ.replace("１．７５", rate), source="boj"), created_at=NOW
    )
    assert result.status == "unsupported"
    assert result.claims == ()


@pytest.mark.parametrize(
    "continuation",
    [
        "、うち大手9社の当期利益は20億円",
        "、他の1,512社の当期利益は20億円",
        "、前年度の当期利益は20億円",
        "、営業利益は30億円、当期利益は20億円",
        "、当期利益は不明、大手9社の当期利益は20億円",
        "、当期利益は円、大手9社の当期利益は20億円",
    ],
)
def test_tsr_profit_cannot_cross_a_changed_subject_period_or_unknown_value(continuation):
    text = INFORMATION.replace(
        "（前年度比3.2％増）、当期利益は1兆2,345億円（同4.2％増）", continuation
    )
    projected = document(text)
    result = extract_tsr_performance(projected, created_at=NOW)
    assert any(claim.predicate == "revenue" for claim in result.claims)
    assert all(claim.predicate != "net_income" for claim in result.claims)
    assert result.evidence == projected.evidence
    result.verify_text(projected)


@pytest.mark.parametrize("change", ["", "（前年度比3.2％増）", "（同3.2％減）"])
def test_tsr_direct_same_population_profit_preserves_explicit_zero_and_span(change):
    text = INFORMATION.replace(
        "（前年度比3.2％増）、当期利益は1兆2,345億円（同4.2％増）",
        change + "、当期利益は0円、うち大手9社の当期利益は20億円",
    )
    projected = document(text)
    result = extract_tsr_performance(projected, created_at=NOW)
    profit = next(claim for claim in result.claims if claim.predicate == "net_income")
    assert profit.quantity.value == Decimal(0)
    assert profit.quantity.basis == "net_income"
    assert profit.scope.population_size == 2222
    assert profit.scope.period == "FY2025"
    assert projected.text[profit.spans[-1].start : profit.spans[-1].end].endswith("当期利益は0円")
    assert "9社" not in projected.text[profit.spans[-1].start : profit.spans[-1].end]
    result.verify_text(projected)


@pytest.mark.parametrize("subject", ["", "うち大手9社の"])
def test_tsr_pharmaceutical_profit_requires_the_same_survey_subject(subject):
    text = PHARMA.replace("2兆3,400億円。", f"2兆3,400億円、{subject}当期利益は20億円。")
    result = extract_tsr_performance(document(text), created_at=NOW)
    claims = {claim.claim_id: claim for claim in result.claims}
    assert claims["revenue"].quantity.value == Decimal("2340000000000")
    if subject:
        assert "net_income" not in claims
    else:
        assert claims["net_income"].quantity.value == Decimal("2000000000")
        assert claims["net_income"].scope == claims["revenue"].scope

"""依頼・policy・固定入力の構造と意味を検証する。"""

from datetime import datetime

import pytest
from tests.helpers.generated_selection import (
    generated_draft_for,
    legacy_selection_payload,
    seed_generated_selection,
)
from tests.helpers.research_selection import selected_target, selection

from baibai_engine.investment_judgment.workflow.operation.models import OperationPayload
from baibai_engine.investment_judgment.workflow.operation.service import OperationService
from baibai_engine.investment_judgment.workflow.selection import (
    GeneratedResearchSelectionDraft,
    GeneratedResearchSelectionV5,
    ResearchRequest,
    parse_selection,
    selection_sha256,
)
from baibai_engine.investment_judgment.workflow.selection_policy import (
    ResearchCapacity,
    validate_capacity,
)

NOW = datetime.fromisoformat("2026-10-14T18:00:00+09:00")


@pytest.mark.parametrize("count", [0, 1, 3])
def test_capacity_accepts_saved_policy_and_hash_covers_the_entire_input(tmp_path, count):
    value = seed_generated_selection(
        runs=tmp_path / "runs", now=NOW, tickers=tuple(str(1000 + i) for i in range(count))
    )
    assert parse_selection(value.model_dump(mode="json")) == value
    assert selection_sha256(value) != selection_sha256(
        value.model_copy(update={"selection_summary": "different reason"})
    )


@pytest.mark.parametrize(
    "change",
    [
        {"request": {"text": " ", "scope": "discover_new"}},
        {"request": {"text": "request", "scope": "specified_stocks"}},
        {"request": {"text": "request", "scope": "discover_new", "requested_tickers": ["1234"]}},
        {
            "request": {
                "text": "request",
                "scope": "specified_stocks",
                "requested_tickers": ["1234", "1234"],
            }
        },
        {"input_known_at": "2026-10-14T18:00:00"},
        {"research_as_of": "2026-10-15"},
        {"request": {"text": "request", "scope": "review_positions"}},
        {
            "targets": [
                {
                    "ticker": "1234",
                    "purpose": "new",
                    "rationale": " ",
                    "research_question": "q",
                    "key_risk": "r",
                }
            ]
        },
    ],
)
def test_invalid_request_scope_time_and_reason_rejected(tmp_path, change):
    raw = seed_generated_selection(runs=tmp_path / "runs", now=NOW, tickers=("1234",)).model_dump(
        mode="json"
    )
    raw.update(change)
    with pytest.raises(ValueError, match=r"validation error|capacity"):
        parse_selection(raw)


@pytest.mark.parametrize("ticker", ["AAPL", "NVDA", "86A7", "8B97", "869E"])
def test_new_japanese_research_draft_rejects_non_japanese_codes(ticker):
    with pytest.raises(ValueError, match="not a Japanese stock code"):
        GeneratedResearchSelectionDraft(
            schema_version=2,
            request=ResearchRequest(
                text="指定銘柄を調査", scope="specified_stocks", requested_tickers=(ticker,)
            ),
            research_as_of=NOW.date(),
            input_known_at=NOW,
            generation_id="synthetic",
            selection_summary="指定銘柄",
            targets=(selected_target(ticker),),
        )


def test_new_operation_does_not_admit_non_japanese_code_from_saved_shape(tmp_path):
    runs = tmp_path / "runs"
    saved = seed_generated_selection(
        runs=runs, now=NOW, tickers=("AAPL",), scope="specified_stocks"
    )
    assert parse_selection(saved.model_dump(mode="json")) == saved
    app = tmp_path / "app"
    with pytest.raises(ValueError, match="not a Japanese stock code"):
        OperationService(app, runs_path=runs).start(
            session_kind="capital-allocation",
            as_of=NOW.date(),
            started_at=NOW,
            payload=OperationPayload(
                checkpoint="start", artifacts=(saved.model_dump(mode="json"),)
            ),
        )
    assert not app.exists()


@pytest.mark.parametrize(
    ("code", "ticker"),
    [("8697", "8697"), (" 285a ", "285A"), ("9a76", "9A76"), ("9a7a", "9A7A")],
)
def test_japanese_holding_draft_accepts_standard_code_forms(code, ticker):
    draft = GeneratedResearchSelectionDraft(
        schema_version=2,
        request=ResearchRequest(text="保有を点検", scope="review_positions"),
        research_as_of=NOW.date(),
        input_known_at=NOW,
        generation_id="synthetic",
        selection_summary="保有点検",
        targets=(selected_target(code, "holding"),),
    )
    assert draft.targets[0].ticker == ticker


def test_draft_four_parses_but_canonical_and_new_write_reject_it(tmp_path):
    with pytest.raises(ValueError, match="saved research capacity"):
        validate_capacity(4, ResearchCapacity())
    current = seed_generated_selection(
        runs=tmp_path / "runs", now=NOW, tickers=("1000", "1001", "1002")
    )
    draft_raw = generated_draft_for(current).model_dump(mode="json")
    draft_raw["targets"].append(selected_target("1003").model_dump(mode="json"))
    assert len(GeneratedResearchSelectionDraft.model_validate(draft_raw).targets) == 4
    current_raw = current.model_dump(mode="json")
    current_raw["targets"] = draft_raw["targets"]
    current_raw["inputs"]["generation"]["subjects"].append("1003")
    current_raw["inputs"]["saved_company_context"]["1003"] = {
        "research": {"status": "not_found"},
        "assessment": {"status": "not_found"},
    }
    with pytest.raises(ValueError, match="saved research capacity"):
        GeneratedResearchSelectionV5.model_validate(current_raw)
    current_raw["capacity"]["max_deep_research_targets"] = 4
    expanded = GeneratedResearchSelectionV5.model_validate(current_raw)
    with pytest.raises(ValueError, match="current capacity"):
        OperationService(tmp_path / "app", runs_path=tmp_path / "runs").start(
            session_kind="capital-allocation",
            as_of=NOW.date(),
            started_at=NOW,
            payload=OperationPayload(
                checkpoint="start", artifacts=(expanded.model_dump(mode="json"),)
            ),
        )
    assert not (tmp_path / "app").exists()


@pytest.mark.parametrize(
    "modify",
    [
        lambda p: p["inputs"]["generation"]["subjects"].remove("1234"),
        lambda p: p["inputs"]["saved_company_context"].clear(),
        lambda p: p["inputs"]["saved_company_context"].update({"5678": {}}),
        lambda p: p["inputs"].update(screening_selection_id=None),
        lambda p: p["inputs"].update(screening_published_at="2026-10-15T00:00:00+09:00"),
    ],
)
def test_v5_requires_exact_subject_coverage_and_consistent_screening_receipt(tmp_path, modify):
    raw = seed_generated_selection(runs=tmp_path / "runs", now=NOW, tickers=("1234",)).model_dump(
        mode="json"
    )
    modify(raw)
    with pytest.raises(ValueError, match="validation error"):
        parse_selection(raw)


def test_normalization_todo_text_and_legacy_rejection(tmp_path):
    draft = generated_draft_for(
        seed_generated_selection(
            runs=tmp_path / "runs", now=NOW, tickers=("285A",), scope="specified_stocks"
        )
    ).model_dump(mode="json")
    draft["targets"][0]["ticker"] = "285a"
    draft["targets"][0]["rationale"] = " TODO means an open research question "
    assert (
        GeneratedResearchSelectionDraft.model_validate(draft)
        .targets[0]
        .rationale.startswith("TODO")
    )
    with pytest.raises(ValueError, match="latest Runs"):
        parse_selection({"kind": "research_selection", "request": "old", "targets": []})


@pytest.mark.parametrize("version", [2, 3, 4])
def test_saved_legacy_selection_cannot_start_new_operation(tmp_path, version):
    runs = tmp_path / "fixture-runs"
    current = seed_generated_selection(runs=runs, now=NOW, tickers=("1234",))
    raw = (
        selection(now=NOW, tickers=("1234",)).model_dump(mode="json")
        if version == 2
        else legacy_selection_payload(current, runs, version=version)
    )
    with pytest.raises(ValueError, match="latest Runs"):
        parse_selection(raw)
    with pytest.raises(ValueError, match="investment-judgment prepare"):
        OperationService(tmp_path / "app", runs_path=tmp_path / "absent-runs").start(
            session_kind="capital-allocation",
            as_of=NOW.date(),
            started_at=NOW,
            payload=OperationPayload(checkpoint="new request", artifacts=(raw,)),
        )
    assert not (tmp_path / "app").exists()
    assert not (tmp_path / "absent-runs").exists()

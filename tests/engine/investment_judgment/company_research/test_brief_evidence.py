"""出典の階層・時点・共有関係を保ち、抜粋を独立した根拠として数えない。"""

import json

from tests.engine.investment_judgment.company_research.brief_data import (
    NOW,
    make_hypothesis,
    make_source,
    save_evidence_context,
)

from baibai_engine.investment_judgment.company_research.context import company_context_brief
from baibai_engine.investment_judgment.company_research.query import research_catalog


def test_revisit_keeps_shared_reference_and_each_source_clock_without_upgrading_unknowns(tmp_path):
    path = tmp_path / "app"
    sources = [
        make_source("company"),
        make_source("external", day="2026-08-31", local=True),
        {**make_source("revision"), "ref": "https://example.test/revision"},
    ]
    citations = ["external", "company", "company", "revision"]
    hypotheses = [
        make_hypothesis("会社資料は利益計画を掲げる", ["company"], result="supported"),
        make_hypothesis("外部値は同じ対象期・基準の独立予想か", citations),
        make_hypothesis("未取得の業界見通しが計画を支持するか", []),
    ]
    context = save_evidence_context(path, sources, hypotheses)
    retained = context.model_dump_json()
    before = path.read_bytes()
    brief = research_catalog(path, as_of=NOW.date(), known_at=NOW)["items"][0]["research"]
    expected = {
        source["source_id"]: {
            key: source[key] for key in ("source_id", "source_tier", "as_of", "retrieved_at")
        }
        for source in sources
    }
    first, second, unknown = brief["hypotheses"]
    assert first["sources"] == [expected["company"]]
    assert second["sources"] == [expected["external"], expected["company"], expected["revision"]]
    assert context.research.record.document.hypotheses[1].source_ids == tuple(citations)
    assert second["result"] == "unresolved"
    assert second["reason"] == hypotheses[1]["reason"]
    assert unknown["sources"] == []
    assert unknown["sources_omitted"] == second["sources_omitted"] == 0
    assert unknown["result"] == "unresolved"
    assert brief["source_dates"] == ["2026-08-31", "2026-10-14"]
    assert "exact reference" in brief["display"]
    # IDs stay local to the exact record; neither locator deduplication nor extra votes.
    assert first["sources"][0] == second["sources"][1]
    first["sources"][0]["as_of"] = "1900-01-01"
    assert second["sources"][1]["as_of"] == "2026-10-14"
    assert context.model_dump_json() == retained
    assert path.read_bytes() == before


def test_hypothesis_citations_are_bounded_explicitly_without_changing_retained_context(tmp_path):
    sources = [make_source(f"source-{index}") for index in range(6)]
    hypotheses = [
        make_hypothesis(f"仮説{index}" * 100, [source["source_id"] for source in sources])
        for index in range(6)
    ]
    context = save_evidence_context(tmp_path / "app", sources, hypotheses)
    retained = context.model_dump_json()
    brief = company_context_brief(context)["research"]
    assert len(brief["hypotheses"]) == 3
    for hypothesis in brief["hypotheses"]:
        assert len(hypothesis["statement"]) == 240
        assert [source["source_id"] for source in hypothesis["sources"]] == [
            "source-0",
            "source-1",
            "source-2",
        ]
        assert hypothesis["sources_omitted"] == 3
    assert context.model_dump_json() == retained


def test_same_external_ref_is_bounded_without_locator_or_source_clock_collapse(tmp_path):
    sources = [
        make_source(f"copy-{index}", day="2026-08-31" if index else "2026-10-14")
        for index in range(6)
    ]
    # Never repeat an authenticated/private locator in the first-view projection.
    for item in sources:
        item["ref"] = "https://user:synthetic-secret@example.test/document?token=synthetic-token"
    sources[1]["source_tier"] = "secondary"
    local = make_source("local", local=True)
    second_local = make_source("another-local", local=True)
    sources.extend([local, second_local])
    sources.append(make_source("different-ref"))
    context = save_evidence_context(
        tmp_path / "app",
        sources,
        [
            make_hypothesis("出典の違いを確認する", ["copy-0", "copy-1", "local"]),
            make_hypothesis("別のURL", ["different-ref"]),
        ],
    )
    original = context.model_dump_json()
    brief = company_context_brief(context)["research"]
    first, second, local_brief = brief["hypotheses"][0]["sources"]
    assert first["source_tier"] == "primary"
    assert second["source_tier"] == "secondary"
    assert first["same_external_ref_source_ids"] == ["copy-1", "copy-2", "copy-3"]
    assert second["same_external_ref_source_ids"] == ["copy-0", "copy-2", "copy-3"]
    assert first["same_external_ref_sources_omitted"] == 2
    assert first["as_of"] == "2026-10-14"
    assert second["as_of"] == "2026-08-31"
    assert local_brief["source_tier"] == "local_data"
    assert "same_external_ref_source_ids" not in local_brief
    assert "same_external_ref_source_ids" not in brief["hypotheses"][1]["sources"][0]
    rendered = json.dumps(brief)
    assert "synthetic-secret" not in rendered
    assert "synthetic-token" not in rendered
    assert "https://" not in rendered
    assert '"provider"' not in rendered
    assert '"dataset"' not in rendered
    first["same_external_ref_source_ids"].clear()
    assert context.model_dump_json() == original

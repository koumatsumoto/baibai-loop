"""部分保存、再訪、固定入力を有限fixtureで確認する。実原典の真偽は認定しない。"""

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from tests.helpers.assessment_v1 import assessment_id, pair_payload, update_review_hash
from tests.helpers.generated_selection import generated_draft_for, seed_generated_selection

from baibai_engine.investment_judgment.company_research.context import AvailableResearch, Unreadable
from baibai_engine.investment_judgment.company_research.document import (
    ResearchDocument,
    ResearchDraft,
    research_sha256,
    scaffold_research,
)
from baibai_engine.investment_judgment.company_research.query import (
    read_company_contexts,
    research_catalog,
)
from baibai_engine.investment_judgment.company_research.store import (
    ResearchConflictError,
    ResearchReadError,
    ResearchStoreService,
    load_research,
    require_research_ref,
)
from baibai_engine.investment_judgment.stock_assessment.store import AssessmentStoreService
from baibai_engine.investment_judgment.workflow.operation.progress import selection_binding
from baibai_engine.investment_judgment.workflow.operation.service import OperationService
from baibai_engine.investment_judgment.workflow.selection import (
    GeneratedResearchSelectionV5,
    parse_selection,
    selection_sha256,
)
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.investment_judgment.workflow.workspace import (
    prepare_selected_workspace,
    resume_selected_workspace,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.sqlite.application.read import connect_read_only
from baibai_engine.storage.sqlite.application.write import connect_rw, initialize_database

NOW = datetime.fromisoformat("2026-10-14T18:00:00+09:00")
AS_OF = NOW.date()


def draft(identity="r1", *, ticker="1234", as_of="2026-10-14", prior=None, evidence=False):
    document = {
        "ticker": ticker,
        "as_of": as_of,
        "investigated_scope": "契約更新の公開資料を検索したが条件を確認できず",
        "unresolved_questions": ["次回開示で更新条件と借換期限を確認する"],
    }
    if evidence:
        document.update(
            sources=[
                {
                    "source_id": "ir",
                    "ticker": ticker,
                    "source_tier": "primary",
                    "ref": "https://example.test/ir",
                    "retrieved_at": "2026-10-01T16:00:00+09:00",
                    "as_of": "2026-09-30",
                    "used_for": "借換と顧客依存",
                }
            ],
            facts=[
                {
                    "fact_id": "debt",
                    "fact_kind": "other",
                    "value": "返済期限は年度末",
                    "unit": "text",
                    "as_of": "2026-09-30",
                    "source_ids": ["ir"],
                }
            ],
            hypotheses=[
                {
                    "statement": "顧客依存が小さい",
                    "origin": "research",
                    "result": "refuted",
                    "reason": "最大顧客の比率が高い",
                    "source_ids": ["ir"],
                }
            ],
        )
    return ResearchDraft.model_validate(
        {
            "research_id": identity,
            "prior_research_ref": None if prior is None else prior.model_dump(mode="json"),
            "document": document,
        }
    )


def read(path, ticker="1234", *, as_of=AS_OF, known_at=NOW):
    return read_company_contexts(path, tickers=(ticker,), as_of=as_of, known_at=known_at)[ticker]


def test_partial_search_failure_save_and_exact_read_has_no_valuation_or_review(tmp_path):
    path = tmp_path / "app"
    saved = ResearchStoreService(path, clock=lambda: NOW).save(draft())
    with closing(connect_read_only(path)) as connection:
        assert require_research_ref(connection, saved.reference) == saved
        assert connection.execute("SELECT COUNT(*) FROM stock_assessment").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM operation_session").fetchone()[0] == 0
        with pytest.raises(ResearchReadError, match="reference differs"):
            require_research_ref(
                connection, saved.reference.model_copy(update={"payload_sha256": "a" * 64})
            )
    assert saved.document.sources == ()
    assert saved.document.hypotheses == ()
    assert read(path).research.role == "unreviewed_research"
    with pytest.raises(ValueError, match="requires a fact"):
        ResearchDocument(ticker="1234", as_of=NOW.date(), investigated_scope="検索のみ")
    with pytest.raises(ValueError, match="Extra inputs"):
        ResearchDraft.model_validate(
            {**draft().model_dump(mode="json"), "recorded_at": NOW.isoformat()}
        )


def test_snapshot_scaffold_retry_and_stale_prior_are_distinct(tmp_path):
    path = tmp_path / "app"
    service = ResearchStoreService(path, clock=lambda: NOW)
    original_draft = draft(evidence=True)
    r1 = service.save(original_draft)
    assert (
        ResearchStoreService(path, clock=lambda: NOW + timedelta(days=1)).save(original_draft) == r1
    )
    copied = scaffold_research(research_id="r2", ticker="1234", as_of=NOW.date(), prior=r1)
    assert copied["document"]["sources"] == r1.document.model_dump(mode="json")["sources"]
    assert copied["document"]["facts"] == r1.document.model_dump(mode="json")["facts"]
    assert copied["document"]["hypotheses"] == r1.document.model_dump(mode="json")["hypotheses"]
    assert copied["document"]["investigated_scope"] == ""
    copied["document"]["investigated_scope"] = (
        "新製品のみ追加検索。借換と顧客依存は再確認していない"
    )
    r2 = ResearchStoreService(path, clock=lambda: NOW + timedelta(microseconds=1)).save(
        ResearchDraft.model_validate(copied)
    )
    assert r2.document.unresolved_questions == r1.document.unresolved_questions
    assert read(path, known_at=NOW + timedelta(seconds=1)).research.record == r2
    with pytest.raises(ResearchConflictError, match="latest"):
        service.save(draft("parallel", prior=r1.reference))
    with pytest.raises(ResearchConflictError, match="immutable"):
        service.save(draft("r1"))
    # A late retry is still the original immutable snapshot, not a new head.
    assert service.save(original_draft) == r1
    with closing(connect_read_only(path)) as connection:
        assert load_research(connection, "r1") == r1


@pytest.mark.parametrize("command", ["get", "latest"])
def test_current_research_cli_uses_only_its_own_document(tmp_path, monkeypatch, capsys, command):
    import json

    from baibai_engine.cli import company_research as cli
    from baibai_engine.investment_judgment.company_research import query

    db = tmp_path / "app.sqlite"
    first = ResearchStoreService(db, clock=lambda: NOW).save(draft("older-research", evidence=True))
    clock = NOW + timedelta(minutes=1)
    current = draft("current-research", evidence=True).document
    current_digest = research_sha256(current)
    # The selected row predates this change and still has a stored legacy association.
    with closing(connect_rw(db)) as connection, connection:
        connection.execute(
            "INSERT INTO company_research(research_id,ticker,as_of,recorded_at,prior_research_id,"
            "payload,payload_sha256) VALUES (?,?,?,?,?,?,?)",
            (
                "current-research",
                current.ticker,
                current.as_of.isoformat(),
                clock.isoformat(),
                first.reference.research_id,
                canonical_json(current.model_dump(mode="json")),
                current_digest,
            ),
        )
    statements = []

    def tracing_read(path):
        connection = connect_read_only(path)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(cli, "connect_read_only", tracing_read)
    monkeypatch.setattr(query, "connect_read_only", tracing_read)
    args = (
        ["--research-id", "current-research", "--sha256", current_digest]
        if command == "get"
        else ["--ticker", "1234", "--asof", AS_OF.isoformat()]
    )
    original = db.read_bytes()
    assert cli.main([command, *args, "--db", str(db)], now=clock) == 0
    result = json.loads(capsys.readouterr().out)
    if command == "latest":
        result = result["research"]["record"]
    assert result["reference"] == {
        "research_id": "current-research",
        "payload_sha256": current_digest,
    }
    assert result["document"] == current.model_dump(mode="json")
    assert not any("'older-research'" in sql for sql in statements)
    assert db.read_bytes() == original


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_external_source_preserves_cited_scheme_through_save_and_read(tmp_path, scheme):
    value = draft(evidence=True).model_dump(mode="json")
    ref = f"{scheme}://example.test/ir?period=2026#safety"
    value["document"]["sources"][0]["ref"] = ref
    submitted = ResearchDraft.model_validate(value)
    service = ResearchStoreService(tmp_path / "app", clock=lambda: NOW)
    saved = service.save(submitted)
    assert saved.document.sources[0].ref == ref
    assert service.save(submitted) == saved
    with closing(connect_read_only(tmp_path / "app")) as connection:
        assert load_research(connection, saved.reference.research_id) == saved


@pytest.mark.parametrize(
    "ref", [None, "file:///tmp/ir.pdf", "javascript:alert(1)", "ftp://ir.test"]
)
def test_external_source_still_requires_a_web_ref(ref):
    value = draft(evidence=True).model_dump(mode="json")
    value["document"]["sources"][0]["ref"] = ref
    with pytest.raises(ValueError, match=r"external source requires an HTTP\(S\) ref"):
        ResearchDraft.model_validate(value)


@pytest.mark.parametrize(
    "ref",
    [
        "https://",
        "https:///filing.pdf",
        "https://?period=2026",
        "https:// /filing.pdf",
        "https://[example.test/filing.pdf",
    ],
)
def test_new_research_requires_an_external_host(tmp_path, ref):
    payload = draft(evidence=True).model_dump(mode="json")
    payload["document"]["sources"][0]["ref"] = ref
    service = ResearchStoreService(tmp_path / "app", clock=lambda: NOW)
    with pytest.raises(ValueError, match=r"external source ir requires an HTTP\(S\) host"):
        service.save(ResearchDraft.model_validate(payload))


def test_precheck_research_can_be_read_retried_and_superseded(tmp_path):
    path = tmp_path / "app"
    payload = draft(evidence=True).model_dump(mode="json")
    payload["document"]["sources"][0]["ref"] = "https://"
    original = ResearchDraft.model_validate(payload)
    digest = research_sha256(original.document)
    initialize_database(path)
    with closing(connect_rw(path)) as connection, connection:
        connection.execute(
            "INSERT INTO company_research(research_id,ticker,as_of,recorded_at,prior_research_id,"
            "payload,payload_sha256) VALUES (?,?,?,?,?,?,?)",
            (
                original.research_id,
                original.document.ticker,
                original.document.as_of.isoformat(),
                NOW.isoformat(),
                None,
                canonical_json(original.document.model_dump(mode="json")),
                digest,
            ),
        )
    stored = read(path).research.record
    assert stored.reference.payload_sha256 == digest
    assert stored.document.sources[0].ref == "https://"
    service = ResearchStoreService(path, clock=lambda: NOW + timedelta(seconds=1))
    assert service.save(original) == stored
    successor = service.save(draft("r2", prior=stored.reference, evidence=True))
    assert successor.prior_research_ref is None
    assert successor.document.sources[0].ref == "https://example.test/ir"


@pytest.mark.parametrize(
    "change",
    [
        "source_duplicate",
        "fact_duplicate",
        "unknown_ref",
        "wrong_ticker",
        "future_source",
        "future_fact",
    ],
)
def test_evidence_reference_and_date_integrity(change):
    raw = draft(evidence=True).model_dump(mode="json")
    document = raw["document"]
    if change == "source_duplicate":
        document["sources"] *= 2
    elif change == "fact_duplicate":
        document["facts"] *= 2
    elif change == "unknown_ref":
        document["facts"][0]["source_ids"] = ["missing"]
    elif change == "wrong_ticker":
        document["sources"][0]["ticker"] = "5678"
    elif change == "future_source":
        document["sources"][0]["as_of"] = "2026-10-15"
    else:
        document["facts"][0]["as_of"] = "2026-10-15"
    with pytest.raises(ValueError, match=r"source|fact"):
        ResearchDraft.model_validate(raw)


def test_latest_uses_real_instant_two_cutoffs_and_monotonic_revision_order(tmp_path):
    path = tmp_path / "app"
    r1 = ResearchStoreService(path, clock=lambda: NOW).save(draft(as_of="2026-10-13"))
    offset_now = datetime.fromisoformat("2026-10-14T09:00:00.000001+00:00")
    r2 = ResearchStoreService(path, clock=lambda: offset_now).save(draft("r2", prior=r1.reference))
    assert read(path).research.record == r1
    assert read(path, known_at=offset_now).research.record == r2
    assert (
        read(path, as_of=NOW.date() - timedelta(days=1), known_at=offset_now).research.record == r1
    )
    with pytest.raises(ResearchConflictError, match="advance"):
        ResearchStoreService(path, clock=lambda: offset_now).save(draft("r0", prior=r2.reference))
    with pytest.raises(ResearchConflictError, match="advance"):
        ResearchStoreService(path, clock=lambda: offset_now + timedelta(seconds=1)).save(
            draft("r3", prior=r2.reference, as_of="2026-10-13")
        )
    with pytest.raises(ResearchConflictError, match="advance"):
        ResearchStoreService(path, clock=lambda: NOW).save(draft("r3", prior=r2.reference))
    with pytest.raises(ValueError, match="timezone"):
        read(path, known_at=NOW.replace(tzinfo=None))


def test_corrupt_latest_is_isolated_but_broken_database_is_not_absence(tmp_path):
    path = tmp_path / "app"
    service = ResearchStoreService(path, clock=lambda: NOW)
    r1 = service.save(draft())
    service.save(draft("r2", prior=r1.reference))
    service.save(draft("other", ticker="5678"))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TRIGGER company_research_immutable")
        connection.execute(
            "UPDATE company_research SET payload=json_set(payload, '$.schema_version', 999) WHERE research_id='r2'"
        )
    results = read_company_contexts(
        path, tickers=("1234", "5678", "9999"), as_of=AS_OF, known_at=NOW
    )
    assert isinstance(results["1234"].research, Unreadable)
    assert results["1234"].research.record_id == "r2"
    assert isinstance(results["5678"].research, AvailableResearch)
    assert results["9999"].research.status == "not_found"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA user_version=25")
    with pytest.raises(RuntimeError, match="schema"):
        read(path)


def test_current_revisit_does_not_require_receipts_from_earlier_information_days(tmp_path):
    path = tmp_path / "app"
    saved = ResearchStoreService(path, clock=lambda: NOW).save(draft())
    document, review = pair_payload()
    AssessmentStoreService(path, clock=lambda: NOW).publish_reviewed_assessment(
        assessment_id(), document, review
    )
    # Prior dates are irrelevant once a newer eligible date exists. If we ask for
    # that older date itself, an unknown receipt is not a valid publication.
    older = AS_OF - timedelta(days=1)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO company_research VALUES ('prior', '1234', ?, 'unknown', NULL, '{}', '')",
            (older.isoformat(),),
        )
        db.execute(
            "INSERT INTO stock_assessment VALUES (?, '1234', ?, 'uncertain', 'unknown', NULL, '{}', '')",
            (assessment_id(10), older.isoformat()),
        )
    context = read(path)
    assert context.research.record == saved
    assert context.assessment.reference.assessment_id == assessment_id()
    earlier = read(path, as_of=older)
    assert isinstance(earlier.research, Unreadable)
    assert isinstance(earlier.assessment, Unreadable)


def test_catalog_includes_assessment_only_and_revisits_noncandidate(tmp_path):
    path, runs = tmp_path / "app", tmp_path / "runs"
    document, review = pair_payload(ticker="5678")
    pair = AssessmentStoreService(path, clock=lambda: NOW).publish_reviewed_assessment(
        assessment_id(), document, review
    )
    ResearchStoreService(path, clock=lambda: NOW).save(draft())
    first = research_catalog(path, as_of=AS_OF, known_at=NOW, limit=1)
    second = research_catalog(
        path, as_of=AS_OF, known_at=NOW, after_ticker=first["next_after_ticker"], limit=1
    )
    assert [first["items"][0]["ticker"], second["items"][0]["ticker"]] == ["1234", "5678"]
    assert second["next_after_ticker"] is None
    historical = second["items"][0]
    assert historical["research"]["status"] == "not_found"
    assert historical["assessment"]["reference"]["core_sha256"] == pair.core_sha256
    assert "not_current_readiness" in historical["assessment"]["role"]
    selected = seed_generated_selection(indexed=True, runs=runs, now=NOW, tickers=())
    context = load_generated_selection_context(
        request=selected.request,
        generation_id=selected.inputs.generation.generation_id,
        screening_selection_id=selected.inputs.screening_selection_id,
        research_as_of=NOW.date(),
        known_at=NOW,
        runs_path=runs,
        db_path=path,
        comparison_tickers=("5678",),
    )
    assert "candidate_tickers" not in context
    assert context["saved_company_context"]["5678"]["assessment"] == historical["assessment"]
    assert context["generation_id"] == selected.inputs.generation.generation_id
    with closing(connect_read_only(path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM company_research").fetchone()[0] == 1
    # A partial new Research must not hide an existing Assessment conclusion.
    ResearchStoreService(path, clock=lambda: NOW).save(draft("partial", ticker="5678"))
    context = read(path, "5678")
    assert context.research.status == context.assessment.status == "available"
    assert context.assessment.reference.core_sha256 == pair.core_sha256


@pytest.mark.parametrize("kind", ["research", "assessment"])
def test_revisit_brief_keeps_new_earnings_source_date_in_bounded_noncandidate_context(
    tmp_path, kind
):
    path, runs = tmp_path / "app", tmp_path / "runs"
    # New earnings evidence can be appended to years of retained material.
    # Retrieval/snapshot dates do not replace each source's original date.
    dates = ("2026-06-30", "2026-01-31", "2026-09-30", "2026-10-14", "2026-03-31")
    sources = [
        {
            "source_id": f"retained_{index}",
            "ticker": "1234",
            "source_tier": "primary",
            "ref": f"https://example.test/ir/{index}",
            "retrieved_at": (NOW - timedelta(hours=3)).isoformat(),
            "as_of": day,
            "used_for": "原日付を保った決算比較。再確認済みの意味ではない",
        }
        for index, day in enumerate(dates)
    ]
    if kind == "research":
        raw = draft(evidence=True).model_dump(mode="json")
        raw["document"]["sources"].extend(sources)
        saved = ResearchStoreService(path, clock=lambda: NOW).save(
            ResearchDraft.model_validate(raw)
        )
        reference = saved.reference.model_dump(mode="json")
    else:
        document, review = pair_payload()
        document["input_snapshot"]["sources"].extend(sources)
        update_review_hash(document, review)
        saved = AssessmentStoreService(path, clock=lambda: NOW).publish_reviewed_assessment(
            assessment_id(), document, review
        )
        reference = {
            "assessment_id": saved.assessment_id,
            "core_sha256": saved.core_sha256,
            "review_id": saved.review.review_id,
        }
    original = read(path).model_dump_json()
    catalog = research_catalog(path, as_of=AS_OF, known_at=NOW)
    brief = catalog["items"][0][kind]
    assert brief["source_dates"] == ["2026-06-30", "2026-09-30", "2026-10-14"]
    assert brief["reference"] == reference
    assert "brief_only" in brief["display"]

    selected = seed_generated_selection(indexed=True, runs=runs, now=NOW, tickers=())
    context = load_generated_selection_context(
        request=selected.request,
        generation_id=selected.inputs.generation.generation_id,
        screening_selection_id=selected.inputs.screening_selection_id,
        research_as_of=AS_OF,
        known_at=NOW,
        runs_path=runs,
        db_path=path,
        comparison_tickers=("1234",),
    )
    assert "candidate_tickers" not in context
    assert context["saved_company_context"]["1234"][kind] == brief
    context["saved_company_context"]["1234"][kind]["source_dates"].clear()
    assert read(path).model_dump_json() == original
    assert research_catalog(path, as_of=AS_OF, known_at=NOW - timedelta(seconds=1))["items"] == []


def test_selection_v5_freezes_research_and_signed_assessment_without_rereading_latest(
    tmp_path, monkeypatch
):
    path, runs = tmp_path / "app", tmp_path / "runs"
    r1 = ResearchStoreService(path, clock=lambda: NOW - timedelta(seconds=1)).save(
        draft(evidence=True)
    )
    ResearchStoreService(path, clock=lambda: NOW).save(draft("unselected", ticker="5678"))
    document, review = pair_payload()
    assessments = AssessmentStoreService(path, clock=lambda: NOW)
    pair = assessments.publish_reviewed_assessment(assessment_id(), document, review)
    selected = seed_generated_selection(runs=runs, now=NOW, tickers=("1234",), db=path)
    prepared = prepare_selected_workspace(
        draft=generated_draft_for(selected),
        db_path=path,
        workspace=tmp_path / "workspace",
        runs_path=runs,
        now=NOW,
    )
    operation = OperationService(path).get(prepared.operation_id)
    saved = selection_binding(operation.payload)
    assert isinstance(saved, GeneratedResearchSelectionV5)
    assert set(saved.inputs.saved_company_context) == {"1234"}
    frozen = saved.inputs.saved_company_context["1234"]
    assert frozen.research.record == r1
    assert frozen.assessment.reference.core_sha256 == pair.core_sha256
    assert frozen.assessment.reference.review_id == pair.review.review_id
    before = (tmp_path / "workspace/domain-inputs.yaml").read_bytes()
    digest = selection_sha256(saved)
    latest = ResearchStoreService(path, clock=lambda: NOW + timedelta(seconds=1)).save(
        draft("r2", prior=r1.reference)
    )
    assert read(path, known_at=NOW + timedelta(seconds=2)).research.record == latest
    assert assessments.publish_reviewed_assessment(assessment_id(), document, review) == pair
    runs.unlink()
    monkeypatch.setattr(
        "baibai_engine.investment_judgment.company_research.query.company_context",
        lambda *a, **kw: pytest.fail("resume must not reread current context"),
    )
    resume_selected_workspace(
        operation_id=prepared.operation_id,
        db_path=path,
        workspace=tmp_path / "workspace",
        now=NOW + timedelta(seconds=2),
    )
    assert (tmp_path / "workspace/domain-inputs.yaml").read_bytes() == before
    assert (
        selection_sha256(
            selection_binding(OperationService(path).get(prepared.operation_id).payload)
        )
        == digest
    )
    raw = saved.model_dump(mode="json")
    raw["inputs"]["saved_company_context"].clear()
    with pytest.raises(ValueError, match="exactly cover"):
        parse_selection(raw)


def test_unwritten_store_is_absence_but_missing_current_table_is_not(tmp_path):
    path = tmp_path / "app"
    with closing(sqlite3.connect(path)):
        pass
    assert read(path).research.status == "not_found"
    assert research_catalog(path, as_of=AS_OF, known_at=NOW)["items"] == []
    ResearchStoreService(path, clock=lambda: NOW).save(draft())
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TABLE company_research")
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        read(path)


@pytest.mark.parametrize("change", ["schema_version", "investigated_scope", "source_ref"])
def test_save_revalidates_copied_document_before_advancing_research_chain(tmp_path, change):
    path = tmp_path / "app"
    first = ResearchStoreService(path, clock=lambda: NOW).save(draft(evidence=True))
    proposed = draft("r2", prior=first.reference, evidence=True)
    if change == "source_ref":
        copied_source = proposed.document.sources[0].model_copy(
            update={"ref": "javascript:alert(1)"}
        )
        copied_document = proposed.document.model_copy(update={"sources": (copied_source,)})
    else:
        copied_document = proposed.document.model_copy(
            update={change: 99 if change == "schema_version" else ""}
        )
    invalid = proposed.model_copy(update={"document": copied_document})
    before = path.read_bytes()
    service = ResearchStoreService(path, clock=lambda: NOW + timedelta(seconds=1))
    error = r"HTTP\(S\)" if change == "source_ref" else change
    with pytest.raises(ValueError, match=error):
        service.save(invalid)
    assert path.read_bytes() == before
    assert read(path, known_at=NOW + timedelta(seconds=1)).research.record == first
    saved = service.save(proposed)
    with closing(connect_read_only(path)) as connection:
        assert load_research(connection, "r2") == saved
        assert connection.execute("SELECT COUNT(*) FROM company_research").fetchone()[0] == 2


def test_valid_copied_research_keeps_canonical_content_and_idempotent_retry(tmp_path):
    path = tmp_path / "app"
    service = ResearchStoreService(path, clock=lambda: NOW)
    first = service.save(draft(evidence=True))
    original = draft("r2", prior=first.reference, evidence=True)
    copied = original.model_copy(
        update={
            "document": original.document.model_copy(
                update={"investigated_scope": "追加検索したが新しい根拠は未確認"}
            )
        }
    )
    saved = service.save(copied)
    with closing(connect_read_only(path)) as connection:
        assert load_research(connection, "r2") == saved
    assert saved.document.model_dump(mode="json") == copied.document.model_dump(mode="json")
    before = path.read_bytes()
    assert ResearchStoreService(path, clock=lambda: NOW + timedelta(days=1)).save(copied) == saved
    assert path.read_bytes() == before

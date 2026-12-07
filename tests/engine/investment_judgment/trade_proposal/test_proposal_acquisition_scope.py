"""Independent current requests and shared capital allocation stay distinct."""

import json

from tests.helpers.generated_selection import generated_draft_for, seed_generated_selection
from tests.helpers.proposal import (
    PREPARED,
    PROPOSAL_ID,
    PUBLISHED,
    backend_case,
    read_saved_proposal,
    reviewed_proposal,
)

from baibai_engine.cli.investment_judgment import main
from baibai_engine.investment_judgment.trade_proposal.service import TradeProposalService
from baibai_engine.investment_judgment.workflow.operation.progress import (
    progress_binding,
    selection_binding,
)
from baibai_engine.investment_judgment.workflow.selection import selection_sha256
from baibai_engine.investment_judgment.workflow.workspace.selected_prepare import (
    prepare_selected_workspace,
)
from baibai_engine.portfolio.ledger.store import LedgerStoreService


def test_shared_allocation_remains_unresolved_but_independent_request_can_continue(
    tmp_path, capsys
):
    case = backend_case(tmp_path, tickers=("1234", "5678"))
    ledger = LedgerStoreService(case.app).load()
    shared = case.operations.record_unfinished(
        case.operation.operation_id,
        ticker="5678",
        reason="判断に必要な一次資料の取得失敗。代替原本も未取得。",
        references=("synthetic:required-source-503",),
        acquisition_failed=True,
        now=PREPARED,
    )
    draft = tmp_path / "shared-proposal.yaml"
    assert (
        main(
            [
                "trade-proposal-context",
                "--operation-id",
                shared.operation_id,
                "--proposal-id",
                PROPOSAL_ID,
                "--db",
                str(case.app),
                "--sqlite-path",
                str(case.market),
                "--out",
                str(draft),
            ],
            now=PREPARED,
        )
        == 3
    )
    response = capsys.readouterr()
    assert json.loads(response.out) == {"status": "acquisition_retry_required", "tickers": ["5678"]}
    assert not draft.exists()

    closed = case.operations.complete(
        shared.operation_id,
        acquisition_unresolved=True,
        result="共同の資金配分は未評価。1234の評価は保持。",
        next="5678の一次資料が読めたら比較から再開する。",
        completed_at=PREPARED,
    )
    progress = progress_binding(closed.payload)
    assert progress == progress_binding(shared.payload)
    assert selection_binding(closed.payload) == selection_binding(shared.payload)
    assert progress.proposal_ref is None

    # 今回は別に依頼された1234だけの案件。元案件のscopeを縮めない。
    known_at = PREPARED
    selected = seed_generated_selection(
        db=case.app, runs=case.runs, now=known_at, tickers=("1234",), scope="specified_stocks"
    )
    prepared = prepare_selected_workspace(
        draft=generated_draft_for(selected),
        db_path=case.app,
        workspace=tmp_path / "independent",
        runs_path=case.runs,
        now=known_at,
    )
    case.operation = case.operations.record_assessment(
        prepared.operation_id, case.pair.assessment_id, now=PREPARED
    )
    proposal = reviewed_proposal(case)
    service = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED,
    )
    assert service.check(proposal).valid
    published = service.publish(proposal)
    assert published.research_scope.operation_id != shared.operation_id
    assert published.research_scope.selection_sha256 == selection_sha256(selected)
    assert [(item.ticker, item.action) for item in published.items] == [("1234", "buy")]
    assert read_saved_proposal(proposal_id=published.proposal_id, db_path=case.app) == published
    completed = case.operations.complete(
        case.operation.operation_id,
        proposal_id=published.proposal_id,
        result="独立依頼の1234だけを提案。",
        next="共同の比較は5678の資料取得後に見直す。",
        completed_at=PUBLISHED,
    )
    assert completed.status == "completed"
    assert case.operations.get(closed.operation_id) == closed
    assert LedgerStoreService(case.app).load() == ledger

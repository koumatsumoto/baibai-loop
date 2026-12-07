"""現在の提案で、実保有と元提案の明示的な約定参照を区別する。"""

import sqlite3
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

import pytest
from tests.helpers.assessment_v1 import assessment_id, pair_payload
from tests.helpers.generated_selection import seed_generated_selection
from tests.helpers.proposal import (
    PROPOSAL_ID,
    PUBLISHED,
    authored_defer_fixture,
    backend_case,
    bind_review,
    read_saved_proposal,
    reviewed_proposal,
)
from tests.helpers.serving import read_latest_proposal

from baibai_engine.investment_judgment.stock_assessment.store import AssessmentStoreService
from baibai_engine.investment_judgment.trade_proposal import inputs as input_reader
from baibai_engine.investment_judgment.trade_proposal.contracts import proposal_draft_sha256
from baibai_engine.investment_judgment.trade_proposal.query import load_proposal_with_assessments
from baibai_engine.investment_judgment.trade_proposal.record_contracts import (
    ProposalCorrectionDraft,
    ProposalReference,
)
from baibai_engine.investment_judgment.trade_proposal.records import ProposalRecordService
from baibai_engine.investment_judgment.trade_proposal.service import TradeProposalService
from baibai_engine.investment_judgment.workflow.operation.models import OperationPayload
from baibai_engine.investment_judgment.workflow.operation.service import OperationService
from baibai_engine.portfolio.ledger.events import ExecutionEvent, ReservationEvent
from baibai_engine.portfolio.ledger.store import LedgerStoreService

START = PUBLISHED + timedelta(minutes=20)
RECEIPT = PUBLISHED + timedelta(hours=1)
NOW = PUBLISHED + timedelta(hours=2)
B = "investment-proposal-00000000-0000-4000-8000-000000000004"


def _ref(proposal):
    return ProposalReference(
        proposal_id=proposal.proposal_id, draft_sha256=proposal_draft_sha256(proposal)
    )


def _setup(tmp_path, *, scope="review_positions", linked="erroneous", before_proposal=False):
    case = backend_case(tmp_path)
    a = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED,
    ).publish(reviewed_proposal(case))
    b = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED + timedelta(minutes=1),
    ).publish(reviewed_proposal(case, proposal_id=B))
    case.operations.complete(
        case.operation.operation_id,
        proposal_id=b.proposal_id,
        result="合成の初回提案を保存",
        next="報告された保有の再検討は別Operation",
        completed_at=PUBLISHED + timedelta(minutes=2),
    )
    reference = {"erroneous": b.proposal_id, "replacement": a.proposal_id, "unlinked": None}[linked]
    store = LedgerStoreService(case.app)
    ledger, head = store.load_with_head()
    bought_at = PUBLISHED + (timedelta(seconds=20) if before_proposal else timedelta(minutes=4))
    reservation = ReservationEvent.model_validate(
        dict(
            type="reservation",
            event_id="synthetic-order",
            reservation_id="synthetic-reservation",
            order_id="synthetic-broker-order",
            occurred_at=bought_at - timedelta(minutes=1),
            ticker="1234",
            side="buy",
            sector="情報・通信業",
            common_factors=["domestic-demand"],
            decision_reference=reference,
            quantity=100,
            price_guard_yen="1000",
            expires_at=NOW,
        )
    )
    execution = ExecutionEvent.model_validate(
        dict(
            type="execution",
            event_id="synthetic-fill",
            execution_id="synthetic-broker-fill",
            occurred_at=bought_at,
            ticker="1234",
            side="buy",
            reservation_id=reservation.reservation_id,
            decision_reference=reference,
            quantity=100,
            price_yen="1000",
        )
    )
    store.apply_document(
        expected_head=head,
        expected_document=ledger,
        replacement=ledger.model_copy(
            update={
                "events": (*ledger.events, reservation, execution),
                "as_of": PUBLISHED + timedelta(minutes=5),
            }
        ),
    )
    selected = seed_generated_selection(
        db=case.app,
        runs=case.runs,
        now=START,
        tickers=("1234",) if scope == "review_positions" else ("5678",),
        scope=scope,
    )
    operations = OperationService(case.app, runs_path=case.runs)
    operation = operations.start(
        session_kind="position-review" if scope == "review_positions" else "capital-allocation",
        as_of=selected.research_as_of,
        started_at=START,
        ticker="1234" if scope == "review_positions" else None,
        payload=OperationPayload(
            checkpoint="research", artifacts=(selected.model_dump(mode="json"),)
        ),
    )
    if scope == "review_positions":
        operations.record_assessment(operation.operation_id, case.pair.assessment_id, now=START)
    else:
        operations.record_unfinished(
            operation.operation_id,
            ticker="5678",
            reason="合成の未調査",
            references=("synthetic",),
            now=START,
        )
    return SimpleNamespace(case=case, a=a, b=b, operation=operation, store=store)


def _context(fixture, *, now=NOW):
    return input_reader.build_proposal_context(
        proposal_id=PROPOSAL_ID,
        operation_id=fixture.operation.operation_id,
        db_path=fixture.case.app,
        listing_reader=fixture.case.listing_reader,
        sqlite_path=fixture.case.market,
        now=now,
    )


def _correct(fixture):
    return ProposalRecordService(fixture.case.app, clock=lambda: RECEIPT).correct(
        ProposalCorrectionDraft(
            correction_id="synthetic-correction",
            erroneous_ref=_ref(fixture.b),
            replacement_ref=_ref(fixture.a),
            reason="合成：提案全体の誤記録を訂正。実施報告や各仮説の採否は変更しない。",
        ),
        expected_latest_ref=_ref(fixture.b),
    )


def test_current_position_does_not_read_an_old_proposal_correction(tmp_path):
    f = _setup(tmp_path)
    before = _context(f)
    correction = _correct(f)
    with closing(sqlite3.connect(f.case.app)) as connection, connection:
        connection.execute("DROP TRIGGER proposal_correction_no_update")
        connection.execute(
            "UPDATE proposal_correction SET payload='{}' WHERE correction_id=?",
            (correction.correction_id,),
        )
    snapshot = f.case.app.read_bytes()
    context = _context(f)
    assert "reported_buy_proposal_records" not in context.payload()
    assert context.inputs.positions == before.inputs.positions
    assert context.inputs.positions[0].quantity == 100
    assert context.inputs.positions[0].original_assessment_ref == f.b.items[0].assessment_ref
    assert read_saved_proposal(proposal_id=f.b.proposal_id, db_path=f.case.app) == f.b
    retry = TradeProposalService(
        f.case.app,
        listing_reader=f.case.listing_reader,
        sqlite_path=f.case.market,
        clock=lambda: NOW,
    ).publish(f.b)
    assert retry == f.b
    assert f.case.app.read_bytes() == snapshot


def test_reported_reference_survives_when_the_proposal_was_not_known_at_the_buy(tmp_path):
    f = _setup(tmp_path, before_proposal=True)
    _correct(f)
    context = _context(f)
    [position] = context.inputs.positions
    assert position.original_assessment_ref is None
    assert "提案公開は買付より後" in position.original_reason_unavailable_reason
    assert "reported_buy_proposal_records" not in context.payload()


@pytest.mark.parametrize("scope", ["specified_stocks", "review_positions"])
def test_no_legacy_buy_report_is_needed_for_current_proposal(tmp_path, scope):
    f = _setup(tmp_path, scope=scope)
    prior = _context(f)
    ledger = f.store.load_with_head()
    with closing(sqlite3.connect(f.case.app)) as connection, connection:
        connection.execute("DROP TRIGGER investment_proposal_immutable")
        connection.execute(
            "UPDATE investment_proposal SET payload=json_set(payload,'$.schema_version',2)"
            " WHERE proposal_id=?",
            (f.b.proposal_id,),
        )
    before = f.case.app.read_bytes()
    args = {
        "proposal_id": "investment-proposal-00000000-0000-4000-8000-000000000006",
        "operation_id": f.operation.operation_id,
        "db_path": f.case.app,
        "listing_reader": f.case.listing_reader,
        "sqlite_path": f.case.market,
        "now": NOW,
    }
    context = input_reader.build_proposal_context(**args)
    [position] = context.inputs.positions
    assert position.quantity == prior.inputs.positions[0].quantity == 100
    assert position.cost_yen == prior.inputs.positions[0].cost_yen
    assert position.original_assessment_ref is None
    assert "保存された元提案を読み取れません" in position.original_reason_unavailable_reason
    assert "reported_buy_proposal_records" not in context.payload()
    assert context.inputs.quotes == prior.inputs.quotes
    assert f.case.app.read_bytes() == before
    raw = authored_defer_fixture(**args)
    review = bind_review(raw, {f.case.pair.assessment_id: f.case.pair.document}, reviewed_at=NOW)
    published = TradeProposalService(
        f.case.app,
        listing_reader=f.case.listing_reader,
        sqlite_path=f.case.market,
        clock=lambda: NOW,
    ).publish(review)
    assert published.items[0].ticker == context.research_scope.targets[0].ticker
    assert f.store.load_with_head() == ledger
    assert read_saved_proposal(proposal_id=published.proposal_id, db_path=f.case.app) == published


@pytest.mark.parametrize("reassessed", [False, True], ids=["unchanged", "updated"])
def test_holding_proposal_reads_each_distinct_reviewed_assessment_once(tmp_path, reassessed):
    f = _setup(tmp_path)
    pair = f.case.pair
    if reassessed:
        document, review = pair_payload(review_number=59)
        pair = AssessmentStoreService(f.case.app, clock=lambda: START).publish_reviewed_assessment(
            assessment_id(59), document, review, supersedes_id=f.case.pair.assessment_id
        )
        OperationService(f.case.app, runs_path=f.case.runs).record_assessment(
            f.operation.operation_id, pair.assessment_id, now=START
        )
    raw = authored_defer_fixture(
        db_path=f.case.app,
        proposal_id="investment-proposal-00000000-0000-4000-8000-000000000022",
        operation_id=f.operation.operation_id,
        listing_reader=f.case.listing_reader,
        sqlite_path=f.case.market,
        now=NOW,
    )
    signed = bind_review(raw, {pair.assessment_id: pair.document}, reviewed_at=NOW)
    published = TradeProposalService(
        f.case.app,
        listing_reader=f.case.listing_reader,
        sqlite_path=f.case.market,
        clock=lambda: NOW,
    ).publish(signed)
    expected = {pair.assessment_id, f.case.pair.assessment_id}
    assert published.items[0].assessment_ref.assessment_id == pair.assessment_id
    assert (
        published.inputs.positions[0].original_assessment_ref.assessment_id
        == f.case.pair.assessment_id
    )
    queries = []
    with closing(sqlite3.connect(f.case.app)) as connection:
        connection.set_trace_callback(queries.append)
        proposal, pairs = load_proposal_with_assessments(connection, published.proposal_id)
    assert proposal == published
    assert pairs.keys() == expected
    assert sum("FROM stock_assessment a " in query for query in queries) == len(expected)


def test_current_no_action_survives_archived_unrelated_purchase_assessment(tmp_path):
    f = _setup(tmp_path, scope="specified_stocks")
    doc, review = pair_payload(ticker="5678", review_number=59)
    pair = AssessmentStoreService(f.case.app, clock=lambda: START).publish_reviewed_assessment(
        assessment_id(59), doc, review
    )
    ops = OperationService(f.case.app, runs_path=f.case.runs)
    ops.record_assessment(f.operation.operation_id, pair.assessment_id, now=START)
    nextid = "investment-proposal-00000000-0000-4000-8000-000000000022"
    draft = authored_defer_fixture(
        db_path=f.case.app,
        proposal_id=nextid,
        operation_id=f.operation.operation_id,
        listing_reader=f.case.listing_reader,
        sqlite_path=f.case.market,
        now=NOW,
    )
    item = draft["items"][0]
    item.update(action="no_action", rationale="同じ元手を維持する。注文しない。")
    del item["blockers"], item["resume_conditions"]
    draft.update(
        headline="現在の5678", comparison="同額現金で待機。", forgone="現時点の機会を逃し得る。"
    )
    signed = bind_review(draft, {pair.assessment_id: pair.document}, reviewed_at=NOW)
    current = TradeProposalService(
        f.case.app,
        listing_reader=f.case.listing_reader,
        sqlite_path=f.case.market,
        clock=lambda: NOW,
    ).publish(signed)
    assert current.inputs.positions[0].ticker == "1234"
    assert current.items[0].ticker == "5678"
    assert (
        current.inputs.positions[0].original_assessment_ref.assessment_id
        == f.case.pair.assessment_id
    )
    assert read_latest_proposal(f.case.app, generated_at=NOW).status == "ready"

    with closing(sqlite3.connect(f.case.app)) as db, db:
        db.execute("DROP TRIGGER stock_assessment_immutable")
        db.execute(
            "UPDATE stock_assessment SET payload='{}' WHERE assessment_id=?",
            (f.case.pair.assessment_id,),
        )
    latest = read_latest_proposal(f.case.app, generated_at=NOW)
    assert latest.status == "ready"
    assert latest.proposal.proposal_id == nextid
    # Unlike the former purchase rationale for 1234, the exact current case is essential.
    with closing(sqlite3.connect(f.case.app)) as db, db:
        db.execute(
            "UPDATE stock_assessment SET payload='{}' WHERE assessment_id=?", (pair.assessment_id,)
        )
    assert read_latest_proposal(f.case.app, generated_at=NOW).status == "unavailable"

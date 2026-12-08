from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from tests.helpers.proposal import (
    PREPARED,
    PROPOSAL_ID,
    PUBLISHED,
    authored_defer_fixture,
    backend_case,
    bind_review,
    read_saved_proposal,
    reviewed_proposal,
    write_jp_proposal_listing,
)

from baibai_engine.investment_judgment.trade_proposal import inputs as input_reader
from baibai_engine.investment_judgment.trade_proposal.contracts import ProposalError
from baibai_engine.investment_judgment.trade_proposal.fingerprint import proposal_inputs_fingerprint
from baibai_engine.investment_judgment.trade_proposal.inputs import (
    build_proposal_context,
    collect_proposal_inputs,
)
from baibai_engine.investment_judgment.trade_proposal.record_contracts import (
    HumanProposalReportDraft,
    ProposalReference,
)
from baibai_engine.investment_judgment.trade_proposal.records import ProposalRecordService
from baibai_engine.investment_judgment.trade_proposal.scaffold import scaffold_proposal
from baibai_engine.investment_judgment.trade_proposal.service import TradeProposalService
from baibai_engine.storage.sqlite.application.read import connect_read_only


def _collect(case, *, now=PREPARED, proposal_id=PROPOSAL_ID, tickers=("1234",), queries=None):
    with closing(connect_read_only(case.app)) as connection, connection:
        if queries is not None:
            connection.set_trace_callback(queries.append)
        connection.execute("BEGIN")
        return collect_proposal_inputs(
            connection,
            tickers=tickers,
            proposal_id=proposal_id,
            now=now,
            current_listing=case.listing_reader(),
            sqlite_path=case.market,
            budget_min_yen=200000,
            budget_max_yen=300000,
        )


def test_collect_preserves_meta_cutoff_and_stable_daily_label(tmp_path):
    case = backend_case(tmp_path)
    first = _collect(case)
    second = _collect(case, now=PUBLISHED)
    assert first.checked_at != second.checked_at
    assert first.ledger_as_of == second.ledger_as_of == case.ledger.as_of
    assert first.ledger_head == second.ledger_head == 1
    assert first.quotes[0].price_as_of == second.quotes[0].price_as_of == PREPARED.date()
    assert "observed_at" not in first.quotes[0].model_dump()
    assert proposal_inputs_fingerprint(first) == proposal_inputs_fingerprint(second)
    context = build_proposal_context(
        proposal_id=PROPOSAL_ID,
        operation_id=case.operation.operation_id,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PREPARED,
    )
    assert context.proposal_id == PROPOSAL_ID
    assert context.next_order_session.isoformat() == "2026-10-15"
    actual = context.calculations["1234"]["buy_at_actual_quote"]
    conditional = context.calculations["1234"]["calculation_at_maximum_price"]
    assert actual["current_price_above_maximum"] is True
    assert conditional["hard_blockers"] == []
    assert actual["capital_comparison"] is None
    assert conditional["capital_comparison"]["quantity_basis"] == "quantity_ceiling"
    assert Decimal(conditional["capital_comparison"]["notional_yen"]) == 300000
    assert Decimal(conditional["capital_comparison"]["base"]["profit_loss_yen"]) == 30000
    assert context.calculations["1234"]["maximum_common_grid_price_yen"] == "1000"


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"C": 800}, None),
        ({"C": 1160}, None),
        ({"C": 1160, "L": None}, None),
        ({"C": 1050, "O": None, "H": None}, 1050),
        ({"O": None, "H": None, "L": None, "Vo": None}, 1100),
        ({"Vo": -5}, 1100),
    ],
)
def test_proposal_quote_requires_coherence_with_observed_raw_daily_range(tmp_path, entry, expected):
    from tests.helpers.price_native import project_price_records

    case = backend_case(tmp_path)
    today = {
        "Code": "12340",
        "Date": "2026-10-14",
        "O": 1100,
        "H": 1150,
        "L": 1050,
        "C": 1100,
        "Vo": 2000,
        "Va": 2222222,
        "AdjFactor": 1,
        "AdjC": 180,
    }
    project_price_records(
        case.market,
        [{**today, "Date": "2026-10-13"}, {**today, **entry}],
    )
    context = build_proposal_context(
        proposal_id=PROPOSAL_ID,
        operation_id=case.operation.operation_id,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PREPARED,
    )
    calculation = context.calculations["1234"]
    if expected is None:
        assert context.inputs.quotes == ()  # No previous-date quote or vendor AdjC substitute.
        assert calculation["current_quote_projection"] is None
        assert "buy_at_actual_quote" not in calculation
    else:
        (quote,) = context.inputs.quotes
        assert (quote.price_yen, quote.price_as_of, quote.price_basis) == (
            Decimal(expected),
            PREPARED.date(),
            "last_close_unadjusted",
        )
        assert calculation["buy_at_actual_quote"]["current_price_above_maximum"] is True


def test_collect_uses_one_quote_read_for_holdings_and_candidates(tmp_path):
    from tests.helpers.screening_sqlite import seed_daily_bars

    from baibai_engine.storage.sqlite.source_cache.read import connect_read_only as connect_market

    case = backend_case(tmp_path, holding=True)
    seed_daily_bars(
        case.market,
        [
            ("2345", "2026-10-14", 2000.0, 1.0),
            ("3456", "2026-10-13", 3000.0, 1.0),
            ("3456", "2026-10-14", None, 1.0),
            ("4567", "2026-10-13", 4000.0, 1.0),
            ("2345", "2026-10-15", 9800.0, 1.0),
        ],
    )
    statements: list[str] = []
    with (
        closing(connect_read_only(case.app)) as application,
        closing(connect_market(case.market)) as market,
    ):
        application.execute("BEGIN")
        market.execute("BEGIN")
        market.set_trace_callback(statements.append)
        inputs = collect_proposal_inputs(
            application,
            tickers=("4567", "3456", "2345", "1234", "2345"),
            proposal_id=PROPOSAL_ID,
            now=PREPARED,
            current_listing=case.listing_reader(),
            sqlite_path=case.market,
            budget_min_yen=200000,
            budget_max_yen=300000,
            market_connection=market,
        )
        assert application.in_transaction
        assert market.in_transaction

    assert [(quote.ticker, quote.price_yen, quote.price_as_of) for quote in inputs.quotes] == [
        ("1234", Decimal(1100), PREPARED.date()),
        ("2345", Decimal(2000), PREPARED.date()),
    ]
    assert inputs.positions[0].quantity_basis_confirmed
    assert inputs.total_capital_yen == Decimal(320000)
    assert statements.count("PRAGMA user_version") == 1
    assert sum("SELECT MAX(traded_at)" in statement for statement in statements) == 1
    assert (
        sum(
            statement.startswith("SELECT ticker, close,") and "FROM jquants_daily_bars" in statement
            for statement in statements
        )
        == 1
    )


def test_null_sell_reference_all_active_and_no_unexecuted_sell_proceeds(tmp_path):
    case = backend_case(tmp_path, holding=True, active_sell=True)
    inputs = _collect(case)
    assert len(inputs.active_reservations) == 1
    assert inputs.active_reservations[0].decision_reference is None
    assert inputs.active_reservations[0].reserved_yen == 0
    assert inputs.available_cash_yen == Decimal(210000)
    assert inputs.total_capital_yen == Decimal(320000)
    assert inputs.positions[0].original_assessment_ref is None
    assert "現在評価では補完しない" in inputs.positions[0].original_reason_unavailable_reason
    proposal = reviewed_proposal(case, action="hold")
    assert (
        TradeProposalService(
            case.app,
            listing_reader=case.listing_reader,
            sqlite_path=case.market,
            clock=lambda: PUBLISHED,
        )
        .publish(proposal)
        .items[0]
        .action
        == "hold"
    )


def test_stale_quote_keeps_confirmed_quantity_but_cannot_value_capital(tmp_path):
    case = backend_case(tmp_path, holding=True)
    inputs = _collect(case, now=PREPARED + timedelta(days=30))
    assert inputs.quotes[0].price_as_of == PREPARED.date()
    assert inputs.positions[0].quantity_basis_confirmed
    assert inputs.total_capital_yen is None


def test_missing_quote_keeps_quantity_cost_and_unknown_nav(tmp_path):
    case = backend_case(tmp_path, holding=True, broken=True)
    with closing(sqlite3.connect(case.market)) as connection, connection:
        connection.execute("UPDATE jquants_daily_bars SET close=NULL")
    inputs = _collect(case)
    assert inputs.quotes == ()
    assert inputs.positions[0].quantity == 100
    assert inputs.positions[0].cost_yen == Decimal(90000)
    assert not inputs.positions[0].quantity_basis_confirmed
    assert inputs.total_capital_yen is None
    proposal = reviewed_proposal(case, action="sell")
    assert proposal.items[0].terms is None
    assert (
        TradeProposalService(
            case.app,
            listing_reader=case.listing_reader,
            sqlite_path=case.market,
            clock=lambda: PUBLISHED,
        )
        .publish(proposal)
        .items[0]
        .action
        == "sell"
    )


def test_hold_case_intact_can_use_old_valuation_without_same_day_return_claim(tmp_path):
    case = backend_case(tmp_path, holding=True, assessment_as_of="2026-10-13")
    raw = reviewed_proposal(case, action="hold").payload()
    raw["items"][0]["return_calculation_unavailable_reason"] = (
        "旧日起点のため当日収益が十分とは主張しない。"
    )
    proposal = bind_review(raw, {case.pair.assessment_id: case.pair.document})
    assert (
        TradeProposalService(
            case.app,
            listing_reader=case.listing_reader,
            sqlite_path=case.market,
            clock=lambda: PUBLISHED,
        )
        .publish(proposal)
        .items[0]
        .holding_basis
        == "investment_case_intact"
    )


@pytest.mark.parametrize(
    ("assessment_as_of", "valuation_unresolved", "blocker_code"),
    [
        ("2026-10-13", False, "valuation_basis_requires_refresh"),
        ("2026-10-14", True, "valuation_unresolved"),
    ],
)
def test_intact_hold_with_sufficient_reward_still_requires_current_resolved_arithmetic(
    tmp_path, assessment_as_of, valuation_unresolved, blocker_code
):
    case = backend_case(
        tmp_path,
        holding=True,
        assessment_as_of=assessment_as_of,
        valuation_unresolved=valuation_unresolved,
    )
    raw = reviewed_proposal(case, action="hold").payload()
    raw["items"][0]["remaining_reward"] = {
        "status": "sufficient",
        "reason": "合成の残存見返りは十分と判断した。",
    }
    proposal = bind_review(raw, {case.pair.assessment_id: case.pair.document})
    service = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED,
    )
    validation = service.check(proposal)
    assert not validation.valid
    assert blocker_code in {reason.code for reason in validation.blockers}
    before = case.app.read_bytes()
    with pytest.raises(ProposalError, match="同日起点 valuation と現在算術が必要"):
        service.publish(proposal)
    assert case.app.read_bytes() == before


@pytest.mark.parametrize("holding_basis", ["investment_case_intact", "sufficient_remaining_reward"])
def test_same_day_sufficient_reward_is_verified_for_each_hold_basis(tmp_path, holding_basis):
    case = backend_case(tmp_path, holding=True)
    raw = reviewed_proposal(case, action="hold").payload()
    raw["items"][0]["holding_basis"] = holding_basis
    raw["items"][0]["remaining_reward"] = {
        "status": "sufficient",
        "reason": "同日起点の価値と現在quoteから残存見返りを確認した。",
    }
    proposal = bind_review(raw, {case.pair.assessment_id: case.pair.document})
    service = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED,
    )
    assert service.check(proposal).valid
    assert service.publish(proposal).items[0].holding_basis == holding_basis


def test_inputs_accept_ledger_at_its_cutoff_but_not_before_it(tmp_path):
    case = backend_case(tmp_path)
    assert _collect(case, now=case.ledger.as_of).available_cash_yen == 300000
    with pytest.raises(ProposalError, match="ledger contains facts after"):
        _collect(case, now=case.ledger.as_of - timedelta(microseconds=1))


def test_expired_active_sell_reservation_is_retained(tmp_path):
    case = backend_case(tmp_path, holding=True, active_sell=True)
    inputs = _collect(case, now=PUBLISHED + timedelta(days=2))
    assert len(inputs.active_reservations) == 1
    assert inputs.active_reservations[0].decision_reference is None
    assert inputs.available_cash_yen == Decimal(210000)


@pytest.mark.parametrize("holding", [False, True])
def test_scaffold_keeps_signal_integration_as_authoring_not_a_price_gate(tmp_path, holding):
    case = backend_case(tmp_path, holding=holding)
    context = build_proposal_context(
        operation_id=case.operation.operation_id,
        proposal_id=PROPOSAL_ID,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PREPARED,
    )
    raw = scaffold_proposal(context)
    assert raw["items"] == [
        {
            "ticker": "1234",
            "action": None,
            "rationale": None,
            "review_conditions": [],
            "assessment_ref": context.research_scope.outcomes[0].assessment_ref.model_dump(
                mode="json"
            ),
        }
    ]
    assert raw["review"] is None
    assert all(raw[key] is None for key in ("headline", "comparison", "forgone"))


@pytest.mark.parametrize("with_report", [False, True])
def test_current_authoring_does_not_load_or_repeat_a_prior_buy(tmp_path, monkeypatch, with_report):
    case = backend_case(tmp_path)
    saved = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED,
    ).publish(reviewed_proposal(case))
    reported = PUBLISHED + timedelta(seconds=1)
    if with_report:
        ProposalRecordService(case.app, clock=lambda: reported).report(
            HumanProposalReportDraft(
                report_id="synthetic-prior-report",
                proposal_ref=ProposalReference(
                    proposal_id=saved.proposal_id, draft_sha256=saved.review.draft_sha256
                ),
                outcome="not_purchased",
                statement="合成の本人による前回のみの説明。",
                reported_at=reported,
            )
        )
    read_tables = set()

    def tracked(path):
        connection = connect_read_only(path)

        def remember(action, table, _column, _db, _trigger):
            if action == sqlite3.SQLITE_READ:
                read_tables.add(table)
            return sqlite3.SQLITE_OK

        connection.set_authorizer(remember)
        return connection

    monkeypatch.setattr(input_reader, "connect_read_only", tracked)
    context = build_proposal_context(
        operation_id=case.operation.operation_id,
        proposal_id="investment-proposal-00000000-0000-4000-8000-000000000004",
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PUBLISHED + timedelta(minutes=1),
    )
    assert not read_tables.intersection(
        {"investment_proposal", "investment_proposal_item", "proposal_human_report"}
    )
    payload = context.payload()
    assert "previous_buy_context" not in payload
    assert "reported_buy_proposal_records" not in payload
    assert "合成の本人による前回のみの説明。" not in str(payload)
    draft = scaffold_proposal(context)
    assert draft["items"][0]["action"] is None
    assert draft["items"][0]["review_conditions"] == []
    assert "terms" not in draft["items"][0]
    assert "合成の本人による前回のみの説明。" not in str(draft)


def test_partial_buy_uses_saved_hope_ceiling_cash_and_never_creates_binding(tmp_path):
    case = backend_case(tmp_path, cash_yen=95000)
    case.listing_path.unlink()
    raw = authored_defer_fixture(
        operation_id=case.operation.operation_id,
        proposal_id=PROPOSAL_ID,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PREPARED,
    )
    item = raw["items"][0]
    item.pop("blockers")
    item.pop("resume_conditions")
    item.update(
        action="buy",
        timing="wait_limit",
        terms=None,
        proposed_limit_yen="900",
        terms_unavailable_reasons=[
            {
                "code": "security_classification_unavailable",
                "message": "分類未確認のため具体条件は未確定。",
            }
        ],
    )
    proposal = bind_review(raw, {case.pair.assessment_id: case.pair.document})
    service = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED,
    )
    assert service.check(proposal).valid
    assert service.publish(proposal).items[0].proposed_limit_yen == Decimal(900)
    with closing(sqlite3.connect(case.app)) as connection, connection:
        assert (
            connection.execute("SELECT count(*) FROM position_decision_reference").fetchone()[0]
            == 0
        )
    raw["proposal_id"] = "investment-proposal-00000000-0000-4000-8000-000000000009"
    raw["items"][0]["proposed_limit_yen"] = "1000"
    too_expensive = bind_review(raw, {case.pair.assessment_id: case.pair.document})
    assert not service.check(too_expensive).valid


@pytest.mark.parametrize(
    ("reservation_at", "execution_at", "occurred_on", "unavailable_reason"),
    [
        ("2026-10-15T09:00:00+09:00", "2026-10-15T09:01:00+09:00", None, None),
        ("2026-10-14T09:00:00+09:00", "2026-10-14T09:01:00+09:00", None, "評価公開は買付より後"),
        ("2026-10-14T16:09:00+09:00", "2026-10-14T16:10:00+09:00", None, "提案公開は買付より後"),
        ("2026-10-14T16:19:00+09:00", "2026-10-14T07:20:00Z", None, None),
        ("2026-10-14T09:00:00+09:00", "2026-10-14T09:01:00+09:00", "2026-10-14", None),
        ("2026-10-15T09:00:00+09:00", "2026-10-15T09:01:00+09:00", "2026-10-15", None),
        (
            "2026-10-13T09:00:00+09:00",
            "2026-10-13T09:01:00+09:00",
            "2026-10-13",
            "評価公開は買付より後",
        ),
    ],
)
def test_original_reason_respects_reported_buy_time_precision(
    tmp_path, reservation_at, execution_at, occurred_on, unavailable_reason
):
    # The earlier-day negative case needs cash to exist before its reported fill.
    case = backend_case(tmp_path, opening_at="2026-10-13T09:00:00+09:00")
    proposal = reviewed_proposal(case)
    proposal = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED,
    ).publish(proposal)
    from baibai_engine.portfolio.ledger.events import ExecutionEvent, ReservationEvent
    from baibai_engine.portfolio.ledger.store import LedgerStoreService

    store = LedgerStoreService(case.app)
    ledger, head = store.load_with_head()
    reservation = ReservationEvent.model_validate(
        {
            "type": "reservation",
            "event_id": "next-real-order",
            "reservation_id": "next-real-reservation",
            "order_id": "next-broker-order",
            "occurred_at": reservation_at,
            "ticker": "1234",
            "side": "buy",
            "sector": "情報・通信業",
            "common_factors": ["domestic-demand"],
            "decision_reference": proposal.proposal_id,
            "quantity": 200,
            "price_guard_yen": "1000",
            "expires_at": "2026-10-15T15:30:00+09:00",
        }
    )
    execution = ExecutionEvent.model_validate(
        {
            "type": "execution",
            "event_id": "next-real-fill",
            "execution_id": "next-broker-fill",
            "occurred_at": execution_at,
            "occurred_on": occurred_on,
            "ticker": "1234",
            "side": "buy",
            "reservation_id": reservation.reservation_id,
            "decision_reference": proposal.proposal_id,
            "quantity": 100,
            "price_yen": "1000",
        }
    )
    replacement = ledger.model_copy(
        update={
            "events": (*ledger.events, reservation, execution),
            "as_of": PUBLISHED + timedelta(days=1),
        }
    )
    store.apply_document(expected_head=head, expected_document=ledger, replacement=replacement)
    from tests.helpers.screening_sqlite import seed_daily_bars

    seed_daily_bars(case.market, [("1234", "2026-10-15", 900.0, 1.0)])
    queries = []
    inputs = _collect(case, now=PUBLISHED + timedelta(days=1), queries=queries)
    # 元評価の公開時刻は同じreadで検証済み。時刻だけを再照会しない。
    assert sum("FROM stock_assessment " in query for query in queries) == 1
    assert inputs.prior_buy_execution_references == (execution.execution_id,)
    if unavailable_reason is not None:
        assert inputs.positions[0].original_assessment_ref is None
        assert unavailable_reason in inputs.positions[0].original_reason_unavailable_reason
    else:
        assert inputs.positions[0].original_assessment_ref == proposal.items[0].assessment_ref
        assert inputs.positions[0].original_reason_unavailable_reason is None
    assert (
        _collect(
            case, now=PUBLISHED + timedelta(days=1), proposal_id="other-new-identity"
        ).prior_buy_execution_references
        == ()
    )
    assert read_saved_proposal(proposal_id=proposal.proposal_id, db_path=case.app) == proposal
    context = build_proposal_context(
        operation_id=case.operation.operation_id,
        proposal_id=proposal.proposal_id,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PUBLISHED + timedelta(days=1),
    )
    assert context.inputs.prior_buy_execution_references == (execution.execution_id,)
    assert context.inputs.positions[0].quantity == 100
    [active] = context.inputs.active_reservations
    assert active.decision_reference == proposal.proposal_id
    assert active.reserved_yen == 100000
    at_quote = context.calculations["1234"]["buy_at_actual_quote"]
    assert "active_reservation_exists" in {reason["code"] for reason in at_quote["hard_blockers"]}


@pytest.mark.parametrize(("kind", "unchanged"), [("3", True), ("1", False)])
def test_holding_quantity_uses_share_units_not_the_price_adjustment(tmp_path, kind, unchanged):
    from baibai_engine.portfolio.holdings.valuation import current_portfolio

    case = backend_case(tmp_path, holding=True)
    with closing(sqlite3.connect(case.market)) as connection, connection:
        connection.executemany(
            "INSERT INTO jquants_daily_bars "
            "(ticker, traded_at, close, adjustment_factor, ex_right_type) VALUES (?, ?, ?, ?, ?)",
            [
                ("1234", "2026-10-15", 1000.0, 0.8, kind),
                ("1234", "2026-10-16", 1000.0, 1.0, None),
            ],
        )
    now = PUBLISHED + timedelta(days=2)
    inputs = _collect(case, now=now)
    assert inputs.positions[0].quantity == 100
    assert inputs.positions[0].cost_yen == Decimal(90000)
    assert inputs.positions[0].quantity_basis_confirmed is unchanged
    assert inputs.total_capital_yen == (Decimal(310000) if unchanged else None)
    portfolio = current_portfolio(case.ledger, sqlite_path=case.market, now=now)
    assert portfolio.holdings[0].quantity == 100
    assert portfolio.holdings[0].market_value_yen == (100000 if unchanged else None)


@pytest.mark.parametrize(("product_category", "expected_common"), [("011", True), ("014", False)])
def test_classification_uses_native_product_not_sector(tmp_path, product_category, expected_common):
    case = backend_case(tmp_path)
    write_jp_proposal_listing(case.listing_path, product_category=product_category, sector="新業種")
    with closing(sqlite3.connect(case.market)) as connection:
        assert not connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='jquants_master_snapshots'"
        ).fetchone()
    classification = next(
        row for row in _collect(case).security_classification if row.ticker == "1234"
    )
    assert classification.model_dump(mode="json") == {
        "ticker": "1234",
        "market_segment": "Prime",
        "is_common_stock": expected_common,
        "snapshot_date": "2026-10-14",
    }
    context = build_proposal_context(
        proposal_id=PROPOSAL_ID,
        operation_id=case.operation.operation_id,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PREPARED,
    )
    row = context.calculations["1234"]
    assert row["maximum_common_grid_price_yen"] == ("1000" if expected_common else None)
    if not expected_common:
        _assert_buy_context_keeps_price_math_without_terms(
            row, "security_classification_unavailable"
        )


def _assert_buy_context_keeps_price_math_without_terms(row, code):
    assert row["current_quote_projection"]["price_yen"] == 1100
    assert row["maximum_common_grid_price_yen"] is None
    for key in ("buy_at_actual_quote", "calculation_at_maximum_price"):
        result = row[key]
        assert Decimal(result["maximum_price_yen"]) == 1000
        assert result["limit_price_projection"] is not None
        assert code in {reason["code"] for reason in result["hard_blockers"]}
        assert result["quantity"] == 0
        assert result["maximum_quantity"] is None
        assert result["capital_comparison"] is None


def test_unknown_order_session_keeps_per_share_arithmetic_in_authoring(tmp_path):
    case = backend_case(tmp_path)
    with closing(sqlite3.connect(case.market)) as connection, connection:
        connection.execute("DELETE FROM jquants_market_calendar WHERE day = '2026-10-15'")
    context = build_proposal_context(
        proposal_id=PROPOSAL_ID,
        operation_id=case.operation.operation_id,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PREPARED,
    )
    assert context.next_order_session is None
    _assert_buy_context_keeps_price_math_without_terms(
        context.calculations["1234"], "order_session_unknown"
    )


@pytest.mark.parametrize("consumer", ["current_portfolio", "proposal"])
def test_current_valuation_keeps_quotes_and_share_basis_in_one_snapshot(
    tmp_path, monkeypatch, consumer
):
    from tests.helpers.screening_sqlite import seed_daily_bars

    from baibai_engine.investment_judgment.trade_proposal import inputs as input_reader
    from baibai_engine.portfolio.holdings import valuation

    case = backend_case(tmp_path, holding=True)
    seed_daily_bars(
        case.market,
        [("1234", "2026-10-15", 1000.0, 1.0), ("5678", "2026-10-15", 1100.0, 1.0)],
    )
    with closing(sqlite3.connect(case.market)) as setup:
        assert setup.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
    now = PUBLISHED + timedelta(days=1)
    owner = valuation if consumer == "current_portfolio" else input_reader
    read_quotes = owner.read_unadjusted_closes
    commits = 0

    def commit_after_quotes(**kwargs):
        nonlocal commits
        quotes = read_quotes(**kwargs)
        with closing(sqlite3.connect(case.market)) as writer, writer:
            writer.execute(
                "UPDATE jquants_daily_bars SET close = 9999.0, "
                "adjustment_factor = 0.5, ex_right_type = '1' WHERE traded_at = '2026-10-15'"
            )
        write_jp_proposal_listing(case.listing_path, product_category="014")
        commits += 1
        return quotes

    monkeypatch.setattr(owner, "read_unadjusted_closes", commit_after_quotes)
    if consumer == "current_portfolio":
        portfolio = valuation.current_portfolio(case.ledger, sqlite_path=case.market, now=now)
        assert portfolio.holdings[0].market_value_yen == 100000
        assert portfolio.total_capital_yen == 310000
        assert portfolio.ledger_as_of == case.ledger.as_of
    else:
        inputs = _collect(case, now=now, tickers=("1234", "5678"))
        assert inputs.positions[0].quantity_basis_confirmed
        assert inputs.total_capital_yen == Decimal(310000)
        # Both holding and candidate quotes precede the writer commit.
        assert [(quote.ticker, quote.price_yen) for quote in inputs.quotes] == [
            ("1234", Decimal(1000)),
            ("5678", Decimal(1100)),
        ]
    assert commits == 1
    monkeypatch.setattr(owner, "read_unadjusted_closes", read_quotes)
    refreshed = _collect(case, now=now, tickers=("1234", "5678"))
    assert [(item.ticker, item.price_yen) for item in refreshed.quotes] == [
        ("1234", Decimal(9999)),
        ("5678", Decimal(9999)),
    ]
    assert not refreshed.positions[0].quantity_basis_confirmed
    assert refreshed.total_capital_yen is None


@pytest.mark.parametrize(
    ("consumer", "action"),
    [
        ("context", "buy"),
        ("context", "hold"),
        ("check", "buy"),
        ("check", "hold"),
        ("preview", "buy"),
        ("preview", "hold"),
        ("preview", "no_action"),
    ],
)
def test_assessment_basis_uses_quote_snapshot_across_wal_correction(
    tmp_path, monkeypatch, consumer, action
):
    from baibai_engine.investment_judgment.trade_proposal import inputs as input_reader
    from baibai_engine.investment_judgment.trade_proposal import service as proposal_service
    from baibai_engine.investment_judgment.trade_proposal.preview import preview_current_terms

    case = backend_case(tmp_path, holding=action == "hold", assessment_quote_as_of="2026-10-13")
    proposal = reviewed_proposal(case, action=action)
    if action == "hold":
        raw = proposal.payload()
        raw["items"][0]["remaining_reward"] = {
            "status": "sufficient",
            "reason": "同日起点の現在算術による残存見返りを主張する。",
        }
        proposal = bind_review(raw, {case.pair.assessment_id: case.pair.document})
    service = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED,
    )
    if consumer == "preview":
        proposal = service.publish(proposal)
    with closing(sqlite3.connect(case.market)) as writer, writer:
        assert writer.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
        writer.execute("UPDATE jquants_daily_bars SET adjustment_factor = 0.5, ex_right_type = '1'")

    collect = input_reader.collect_proposal_inputs
    observed = []

    def collect_then_correct(*args, **kwargs):
        inputs = collect(*args, **kwargs)
        observed.append(inputs)
        with closing(sqlite3.connect(case.market)) as writer, writer:
            writer.execute(
                "UPDATE jquants_daily_bars SET close = 2200, "
                "adjustment_factor = 1.0, ex_right_type = NULL"
            )
        return inputs

    owner = proposal_service if consumer == "check" else input_reader
    monkeypatch.setattr(owner, "collect_proposal_inputs", collect_then_correct)
    if consumer == "context":
        context = build_proposal_context(
            proposal_id=PROPOSAL_ID,
            operation_id=case.operation.operation_id,
            db_path=case.app,
            listing_reader=case.listing_reader,
            sqlite_path=case.market,
            now=PUBLISHED,
        )
        row = context.calculations["1234"]
        assert row["current_quote_projection"] is None
        if action == "buy":
            result = row["buy_at_actual_quote"]
            assert result["current_price_projection"] is None
            assert result["quantity"] == 0
            assert "corporate_action_unresolved" in {row["code"] for row in result["hard_blockers"]}
    elif consumer == "check":
        validation = service.check(proposal)
        assert not validation.valid
        assert "corporate_action_unresolved" in {reason.code for reason in validation.blockers}
    else:
        preview = preview_current_terms(
            proposal_id=proposal.proposal_id,
            db_path=case.app,
            listing_reader=case.listing_reader,
            sqlite_path=case.market,
            now=PUBLISHED,
        )
        result = preview.items[0]["current_quote_calculation"]
        if action == "no_action":
            # An unavailable current projection does not invalidate an economic
            # decision to do nothing, nor rewrite its saved assessment.
            assert preview.status == "unchanged"
            assert result is None
        else:
            assert preview.status == "blocked"
            assert result["current_price_projection"] is None
            assert "corporate_action_unresolved" in {
                reason["code"] for reason in preview.items[0]["blockers"]
            }
            if action == "buy":
                assert Decimal(result["calculation_price_yen"]) == Decimal(1100)
                assert result["quantity"] == 0
            else:
                assert result["current_position"]["quantity"] == 100
                assert result["current_position"]["quantity_basis_confirmed"]
                assert (
                    result["return_calculation_unavailable_reason"] == "corporate_action_unresolved"
                )
        assert read_saved_proposal(proposal_id=proposal.proposal_id, db_path=case.app) == proposal
    assert len(observed) == 1
    assert observed[0].quotes[0].price_yen == Decimal(1100)
    monkeypatch.setattr(owner, "collect_proposal_inputs", collect)
    # A separate evaluation sees all of the correction, not the old cheap quote
    # combined with the corrected unit factor. The saved assessment is unchanged.
    corrected = build_proposal_context(
        proposal_id=PROPOSAL_ID,
        operation_id=case.operation.operation_id,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PUBLISHED,
    )
    assert corrected.inputs.quotes[0].price_yen == Decimal(2200)
    projection = corrected.calculations["1234"]["current_quote_projection"]
    assert projection["price_yen"] == 2200
    assert corrected.assessments[case.pair.assessment_id] == case.pair


@pytest.mark.parametrize(("kind", "unchanged"), [("1", False), ("2", False), ("3", True)])
def test_known_intraday_action_without_new_fill_reaches_sell_quantity_gate(
    tmp_path, kind, unchanged
):
    from baibai_engine.investment_judgment.trade_proposal.conditions import (
        terms_unavailable_reasons,
    )

    case = backend_case(tmp_path, holding=True, broken=True)
    proposal = reviewed_proposal(case, action="sell")
    now = (PUBLISHED + timedelta(days=1)).replace(hour=10)
    write_jp_proposal_listing(case.listing_path, received_at=now)
    with closing(sqlite3.connect(case.market)) as connection, connection:
        connection.execute(
            "INSERT INTO jquants_daily_bars "
            "(ticker, traded_at, close, adjustment_factor, ex_right_type) "
            "VALUES ('1234', '2026-10-15', NULL, 0.5, ?)",
            (kind,),
        )
    inputs = _collect(case, now=now)
    assert inputs.quotes[0].price_as_of == PREPARED.date()
    assert inputs.quotes[0].price_yen == Decimal(1100)
    assert inputs.positions[0].quantity == 100
    assert inputs.positions[0].cost_yen == Decimal(90000)
    assert inputs.positions[0].quantity_basis_confirmed is unchanged
    assert inputs.available_cash_yen == Decimal(210000)
    assert inputs.total_capital_yen == (Decimal(320000) if unchanged else None)
    from baibai_engine.portfolio.holdings.market_observations import next_order_session

    session = next_order_session(sqlite_path=case.market, now=now)
    reasons = terms_unavailable_reasons(proposal.items[0], inputs, now=now, session=session)
    assert {reason.code for reason in reasons} == (
        set() if unchanged else {"quantity_basis_unconfirmed"}
    )


@pytest.mark.parametrize("consumer", ["context", "check", "preview"])
def test_classification_and_order_session_share_the_quote_snapshot(tmp_path, monkeypatch, consumer):
    from baibai_engine.investment_judgment.trade_proposal import inputs as input_reader
    from baibai_engine.investment_judgment.trade_proposal.preview import preview_current_terms

    case = backend_case(tmp_path)
    proposal = reviewed_proposal(case)
    service = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED,
    )
    if consumer == "preview":
        proposal = service.publish(proposal)
    with closing(sqlite3.connect(case.market)) as setup:
        assert setup.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
    read_quotes = input_reader.read_unadjusted_closes
    commits = 0

    def quotes_then_correct(**kwargs):
        nonlocal commits
        quotes = read_quotes(**kwargs)
        with closing(sqlite3.connect(case.market)) as writer, writer:
            writer.execute("UPDATE jquants_daily_bars SET close = 2200")
            writer.execute(
                "UPDATE jquants_market_calendar SET holiday_division = '0' WHERE day = '2026-10-15'"
            )
        write_jp_proposal_listing(case.listing_path, product_category="014")
        commits += 1
        return quotes

    monkeypatch.setattr(input_reader, "read_unadjusted_closes", quotes_then_correct)
    if consumer == "context":
        context = build_proposal_context(
            proposal_id=PROPOSAL_ID,
            operation_id=case.operation.operation_id,
            db_path=case.app,
            listing_reader=case.listing_reader,
            sqlite_path=case.market,
            now=PUBLISHED,
        )
        assert context.inputs.quotes[0].price_yen == Decimal(1100)
        assert context.inputs.security_classification[0].is_common_stock
        assert context.next_order_session.isoformat() == "2026-10-15"
        assert context.calculations["1234"]["maximum_common_grid_price_yen"] == "1000"
    elif consumer == "check":
        assert service.check(proposal).valid
    else:
        preview = preview_current_terms(
            proposal_id=proposal.proposal_id,
            db_path=case.app,
            listing_reader=case.listing_reader,
            sqlite_path=case.market,
            now=PUBLISHED,
        )
        assert preview.status == "unchanged"
        assert preview.items[0]["blockers"] == []
        assert read_saved_proposal(proposal_id=proposal.proposal_id, db_path=case.app) == proposal
    assert commits == 1
    monkeypatch.setattr(input_reader, "read_unadjusted_closes", read_quotes)
    # The next independent read sees the whole correction. No reader closes or
    # commits its caller's snapshot, and no saved proposal is rewritten.
    corrected = build_proposal_context(
        proposal_id=PROPOSAL_ID,
        operation_id=case.operation.operation_id,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PUBLISHED,
    )
    assert corrected.inputs.quotes[0].price_yen == Decimal(2200)
    assert not corrected.inputs.security_classification[0].is_common_stock
    assert corrected.next_order_session.isoformat() == "2026-10-16"
    assert corrected.calculations["1234"]["maximum_common_grid_price_yen"] is None


@pytest.mark.parametrize("phase", ["context", "check", "publish", "preview"])
def test_arriving_market_waits_for_the_next_proposal_phase(tmp_path, monkeypatch, phase):
    from baibai_engine.investment_judgment.trade_proposal.contracts import ProposalConflictError
    from baibai_engine.investment_judgment.trade_proposal.preview import preview_current_terms

    case = backend_case(tmp_path)
    service = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED,
    )
    draft = reviewed_proposal(case, action="defer" if phase == "publish" else "buy")
    if phase == "preview":
        service.publish(draft)
    before = case.app.read_bytes()

    def read():
        if phase == "context":
            return build_proposal_context(
                operation_id=case.operation.operation_id,
                proposal_id=PROPOSAL_ID,
                db_path=case.app,
                listing_reader=case.listing_reader,
                sqlite_path=case.market,
                now=PUBLISHED,
            ).payload()
        if phase == "preview":
            return preview_current_terms(
                proposal_id=PROPOSAL_ID,
                db_path=case.app,
                listing_reader=case.listing_reader,
                sqlite_path=case.market,
                now=PUBLISHED,
            ).payload()
        with pytest.raises(ProposalConflictError, match="input facts changed"):
            (service.check if phase == "check" else service.publish)(draft)
        return None

    pending = case.market.rename(tmp_path / "incoming-market.sqlite")
    absent = read()
    if phase == "context":
        assert absent["inputs"]["quotes"] == []
        assert absent["next_order_session"] is None
    if phase == "preview":
        assert absent["status"] == "blocked"

    exists = Path.exists
    probes = []

    def arrive_after_probe(path):
        present = exists(path)
        if path == case.market:
            probes.append(present)
            if not present:
                pending.replace(path)
        return present

    with monkeypatch.context() as patch:
        patch.setattr(Path, "exists", arrive_after_probe)
        assert read() == absent
    assert probes == [False]
    assert case.app.read_bytes() == before

    # New phases see the real file. Do not carry missing/stale market evidence
    # into a later writer check, or change a proposal already stored for preview.
    if phase == "context":
        present = read()
        assert [q["ticker"] for q in present["inputs"]["quotes"]] == ["1234"]
        assert present["next_order_session"] == "2026-10-15"
    elif phase == "preview":
        assert read()["status"] == "unchanged"
    else:
        assert service.check(draft).valid


@pytest.mark.parametrize("next_known", [True, False])
def test_missing_today_calendar_does_not_hide_pinned_listing_classification(tmp_path, next_known):
    case = backend_case(tmp_path)
    with closing(sqlite3.connect(case.market)) as connection, connection:
        connection.execute("DELETE FROM jquants_market_calendar WHERE day = '2026-10-14'")
        if not next_known:
            connection.execute("DELETE FROM jquants_market_calendar WHERE day = '2026-10-15'")
    context = build_proposal_context(
        proposal_id=PROPOSAL_ID,
        operation_id=case.operation.operation_id,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PREPARED,
    )
    assert context.inputs.security_classification[0].snapshot_date == date(2026, 10, 14)
    assert context.calculations["1234"]["current_quote_projection"]["price_yen"] == 1100
    if next_known:
        assert context.next_order_session == date(2026, 10, 15)
        assert context.calculations["1234"]["maximum_common_grid_price_yen"] == "1000"
    else:
        assert context.next_order_session is None
        _assert_buy_context_keeps_price_math_without_terms(
            context.calculations["1234"], "order_session_unknown"
        )

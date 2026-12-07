"""保存入力・独立Review・現在gateを照合して、提案だけを原子的に発行する。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from functools import cache
from pathlib import Path

from baibai_engine.investment_judgment.draft_files import parse_authored_yaml
from baibai_engine.investment_judgment.independent_review.lifecycle import review_is_in_order
from baibai_engine.investment_judgment.stock_assessment.store import (
    ReviewedAssessment,
    latest_assessment_id,
    load_reviewed_assessment,
    require_assessment_ref,
)
from baibai_engine.investment_judgment.trade_proposal.conditions import (
    assessment_quote_basis,
    buy_evaluation_payload,
    buy_evaluator,
    has_verified_business_rebuttal,
    no_action_blocker,
    proposal_quote,
    terms_unavailable_reasons,
)
from baibai_engine.investment_judgment.trade_proposal.contracts import (
    BuyItem,
    GateReason,
    HoldItem,
    ProposalConflictError,
    ProposalError,
    SellItem,
    TradeProposal,
    TradeProposalDraft,
    load_proposal_draft,
    proposal_draft_sha256,
)
from baibai_engine.investment_judgment.trade_proposal.fingerprint import proposal_inputs_fingerprint
from baibai_engine.investment_judgment.trade_proposal.holding_policy import (
    evaluate_holding_proposal,
)
from baibai_engine.investment_judgment.trade_proposal.inputs import (
    DEFAULT_BUDGET_MAX_YEN,
    DEFAULT_BUDGET_MIN_YEN,
    ProposalListingReader,
    collect_proposal_inputs,
    pin_proposal_listing,
    proposal_liquidity_context,
    proposal_market_snapshot,
)
from baibai_engine.investment_judgment.trade_proposal.policy import validate_proposal_policy
from baibai_engine.investment_judgment.trade_proposal.query import load_investment_proposal
from baibai_engine.investment_judgment.trade_proposal.warnings import build_proposal_warnings
from baibai_engine.investment_judgment.workflow.operation.progress import AcquisitionRetryRequired
from baibai_engine.investment_judgment.workflow.operation.research_binding import (
    require_proposal_research_scope,
)
from baibai_engine.investment_judgment.workflow.selection import saved_market_assessment
from baibai_engine.machine_analysis.observations.prices.sessions import latest_eligible_close_date
from baibai_engine.portfolio.holdings.market_observations import (
    OrderSessionBounds,
    read_order_session_bounds,
)
from baibai_engine.portfolio.policy import PORTFOLIO_POLICY
from baibai_engine.primitives.json import canonical_json
from baibai_engine.primitives.time import JST
from baibai_engine.storage.paths import MARKET_DB_PATH
from baibai_engine.storage.sqlite.application.read import connect_read_only
from baibai_engine.storage.sqlite.application.write import connect_existing


def _limit_for_partial_buy(item: BuyItem) -> Decimal:
    if item.terms is not None:
        return item.terms.limit_price_yen
    assert item.proposed_limit_yen is not None
    return item.proposed_limit_yen


def _newer_assessment_contradicts_no_action(
    connection: sqlite3.Connection, pair: ReviewedAssessment, head_id: str | None
) -> bool:
    """後続の公開評価と食い違う事業反証・支持を新しい見送りに使わない。"""
    if head_id is None or head_id == pair.assessment_id:
        return False
    rebuttal = has_verified_business_rebuttal(pair)
    supported = pair.document.conclusion.stance == "supported"
    if not (rebuttal or supported):
        return False
    head = load_reviewed_assessment(connection, head_id)
    if rebuttal:
        return not has_verified_business_rebuttal(head)
    return (
        head.document.conclusion.stance == "unsupported"
        or head.document.valuation.status == "unresolved"
    )


def _validate_action(
    connection: sqlite3.Connection,
    proposal: TradeProposalDraft,
    item: BuyItem | HoldItem | SellItem,
    pair: ReviewedAssessment,
    *,
    sqlite_path: Path,
    now: datetime,
    market_connection: sqlite3.Connection | None,
    order_sessions: Callable[[], OrderSessionBounds],
) -> tuple[tuple[GateReason, ...], dict[str, object]]:
    latest = latest_assessment_id(connection, item.ticker) == pair.assessment_id
    inputs = proposal.inputs
    blockers: list[GateReason] = []
    calculation: dict[str, object] = {}
    sessions = (
        order_sessions()
        if item.action == "buy" or (item.action == "sell" and item.conditional_recovery is None)
        else None
    )
    unavailable = (
        terms_unavailable_reasons(
            item, inputs, now=now, session=None if sessions is None else sessions.confirmed_session
        )
        if item.action in {"buy", "sell"}
        else ()
    )
    if item.action == "buy":
        assert sessions is not None
        evaluate = buy_evaluator(
            pair,
            inputs=inputs,
            sessions=sessions,
            latest=latest,
            sqlite_path=sqlite_path,
            now=now,
            market_connection=market_connection,
        )
        result = evaluate(
            _limit_for_partial_buy(item), None if item.terms is None else item.terms.quantity
        )
        blockers.extend(result.hard_blockers)
        calculation = buy_evaluation_payload(
            result, order_blockers=unavailable, show_order_amounts=item.terms is not None
        )
        if item.terms is not None and (
            (
                result.maximum_price_yen is not None
                and item.terms.maximum_entry_price_yen != result.maximum_price_yen
            )
            or item.terms.valuation_as_of != pair.document.input_snapshot.as_of
        ):
            blockers.append(
                GateReason(
                    code="buy_terms_calculation_differs",
                    message="買付条件が保存評価と現在入力の純粋算術へ一致しません。",
                )
            )
    else:
        quote = proposal_quote(inputs, item.ticker)
        result_holding = evaluate_holding_proposal(
            pair.document,
            position=item.position,
            as_of=now.astimezone(JST).date(),
            quote=quote,
            price_basis_confirmed=assessment_quote_basis(
                pair.document,
                quote,
                sqlite_path=sqlite_path,
                now=now,
                market_connection=market_connection,
            ),
            remaining_reward=item.remaining_reward,
            case_reassessment_reason=item.case_reassessment_reason,
            primary_verified=pair.review.primary_source_check == "verified",
            reviewed=True,
            latest=latest,
            max_quote_age_days=PORTFOLIO_POLICY["valuation"]["market_price_max_age_days"],
            conditional_recovery=item.conditional_recovery if item.action == "sell" else None,
            board_lot=inputs.board_lot,
            proposed_sell_limit_yen=(
                item.terms.limit_price_yen
                if item.action == "sell" and item.terms is not None
                else None
            ),
        )
        calculation = {
            "current_price_projection": result_holding.current_price_projection,
            "sell_limit_projection": result_holding.sell_limit_projection,
        }
        blockers.extend(result_holding.hard_blockers)
        if (
            item.action == "sell"
            and item.reason_code == "economic_invalidation"
            and item.remaining_reward is not None
            and item.remaining_reward.status != "uncertain"
        ):
            blockers.append(
                GateReason(
                    code="invalidation_reward_unverified",
                    message=(
                        "仮説破綻による売却では残存見返りを算出しません。"
                        "remaining_reward: null とするか、"
                        "同じ欄に status: uncertain と理由を指定してください。"
                    ),
                )
            )
        if (
            result_holding.action != item.action
            or (
                item.action == "hold"
                and result_holding.holding_basis != item.holding_basis
                and not (
                    item.holding_basis == "investment_case_intact"
                    and result_holding.holding_basis == "sufficient_remaining_reward"
                )
            )
            or (item.action == "sell" and result_holding.reason_code != item.reason_code)
        ):
            blockers.append(
                GateReason(
                    code="holding_judgment_differs",
                    message="保有行動・根拠が今回の仮説確認/残存見返り判断へ一致しません。",
                )
            )
    if item.action in {"buy", "sell"}:
        if item.terms is None:
            if {reason.code for reason in unavailable} != {
                reason.code for reason in item.terms_unavailable_reasons
            }:
                blockers.append(
                    GateReason(
                        code="terms_unavailable_reasons_differ",
                        message="具体条件の不足理由が現在入力へ一致しません。",
                    )
                )
        else:
            blockers.extend(unavailable)
            if (
                item.action == "sell"
                and item.terms.valuation_as_of != pair.document.input_snapshot.as_of
            ):
                blockers.append(
                    GateReason(
                        code="sell_valuation_basis_differs",
                        message="売却条件の評価日は参照した保存評価の基準日へ一致させてください。",
                    )
                )
    return tuple(blockers), calculation


@dataclass(frozen=True, slots=True)
class ProposalValidation:
    valid: bool
    draft_sha256: str
    blockers: tuple[GateReason, ...]
    calculations: dict[str, dict[str, object]]

    def payload(self) -> dict[str, object]:
        return {
            "status": "valid" if self.valid else "blocked",
            "valid": self.valid,
            "draft_sha256": self.draft_sha256,
            "blockers": [reason.model_dump(mode="json") for reason in self.blockers],
            "calculations": self.calculations,
        }


def _check_validated_proposal(
    connection: sqlite3.Connection,
    proposal: TradeProposalDraft,
    *,
    sqlite_path: Path,
    now: datetime,
    listing_reader: ProposalListingReader | None,
    require_review: bool = True,
) -> ProposalValidation:
    """構造を検証済みのdraftと、その時点の保存入力・発行条件を比較する。"""
    with proposal_market_snapshot(sqlite_path) as market_connection:
        return _check_proposal(
            connection,
            proposal,
            sqlite_path=sqlite_path,
            now=now,
            require_review=require_review,
            market_connection=market_connection,
            listing_reader=listing_reader,
        )


def _check_proposal(
    connection: sqlite3.Connection,
    proposal: TradeProposalDraft,
    *,
    sqlite_path: Path,
    now: datetime,
    require_review: bool,
    market_connection: sqlite3.Connection | None,
    listing_reader: ProposalListingReader | None,
) -> ProposalValidation:
    validate_proposal_policy(proposal)
    if now.utcoffset() is None:
        raise ProposalError("proposal clock requires a timezone")
    try:
        selection = require_proposal_research_scope(
            connection,
            scope=proposal.research_scope,
            request_scope=proposal.request_scope,
            published_at=now,
        )
    except AcquisitionRetryRequired:
        raise
    except ValueError as error:
        raise ProposalConflictError(str(error)) from error
    if proposal.prepared_at < selection.input_known_at:
        raise ProposalConflictError("proposal preparation precedes its saved Research inputs")
    if proposal.liquidity_context != proposal_liquidity_context(selection):
        raise ProposalConflictError("proposal liquidity differs from the saved selection snapshot")
    market_context = saved_market_assessment(selection)
    context_id = market_context.get("context_id") if isinstance(market_context, dict) else None
    if proposal.market_context_assessment_id != context_id:
        raise ProposalConflictError(
            "proposal Market Context Assessment differs from saved selection"
        )
    if proposal.as_of != now.astimezone(JST).date():
        # Listing receipts are current-only; a changed business date requires a new
        # context, not a comparison of the old draft against different-session facts.
        return ProposalValidation(
            False,
            proposal_draft_sha256(proposal),
            (
                GateReason(
                    code="proposal_basis_requires_refresh",
                    message="新規発行する提案の基準日は本日である必要があります。",
                ),
            ),
            {},
        )
    order_tickers = frozenset(
        item.ticker
        for item in proposal.items
        if item.action == "buy" or (item.action == "sell" and item.conditional_recovery is None)
    )
    actual = collect_proposal_inputs(
        connection,
        tickers=tuple(target.ticker for target in proposal.research_scope.targets),
        proposal_id=proposal.proposal_id,
        now=now,
        sqlite_path=sqlite_path,
        budget_min_yen=DEFAULT_BUDGET_MIN_YEN,
        budget_max_yen=DEFAULT_BUDGET_MAX_YEN,
        current_listing=pin_proposal_listing(listing_reader) if order_tickers else None,
        market_connection=market_connection,
    )
    if proposal_inputs_fingerprint(
        actual, order_tickers=order_tickers
    ) != proposal_inputs_fingerprint(proposal.inputs, order_tickers=order_tickers):
        raise ProposalConflictError(
            "proposal input facts changed; resnapshot and independently review"
        )
    draft_hash = proposal_draft_sha256(proposal)
    review = proposal.review
    if require_review:
        if review is None:
            raise ProposalConflictError("independent proposal content review is required")
        if review.draft_sha256 != draft_hash:
            raise ProposalConflictError(
                f"proposal content review binds a different draft; expected {draft_hash}"
            )
    pairs: dict[str, ReviewedAssessment] = {}
    calculations: dict[str, dict[str, object]] = {}
    blockers: list[GateReason] = []
    if not require_review and review is not None and review.draft_sha256 != draft_hash:
        blockers.append(
            GateReason(
                code="proposal_content_review_stale",
                message="内容Reviewは変更前の本文を指しています。",
            )
        )
    if (
        proposal.prepared_at > now
        or proposal.inputs.checked_at > now
        or (
            review is not None
            and not review_is_in_order(proposal.prepared_at, review.reviewed_at, by=now)
        )
    ):
        blockers.append(
            GateReason(
                code="proposal_time_after_publish",
                message="準備・入力収集・独立Reviewの時刻を現在発行時刻までに揃えてください。",
            )
        )
    if review is not None and proposal.inputs.checked_at > review.reviewed_at:
        blockers.append(
            GateReason(
                code="proposal_inputs_after_review",
                message="保存入力の収集時刻は、その入力を確認した独立Review以前である必要があります。",
            )
        )
    close_cutoff = latest_eligible_close_date(proposal.inputs.checked_at)
    if any(quote.price_as_of > close_cutoff for quote in proposal.inputs.quotes):
        blockers.append(
            GateReason(
                code="quote_session_after_inputs",
                message="保存終値の対象日は、入力収集時点で利用できる取引日以前である必要があります。",
            )
        )

    @cache
    def order_sessions() -> OrderSessionBounds:
        return read_order_session_bounds(
            sqlite_path=sqlite_path, now=now, connection=market_connection
        )

    for item in proposal.items:
        if item.assessment_ref is None:
            continue
        pair = require_assessment_ref(connection, item.assessment_ref)
        pairs[pair.assessment_id] = pair
        if pair.document.input_snapshot.ticker != item.ticker:
            raise ProposalConflictError("proposal item and exact assessment ticker differ")
        if pair.published_at > now:
            blockers.append(
                GateReason(
                    code="assessment_after_proposal",
                    message="参照評価の公開が今回提案時刻より後です。",
                )
            )
        if review is not None and pair.review.reviewed_at > review.reviewed_at:
            blockers.append(
                GateReason(
                    code="assessment_after_review",
                    message="参照評価の独立Reviewは、提案の独立Review以前である必要があります。",
                )
            )
        if item.action == "no_action":
            head_id = latest_assessment_id(connection, item.ticker)
            if _newer_assessment_contradicts_no_action(connection, pair, head_id):
                blockers.append(
                    GateReason(
                        code="latest_assessment_required",
                        message=(
                            "新しい公開評価で見送りの根拠が変わったため、"
                            "旧評価で見送りを確定できません。再比較するかdeferで記録してください。"
                        ),
                    )
                )
                continue
            reason = no_action_blocker(
                pair,
                is_latest=head_id == pair.assessment_id,
                inputs=proposal.inputs,
                sqlite_path=sqlite_path,
                now=now,
                market_connection=market_connection,
                order_sessions=order_sessions,
            )
            if reason is not None:
                blockers.append(reason)
        if item.action in {"buy", "hold", "sell"}:
            action_blockers, calculation = _validate_action(
                connection,
                proposal,
                item,
                pair,
                sqlite_path=sqlite_path,
                now=now,
                market_connection=market_connection,
                order_sessions=order_sessions,
            )
            blockers.extend(action_blockers)
            calculations[item.ticker] = calculation
    warnings = build_proposal_warnings(
        proposal.inputs,
        proposal.items,
        proposal.liquidity_context,
        assessments={identity: pair.document for identity, pair in pairs.items()},
    )
    if (
        proposal.warnings != warnings.warnings
        or proposal.portfolio_exposure != warnings.portfolio_exposure
    ):
        raise ProposalConflictError(
            "proposal warning/exposure projection differs from fixed inputs"
        )
    for item in proposal.items:
        if (
            item.action in {"buy", "sell"}
            and item.terms is not None
            and item.terms.warnings != warnings.terms_warnings.get(item.ticker, ())
        ):
            raise ProposalConflictError("proposal terms warnings differ from fixed inputs")
    return ProposalValidation(not blockers, draft_hash, tuple(blockers), calculations)


class TradeProposalService:
    def __init__(
        self,
        db_path: Path | None = None,
        *,
        sqlite_path: Path = MARKET_DB_PATH,
        clock: Callable[[], datetime] | None = None,
        listing_reader: ProposalListingReader | None = None,
    ) -> None:
        self._db_path = db_path
        self._sqlite_path = sqlite_path
        self._clock = clock or (lambda: datetime.now(JST))
        self._listing_reader = listing_reader

    def check(
        self, proposal: TradeProposalDraft, *, require_review: bool = True
    ) -> ProposalValidation:
        if not isinstance(proposal, TradeProposalDraft):
            raise TypeError("proposal check requires a TradeProposalDraft")
        proposal = load_proposal_draft(proposal)
        with closing(connect_read_only(self._db_path)) as connection:
            connection.execute("BEGIN")
            return _check_validated_proposal(
                connection,
                proposal,
                sqlite_path=self._sqlite_path,
                now=self._clock(),
                listing_reader=self._listing_reader,
                require_review=require_review,
            )

    def publish(self, proposal: TradeProposalDraft | str) -> TradeProposal:
        """作者のYAMLかtyped draftを一度検証し、同じ本文で発行条件とhashを照合する。"""
        if not isinstance(proposal, (str, TradeProposalDraft)):
            raise TypeError("proposal publication requires authored YAML or a TradeProposalDraft")
        # YAMLに未検証の子modelは入らない。typed draftはload_proposal_draftで全体を再検証する。
        raw = (
            parse_authored_yaml(proposal, label="proposal")
            if isinstance(proposal, str)
            else proposal
        )
        proposal = load_proposal_draft(raw)
        with closing(connect_existing(self._db_path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    "SELECT 1 FROM investment_proposal WHERE proposal_id=?", (proposal.proposal_id,)
                ).fetchone()
                if existing is not None:
                    stored = load_investment_proposal(connection, proposal.proposal_id)
                    if canonical_json(
                        stored.model_dump(mode="json", exclude={"published_at"})
                    ) != canonical_json(proposal.model_dump(mode="json", exclude={"published_at"})):
                        raise ProposalConflictError(
                            "immutable investment proposal differs from its existing publication"
                        )
                    connection.rollback()
                    return stored
                # Waiting for the writer can cross the JST date or order-session boundary.
                now = self._clock()
                validation = _check_validated_proposal(
                    connection,
                    proposal,
                    sqlite_path=self._sqlite_path,
                    now=now,
                    listing_reader=self._listing_reader,
                )
                if not validation.valid:
                    raise ProposalError("; ".join(reason.message for reason in validation.blockers))
                published = TradeProposal.model_validate(
                    {**proposal.model_dump(mode="python"), "published_at": now}
                )
                connection.execute(
                    "INSERT INTO investment_proposal(proposal_id,as_of,prepared_at,published_at,"
                    "request_scope,payload,draft_sha256) VALUES (?,?,?,?,?,?,?)",
                    (
                        published.proposal_id,
                        published.as_of.isoformat(),
                        published.prepared_at.isoformat(),
                        published.published_at.isoformat(),
                        published.request_scope,
                        canonical_json(published.payload()),
                        validation.draft_sha256,
                    ),
                )
                connection.executemany(
                    "INSERT INTO investment_proposal_item(proposal_id,item_index,ticker,action,"
                    "assessment_id) VALUES (?,?,?,?,?)",
                    [
                        (
                            published.proposal_id,
                            index,
                            item.ticker,
                            item.action,
                            None
                            if item.assessment_ref is None
                            else item.assessment_ref.assessment_id,
                        )
                        for index, item in enumerate(published.items)
                    ],
                )
                for item in published.items:
                    if item.action == "buy" and item.terms is not None:
                        connection.execute(
                            "INSERT INTO position_decision_reference(reference,ticker,side,origin,"
                            "proposal_id,source_id,source_digest) "
                            "VALUES (?,?,'buy','proposal',?,?,?)",
                            (
                                published.proposal_id,
                                item.ticker,
                                published.proposal_id,
                                published.proposal_id,
                                validation.draft_sha256,
                            ),
                        )
                stored = load_investment_proposal(connection, published.proposal_id)
                connection.commit()
                return stored
            except BaseException:
                connection.rollback()
                raise

"""現在の提案条件を読み取り専用で評価する。公開transactionやstore書込は所有しない。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from baibai_engine.investment_judgment.stock_assessment.document import StockAssessmentDocument
from baibai_engine.investment_judgment.stock_assessment.price_value import referenced_price_fact
from baibai_engine.investment_judgment.trade_proposal.contracts import (
    BuyItem,
    GateReason,
    HoldItem,
    PositionInput,
    ProposalInputs,
    QuoteInput,
    SecurityClassification,
    SellItem,
)
from baibai_engine.investment_judgment.trade_proposal.entry_policy import (
    BuyTermsEvaluation,
    acquisition_blocker,
    prepare_buy_terms,
)
from baibai_engine.investment_judgment.trade_proposal.holding_policy import (
    HoldingProposalEvaluation,
    evaluate_holding_proposal,
)
from baibai_engine.machine_analysis.observations.stocks.universe import ELIGIBLE_MARKETS
from baibai_engine.portfolio.holdings.market_observations import market_basis_is_confirmed
from baibai_engine.portfolio.holdings.price_grid import (
    PRICE_GRID_CONFIRMED_AT,
    PRICE_GRID_VALID_UNTIL,
)
from baibai_engine.portfolio.policy import PORTFOLIO_POLICY
from baibai_engine.primitives.numbers import finite_decimal
from baibai_engine.primitives.time import JST

if TYPE_CHECKING:
    from baibai_engine.investment_judgment.stock_assessment.store import ReviewedAssessment
    from baibai_engine.portfolio.holdings.market_observations import OrderSessionBounds


def proposal_quote(inputs: ProposalInputs, ticker: str) -> QuoteInput | None:
    return next((quote for quote in inputs.quotes if quote.ticker == ticker), None)


def proposal_classification(inputs: ProposalInputs, ticker: str) -> SecurityClassification | None:
    return next((row for row in inputs.security_classification if row.ticker == ticker), None)


def _quote_is_current(quote: QuoteInput, now: datetime) -> bool:
    age = (now.astimezone(JST).date() - quote.price_as_of).days
    return 0 <= age <= PORTFOLIO_POLICY["valuation"]["market_price_max_age_days"]


def assessment_quote_basis(
    assessment: StockAssessmentDocument,
    quote: QuoteInput | None,
    *,
    sqlite_path: Path,
    now: datetime,
    market_connection: sqlite3.Connection | None,
) -> bool:
    """Compare quote units, including received actions through the judgment day."""
    price_fact = referenced_price_fact(assessment)
    return (
        quote is not None
        and market_connection is not None
        and price_fact is not None
        and market_basis_is_confirmed(
            basis="price",
            sqlite_path=sqlite_path,
            ticker=quote.ticker,
            from_date=price_fact.as_of,
            through_date=quote.price_as_of,
            known_actions_through=now.astimezone(JST).date(),
            connection=market_connection,
        )
    )


def has_verified_business_rebuttal(pair: ReviewedAssessment) -> bool:
    return (
        pair.document.investment_case.status == "broken"
        and pair.review.primary_source_check == "verified"
        and pair.document.has_primary_case_source()
    )


def no_action_blocker(
    pair: ReviewedAssessment,
    *,
    is_latest: bool,
    inputs: ProposalInputs,
    sqlite_path: Path,
    now: datetime,
    market_connection: sqlite3.Connection | None,
    order_sessions: Callable[[], OrderSessionBounds],
) -> GateReason | None:
    """新規見送りの根拠を確認。資本代替の内容は提案の独立Reviewに委ねる。"""
    assessment = pair.document
    thesis = assessment.investment_case
    if has_verified_business_rebuttal(pair):
        return None  # 確認済みの事業反証は、株価や数値評価を必要としない。
    finding = assessment.price_value_case
    # A negative overall stance does not settle a thesis explicitly recorded as uncertain.
    settled = assessment.conclusion.stance != "uncertain" and thesis.status != "uncertain"
    if finding is not None and (
        finding.status == "not_supported_at_quote"
        or (
            finding.status == "supported_at_quote"
            and (settled or pair.review.primary_source_check == "verified")
        )
    ):
        limit = finding.acquisition_limit
        bounds = (
            order_sessions()
            if limit is not None and limit.last_eligible_trade_date is not None
            else None
        )
        if issue := acquisition_blocker(
            assessment,
            None if bounds is None else bounds.confirmed_session,
            earliest_possible_day=None if bounds is None else bounds.earliest_possible_day,
        ):
            return GateReason(
                code="no_action_reviewed_quote_mismatch",
                message=(
                    "取得権の期限までに利用できる立会がないため、その権利を除いて再評価してください。"
                    if issue.code == "right_acquisition_expired"
                    else "取得権の最終立会が未確認です。取引日程を確認して再評価してください。"
                ),
            )
        if finding.status == "supported_at_quote" and settled:
            return None  # 確認した取得権を失わない限り、現金・代替の選択に現在quoteは不要。
        quote = proposal_quote(inputs, assessment.input_snapshot.ticker)
        observed = referenced_price_fact(assessment)
        if (
            quote is not None
            and _quote_is_current(quote, now)
            and observed is not None
            and not isinstance(observed.value, bool | str)
            and is_latest
            and observed.as_of == quote.price_as_of
            and observed.price_basis == quote.price_basis
            and finite_decimal(observed.value) == quote.price_yen
            and (observed.observed_at is None or observed.observed_at <= inputs.checked_at)
            and assessment_quote_basis(
                assessment,
                quote,
                sqlite_path=sqlite_path,
                now=now,
                market_connection=market_connection,
            )
        ):
            return None
        return GateReason(
            code="no_action_reviewed_quote_mismatch",
            message="確定終値の鮮度を確認し、日付・金額・株式単位・取得権を最新の査読結果と照合して再評価してください。",
        )
    return GateReason(
        code="no_action_comparison_incomplete",
        message=(
            "事業の反証も経済比較も未確定です。必要な一次資料を確認して再評価してください。"
            "判断を左右する事実が未公表と確認できた場合は、見直し条件を添えて保留にできます。"
        ),
    )


def evaluate_holding_item(
    item: HoldItem | SellItem,
    pair: ReviewedAssessment,
    *,
    position: PositionInput,
    inputs: ProposalInputs,
    latest: bool,
    sqlite_path: Path,
    now: datetime,
    market_connection: sqlite3.Connection | None,
) -> HoldingProposalEvaluation:
    quote = proposal_quote(inputs, item.ticker)
    return evaluate_holding_proposal(
        pair.document,
        position=position,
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
            item.terms.limit_price_yen if item.action == "sell" and item.terms is not None else None
        ),
    )


def buy_evaluator(
    pair: ReviewedAssessment,
    *,
    inputs: ProposalInputs,
    sessions: OrderSessionBounds,
    latest: bool,
    sqlite_path: Path,
    now: datetime,
    market_connection: sqlite3.Connection | None,
) -> Callable[[Decimal, int | None], BuyTermsEvaluation]:
    quote = proposal_quote(inputs, pair.document.input_snapshot.ticker)
    ticker = pair.document.input_snapshot.ticker
    return prepare_buy_terms(
        pair.document,
        reviewed=True,
        latest=latest,
        as_of=now.astimezone(JST).date(),
        quote=quote,
        target_session=sessions.confirmed_session,
        earliest_possible_day=sessions.earliest_possible_day,
        basis_confirmed=assessment_quote_basis(
            pair.document,
            quote,
            sqlite_path=sqlite_path,
            now=now,
            market_connection=market_connection,
        ),
        market_price_max_age_days=PORTFOLIO_POLICY["valuation"]["market_price_max_age_days"],
        held_quantity=sum(
            position.quantity for position in inputs.positions if position.ticker == ticker
        ),
        active_reservation=any(
            reservation.ticker == ticker for reservation in inputs.active_reservations
        ),
        proposal_executed=bool(inputs.prior_buy_execution_references),
        available_cash_yen=inputs.available_cash_yen,
        budget_max_yen=Decimal(inputs.budget_max_yen),
        board_lot=inputs.board_lot,
    )


def buy_evaluation_payload(
    result: BuyTermsEvaluation,
    *,
    order_blockers: tuple[GateReason, ...] = (),
    show_order_amounts: bool = True,
) -> dict[str, object]:
    # 終値・仮の指値での一株価値は、元の注文案を再利用できることとは別。
    reasons = {reason.code: reason for reason in (*order_blockers, *result.hard_blockers)}
    show_order_amounts = show_order_amounts and not order_blockers
    return {
        "hard_blockers": [reason.model_dump(mode="json") for reason in reasons.values()],
        "maximum_price_yen": None
        if result.maximum_price_yen is None
        else str(result.maximum_price_yen),
        "quantity": result.quantity if show_order_amounts else 0,
        "maximum_quantity": result.maximum_quantity if show_order_amounts else None,
        "current_price_above_maximum": result.current_price_above_maximum,
        "current_price_projection": result.current_price_projection,
        "limit_price_projection": result.limit_price_projection,
        "capital_comparison": result.capital_comparison if show_order_amounts else None,
    }


def order_market_unavailable_reasons(
    classification: SecurityClassification | None,
    session: date | None,
) -> tuple[GateReason, ...]:
    """執筆・検査・previewで、銘柄や立会の不明を発注条件の成立と見なさない。"""
    reasons: list[GateReason] = []
    if (
        classification is None
        or classification.market_segment.strip().upper() not in ELIGIBLE_MARKETS
        or not classification.is_common_stock
    ):
        reasons.append(
            GateReason(
                code="security_classification_unavailable",
                message="原本の商品区分・銘柄コード・市場から東証普通株と確認できません。",
            )
        )
    if session is None:
        reasons.append(
            GateReason(
                code="order_session_unknown", message="次の注文可能sessionを確認できません。"
            )
        )
    elif not PRICE_GRID_CONFIRMED_AT <= session < PRICE_GRID_VALID_UNTIL:
        reasons.append(
            GateReason(
                code="price_grid_rule_unavailable",
                message="次sessionへ適用できる呼値ruleが未確定です。",
            )
        )
    return tuple(reasons)


def terms_unavailable_reasons(
    item: BuyItem | SellItem,
    inputs: ProposalInputs,
    *,
    now: datetime,
    session: date | None,
) -> tuple[GateReason, ...]:
    """経済判断と独立した、具体注文条件の不足を現在入力から列挙する。"""
    if item.action == "sell" and item.conditional_recovery is not None:
        return (
            GateReason(
                code="conditional_recovery_not_order_terms",
                message="台帳上の保有を減らす条件案です。実口座・売却可能数・未成立注文・売値は未確認で、注文条件は提示しません。",
            ),
        )
    reasons: list[GateReason] = []
    quote = proposal_quote(inputs, item.ticker)
    if quote is None or not _quote_is_current(quote, now):
        reasons.append(
            GateReason(
                code="quote_missing_or_stale", message="現在quoteが欠測または鮮度期限外です。"
            )
        )
    if item.action == "sell":
        if any(reservation.ticker == item.ticker for reservation in inputs.active_reservations):
            reasons.append(
                GateReason(
                    code="active_reservation_exists",
                    message="同銘柄の既存注文の処理確認が必要です。",
                )
            )
        position = next((row for row in inputs.positions if row.ticker == item.ticker), None)
        if (
            position is None
            or not position.quantity_basis_confirmed
            or position.quantity % inputs.board_lot
        ):
            reasons.append(
                GateReason(
                    code="quantity_basis_unconfirmed",
                    message="全保有数量・株式単位または端株ルートの確認が必要です。",
                )
            )
    reasons.extend(
        order_market_unavailable_reasons(proposal_classification(inputs, item.ticker), session)
    )
    if session is not None and item.terms is not None and item.terms.target_session != session:
        reasons.append(
            GateReason(
                code="target_session_not_next_available",
                message="保存条件の対象日が次の注文可能sessionと異なります。",
            )
        )
    return tuple(reasons)

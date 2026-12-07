"""不変の提案と訂正・人間報告を読む。現在の入力や適用資格は再評価しない。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime
from itertools import groupby
from typing import cast

from baibai_engine.investment_judgment.stock_assessment.store import (
    ReviewedAssessment,
    require_assessment_ref,
)
from baibai_engine.investment_judgment.trade_proposal.contracts import (
    ProposalConflictError,
    TradeProposal,
    proposal_draft_sha256,
)
from baibai_engine.investment_judgment.trade_proposal.record_contracts import (
    HumanProposalReport,
    ProposalCorrection,
    ProposalRecords,
    ProposalReference,
)
from baibai_engine.investment_judgment.trade_proposal.report_perspectives import estimate_missing
from baibai_engine.investment_judgment.workflow.selection import (
    GeneratedResearchSelectionV5,
    selection_payload_and_sha256,
)
from baibai_engine.primitives.time import JST


def has_published_proposal_for_operation(connection: sqlite3.Connection, operation_id: str) -> bool:
    """Operationへの参照束縛前も含め、公開済み提案の存在だけを確認する。"""
    return (
        connection.execute(
            "SELECT 1 FROM investment_proposal "
            "WHERE json_extract(payload, '$.research_scope.operation_id') = ? LIMIT 1",
            (operation_id,),
        ).fetchone()
        is not None
    )


def load_investment_proposal(connection: sqlite3.Connection, proposal_id: str) -> TradeProposal:
    return _load_investment_proposal(connection, proposal_id, None)


def load_proposal_with_assessments(
    connection: sqlite3.Connection, proposal_id: str
) -> tuple[TradeProposal, dict[str, ReviewedAssessment]]:
    """保存表示・振り返りには同じ読取で検証した評価pairも渡す。"""
    pairs: dict[str, ReviewedAssessment] = {}
    return _load_investment_proposal(connection, proposal_id, pairs), pairs


def _load_investment_proposal(
    connection: sqlite3.Connection, proposal_id: str, pairs: dict[str, ReviewedAssessment] | None
) -> TradeProposal:
    """本文/hash/index/正確な評価pairを検証する。現在の資格やprogressは読まない。"""

    row = connection.execute(
        "SELECT as_of,prepared_at,published_at,request_scope,payload,draft_sha256 "
        "FROM investment_proposal WHERE proposal_id=?",
        (proposal_id,),
    ).fetchone()
    if row is None:
        raise FileNotFoundError(f"investment proposal is unavailable: {proposal_id}")
    proposal = TradeProposal.model_validate_json(str(row[4]))
    draft_hash = proposal_draft_sha256(proposal)
    if (
        proposal.proposal_id != proposal_id
        or proposal.as_of.isoformat() != str(row[0])
        or proposal.prepared_at != datetime.fromisoformat(str(row[1]))
        or proposal.published_at != datetime.fromisoformat(str(row[2]))
        or proposal.request_scope != str(row[3])
        or draft_hash != str(row[5])
        or draft_hash != proposal.review.draft_sha256
    ):
        raise ProposalConflictError("stored proposal identity/hash differs from its payload")
    actual_items = connection.execute(
        "SELECT item_index,ticker,action,assessment_id FROM investment_proposal_item "
        "WHERE proposal_id=? ORDER BY item_index",
        (proposal_id,),
    ).fetchall()
    expected_items = [
        (
            index,
            item.ticker,
            item.action,
            None if item.assessment_ref is None else item.assessment_ref.assessment_id,
        )
        for index, item in enumerate(proposal.items)
    ]
    if [tuple(item) for item in actual_items] != expected_items:
        raise ProposalConflictError("stored proposal item index differs from its payload")
    for item in proposal.items:
        if item.assessment_ref is not None:
            pair = require_assessment_ref(connection, item.assessment_ref)
            if pair.document.input_snapshot.ticker != item.ticker:
                raise ProposalConflictError("stored proposal assessment ticker differs")
            if pairs is not None:
                pairs[pair.assessment_id] = pair
    # Only rows for a current holding judgment can display its original rationale.
    # An unrelated position's old reference must not decide whether the new proposal is readable.
    holding_targets = {
        target.ticker for target in proposal.research_scope.targets if target.purpose == "holding"
    }
    for position in proposal.inputs.positions:
        if position.ticker in holding_targets and position.original_assessment_ref is not None:
            pair = require_assessment_ref(connection, position.original_assessment_ref)
            if pair.document.input_snapshot.ticker != position.ticker:
                raise ProposalConflictError("stored original assessment ticker differs")
            if pairs is not None:
                pairs[pair.assessment_id] = pair
    binding = connection.execute(
        "SELECT reference,ticker,side,origin,proposal_id,source_id,source_digest "
        "FROM position_decision_reference WHERE proposal_id=?",
        (proposal_id,),
    ).fetchall()
    expected_bindings = [
        (proposal_id, item.ticker, "buy", "proposal", proposal_id, proposal_id, draft_hash)
        for item in proposal.items
        if item.action == "buy" and item.terms is not None
    ]
    if [tuple(item) for item in binding] != expected_bindings:
        raise ProposalConflictError("stored proposal buy binding differs from its concrete item")
    return proposal


def load_latest_investment_proposal(connection: sqlite3.Connection) -> TradeProposal | None:
    proposal_id = ProposalRecordReader(connection).latest_id()
    return None if proposal_id is None else load_investment_proposal(connection, proposal_id)


def _require_ref(connection: sqlite3.Connection, reference: ProposalReference) -> TradeProposal:
    proposal = load_investment_proposal(connection, reference.proposal_id)
    if proposal.review.draft_sha256 != reference.draft_sha256:
        raise ProposalConflictError("proposal record exact reference differs")
    return proposal


def _stored_instant(value: str) -> datetime:
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise ProposalConflictError("stored proposal record time must include a timezone")
    return instant


def _verified_correction(connection: sqlite3.Connection, row: Sequence[str]) -> ProposalCorrection:
    record = ProposalCorrection.model_validate_json(row[4])
    if (
        record.correction_id != row[0]
        or record.erroneous_ref.proposal_id != row[1]
        or record.replacement_ref.proposal_id != row[2]
        or record.recorded_at != _stored_instant(row[3])
    ):
        raise ProposalConflictError("stored proposal correction header differs")
    # 撤回済みの本文や評価は表示しない。訂正が指す発行時のID・hash・順序だけを使う。
    withdrawn = connection.execute(
        "SELECT as_of,published_at FROM investment_proposal WHERE proposal_id=? AND draft_sha256=?",
        (record.erroneous_ref.proposal_id, record.erroneous_ref.draft_sha256),
    ).fetchone()
    if withdrawn is None:
        raise ProposalConflictError("proposal record exact reference differs")
    published_at = _stored_instant(withdrawn[1])
    withdrawn_rank = (
        date.fromisoformat(withdrawn[0]),
        published_at,
        record.erroneous_ref.proposal_id,
    )
    replacement = _require_ref(connection, record.replacement_ref)
    replacement_rank = (replacement.as_of, replacement.published_at, replacement.proposal_id)
    if replacement_rank >= withdrawn_rank or record.recorded_at < max(
        published_at, replacement.published_at
    ):
        raise ProposalConflictError("correction must reference an earlier saved proposal")
    return record


def _read_corrections(
    connection: sqlite3.Connection,
    proposal_id: str,
    *,
    recorded_through: datetime | None,
    outgoing_only: bool = False,
) -> Iterator[ProposalCorrection]:
    sql = (
        "SELECT correction_id,erroneous_proposal_id,replacement_proposal_id,recorded_at,payload "
        "FROM proposal_correction WHERE erroneous_proposal_id=?"
    )
    if outgoing_only:
        rows = connection.execute(sql, (proposal_id,))
    else:
        rows = connection.execute(
            sql + " OR replacement_proposal_id=? ORDER BY correction_id",
            (proposal_id, proposal_id),
        )
    for row in rows:
        if recorded_through is not None and _stored_instant(row[3]) > recorded_through:
            continue
        if any(
            recorded_through is None or _stored_instant(related[0]) <= recorded_through
            for related in connection.execute(
                "SELECT recorded_at FROM proposal_correction "
                "WHERE erroneous_proposal_id=? OR replacement_proposal_id=?",
                (row[2], row[1]),
            )
        ):
            raise ProposalConflictError("duplicate or chained proposal correction")
        yield _verified_correction(connection, row)


def verified_human_report(proposal: TradeProposal, row: Sequence[str]) -> HumanProposalReport:
    report = HumanProposalReport.model_validate_json(row[2])
    if (
        report.report_id != row[0]
        or report.proposal_ref.proposal_id != proposal.proposal_id
        or report.proposal_ref.draft_sha256 != proposal.review.draft_sha256
        or report.recorded_at != _stored_instant(row[1])
        or not proposal.published_at <= report.reported_at <= report.recorded_at
    ):
        raise ProposalConflictError("stored human report identity or time differs")
    return report


def is_erroneous_proposal_as_of(
    connection: sqlite3.Connection, proposal_id: str, known_at: datetime
) -> bool:
    return (
        next(
            _read_corrections(
                connection, proposal_id, recorded_through=known_at, outgoing_only=True
            ),
            None,
        )
        is not None
    )


class ProposalRecordReader:
    """署名済み本文と、その対象に適用する訂正だけを同じsnapshotから読む。"""

    def __init__(
        self, connection: sqlite3.Connection, *, recorded_through: datetime | None = None
    ) -> None:
        if recorded_through is not None and recorded_through.utcoffset() is None:
            raise ValueError("proposal record cutoff requires a timezone")
        self._connection = connection
        self._recorded_through = recorded_through

    def erroneous_correction(self, proposal_id: str) -> ProposalCorrection | None:
        return next(
            _read_corrections(
                self._connection,
                proposal_id,
                recorded_through=self._recorded_through,
                outgoing_only=True,
            ),
            None,
        )

    def latest_id(self) -> str | None:
        """最大の有効な発行を選ぶ。候補の不読で旧版へ戻さない。"""

        rows = self._connection.execute(
            "SELECT proposal_id,published_at,as_of FROM investment_proposal"
        )
        dated = []
        invalid_days = set()
        for proposal_id, published_at, as_of in rows:
            try:
                day = date.fromisoformat(as_of)
            except ValueError:
                # The writer publishes only on the proposal's JST business day.
                # Use its receipt solely to bound rank, never to repair or serve the row.
                try:
                    day = _stored_instant(published_at).astimezone(JST).date()
                except ValueError as error:
                    raise ProposalConflictError(
                        "invalid stored proposal publication date"
                    ) from error
                invalid_days.add(proposal_id)
            dated.append((day, published_at, proposal_id))

        # Validate only an outgoing correction that could remove a candidate. Older
        # unrelated bodies, including retired formats, cannot affect current ranking.
        def day_of(row: tuple[date, str, str]) -> date:
            return row[0]

        for _, group in groupby(sorted(dated, key=day_of, reverse=True), key=day_of):
            # Python uses aware microsecond instants; SQLite string/date functions don't.
            try:
                headers = sorted(
                    ((_stored_instant(stamp), proposal_id) for _, stamp, proposal_id in group),
                    reverse=True,
                )
            except ValueError as error:
                raise ProposalConflictError("invalid stored proposal publication header") from error
            for _, proposal_id in headers:
                if self.erroneous_correction(proposal_id) is None:
                    if proposal_id in invalid_days:
                        raise ProposalConflictError("invalid stored proposal publication date")
                    return cast(str, proposal_id)
        return None

    def read(
        self, proposal: TradeProposal
    ) -> tuple[list[ProposalCorrection], list[HumanProposalReport]]:
        """同一transactionで検証済みの提案ID・hash・時点に人間報告を照合する。"""
        proposal_id = proposal.proposal_id
        reports = []
        for row in self._connection.execute(
            "SELECT report_id,recorded_at,payload FROM proposal_human_report WHERE proposal_id=?",
            (proposal_id,),
        ):
            if (
                self._recorded_through is not None
                and _stored_instant(row[1]) > self._recorded_through
            ):
                continue
            reports.append(verified_human_report(proposal, row))
        reports.sort(key=lambda report: (report.recorded_at, report.report_id))
        return list(
            _read_corrections(
                self._connection, proposal_id, recorded_through=self._recorded_through
            )
        ), reports


def proposal_records(
    connection: sqlite3.Connection,
    proposal: TradeProposal,
    *,
    recorded_through: datetime | None = None,
) -> ProposalRecords:
    corrections, reports = ProposalRecordReader(connection, recorded_through=recorded_through).read(
        proposal
    )
    return {
        "corrections": [record.model_dump(mode="json") for record in corrections],
        "human_reports": [report.model_dump(mode="json") for report in reports],
    }


def _saved_proposal_selection(
    connection: sqlite3.Connection, proposal: TradeProposal
) -> tuple[dict[str, object] | None, str | None]:
    """Read just the proposal-bound Selection, never the latest operation or market models."""
    scope = proposal.research_scope
    # This optional historical evidence must not reapply active/current-progress admission.
    row = connection.execute(
        "SELECT payload FROM operation_session WHERE operation_id=?", (scope.operation_id,)
    ).fetchone()
    if row is None:
        return None, "operation_not_found"
    try:
        payload = json.loads(str(row[0]))
        if not isinstance(payload, dict):
            raise ValueError("unreadable saved artifacts")
        artifacts = payload.get("artifacts", [])
        if not isinstance(artifacts, list) or not all(isinstance(item, dict) for item in artifacts):
            raise ValueError("unreadable saved artifacts")
        selections = [
            artifact for artifact in artifacts if artifact.get("kind") == "research_selection"
        ]
        if not selections:
            return None, "selection_not_recorded"
        if len(selections) != 1:
            raise ValueError("one fixed research selection is required")
        raw = selections[0]
        if raw.get("schema_version") != 5:
            return None, "selection_unsupported"
        selection = GeneratedResearchSelectionV5.model_validate(raw)
    except (ValueError, TypeError):
        return None, "selection_unreadable"
    normalized, digest = selection_payload_and_sha256(selection)
    return (
        (normalized, None)
        if digest == scope.selection_sha256
        else (None, "selection_hash_mismatch")
    )


def _market_context_from_selection(
    proposal: TradeProposal, selection: dict[str, object] | None, reason: str | None
) -> dict[str, object]:
    result: dict[str, object] = {
        "source": "proposal_fixed_selection",
        "selection_sha256": proposal.research_scope.selection_sha256,
        "status": "unavailable",
        "assessment": None,
    }
    if selection is None:
        return {**result, "reason": reason}
    inputs = selection["inputs"]
    assert isinstance(inputs, dict)
    assessment = inputs.get("saved_market_context_assessment")
    if assessment is None and proposal.market_context_assessment_id is None:
        return {**result, "status": "not_recorded"}
    if (
        not isinstance(assessment, dict)
        or assessment.get("context_id") != proposal.market_context_assessment_id
    ):
        return {**result, "reason": "market_context_reference_mismatch"}
    return {**result, "status": "retained", "assessment": deepcopy(assessment)}


def saved_proposal_market_context(
    connection: sqlite3.Connection, proposal: TradeProposal
) -> dict[str, object]:
    return _market_context_from_selection(
        proposal, *_saved_proposal_selection(connection, proposal)
    )


@dataclass(frozen=True)
class SavedProposalReportContext:
    market: dict[str, object]
    charts: dict[str, dict[str, object]]


def saved_proposal_report_context(
    connection: sqlite3.Connection, proposal: TradeProposal, pairs: dict[str, ReviewedAssessment]
) -> SavedProposalReportContext:
    """Read one fixed selection for all report context; never use another case."""
    selection, reason = _saved_proposal_selection(connection, proposal)
    market = _market_context_from_selection(proposal, selection, reason)
    charts: dict[str, dict[str, object]] = {}
    if selection is not None:
        for item in proposal.items:
            if item.assessment_ref is None:
                continue
            pair = pairs[item.assessment_ref.assessment_id]
            chart = estimate_missing(
                selection,
                ticker=item.ticker,
                recorded={r.model for r in pair.document.model_perspectives},
                selection_sha256=proposal.research_scope.selection_sha256,
            )
            if chart is not None:
                charts[pair.assessment_id] = chart
    return SavedProposalReportContext(market, charts)

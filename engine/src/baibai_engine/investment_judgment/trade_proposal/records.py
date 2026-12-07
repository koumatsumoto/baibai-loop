"""提案本文を変えない追記サービス。取引ledgerは更新しない。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from datetime import datetime
from pathlib import Path

from baibai_engine.investment_judgment.trade_proposal.contracts import (
    ProposalConflictError,
)
from baibai_engine.investment_judgment.trade_proposal.query import (
    ProposalRecordReader,
    _require_ref,
    load_investment_proposal,
    load_latest_investment_proposal,
    proposal_records,
    verified_human_report,
)
from baibai_engine.investment_judgment.trade_proposal.record_contracts import (
    HumanProposalReport,
    HumanProposalReportDraft,
    ProposalCorrection,
    ProposalCorrectionDraft,
    ProposalRecords,
    ProposalReference,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.primitives.time import JST
from baibai_engine.storage.sqlite.application.read import connect_read_only
from baibai_engine.storage.sqlite.application.write import connect_existing


class ProposalRecordService:
    def __init__(
        self, db_path: Path | None = None, *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self._db_path = db_path
        self._clock = clock or (lambda: datetime.now(JST))

    def correct(
        self, draft: ProposalCorrectionDraft, *, expected_latest_ref: ProposalReference
    ) -> ProposalCorrection:
        draft = ProposalCorrectionDraft.model_validate(draft.model_dump())
        with closing(connect_existing(self._db_path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    "SELECT erroneous_proposal_id FROM proposal_correction WHERE correction_id=?",
                    (draft.correction_id,),
                ).fetchone()
                if existing is not None:
                    saved = ProposalRecordReader(connection).erroneous_correction(existing[0])
                    if (
                        saved is None
                        or saved.model_dump(exclude={"recorded_at"}) != draft.model_dump()
                    ):
                        raise ProposalConflictError("immutable proposal correction differs")
                    _require_ref(connection, draft.erroneous_ref)
                    _require_ref(connection, draft.replacement_ref)
                    connection.rollback()
                    return saved
                latest = load_latest_investment_proposal(connection)
                if (
                    latest is None
                    or ProposalReference(
                        proposal_id=latest.proposal_id, draft_sha256=latest.review.draft_sha256
                    )
                    != expected_latest_ref
                ):
                    raise ProposalConflictError("proposal latest changed; reload before correction")
                _require_ref(connection, draft.erroneous_ref)
                _require_ref(connection, draft.replacement_ref)
                record = ProposalCorrection(**draft.model_dump(), recorded_at=self._clock())
                connection.execute(
                    "INSERT INTO proposal_correction VALUES (?,?,?,?,?)",
                    (
                        record.correction_id,
                        record.erroneous_ref.proposal_id,
                        record.replacement_ref.proposal_id,
                        record.recorded_at.isoformat(),
                        canonical_json(record.model_dump(mode="json")),
                    ),
                )
                if (
                    ProposalRecordReader(connection).erroneous_correction(
                        record.erroneous_ref.proposal_id
                    )
                    != record
                ):
                    raise ProposalConflictError(
                        "stored proposal correction differs from new record"
                    )
                connection.commit()
                return record
            except BaseException:
                connection.rollback()
                raise

    def report(self, draft: HumanProposalReportDraft) -> HumanProposalReport:
        draft = HumanProposalReportDraft.model_validate(draft.model_dump())
        with closing(connect_existing(self._db_path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                proposal = _require_ref(connection, draft.proposal_ref)
                existing = connection.execute(
                    "SELECT report_id,recorded_at,payload,proposal_id FROM proposal_human_report "
                    "WHERE report_id=?",
                    (draft.report_id,),
                ).fetchone()
                if existing is not None:
                    if existing[3] != draft.proposal_ref.proposal_id:
                        raise ProposalConflictError("immutable human proposal report differs")
                    saved = verified_human_report(proposal, existing)
                    if saved.model_dump(exclude={"recorded_at"}) != draft.model_dump():
                        raise ProposalConflictError("immutable human proposal report differs")
                    connection.rollback()
                    return saved
                record = HumanProposalReport(**draft.model_dump(), recorded_at=self._clock())
                if not proposal.published_at <= record.reported_at <= record.recorded_at:
                    raise ProposalConflictError(
                        "human report time precedes proposal or follows receipt"
                    )
                connection.execute(
                    "INSERT INTO proposal_human_report VALUES (?,?,?,?)",
                    (
                        record.report_id,
                        record.proposal_ref.proposal_id,
                        record.recorded_at.isoformat(),
                        canonical_json(record.model_dump(mode="json")),
                    ),
                )
                connection.commit()
                return record
            except BaseException:
                connection.rollback()
                raise

    def read(self, proposal_id: str) -> ProposalRecords:
        with closing(connect_read_only(self._db_path)) as connection:
            connection.execute("BEGIN")
            proposal = load_investment_proposal(connection, proposal_id)
            return proposal_records(connection, proposal)

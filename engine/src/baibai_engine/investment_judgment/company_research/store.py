"""自己完結した企業調査snapshotの追記保存とexact読取。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import date, datetime
from itertools import groupby
from operator import itemgetter
from pathlib import Path

from baibai_engine.investment_judgment.company_research.document import (
    ResearchDocument,
    ResearchDraft,
    ResearchRecord,
    ResearchRef,
    research_sha256,
)
from baibai_engine.investment_judgment.contracts import _datetime
from baibai_engine.primitives.json import canonical_json
from baibai_engine.primitives.time import JST
from baibai_engine.storage.sqlite.application.write import connect_existing, initialize_database


class ResearchConflictError(ValueError):
    """同IDの別内容または既に更新された現行headからの保存。"""


class ResearchReadError(ValueError):
    """選ばれたResearch行が不正。古い正常行へは戻さない。"""


def latest_known_revision(
    rows: sqlite3.Cursor, *, as_of: date, known_at: datetime
) -> tuple[datetime, str] | None:
    """as_ofの降順に受け取り、利用可能な最新日の発行だけを比較する。"""
    _datetime(known_at)
    for day, group in groupby(rows, key=itemgetter(1)):
        try:
            if date.fromisoformat(day) > as_of:
                continue
            eligible = (
                (stamp, str(row[0])) for row in group if (stamp := _datetime(row[2])) <= known_at
            )
            if (latest := max(eligible, default=None)) is not None:
                return latest
        except ValueError as error:
            raise ResearchReadError(f"invalid revision header for {day}") from error
    return None


def latest_research_id(
    connection: sqlite3.Connection, ticker: str, *, as_of: date, known_at: datetime
) -> str | None:
    latest = latest_known_revision(
        connection.execute(
            "SELECT research_id, as_of, recorded_at FROM company_research "
            "WHERE ticker=? ORDER BY as_of DESC",
            (ticker,),
        ),
        as_of=as_of,
        known_at=known_at,
    )
    return None if latest is None else latest[1]


def load_research(connection: sqlite3.Connection, research_id: str) -> ResearchRecord:
    row = connection.execute(
        "SELECT ticker, as_of, recorded_at, payload, payload_sha256 "
        "FROM company_research WHERE research_id=?",
        (research_id,),
    ).fetchone()
    if row is None:
        raise ResearchReadError(f"unknown Research: {research_id}")
    try:
        document = ResearchDocument.model_validate_json(str(row[3]))
        if (str(row[0]), str(row[1])) != (document.ticker, document.as_of.isoformat()):
            raise ValueError("Research metadata differs from payload")
        return ResearchRecord(
            reference=ResearchRef(research_id=research_id, payload_sha256=str(row[4])),
            recorded_at=_datetime(str(row[2])),
            prior_research_ref=None,
            document=document,
        )
    except ValueError as error:
        raise ResearchReadError(f"unreadable Research {research_id}: {error}") from error


def require_research_ref(connection: sqlite3.Connection, reference: ResearchRef) -> ResearchRecord:
    record = load_research(connection, reference.research_id)
    if record.reference != reference:
        raise ResearchReadError("Research reference differs from stored content")
    return record


class ResearchStoreService:
    def __init__(
        self, db_path: Path | None = None, *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self._db_path = db_path
        self._clock = clock or (lambda: datetime.now(JST))

    def save(self, draft: ResearchDraft) -> ResearchRecord:
        # model_copy/model_construct can bypass nested document/source validation.
        draft = ResearchDraft.model_validate(draft.model_dump(mode="python"))
        initialize_database(self._db_path)
        with closing(connect_existing(self._db_path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                result = self._save(connection, draft)
                connection.commit()
                return result
            except BaseException:
                connection.rollback()
                raise

    def _save(self, connection: sqlite3.Connection, draft: ResearchDraft) -> ResearchRecord:
        payload = canonical_json(draft.document.model_dump(mode="json"))
        existing = connection.execute(
            "SELECT payload FROM company_research WHERE research_id=?", (draft.research_id,)
        ).fetchone()
        if existing is not None:
            if str(existing[0]) != payload:
                raise ResearchConflictError(f"immutable Research differs: {draft.research_id}")
            return load_research(connection, draft.research_id)
        # New authoring only: historical reads and same-content retries retain their snapshot.
        sources = {source.source_id: source for source in draft.document.sources}
        for source in sources.values():
            if locator_error := source.authoring_locator_error():
                raise ValueError(locator_error)
        for fact in draft.document.facts:
            if fact.postdates_cited_retrievals(sources):
                raise ValueError(
                    f"market_price {fact.fact_id} postdates all cited source retrievals"
                )
        now = _datetime(self._clock())
        for fact in draft.document.facts:
            if fact.close_date_follows_session_cutoff(now):
                raise ValueError("market_price close date follows the available session")
            if fact.date_only_close_postdates_cited_retrievals(sources):
                raise ValueError(
                    f"market_price {fact.fact_id} close date postdates all cited source retrievals"
                )
        # Compare the current head under the same write transaction, not its ancestors.
        latest = latest_research_id(
            connection,
            draft.document.ticker,
            as_of=date.max,
            known_at=datetime.max.replace(tzinfo=JST),
        )
        expected = draft.prior_research_ref
        if latest != (None if expected is None else expected.research_id):
            raise ResearchConflictError(f"new Research must follow latest: {latest}")
        if expected is not None:
            head_as_of, head_recorded_at, head_sha256 = connection.execute(
                "SELECT as_of, recorded_at, payload_sha256 FROM company_research "
                "WHERE research_id=?",
                (expected.research_id,),
            ).fetchone()
            if head_sha256 != expected.payload_sha256:
                raise ResearchConflictError(f"new Research must follow latest: {latest}")
            head_day, head_instant = date.fromisoformat(head_as_of), _datetime(head_recorded_at)
            if (
                draft.document.as_of < head_day
                or now < head_instant
                or (draft.document.as_of, now, draft.research_id)
                <= (head_day, head_instant, expected.research_id)
            ):
                raise ResearchConflictError("new Research must advance as_of/time/revision order")
        record = ResearchRecord(
            reference=ResearchRef(
                research_id=draft.research_id, payload_sha256=research_sha256(draft.document)
            ),
            recorded_at=now,
            prior_research_ref=None,
            document=draft.document,
        )
        connection.execute(
            "INSERT INTO company_research(research_id,ticker,as_of,recorded_at,"
            "payload,payload_sha256) "
            "VALUES (?,?,?,?,?,?)",
            (
                draft.research_id,
                draft.document.ticker,
                draft.document.as_of.isoformat(),
                now.isoformat(),
                payload,
                record.reference.payload_sha256,
            ),
        )
        return record

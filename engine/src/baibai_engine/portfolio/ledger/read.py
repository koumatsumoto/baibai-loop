"""資本・取引事実を読む工程へ共通snapshotを産み、壊れた台帳の空表示を止める。

connectionとtransactionはcallerが所有する。読取専用consumerとwriterが同じ
再構築・stored-value契約を使い、初期化・commit・rollbackはここで行わない。
"""

from __future__ import annotations

import json
import sqlite3

from baibai_engine.portfolio.ledger.events import PortfolioLedgerDocument
from baibai_engine.storage.sqlite.read import written_schema_version


class LedgerConflictError(ValueError):
    """The stored ledger or requested replacement conflicts with canonical state."""


class LedgerSchemaError(RuntimeError):
    """The canonical ledger tables are incomplete."""


def _require_schema(connection: sqlite3.Connection) -> bool:
    required = connection.execute(
        "SELECT COUNT(*) FROM sqlite_schema WHERE type='table' "
        "AND name IN ('ledger_event', 'ledger_meta')"
    ).fetchone()[0]
    if required == 2:
        return True
    if written_schema_version(connection) is None:
        return False
    raise LedgerSchemaError("application DB ledger schema is incomplete")


def _read_ordered_events(connection: sqlite3.Connection) -> list[dict[str, object]]:
    rows = connection.execute(
        """
        SELECT event_id,payload,occurred_at,append_seq FROM ledger_event
        ORDER BY occurred_at ASC, same_instant_order ASC, append_seq ASC
        """
    )
    events = []
    previous_at: str | None = None
    previous_seq = 0
    for event_id, payload, occurred_at, append_seq in rows:
        # 遅れて届いた事実は過去に挿入できるが、同時刻の FIFO は追記順を守る。
        if occurred_at == previous_at and append_seq <= previous_seq:
            raise LedgerConflictError(
                "ledger same-instant replay order conflicts with append order"
            )
        previous_at, previous_seq = occurred_at, append_seq
        event = json.loads(str(payload))
        if not isinstance(event, dict):
            raise LedgerConflictError("ledger event payload must be an object")
        if event.get("event_id") != str(event_id):
            raise LedgerConflictError("ledger event identity differs from payload")
        events.append(event)
    return events


def load_ledger_document(connection: sqlite3.Connection) -> PortfolioLedgerDocument | None:
    """Read one canonical replay document; only an unimported ledger is absent."""
    if not _require_schema(connection):
        return None
    meta = connection.execute("SELECT payload FROM ledger_meta WHERE singleton = 1").fetchone()
    if meta is None:
        orphaned = connection.execute("SELECT EXISTS(SELECT 1 FROM ledger_event)").fetchone()[0]
        if orphaned:
            raise LedgerConflictError("ledger rows exist without metadata")
        return None
    raw = json.loads(str(meta[0]))
    if not isinstance(raw, dict):
        raise LedgerConflictError("ledger metadata payload must be an object")
    raw["events"] = _read_ordered_events(connection)
    return PortfolioLedgerDocument.model_validate(raw)


def load_ledger_in_transaction(
    connection: sqlite3.Connection,
) -> tuple[PortfolioLedgerDocument, int]:
    """Read a required document and its physical append head in the caller's transaction."""
    document = load_ledger_document(connection)
    if document is None:
        raise LedgerConflictError("ledger has not been imported")
    head = connection.execute("SELECT coalesce(max(append_seq), 0) FROM ledger_event").fetchone()[0]
    return document, int(head)

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from tests.helpers.db_seed import seed_ledger
from tests.helpers.ledger import load_portfolio_ledger

from baibai_engine.portfolio.ledger.events import (
    ContributionEvent,
    PortfolioLedgerDocument,
    ReservationEvent,
)
from baibai_engine.portfolio.ledger.read import LedgerConflictError
from baibai_engine.portfolio.ledger.store import LedgerStoreService
from baibai_engine.storage.sqlite.application.write import initialize_database

FIXTURE = Path("tests/fixtures/portfolio-ledger/representative.yaml")


def test_late_event_is_physically_appended_but_replayed_by_time(tmp_path: Path) -> None:
    path = tmp_path / "app.sqlite"
    source = _store_fixture()
    service = LedgerStoreService(path)
    seed_ledger(path, source)
    head = service.load_with_head()[1]
    occurred_at = source.events[1].occurred_at + timedelta(seconds=1)
    event = ContributionEvent(
        event_id="human-contribution-late",
        occurred_at=occurred_at.isoformat(),
        type="contribution",
        amount_yen=100,
    )
    insertion_index = next(
        index for index, existing in enumerate(source.events) if existing.occurred_at > occurred_at
    )
    replacement = source.model_copy(
        update={
            "events": (
                *source.events[:insertion_index],
                event,
                *source.events[insertion_index:],
            )
        }
    )

    result = service.apply_document(
        expected_head=head,
        expected_document=source,
        replacement=replacement,
    )

    assert result.append_head == head + 1
    assert result.event_ids == (event.event_id,)
    assert service.load() == replacement
    with closing(sqlite3.connect(path)) as connection:
        assert (
            connection.execute(
                "SELECT append_seq FROM ledger_event WHERE event_id = ?", (event.event_id,)
            ).fetchone()[0]
            == head + 1
        )


def test_new_same_instant_event_gets_tail_ordinal(tmp_path: Path) -> None:
    path = tmp_path / "app.sqlite"
    source = _store_fixture()
    service = LedgerStoreService(path)
    seed_ledger(path, source)
    same_at = source.events[2].occurred_at
    same_events = [item for item in source.events if item.occurred_at == same_at]
    event = ContributionEvent(
        event_id="human-contribution-same-instant",
        occurred_at=same_at.isoformat(),
        type="contribution",
        amount_yen=100,
    )
    insertion_index = (
        max(index for index, item in enumerate(source.events) if item.occurred_at == same_at) + 1
    )
    replacement = source.model_copy(
        update={
            "events": (*source.events[:insertion_index], event, *source.events[insertion_index:])
        }
    )

    service.apply_document(
        expected_head=service.load_with_head()[1],
        expected_document=source,
        replacement=replacement,
    )
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute(
            "SELECT same_instant_order FROM ledger_event WHERE event_id = ?",
            (event.event_id,),
        ).fetchone()[0] == len(same_events)


def test_stale_apply_and_event_rewrite_are_no_write(tmp_path: Path) -> None:
    path = tmp_path / "app.sqlite"
    source = _store_fixture()
    service = LedgerStoreService(path)
    seed_ledger(path, source)
    changed_event = source.events[1].model_copy(update={"event_id": "rewritten"})
    replacement = source.model_copy(
        update={"events": (source.events[0], changed_event, *source.events[2:])}
    )

    with pytest.raises(LedgerConflictError, match="removed"):
        service.apply_document(
            expected_head=service.load_with_head()[1],
            expected_document=source,
            replacement=replacement,
        )
    with pytest.raises(LedgerConflictError, match="stale"):
        service.apply_document(
            expected_head=service.load_with_head()[1] + 1,
            expected_document=source,
            replacement=source,
        )
    assert service.load() == source


def test_decision_reference_is_indexed_without_domain_specific_foreign_key(tmp_path: Path) -> None:
    path = tmp_path / "app.sqlite"
    source = _store_fixture()
    service = LedgerStoreService(path)
    seed_ledger(path, source)
    template = next(item for item in source.events if isinstance(item, ReservationEvent))
    native = template.model_copy(
        update={
            "event_id": "human-open-assessment",
            "reservation_id": "reservation-assessment",
            "order_id": "order-assessment",
            "decision_reference": "capital-allocation-assessment-20260719-2331",
            "occurred_at": source.as_of,
            "expires_at": source.as_of + timedelta(days=1),
        }
    )
    replacement = source.model_copy(update={"events": (*source.events, native)})

    service.apply_document(
        expected_head=service.load_with_head()[1],
        expected_document=source,
        replacement=replacement,
    )
    with closing(sqlite3.connect(path)) as connection:
        assert (
            connection.execute(
                "SELECT decision_reference FROM ledger_event WHERE event_id = ?",
                (native.event_id,),
            ).fetchone()[0]
            == "capital-allocation-assessment-20260719-2331"
        )


def _store_fixture() -> PortfolioLedgerDocument:
    return load_portfolio_ledger(FIXTURE)


def test_ledger_queries_open_only_read_connections(tmp_path, monkeypatch):
    import baibai_engine.portfolio.ledger.store as store

    path = tmp_path / "app.sqlite"
    source = _store_fixture()
    seed_ledger(path, source)
    before = path.read_bytes()
    connect = store.connect_read_only
    observed = []

    def query_only(db_path):
        connection = connect(db_path)
        observed.append(connection.execute("PRAGMA query_only").fetchone()[0])
        return connection

    def no_writer(*args, **kwargs):
        pytest.fail("ledger query opened a writer or initialized the store")

    monkeypatch.setattr(store, "connect_read_only", query_only)
    monkeypatch.setattr(store, "connect_existing", no_writer)
    service = LedgerStoreService(path)
    assert service.load() == source
    assert service.load_with_head() == (source, len(source.events))
    assert observed == [1, 1]
    assert path.read_bytes() == before


@pytest.mark.parametrize("unwritten", [True, False], ids=["unwritten", "initialized-unimported"])
def test_optional_reader_distinguishes_unimported_from_required_ledger(tmp_path, unwritten):
    from baibai_engine.portfolio.ledger.read import load_ledger_document, load_ledger_in_transaction
    from baibai_engine.storage.sqlite.application.read import connect_read_only

    path = tmp_path / "app.sqlite"
    if unwritten:
        sqlite3.connect(path).close()
    else:
        initialize_database(path)
    with closing(connect_read_only(path)) as connection:
        assert load_ledger_document(connection) is None
        with pytest.raises(LedgerConflictError, match="not been imported"):
            load_ledger_in_transaction(connection)


@pytest.mark.parametrize(
    ("damage", "error"),
    [
        ("DROP TABLE ledger_meta", RuntimeError),
        ("DROP TABLE ledger_event", RuntimeError),
        ("ALTER TABLE ledger_meta RENAME COLUMN payload TO lost_payload", sqlite3.OperationalError),
        ("DELETE FROM ledger_meta", LedgerConflictError),
        ("UPDATE ledger_meta SET payload='[]'", ValueError),
        ("UPDATE ledger_event SET payload=json_set(payload,'$.type','invalid')", ValueError),
    ],
    ids=[
        "missing-meta-table",
        "missing-event-table",
        "missing-column",
        "orphaned-rows",
        "invalid-meta",
        "invalid-event",
    ],
)
def test_shared_reader_rejects_damaged_canonical_state(tmp_path, damage, error):
    from baibai_engine.portfolio.ledger.read import load_ledger_document
    from baibai_engine.storage.sqlite.application.read import connect_read_only

    path = tmp_path / "app.sqlite"
    seed_ledger(path, _store_fixture())
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute(damage)
    with closing(connect_read_only(path)) as connection, pytest.raises(error):
        load_ledger_document(connection)


def test_ledger_service_uses_shared_reader_validation(tmp_path):

    path = tmp_path / "app.sqlite"
    document = _store_fixture()
    seed_ledger(path, document)
    assert LedgerStoreService(path).load() == document
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("DELETE FROM ledger_meta")
    with pytest.raises(LedgerConflictError, match="without metadata"):
        LedgerStoreService(path).load()


def test_reader_preserves_callers_snapshot_while_another_connection_appends(tmp_path):
    from baibai_engine.portfolio.ledger.read import load_ledger_in_transaction
    from baibai_engine.storage.sqlite.application.read import connect_read_only

    path = tmp_path / "app.sqlite"
    source = _store_fixture()
    seed_ledger(path, source)
    with closing(sqlite3.connect(path)) as setup:
        setup.execute("PRAGMA journal_mode=WAL")
    event = ContributionEvent(
        type="contribution",
        event_id="concurrent-contribution",
        occurred_at=source.as_of.isoformat(),
        amount_yen=100,
    )
    replacement = source.model_copy(update={"events": (*source.events, event)})
    with closing(connect_read_only(path)) as reader:
        reader.execute("BEGIN")
        before, head = load_ledger_in_transaction(reader)
        LedgerStoreService(path).apply_document(
            expected_head=head,
            expected_document=source,
            replacement=replacement,
        )
        assert load_ledger_in_transaction(reader) == (before, head)
        assert reader.in_transaction
        assert reader.execute("PRAGMA query_only").fetchone()[0] == 1
    assert LedgerStoreService(path).load_with_head() == (replacement, head + 1)
    assert LedgerStoreService(path).load() == replacement


def test_ledger_persists_capital_without_a_price_table(tmp_path):
    path = tmp_path / "app.sqlite"
    source = _store_fixture()
    seed_ledger(path, source)
    assert LedgerStoreService(path).load() == source
    with closing(sqlite3.connect(path)) as connection:
        assert (
            connection.execute(
                "SELECT name FROM sqlite_schema WHERE name='ledger_market_price'"
            ).fetchone()
            is None
        )
    assert "market_prices" not in source.model_dump()


@pytest.mark.parametrize("indexed_reference", [None, "retained-buy-reference"])
def test_related_events_follow_retained_payload_with_an_empty_reference_index(
    tmp_path: Path, indexed_reference: str | None
) -> None:
    from baibai_engine.portfolio.ledger.read import related_decision_events
    from baibai_engine.storage.sqlite.application.read import connect_read_only

    path = tmp_path / "app.sqlite"
    source = PortfolioLedgerDocument.model_validate(
        {
            "schema_version": 3,
            "portfolio_scope": "repository_only",
            "as_of": "2026-10-05T18:00:00+09:00",
            "events": [
                {
                    "event_id": "opening",
                    "type": "opening_balance",
                    "occurred_at": "2026-10-01T09:00:00+09:00",
                    "amount_yen": 1_000_000,
                },
                {
                    "event_id": "order",
                    "type": "reservation",
                    "occurred_at": "2026-10-01T10:00:00+09:00",
                    "reservation_id": "saved-reservation",
                    "order_id": "saved-order",
                    "ticker": "1234",
                    "sector": "synthetic",
                    "decision_reference": "retained-buy-reference",
                    "quantity": 200,
                    "price_guard_yen": "1000",
                },
                {
                    "event_id": "fill",
                    "type": "execution",
                    "occurred_at": "2026-10-02T10:00:00+09:00",
                    "execution_id": "saved-fill",
                    "reservation_id": "saved-reservation",
                    "ticker": "1234",
                    "side": "buy",
                    "quantity": 100,
                    "price_yen": "900",
                },
                {
                    "event_id": "other-order",
                    "type": "reservation",
                    "occurred_at": "2026-10-02T11:00:00+09:00",
                    "reservation_id": "other-reservation",
                    "order_id": "other-order",
                    "ticker": "1234",
                    "sector": "synthetic",
                    "decision_reference": "other-reference",
                    "quantity": 100,
                    "price_guard_yen": "1000",
                },
                {
                    "event_id": "release",
                    "type": "release",
                    "occurred_at": "2026-10-05T10:00:00+09:00",
                    "reservation_id": "saved-reservation",
                    "reason": "cancelled",
                },
            ],
        }
    )
    seed_ledger(path, source)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE ledger_event SET decision_reference=? WHERE event_id='order'",
            (indexed_reference,),
        )
    before = path.read_bytes()
    assert LedgerStoreService(path).load() == source
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        arguments = {
            "reference": "retained-buy-reference",
            "ticker": "1234",
            "append_head": len(source.events),
            "as_of": source.as_of.date(),
        }
        assert related_decision_events(connection, **arguments) == (
            source.events[1],
            source.events[2],
            source.events[4],
        )
        for limits in (
            {"append_head": 3},
            {"as_of": source.events[2].occurred_at.date()},
        ):
            assert related_decision_events(connection, **(arguments | limits)) == (
                source.events[1],
                source.events[2],
            )
        assert (
            related_decision_events(
                connection, **(arguments | {"reference": "unrecorded-reference"})
            )
            == ()
        )
    assert path.read_bytes() == before


def test_apply_without_an_existing_store_does_not_bootstrap_a_new_ledger(tmp_path):
    path = tmp_path / "absent" / "app.sqlite"
    source = _store_fixture()
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        LedgerStoreService(path).apply_document(
            expected_head=0,
            expected_document=source,
            replacement=source,
        )
    assert not path.parent.exists()


def test_concurrent_confirmed_drafts_append_only_one_event(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from baibai_engine.portfolio.ledger.drafts import apply_draft, build_event_draft

    path = tmp_path / "app.sqlite"
    document = _store_fixture()
    seed_ledger(path, document)
    barrier = Barrier(2)

    def writer(identity):
        service = LedgerStoreService(path)
        draft = build_event_draft(
            service,
            ContributionEvent(
                type="contribution",
                event_id=identity,
                occurred_at=document.as_of,
                amount_yen=1000,
            ),
        )
        barrier.wait(timeout=10)
        try:
            apply_draft(service, draft, human_confirmed=True)
        except LedgerConflictError as error:
            return str(error)
        return "saved"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(writer, ("first", "second"))) == ["saved", "stale ledger draft"]
    saved, head = LedgerStoreService(path).load_with_head()
    assert head == len(document.events) + 1
    assert saved.events[:-1] == document.events

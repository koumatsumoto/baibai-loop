"""Offline L1 replay uses only complete selected originals and replaces exact L2 keys."""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from tests.helpers.external_assessment_html import (
    kabumap_html,
    monex_html,
    official_html,
    rakuten_html,
)
from tests.helpers.external_assessment_responses import seed_response
from tests.helpers.native_receipt_fixture import seed_native_receipts

from baibai_engine.cli.external_assessment import main as assessment_main
from baibai_engine.data_collection.receipts.public_pages.contract import (
    EQUITY_WEB_SOURCE_RESPONSES_DDL,
)
from baibai_engine.data_collection.receipts.public_pages.receipts import read_responses
from baibai_engine.machine_analysis.observations.external_assessments.identity import (
    MODEL_VALUATION_TABLE,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization import (
    ParseError,
    kabumap,
    monex,
    rakuten,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)
from baibai_engine.machine_analysis.observations.external_assessments.rebuild import (
    rebuild_attempts,
)
from baibai_engine.machine_analysis.observations.external_assessments.store import save_observations
from baibai_engine.storage.sqlite.source_cache.schema import SQLiteSchemaError, open_connection

RECEIVED = datetime(2026, 10, 10, 16, 30, 12, 345678, tzinfo=UTC)


def _capture_store():
    conn = sqlite3.connect(":memory:")
    conn.executescript(EQUITY_WEB_SOURCE_RESPONSES_DDL)
    return closing(conn)


def _originals(conn):
    return read_responses(
        conn,
        [
            row[0]
            for row in conn.execute(
                "SELECT receipt_id FROM equity_web_source_responses ORDER BY receipt_id"
            )
        ],
    )


def _raw_bytes(mirror, fixed):
    return tuple(
        (mirror / obj.key).read_bytes()
        for part in fixed.dataset_manifest("equity_web.source_responses").partitions
        for obj in part.objects
    )


def _capture(
    conn,
    *,
    source="monex",
    ticker="7203",
    attempt=None,
    role="page",
    parent=None,
    body=None,
    encoding="shift_jis",
    at=RECEIVED,
    url=None,
):
    attempt = str(uuid.uuid4()) if attempt is None else attempt
    if url is None:
        url = (
            rakuten.IFRAME_BASE + rakuten.IFRAME_PARAMETER + ticker + ".T"
            if role == "iframe"
            else {"monex": monex, "rakuten": rakuten, "kabumap": kabumap}[source].public_url(ticker)
        )
    if body is None:
        text = (
            rakuten_html(ticker)
            if role == "iframe"
            else monex_html(ticker)
            if source == "monex"
            else official_html(ticker)
            if source == "rakuten"
            else kabumap_html(ticker)
        )
        body = text.encode(encoding)
    receipt_id = seed_response(
        conn,
        attempt_id=attempt,
        source=source,
        requested_ticker=ticker,
        role=role,
        parent_receipt_id=parent,
        requested_url=url,
        received_at_utc=at,
        selected_encoding=encoding,
        body=body,
    )
    return attempt, receipt_id


def _responses(conn, attempt):
    ids = [
        row[0]
        for row in conn.execute(
            "SELECT receipt_id FROM equity_web_source_responses WHERE attempt_id=? ORDER BY receipt_id",
            (attempt,),
        )
    ]
    return read_responses(conn, ids)


def _pair(conn, *, ticker="7203", at=RECEIVED):
    attempt = str(uuid.uuid4())
    _, page = _capture(conn, source="rakuten", ticker=ticker, attempt=attempt, at=at)
    _capture(
        conn,
        source="rakuten",
        ticker=ticker,
        attempt=attempt,
        role="iframe",
        parent=page,
        at=at + timedelta(seconds=2),
    )
    return attempt


@pytest.mark.parametrize(
    ("source", "expected_version", "time_shift"),
    [
        ("monex", "monex-theory-4", 0),
        ("kabumap", "kabumap-quants-5", 0),
        ("rakuten", "rakuten-rating-5", 2),
    ],
)
def test_each_captured_source_decodes_its_original_bytes_encoding_and_time(
    tmp_path, source, expected_version, time_shift
):
    with _capture_store() as conn:
        ticker = "130A" if source == "kabumap" else "7203"
        attempt = (
            _pair(conn) if source == "rakuten" else _capture(conn, source=source, ticker=ticker)[0]
        )
        responses = _responses(conn, attempt)
        assert all(response.selected_encoding == "shift_jis" for response in responses)
        for response in responses:
            expected_html = (
                rakuten_html(ticker)
                if response.role == "iframe"
                else monex_html(ticker)
                if source == "monex"
                else official_html(ticker)
                if source == "rakuten"
                else kabumap_html(ticker)
            )
            assert response.body == expected_html.encode("shift_jis")
            assert response.received_at_utc == RECEIVED + timedelta(
                seconds=2 if response.role == "iframe" else 0
            )
        observation = decode_attempt(responses)
        assert observation.ticker == ticker
        assert observation.parser_version == expected_version
        assert observation.fetched_at_utc == RECEIVED + timedelta(seconds=time_shift)


@pytest.mark.parametrize("source", ["monex", "kabumap", "rakuten"])
def test_missing_value_remains_null_in_a_typed_observation(tmp_path, source):
    with _capture_store() as conn:
        if source == "rakuten":
            attempt = str(uuid.uuid4())
            _, page = _capture(conn, source="rakuten", attempt=attempt)
            _capture(
                conn,
                source="rakuten",
                attempt=attempt,
                role="iframe",
                parent=page,
                body=rakuten_html(value="--").encode("shift_jis"),
            )
        else:
            text = monex_html(value="--") if source == "monex" else kabumap_html(cheap="NA/10")
            attempt = _capture(
                conn,
                source=source,
                ticker="130A" if source == "kabumap" else "7203",
                body=text.encode("shift_jis"),
            )[0]
        observation = decode_attempt(_responses(conn, attempt))
        value = (
            observation.consensus_target
            if source == "monex"
            else observation.undervaluation_score
            if source == "kabumap"
            else observation.rating
        )
        assert value is None


def test_rakuten_rejects_wrong_iframe_url_parent_and_cross_attempt(tmp_path):
    with _capture_store() as conn:
        attempt = _pair(conn)
        page, iframe = sorted(
            _responses(conn, attempt), key=lambda response: response.role == "iframe"
        )
        with pytest.raises(ParseError, match="source_identity"):
            decode_attempt((page, replace(iframe, requested_url=iframe.requested_url[:-2])))
        with pytest.raises(ParseError, match="parent_identity"):
            decode_attempt((page, replace(iframe, parent_receipt_id=str(uuid.uuid4()))))
        with pytest.raises(ParseError, match="attempt_identity"):
            decode_attempt((page, replace(iframe, attempt_id=str(uuid.uuid4()))))
        with pytest.raises(ParseError, match="incomplete_attempt"):
            decode_attempt((page,))
        with pytest.raises(ParseError, match="duplicate_receipt"):
            decode_attempt((page, page))
        with pytest.raises(ParseError, match="duplicate_response_role"):
            decode_attempt((page, replace(page, receipt_id=str(uuid.uuid4()))))


def test_strict_saved_encoding_and_malformed_html_fail_instead_of_normal_null(tmp_path):
    with _capture_store() as conn:
        attempt = _capture(conn)[0]
        response = _responses(conn, attempt)[0]
        with pytest.raises(ParseError, match="response_encoding"):
            decode_attempt((replace(response, selected_encoding="utf-8"),))
        with pytest.raises(ParseError, match="ticker_identity"):
            decode_attempt((replace(response, body=b"<html>no stock identity</html>"),))


def test_selected_replacement_matches_clean_parse_and_preserves_other_keys_and_l1(
    tmp_path, monkeypatch
):
    import requests

    monkeypatch.setattr(
        requests.sessions.Session,
        "request",
        lambda *_args, **_kwargs: pytest.fail("offline rebuild attempted a network call"),
    )
    target = tmp_path / "target.sqlite"
    clean = tmp_path / "clean.sqlite"
    with _capture_store() as conn:
        attempt = _capture(conn)[0]
        other_attempt = _capture(
            conn, ticker="9432", body=monex_html("9432", value="500円").encode("shift_jis")
        )[0]
        parsed = decode_attempt(_responses(conn, attempt))
        other = decode_attempt(_responses(conn, other_attempt))
        originals = _originals(conn)
    with _capture_store() as conn:
        clean_attempt = _capture(conn)[0]
        clean_originals = _originals(conn)
        clean_parsed = decode_attempt(clean_originals)
    open_connection(target).close()
    open_connection(clean).close()
    stale = parsed.model_copy(update={"consensus_target": 1.0})
    earlier = stale.model_copy(update={"fetched_at_utc": RECEIVED - timedelta(seconds=1)})
    save_observations(target, [stale, earlier, other])
    save_observations(clean, [clean_parsed])
    mirror, fixed = seed_native_receipts(target, originals, created_at=RECEIVED)
    clean_mirror, _ = seed_native_receipts(clean, clean_originals, created_at=RECEIVED)
    original_l1 = _raw_bytes(mirror, fixed)
    key = (parsed.ticker, parsed.fetched_at_utc.isoformat(timespec="microseconds"))
    rows = f"SELECT * FROM {MODEL_VALUATION_TABLE}"
    selected = rows + " WHERE (ticker, fetched_at_utc) = (?, ?)"
    unselected = rows + " WHERE (ticker, fetched_at_utc) != (?, ?) ORDER BY ticker, fetched_at_utc"
    with closing(sqlite3.connect(target)) as conn, closing(sqlite3.connect(clean)) as clean_conn:
        before = conn.execute(unselected, key).fetchall()
        assert len(before) == 2
        assert rebuild_attempts(target, attempt_ids=[attempt], mirror=mirror) == 1
        assert rebuild_attempts(clean, attempt_ids=[clean_attempt], mirror=clean_mirror) == 1
        expected = clean_conn.execute(selected, key).fetchone()
        assert expected is not None
        assert conn.execute(selected, key).fetchone() == expected
        assert conn.execute(unselected, key).fetchall() == before
        assert _raw_bytes(mirror, fixed) == original_l1


@pytest.mark.parametrize(
    ("invalid", "message"),
    [
        ("incomplete", "incomplete_attempt"),
        ("malformed", "ticker_identity"),
        ("missing", "not retained"),
        ("duplicate_output", "duplicate output key"),
    ],
)
def test_invalid_selected_attempt_leaves_l2_untouched(tmp_path, invalid, message):
    path = tmp_path / "market.sqlite"
    with _capture_store() as conn:
        valid = _capture(conn)[0]
        parsed = decode_attempt(_responses(conn, valid))
        if invalid == "incomplete":
            bad = _capture(conn, source="rakuten")[0]
        elif invalid == "malformed":
            bad = _capture(conn, ticker="9432", body=b"<html>invalid</html>")[0]
        elif invalid == "missing":
            bad = str(uuid.uuid4())
        else:
            bad = _capture(conn)[0]
        originals = _originals(conn)
    open_connection(path).close()
    stale = parsed.model_copy(update={"consensus_target": 1.0})
    save_observations(path, [stale])
    mirror, _ = seed_native_receipts(path, originals, created_at=RECEIVED)
    with closing(sqlite3.connect(path)) as conn:
        before = conn.execute(f"SELECT * FROM {MODEL_VALUATION_TABLE}").fetchall()
    with pytest.raises(ValueError, match=message):
        rebuild_attempts(path, attempt_ids=[valid, bad], mirror=mirror)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute(f"SELECT * FROM {MODEL_VALUATION_TABLE}").fetchall() == before


def test_sql_failure_rolls_back_all_selected_keys(tmp_path):
    path = tmp_path / "market.sqlite"
    with _capture_store() as conn:
        first = _capture(conn, ticker="7203")[0]
        second = _capture(conn, ticker="9432")[0]
        first_parsed = decode_attempt(_responses(conn, first))
        second_parsed = decode_attempt(_responses(conn, second))
        originals = _originals(conn)
    open_connection(path).close()
    save_observations(
        path,
        [
            first_parsed.model_copy(update={"consensus_target": 1.0}),
            second_parsed.model_copy(update={"consensus_target": 2.0}),
        ],
    )
    mirror, fixed = seed_native_receipts(path, originals, created_at=RECEIVED)
    with closing(sqlite3.connect(path)) as conn:
        before = conn.execute(f"SELECT * FROM {MODEL_VALUATION_TABLE} ORDER BY ticker").fetchall()
        raw_before = _raw_bytes(mirror, fixed)
        conn.execute(
            f"CREATE TRIGGER fail_second_insert BEFORE INSERT ON {MODEL_VALUATION_TABLE} "
            "WHEN NEW.ticker='9432' BEGIN SELECT RAISE(ABORT, 'injected'); END"
        )
        conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        rebuild_attempts(path, attempt_ids=[first, second], mirror=mirror)
    with closing(sqlite3.connect(path)) as conn:
        assert (
            conn.execute(f"SELECT * FROM {MODEL_VALUATION_TABLE} ORDER BY ticker").fetchall()
            == before
        )
        assert _raw_bytes(mirror, fixed) == raw_before


def test_missing_db_and_old_schema_are_never_bootstrapped(tmp_path):
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        rebuild_attempts(missing, attempt_ids=[str(uuid.uuid4())])
    assert not missing.exists()
    sqlite3.connect(missing).close()
    with pytest.raises(SQLiteSchemaError):
        rebuild_attempts(missing, attempt_ids=[str(uuid.uuid4())])


def test_cli_requires_unique_explicit_attempts_and_rebuilds_multiple(tmp_path, capsys):
    path = tmp_path / "market.sqlite"
    with _capture_store() as conn:
        first = _capture(conn, ticker="7203")[0]
        second = _capture(conn, source="kabumap", ticker="130A")[0]
        originals = _originals(conn)
        observations = [decode_attempt(_responses(conn, aid)) for aid in (first, second)]
    open_connection(path).close()
    save_observations(path, observations)
    mirror, _ = seed_native_receipts(path, originals, created_at=RECEIVED)
    args = [
        "rebuild-raw",
        "--db",
        str(path),
        "--mirror",
        str(mirror),
        "--attempt-id",
        first,
        "--attempt-id",
        second,
    ]
    assert assessment_main(args) == 0
    assert '"observations_rebuilt": 2' in capsys.readouterr().out
    assert assessment_main([*args, "--attempt-id", first]) == 1
    assert "rebuild failed" in capsys.readouterr().err

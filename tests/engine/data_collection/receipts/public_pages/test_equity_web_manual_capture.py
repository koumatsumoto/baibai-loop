"""Manual acquisition retains canonical bytes and imports only selected attempts."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import pytest
from tests.helpers.external_assessment_html import (
    kabumap_html,
    monex_html,
    official_html,
)
from tests.helpers.external_assessment_http import BytesSession, _original
from tests.helpers.external_assessment_publication import pair_responses

import baibai_engine.data_collection.transport.public_pages as source_http
import baibai_jobs.acquisition.external_assessments.cli as cli
import baibai_jobs.acquisition.external_assessments.collection as collection
from baibai_engine.data_collection.receipts.public_pages.capture import (
    EquityWebCapture,
    NotSourceCaptureError,
    load_capture,
    save_capture,
)
from baibai_engine.data_collection.receipts.public_pages.models import EquityWebSourceResponse
from baibai_engine.machine_analysis.observations.external_assessments.normalization import (
    ParseError,
    rakuten,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection


def test_active_manual_collect_preserves_bytes_and_cannot_import(monkeypatch, tmp_path, capsys):
    bodies = (
        monex_html(value="--").encode(),
        kabumap_html("7203").encode("shift_jis"),
    )
    client = BytesSession(
        [
            (200, body, {"Content-Type": "text/html; charset=" + encoding})
            for body, encoding in zip(bodies, ("utf-8", "shift_jis"), strict=True)
        ]
    )
    original_collect = collection.collect
    monkeypatch.setattr(source_http, "MIN_REQUEST_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(
        collection,
        "collect",
        lambda *args, **kwargs: original_collect(*args, session=client, **kwargs),
    )
    output = tmp_path / "capture.json"
    before = datetime.now(UTC)
    assert (
        cli.main(
            [
                "collect",
                "--tickers",
                "7203",
                "--source",
                "monex",
                "--source",
                "kabumap",
                "--request-budget",
                "2",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    after = datetime.now(UTC)
    summary = json.loads(capsys.readouterr().out)
    assert summary["outcome_counts"] == {"observed": 2}
    capture = load_capture(output)
    assert tuple(response.body for response in capture.responses) == bodies
    assert tuple(response.role for response in capture.responses) == ("page", "page")
    assert tuple(response.selected_encoding.lower() for response in capture.responses) == (
        "utf-8",
        "shift_jis",
    )
    assert all(before <= response.received_at_utc <= after for response in capture.responses)
    assert all(response.parent_receipt_id is None for response in capture.responses)
    assert capture.selected_attempt_ids == (
        capture.responses[0].attempt_id,
        capture.responses[1].attempt_id,
    )
    assert all(kwargs["allow_redirects"] is False for _, kwargs in client.calls)

    database = tmp_path / "market.sqlite"
    open_connection(database).close()
    before_db = database.read_bytes()
    monkeypatch.setattr(collection, "collect", lambda *a, **k: pytest.fail("import used network"))
    with pytest.raises(SystemExit, match="2"):
        cli.main(["import", "--input", str(output), "--db", str(database)])
    assert database.read_bytes() == before_db
    assert load_capture(output) == capture


def test_parse_failure_originals_are_retained_but_non200_has_no_body(monkeypatch, tmp_path, capsys):
    client = BytesSession(
        [
            (200, b"<html>bad ticker identity</html>", {"Content-Type": "text/html"}),
            (500, b"not a captured response", {}),
        ]
    )
    original_collect = collection.collect
    monkeypatch.setattr(source_http, "MIN_REQUEST_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(
        collection,
        "collect",
        lambda *args, **kwargs: original_collect(*args, session=client, **kwargs),
    )
    output = tmp_path / "failed.json"
    assert (
        cli.main(
            [
                "collect",
                "--tickers",
                "7203",
                "--source",
                "monex",
                "--source",
                "kabumap",
                "--output",
                str(output),
            ]
        )
        == 1
    )
    summary = json.loads(capsys.readouterr().out)
    assert summary["outcome_counts"] == {"parse_failure": 1, "http_failure": 1}
    capture = load_capture(output)
    assert len(capture.responses) == 1
    assert capture.selected_attempt_ids == ()
    assert capture.responses[0].body == b"<html>bad ticker identity</html>"


def test_budget_interruption_retains_only_received_attempt(tmp_path):
    client = BytesSession(
        [(200, monex_html().encode(), {"Content-Type": "text/html; charset=utf-8"})]
    )
    received = []
    result = collection.collect(
        ["7203"],
        sources=("monex", "kabumap"),
        request_budget=1,
        session=client,
        on_received_html=received.append,
    )
    assert result.stop_reason == "request_budget"
    assert [item.status for item in result.outcomes] == ["observed", "not_attempted"]
    assert len(received) == 1
    assert received[0].attempt_id == result.outcomes[0].attempt_id
    assert received[0].role == "page"
    path = tmp_path / "first-only.json"
    capture = EquityWebCapture(tuple(received), (received[0].attempt_id,))
    save_capture(path, capture)
    assert load_capture(path) == capture


def test_incomplete_selected_attempt_keeps_originals_but_cannot_decode(tmp_path):
    valid = _original(body=monex_html(value="--").encode())
    incomplete = EquityWebSourceResponse(
        receipt_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        source="rakuten",
        requested_ticker="7203",
        role="page",
        parent_receipt_id=None,
        requested_url=rakuten.public_url("7203"),
        received_at_utc=valid.received_at_utc,
        selected_encoding="utf-8",
        body=official_html().encode(),
    )
    path = tmp_path / "incomplete.json"
    save_capture(
        path,
        EquityWebCapture((valid, incomplete), (valid.attempt_id, incomplete.attempt_id)),
    )
    capture = load_capture(path)
    assert capture.responses == (valid, incomplete)
    assert capture.selected_attempt_ids == (valid.attempt_id, incomplete.attempt_id)
    with pytest.raises(ParseError, match="incomplete_attempt"):
        decode_attempt((incomplete,))


def test_incomplete_capture_cannot_borrow_iframe_from_other_capture(tmp_path):
    page, iframe = pair_responses(
        "rakuten", "7203", received_at_utc=datetime(2026, 10, 10, 7, tzinfo=UTC)
    )
    complete = tmp_path / "complete.json"
    save_capture(complete, EquityWebCapture((page, iframe), (page.attempt_id,)))
    assert decode_attempt(load_capture(complete).responses) is not None
    outer_only = tmp_path / "outer-only.json"
    save_capture(outer_only, EquityWebCapture((page,), (page.attempt_id,)))
    with pytest.raises(ParseError, match="incomplete_attempt"):
        decode_attempt(load_capture(outer_only).responses)


@pytest.mark.parametrize("change", ["bad_base64", "missing_selected", "duplicate_key"])
def test_invalid_capture_rejected(tmp_path, change):
    original = _original()
    path = tmp_path / "capture.json"
    save_capture(path, EquityWebCapture((original,), (original.attempt_id,)))
    payload = json.loads(path.read_text())
    if change == "bad_base64":
        payload["responses"][0]["body_base64"] = "@@@"
        path.write_text(json.dumps(payload))
    elif change == "missing_selected":
        payload["selected_attempt_ids"] = [str(uuid.uuid4())]
        path.write_text(json.dumps(payload))
    else:
        path.write_text(path.read_text().replace('"format":', '"format":"duplicate", "format":'))
    with pytest.raises(
        ValueError,
        match=r"capture response encoding|selected attempt ID|duplicate capture JSON field",
    ):
        load_capture(path)


def test_old_normalized_stage_is_explicitly_rejected_and_left_untouched(tmp_path):
    path = tmp_path / "old.json"
    old = json.dumps({"format": "external-assessment-staging-v1", "observations": []})
    path.write_text(old)
    with pytest.raises(NotSourceCaptureError):
        load_capture(path)
    assert path.read_text() == old

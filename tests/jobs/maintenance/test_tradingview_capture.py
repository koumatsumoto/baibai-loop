"""Explicit native receipt import retains original results before offline validation."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from mcp.types import CallToolResult
from tests.helpers.tradingview import DAY, PROVIDER_COLUMNS, payload, seed_snapshot, store, stored

from baibai_engine.data_collection.providers.tradingview.contract import (
    BATCH_TOOL,
    OFFICIAL_CONNECTOR_BATCH_TOOL,
)
from baibai_engine.data_collection.providers.tradingview.receipts import (
    TradingViewReceiptError,
    read_tool_results,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.acquisition.tradingview.cli import main
from baibai_jobs.integration.tradingview_receipts import diagnose_receipts
from baibai_jobs.maintenance.tradingview_capture import retain_capture

SATURDAY = DAY + timedelta(days=1)
RECEIVED = datetime(2026, 9, 19, 0, 5, tzinfo=UTC)


def weekend_store(path):
    store(path, 3)
    with closing(open_connection(path)) as conn, conn:
        conn.execute("INSERT INTO jquants_market_calendar VALUES (?,0)", (SATURDAY.isoformat(),))
    return path


def capture_file(
    tmp_path,
    *,
    result=None,
    identity="synthetic-call",
    symbols=("TSE:1000",),
    tool_name=BATCH_TOOL,
):
    if result is None:
        result = CallToolResult(isError=False, content=[], structuredContent=payload(list(symbols)))
    value = {
        "receipt_id": identity,
        "snapshot_date": SATURDAY.isoformat(),
        "master_asof": DAY.isoformat(),
        "tool_name": tool_name,
        "received_at_utc": RECEIVED.isoformat(),
        "requested_symbols": list(symbols),
        "requested_columns": PROVIDER_COLUMNS,
        "result": result.model_dump(mode="json", by_alias=True),
    }
    path = tmp_path / (identity + ".json")
    path.write_text(json.dumps(value, ensure_ascii=False))
    return path


def test_receive_cli_keeps_the_explicit_native_result_without_projecting(tmp_path, capsys):
    source = weekend_store(tmp_path / "source.sqlite")
    symbols = ("TSE:1000", "TSE:1001")
    body = payload(list(symbols), missing=["TSE:1001"])
    body["unknown_provider_metadata"] = {"unit": None, "period": None, "original": "そのまま"}
    result = CallToolResult.model_validate(
        {
            "_meta": {"native": True},
            "isError": False,
            "content": [{"type": "text", "text": "native\nreceipt"}],
            "structuredContent": body,
        }
    )
    captured = capture_file(
        tmp_path, result=result, symbols=symbols, tool_name=OFFICIAL_CONNECTOR_BATCH_TOOL
    )
    assert main(["receive", "--sqlite", str(source), "--capture", str(captured)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["l1_retained"] is True
    assert report["l2_updated"] is False
    assert retain_capture(source, captured)["receipt_id"] == report["receipt_id"]
    with closing(open_connection(source)) as conn:
        assert conn.execute("SELECT count(*) FROM tradingview_forecast_snapshots").fetchone() == (
            0,
        )
        assert conn.execute("SELECT count(*) FROM tradingview_source_receipts").fetchone() == (1,)
        saved = read_tool_results(conn, (report["receipt_id"],))[0]
        assert saved.tool_name == OFFICIAL_CONNECTOR_BATCH_TOOL
        assert saved.received_at_utc == RECEIVED
        assert saved.snapshot_date == SATURDAY
        assert saved.master_asof == DAY
        assert json.loads(saved.result_json)["structuredContent"] == body
        assert json.loads(saved.result_json)["_meta"] == {"native": True}


@pytest.mark.parametrize("kind", ["tool_error", "malformed_business_payload"])
def test_failed_native_result_stays_l1_without_replacing_l2(tmp_path, kind):
    path = weekend_store(tmp_path / "market.sqlite")
    seed_snapshot(path, ["TSE:1000"])
    before = stored(path)
    assert len(before) == 1
    success = capture_file(tmp_path, identity="good-call")
    assert retain_capture(path, success)["l2_updated"] is False
    assert stored(path) == before
    result = (
        CallToolResult(isError=True, content=[{"type": "text", "text": "HTTP 429"}])
        if kind == "tool_error"
        else CallToolResult(isError=False, content=[], structuredContent={"unexpected": None})
    )
    bad_file = capture_file(tmp_path, result=result, identity="failed-call")
    bad = retain_capture(path, bad_file)["receipt_id"]
    shape = diagnose_receipts(path, SATURDAY, [bad])
    assert shape["selected_receipts"] == 1
    assert shape["receipt_outcomes"] == (
        {"provider_http_429": 1} if kind == "tool_error" else {"malformed_envelope": 1}
    )
    with closing(open_connection(path)) as conn:
        assert conn.execute("SELECT count(*) FROM tradingview_source_receipts").fetchone() == (3,)
    assert stored(path) == before


def test_receive_requires_existing_store_and_keeps_capture_timestamp(tmp_path, capsys):
    captured = capture_file(tmp_path)
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        retain_capture(missing, captured)
    assert main(["receive", "--sqlite", str(missing), "--capture", str(captured)]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "TradingView receipt import failed; category=storage\n"
    assert not missing.exists()
    path = weekend_store(tmp_path / "market.sqlite")
    receipt_id = retain_capture(path, captured)["receipt_id"]
    with closing(open_connection(path)) as conn:
        assert read_tool_results(conn, (receipt_id,))[0].received_at_utc == RECEIVED


def test_other_tool_result_is_not_relabelled_as_a_batch(tmp_path):
    path = weekend_store(tmp_path / "market.sqlite")
    captured = capture_file(tmp_path, tool_name="mcp_tv_get_forecasts")
    receipt_id = retain_capture(path, captured)["receipt_id"]
    with pytest.raises(ValueError, match="fixed forecast request"):
        diagnose_receipts(path, SATURDAY, [receipt_id])
    with closing(open_connection(path)) as conn:
        assert read_tool_results(conn, (receipt_id,))[0].tool_name == "mcp_tv_get_forecasts"
        assert conn.execute("SELECT count(*) FROM tradingview_forecast_snapshots").fetchone() == (
            0,
        )


def test_receive_does_not_print_invalid_capture_or_its_path(tmp_path, capsys):
    capture = tmp_path / "private.json"
    capture.write_text('{"url":"https://private.example","access_token":"private"}')
    source = tmp_path / "source.sqlite"
    with pytest.raises(TradingViewReceiptError):
        retain_capture(source, capture)
    assert main(["receive", "--sqlite", str(source), "--capture", str(capture)]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "TradingView receipt import failed; category=storage\n"


def test_receive_hides_unexpected_errors(monkeypatch, capsys):
    def fail(*_):
        raise RuntimeError("private")

    monkeypatch.setattr("baibai_jobs.acquisition.tradingview.cli.retain_capture", fail)
    assert main(["receive", "--sqlite", "private.sqlite", "--capture", "private.json"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "TradingView receipt import failed; category=internal\n"

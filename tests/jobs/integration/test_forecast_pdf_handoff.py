"""Forecast-only primary receipts use the same handoff as actual PDF receipts."""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from tests.engine.machine_analysis.observations.financials.test_forecast_pdf import (
    JP_HEADER,
    JP_TABLE,
)

from baibai_engine.machine_analysis.observations.financials.pdf_statement_reader import (
    read_forecast_pdfs,
    read_pdf_statements,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.acquisition.financial_pdfs import receive
from baibai_jobs.integration.jpx_handoff import import_handoff


@pytest.mark.parametrize("supported", [True, False])
def test_forecast_handoff_receipt_clock_identity_and_scope(tmp_path, monkeypatch, supported):
    url = "https://www2.jpx.co.jp/disc/99990/140120261113123456.pdf"
    body = b"%PDF-synthetic-forecast"
    digest = hashlib.sha256(body).hexdigest()
    captured = datetime(2026, 12, 25, 1, tzinfo=UTC)
    (tmp_path / "capture.pdf").write_bytes(body)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "file": "capture.pdf",
                    "requested_url": url,
                    "request_started_at": (captured - timedelta(seconds=1)).isoformat(),
                    "captured_at": captured.isoformat(),
                    "http_status": 200,
                    "content_type": "application/pdf",
                    "sha256": digest,
                }
            ]
        )
    )

    class Reader:
        def __init__(self, source):
            self.pages = [
                SimpleNamespace(extract_text=lambda: JP_HEADER + (JP_TABLE if supported else ""))
            ]

    monkeypatch.setattr("pypdf.PdfReader", Reader)
    handoff = tmp_path / "handoff"
    report = receive(manifest, handoff, purpose="forecast")
    target = tmp_path / "target.sqlite"
    result = import_handoff(
        handoff / "receipts.sqlite",
        target,
        tuple(report["bundle_ids"]),
        collection="financial_statements",
    )
    assert result.complete is supported
    assert result.report["raw_rows_added"] == 2
    with closing(open_connection(target)) as conn:
        assert read_pdf_statements(conn, as_of=date(2026, 12, 24)) == {}
        assert (
            read_forecast_pdfs(
                conn, as_of=date(2026, 12, 24), known_at=captured - timedelta(seconds=1)
            )
            == {}
        )
        assert read_forecast_pdfs(conn, as_of=date(2026, 11, 12), known_at=captured) == {}
        assert (
            read_forecast_pdfs(conn, as_of=date(2026, 12, 24), tickers=["8888"], known_at=captured)
            == {}
        )
        (item,) = read_forecast_pdfs(conn, as_of=date(2026, 12, 24), known_at=captured)["9999"]
        assert item.source_sha256 == digest
        assert item.source_url == url
        assert item.disclosure_number == "20261113123456"
        assert item.resource_name == "forecast:20261113123456"
        assert item.received_at == captured
        assert (item.kind == "range") is supported
    with pytest.raises(ValueError, match="purpose"):
        receive(manifest, tmp_path / "invalid", collection="capital_actions", purpose="forecast")

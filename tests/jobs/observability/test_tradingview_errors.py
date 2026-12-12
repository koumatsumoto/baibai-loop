"""TradingView receipt import reports only a fixed failure category."""

import sqlite3

import httpx2
import pytest
from mcp.client.auth.exceptions import OAuthTokenError
from mcp.shared.exceptions import MCPError

from baibai_engine.data_collection.providers.tradingview.auth import (
    AuthenticationError,
    SecretPersistenceError,
)
from baibai_engine.machine_analysis.observations.external_assessments.tradingview.observations import (
    FetchError,
    ProviderHTTPError,
    ProviderPayloadError,
)
from baibai_jobs.acquisition.tradingview.cli import main
from baibai_jobs.maintenance.tradingview_capture import retain_capture
from baibai_jobs.observability.tradingview import SourceDataError, failure_category


@pytest.mark.parametrize(
    ("error", "category"),
    [
        (AuthenticationError("private"), "auth"),
        (OAuthTokenError("private"), "auth"),
        (SecretPersistenceError("private"), "secret_persistence"),
        (SourceDataError("private"), "storage"),
        (sqlite3.OperationalError("private"), "storage"),
        (FetchError("private"), "provider_response"),
        (ProviderPayloadError(), "provider_response"),
        (httpx2.ReadTimeout("private"), "provider_transport"),
        (MCPError(-32000, "private", {"access_token": "private"}), "internal"),
        (RuntimeError("private"), "internal"),
    ],
)
def test_safe_category_through_nested_sdk_groups(error, category):
    wrapped = ExceptionGroup(
        "private", [RuntimeError("private"), ExceptionGroup("private", [error])]
    )
    assert failure_category(error) == category
    assert failure_category(wrapped) == category


@pytest.mark.parametrize(
    ("status", "category"),
    [(401, "auth"), (403, "auth"), (429, "provider_rate_limit"), (503, "provider_response")],
)
def test_http_status_category(status, category):
    request = httpx2.Request("GET", "https://example.com")
    response = httpx2.Response(status, request=request)
    for error in (
        httpx2.HTTPStatusError("private", request=request, response=response),
        ProviderHTTPError(status),
    ):
        error.__cause__ = RuntimeError("private-token private-body")
        assert failure_category(error) == category
        assert failure_category(ExceptionGroup("private", [error])) == category


def test_receive_does_not_print_invalid_capture_or_its_path(tmp_path, capsys):
    capture = tmp_path / "private.json"
    capture.write_text('{"url":"https://private.example","access_token":"private"}')
    source = tmp_path / "source.sqlite"
    with pytest.raises(SourceDataError):
        retain_capture(source, capture)
    assert main(["receive", "--sqlite", str(source), "--capture", str(capture)]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "TradingView receipt import failed; category=storage\n"

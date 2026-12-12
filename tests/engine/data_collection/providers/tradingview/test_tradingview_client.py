from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, TextContent

from baibai_engine.data_collection.providers.tradingview.client import fetch_batch
from baibai_engine.data_collection.providers.tradingview.contract import BATCH_TOOL


@pytest.mark.parametrize(
    "received",
    [
        CallToolResult(
            content=[],
            structuredContent={"success": True, "count": 1, "data": {"TSE:7203": {"close": None}}},
        ),
        CallToolResult(isError=True, content=[TextContent(type="text", text="HTTP 429")]),
        CallToolResult(isError=True, content=[TextContent(type="text", text="status code 503")]),
        CallToolResult(content=[], structuredContent={"success": False, "error": "HTTP 429"}),
        CallToolResult(
            content=[TextContent(type="text", text='{"success":false,"error":"HTTP 429"}')]
        ),
        CallToolResult(
            structuredContent={"success": False},
            content=[TextContent(type="text", text='{"success":true,"data":{}}')],
        ),
    ],
    ids=["missing-price", "tool-429", "tool-503", "structured-429", "text-429", "malformed"],
)
def test_official_batch_tool_preserves_raw_response_without_retry(received) -> None:
    original = received.model_dump(by_alias=True)
    session = SimpleNamespace(call_tool=AsyncMock(return_value=received))
    assert asyncio.run(fetch_batch(session, ["TSE:7203"], ["close"])) is received
    assert received.model_dump(by_alias=True) == original
    session.call_tool.assert_awaited_once_with(
        BATCH_TOOL, {"symbols": ["TSE:7203"], "columns": ["close"]}
    )


@pytest.mark.parametrize("symbols", [[], ["TSE:7203"] * 2, [f"TSE:{1000 + i}" for i in range(51)]])
def test_invalid_chunk_never_calls_provider(symbols) -> None:
    session = SimpleNamespace(call_tool=AsyncMock())
    with pytest.raises(ValueError, match="unique symbols"):
        asyncio.run(fetch_batch(session, symbols, ["close"]))
    session.call_tool.assert_not_called()

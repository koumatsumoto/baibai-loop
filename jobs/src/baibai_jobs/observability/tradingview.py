"""Classify TradingView failures without exposing private receipt data."""

from __future__ import annotations

import json
import sqlite3

import httpx2
from mcp.client.auth.exceptions import OAuthFlowError

from baibai_engine.data_collection.providers.tradingview.auth import (
    AuthenticationError,
    SecretPersistenceError,
)
from baibai_engine.machine_analysis.observations.external_assessments.tradingview import (
    observations as observations_owner,
)
from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.storage.sqlite.source_cache.schema import SQLiteSchemaError


class SourceDataError(observations_owner.FetchError):
    """Required local source data is unavailable or invalid."""


def failure_category(exc: BaseException) -> str:
    """Return fixed labels only, including errors wrapped by SDK task groups."""
    if isinstance(exc, BaseExceptionGroup):
        categories = [failure_category(child) for child in exc.exceptions]
        # Prefer actionable root failures over accompanying transport cleanup errors.
        for category in (
            "secret_persistence",
            "auth",
            "storage",
            "provider_rate_limit",
            "provider_response",
            "provider_transport",
        ):
            if category in categories:
                return category
        return "internal"
    if isinstance(exc, SecretPersistenceError):
        return "secret_persistence"
    if isinstance(exc, (AuthenticationError, OAuthFlowError)):
        return "auth"
    if isinstance(exc, (SourceDataError, SQLiteSchemaError, JQuantsProviderError, sqlite3.Error)):
        return "storage"
    if isinstance(exc, (httpx2.HTTPStatusError, observations_owner.ProviderHTTPError)):
        status = (
            exc.status_code
            if isinstance(exc, observations_owner.ProviderHTTPError)
            else exc.response.status_code
        )
        if status in (401, 403):
            return "auth"
        if status == 429:
            return "provider_rate_limit"
        return "provider_response"
    if isinstance(exc, (httpx2.TransportError, TimeoutError)):
        return "provider_transport"
    if isinstance(exc, (observations_owner.FetchError, json.JSONDecodeError)):
        return "provider_response"
    return "internal"

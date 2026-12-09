"""Read the private, explicitly selected US research listing without exposing it in Actions."""

import re
from datetime import date, timedelta
from typing import Literal

from pydantic import UUID4, BaseModel, ConfigDict

from baibai_engine.data_collection.providers.alpaca import is_alpaca_symbol
from baibai_engine.data_collection.transport.http import check_acquisition_deadline
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.r2 import Boto3R2Store
from baibai_jobs.acquisition.economic_staging import stage_prefix


class _ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    nonce: UUID4
    ticker: str
    venue: Literal["XNAS", "XNYS"]
    expected_date: date


def request_key(digest: str) -> str:
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("private Research request requires an exact digest")
    stage = stage_prefix(f"alpaca-sip-close-request-{digest}", namespace="source-inputs")
    return f"{stage}/request.json"


def read_research_request(store: Boto3R2Store, digest: str, *, today: date) -> _ResearchRequest:
    check_acquisition_deadline()
    result = store.get_verified_object(
        request_key(digest), sha256=digest, max_bytes=1024, single_attempt=True
    )
    if result is None:
        raise ValueError("private Research input is absent")
    raw = result[0]
    request = _ResearchRequest.model_validate_json(raw)
    if (
        not is_alpaca_symbol(request.ticker)
        or raw != canonical_json(request.model_dump(mode="json")).encode()
    ):
        raise ValueError("invalid private Research request")
    if not today - timedelta(days=7) <= request.expected_date <= today:
        raise ValueError("Research proof requires a recent New York session")
    return request

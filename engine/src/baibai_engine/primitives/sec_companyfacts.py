"""One native SEC CompanyFacts receipt and its exact, lazily decoded JSON body."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from functools import cached_property
from hashlib import sha256


@dataclass(frozen=True)
class SecCompanyFactsCapture:
    """Original bytes and a source-qualified immutable receipt reference."""

    receipt_id: str
    received_at: datetime
    body_sha256: str
    body: bytes = field(repr=False)

    @cached_property
    def _document(self) -> dict[str, object]:
        """Decode immutable bytes once per capture; filing and cutoff checks stay per use."""
        return _read_companyfacts(self)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate object key")
    return result


def _reject_constant(raw: str) -> object:
    raise ValueError(f"non-JSON number: {raw}")


def _read_companyfacts(capture: SecCompanyFactsCapture) -> dict[str, object]:
    body: object = capture.body
    if not isinstance(body, bytes) or sha256(body).hexdigest() != capture.body_sha256:
        raise ValueError("CompanyFacts body does not match its receipt SHA-256")
    try:
        document = json.loads(
            body.decode("utf-8"),
            parse_float=Decimal,
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except (ValueError, ArithmeticError) as exc:
        raise ValueError("invalid SEC CompanyFacts JSON") from exc
    if not isinstance(document, dict):
        raise ValueError("invalid SEC CompanyFacts document")
    return document

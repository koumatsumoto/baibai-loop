"""The reviewed and public market collection contracts, independent of storage."""

import json
import re
from collections.abc import Iterable
from datetime import datetime
from hashlib import sha256
from typing import Literal

from baibai_engine.opportunities.model import ReviewedOpportunity
from baibai_engine.opportunities.public_view import OpportunityView
from baibai_engine.primitives.json import encode_json, unique_json_object

type Market = Literal["JP", "US"]

_ASSESSMENT_ID = re.compile(r"[a-f0-9]{64}")


def reviewed_instrument(row: ReviewedOpportunity) -> tuple[str, str]:
    return row.assessment.ticker, row.assessment.share_class


def valued_records(records: Iterable[ReviewedOpportunity]) -> tuple[ReviewedOpportunity, ...]:
    """Only an actual current value is publishable; explicit zero is a value."""
    return tuple(row for row in records if row.assessment.current_value_per_share is not None)


def read_reviewed_collection(content: bytes, market: Market) -> tuple[ReviewedOpportunity, ...]:
    """Read the exact market membership without choosing a duplicate JSON key."""
    try:
        obj = json.loads(content, object_pairs_hook=unique_json_object)
        if (
            not isinstance(obj, dict)
            or type(obj.get("schema_version")) is not int
            or obj["schema_version"] != 1
            or obj.get("market") != market
            or not isinstance(rows := obj.get("records"), list)
            or not rows
        ):
            raise ValueError("invalid reviewed source collection")
        reviewed = tuple(ReviewedOpportunity.model_validate(row) for row in rows)
    except ValueError:
        raise ValueError("invalid reviewed source collection") from None
    keys = [reviewed_instrument(row) for row in reviewed]
    if (
        any(row.assessment.market != market for row in reviewed)
        or keys != sorted(set(keys))
        or len({row.assessment_id for row in reviewed}) != len(reviewed)
    ):
        raise ValueError("reviewed source membership differs")
    return reviewed


def serving_generation(content: dict[str, object]) -> str:
    """Digest the collection's contents, without its transport generation and clock."""
    return sha256(encode_json(content).encode()).hexdigest()


def read_serving_collection(content: bytes, market: Market) -> OpportunityView:
    """Validate a market's public wire and original generation, not a new projection."""
    try:
        obj = json.loads(content, object_pairs_hook=unique_json_object)
        if (
            not isinstance(obj, dict)
            or obj.get("schema_version") != 1
            or obj.get("market") != market
            or not isinstance(stamp := obj.get("published_at"), str)
            or datetime.fromisoformat(stamp).utcoffset() is None
        ):
            raise ValueError("invalid serving collection")
        view = OpportunityView.model_validate(obj)
        # Use the original wire fields. Normalizing through the current view
        # model before hashing could drop fields that were actually published.
        core = {k: v for k, v in obj.items() if k not in {"generation", "published_at"}}
        if serving_generation(core) != view.generation:
            raise ValueError("serving generation does not match its content")
    except ValueError:
        raise ValueError("invalid serving collection") from None
    keys = [(item.ticker, item.share_class) for item in view.items]
    if (
        (view.status == "ready") != bool(view.items)
        or keys != sorted(set(keys))
        or len({item.assessment_id for item in view.items}) != len(view.items)
        or any(
            item.market != market
            or item.current_value_per_share is None
            or _ASSESSMENT_ID.fullmatch(item.assessment_id) is None
            for item in view.items
        )
    ):
        raise ValueError("serving collection membership differs")
    return view

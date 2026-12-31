"""The wire contract shared by publication and fixed strategy inputs."""

import json
from hashlib import sha256

import pytest
from tests.engine.opportunities.test_model import cleared, draft

from baibai_engine.opportunities.collections import (
    read_reviewed_collection,
    read_serving_collection,
    valued_records,
)
from baibai_engine.primitives.json import encode_json

_STAMP = "2026-12-09T12:00:00+00:00"


def sample():
    rows = [
        cleared(draft(ticker="1234", current_value_per_share="0")),
        cleared(draft(ticker="2345", current_value_per_share="125")),
        cleared(draft(ticker="3456", current_value_per_share=None)),
        cleared(draft(ticker="5678", current_value_per_share="100")),
    ]
    source = encode_json(
        {"schema_version": 1, "market": "JP", "records": [r.model_dump(mode="json") for r in rows]}
    ).encode()
    public = _body(
        {
            "schema_version": 1,
            "market": "JP",
            "status": "ready",
            "items": [r.public_view().model_dump(mode="json") for r in (rows[0], rows[1], rows[3])],
        },
        _STAMP,
    )
    return source, public


def test_reviewed_and_serving_membership_matches_fixed_source_with_hidden_value():
    source, public = sample()
    rows = read_reviewed_collection(source, "JP")
    view = read_serving_collection(public, "JP")
    assert [row.assessment.ticker for row in rows] == ["1234", "2345", "3456", "5678"]
    assert [row.assessment.ticker for row in valued_records(rows)] == ["1234", "2345", "5678"]
    assert [row.assessment_id for row in valued_records(rows)] == [
        item.assessment_id for item in view.items
    ]
    assert view.generation == json.loads(public)["generation"]
    assert encode_json(view.model_dump(mode="json")).encode() == public


@pytest.mark.parametrize(
    "kind", ["reverse", "duplicate", "market", "version_bool", "version_float"]
)
def test_reviewed_collection_rejects_noncanonical_membership(kind):
    source, _ = sample()
    obj = json.loads(source)
    if kind == "reverse":
        obj["records"].reverse()
    elif kind == "duplicate":
        obj["records"].append(obj["records"][-1])
    elif kind == "market":
        obj["market"] = "US"
    else:
        obj["schema_version"] = True if kind == "version_bool" else 1.0
    with pytest.raises(ValueError, match="reviewed source"):
        read_reviewed_collection(encode_json(obj).encode(), "JP")


def _body(core, published_at):
    return encode_json(
        {
            **core,
            "generation": sha256(encode_json(core).encode()).hexdigest(),
            "published_at": published_at,
        }
    ).encode()


@pytest.mark.parametrize(
    "kind", ["reverse", "duplicate", "duplicate_id", "market", "unvalued", "empty"]
)
def test_serving_collection_rejects_invalid_membership_even_with_its_own_hash(kind):
    _, public = sample()
    obj = json.loads(public)
    stamp = obj.pop("published_at")
    obj.pop("generation")
    items = obj["items"]
    if kind == "reverse":
        items.reverse()
    elif kind == "duplicate":
        items.append(items[-1])
    elif kind == "duplicate_id":
        items[1]["assessment_id"] = items[0]["assessment_id"]
    elif kind == "market":
        items[0]["market"] = "US"
    elif kind == "unvalued":
        items[0]["current_value_per_share"] = None
    else:
        obj["status"] = "empty"
    with pytest.raises(ValueError, match="serving collection membership"):
        read_serving_collection(_body(obj, stamp), "JP")


def test_serving_collection_preserves_original_generation_semantics_and_clock():
    _, public = sample()
    obj = json.loads(public)
    stamp = obj.pop("published_at")
    obj.pop("generation")
    obj["future_wire_field"] = {"retained_in_wire_generation": True}
    wire = _body(obj, stamp)
    # The current typed view intentionally does not know this transport field,
    # but the digest is still the original wire's digest.
    view = read_serving_collection(wire, "JP")
    assert view.generation == json.loads(wire)["generation"]
    assert "future_wire_field" not in view.model_dump(mode="json")
    with pytest.raises(ValueError, match="invalid serving collection"):
        read_serving_collection(_body(obj, "2025-02-04T09:00:00"), "JP")
    with pytest.raises(ValueError, match="invalid serving collection"):
        read_serving_collection(_body(obj, 1738659600), "JP")
    empty = {"schema_version": 1, "market": "JP", "status": "empty", "items": []}
    assert read_serving_collection(_body(empty, stamp), "JP").status == "empty"
    # A ready empty cohort is not an actual published empty edition.
    with pytest.raises(ValueError, match="serving collection membership"):
        read_serving_collection(_body({**empty, "status": "ready"}, stamp), "JP")

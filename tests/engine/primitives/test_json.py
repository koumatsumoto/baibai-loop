"""Canonical identity serialization is independent of any task or judgment domain."""

import json
from datetime import date, datetime
from decimal import Decimal

import pytest

from baibai_engine.primitives.json import canonical_json, encode_json, normalize_json_object


def test_canonical_json_normalizes_supported_representations() -> None:
    value = {
        "date": date(2026, 7, 19),
        "datetime": datetime.fromisoformat("2026-07-19T12:00:00+09:00"),
        "decimal": Decimal("1.20"),
        "tuple": (1, None),
    }
    assert (
        normalize_json_object(value)
        == json.loads(canonical_json(value))
        == {
            "date": "2026-07-19",
            "datetime": "2026-07-19T12:00:00+09:00",
            "decimal": "1.20",
            "tuple": [1, None],
        }
    )


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
@pytest.mark.parametrize("encode", [canonical_json, encode_json, normalize_json_object])
def test_nonfinite_float_cannot_enter_canonical_identity(value, encode):
    with pytest.raises(ValueError, match="Out of range float"):
        encode({"nested": [value]})


@pytest.mark.parametrize("encode", [canonical_json, encode_json])
def test_key_order_is_canonical_without_collapsing_null_zero_false_or_text(encode):
    first = {"text": "0", "null": None, "zero": 0, "false": False}
    second = dict(reversed(list(first.items())))
    expected = '{"false":false,"null":null,"text":"0","zero":0}'
    assert encode(first) == encode(second) == expected


@pytest.mark.parametrize("encode", [canonical_json, normalize_json_object])
def test_unsupported_bytes_are_not_silently_decoded_or_stringified(encode):
    with pytest.raises(TypeError, match="unsupported canonical JSON value: bytes"):
        encode({"raw": b"source"})


@pytest.mark.parametrize("mapping", [{1: "integer", "1": "text"}, {"1": "text", 1: "integer"}])
@pytest.mark.parametrize("encode", [canonical_json, normalize_json_object])
def test_canonical_json_rejects_normalized_mapping_key_collision(mapping, encode):
    with pytest.raises(ValueError, match=r"^duplicate canonical JSON mapping key$"):
        encode({"nested": mapping})

    assert canonical_json({1: "one", "2": "two"}) == '{"1":"one","2":"two"}'

"""Synthetic inputs of the current read-only calculator, not a published assessment."""

import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path

_INPUTS = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures/calculation-input-synthetic.json").read_text(
        encoding="utf-8"
    )
)
NOW = datetime.fromisoformat("2026-10-14T16:06:00+09:00")


def fixture_inputs(*, ticker="1234", as_of="2026-10-14", quote_as_of=None):
    inputs = deepcopy(_INPUTS)
    snapshot = inputs["input_snapshot"]
    snapshot["ticker"] = ticker
    snapshot["as_of"] = as_of
    quote_as_of = quote_as_of or as_of
    for source in snapshot["sources"]:
        source["ticker"] = ticker
        source["as_of"] = quote_as_of if source["source_id"] == "price" else as_of
        source["retrieved_at"] = f"{as_of}T16:00:00+09:00"
    for fact in snapshot["facts"]:
        fact["as_of"] = quote_as_of
        fact["observed_at"] = f"{quote_as_of}T15:30:00+09:00"
    return inputs

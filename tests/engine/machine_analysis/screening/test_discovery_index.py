from __future__ import annotations

import gzip
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest
from tests.helpers.model_generation import seed_retired_header
from tests.helpers.technical_financial import _seed

from baibai_engine.machine_analysis.generation.contracts import GenerationMetadata
from baibai_engine.machine_analysis.screening import discovery_index
from baibai_engine.machine_analysis.screening.discovery_contract import (
    discovery_publication_id,
)
from baibai_engine.machine_analysis.screening.policies.discovery import (
    evaluate_discovery_rows,
    project_discovery_row,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.primitives.json import encode_json


def fixed(path):
    full = _seed(path)
    meta = GenerationMetadata.model_validate(full.model_dump(exclude={"models"}))
    subjects = tuple(sorted(t for t, plan in meta.subject_plan.items() if plan.scope == "stock"))
    rows = {
        t: project_discovery_row(
            t, models=tuple(m for m in full.models if m.subject == t), metadata=meta
        )
        for t in subjects
    }
    compact = evaluate_discovery_rows(meta, tickers=subjects, rows=rows)
    return meta, compact, discovery_publication_id(meta.generation_id)


def test_publication_scope_clocks_values_and_old_body_is_never_opened(tmp_path, monkeypatch):
    path = tmp_path / "runs"
    assert discovery_index.read_discovery_index(path=path).status == "no_publication"
    meta, compact, identity = fixed(path)
    store = ScreeningSelectionStore(path)
    retired_identity = f"selection-{meta.generation_id}-opportunity-discovery-v3"
    seed_retired_header(path, meta.generation_id, retired_identity, meta.evaluation_time)
    with monkeypatch.context() as m:
        m.setattr(gzip, "decompress", lambda *_: pytest.fail("legacy lookup opened the full body"))
        none = discovery_index.read_discovery_index(path=path, selection_id="unknown")
        assert none.status == "no_publication"
        old = discovery_index.read_discovery_index(path=path, selection_id=retired_identity)
        assert (old.status, old.selection_id, old.generation_id, old.rows) == (
            "noncurrent_index",
            retired_identity,
            meta.generation_id,
            (),
        )
    assert store.publish(identity, compact)
    assert not store.publish(identity, compact)
    current = discovery_index.read_discovery_index(path=path)
    assert (current.status, current.selection_id, current.rows) == (
        "indexed",
        identity,
        compact.result.rows,
    )
    assert current.universe_tickers == compact.universe_tickers
    assert identity != retired_identity
    assert (
        discovery_index.read_discovery_index(
            path=path, selection_id=identity, known_at=current.published_at
        ).rows
        == current.rows
    )
    assert (
        discovery_index.read_discovery_index(
            path=path,
            selection_id=identity,
            known_at=current.published_at - timedelta(microseconds=1),
        ).status
        == "no_publication"
    )
    assert (
        discovery_index.read_discovery_index(
            path=path, selection_id=identity, as_of=meta.as_of - timedelta(days=1)
        ).status
        == "no_publication"
    )
    with pytest.raises(ValueError, match="offset"):
        discovery_index.read_discovery_index(
            path=path, known_at=meta.evaluation_time.replace(tzinfo=None)
        )
    assert read_publication(path=path, selection_id=retired_identity, market="JP") is None


@pytest.mark.parametrize("alteration", ["omit", "extra", "replace"])
def test_first_discovery_publication_must_cover_the_saved_stock_plan(tmp_path, alteration):
    runs = tmp_path / "runs"
    _, compact, identity = fixed(runs)
    rows = compact.result.rows
    unplanned = {**rows[-1], "ticker": "901A"}
    changed_rows = {
        "omit": rows[:-1],
        "extra": (*rows, unplanned),
        "replace": (*rows[:-1], unplanned),
    }[alteration]
    wrong_scope = replace(
        compact,
        universe_tickers=tuple(row["ticker"] for row in changed_rows),
        result=replace(compact.result, rows=changed_rows),
    )
    store = ScreeningSelectionStore(runs)
    before = runs.read_bytes()
    with pytest.raises(ValueError, match="saved stock plan"):
        store.publish(identity, wrong_scope)
    assert runs.read_bytes() == before
    assert discovery_index.read_discovery_index(path=runs).status == "no_publication"
    assert store.publish(identity, compact)
    publication = read_publication(path=runs, selection_id=identity, market="JP")
    assert publication is not None
    assert publication.selection == compact


def test_missing_source_is_an_explicit_member_not_an_absent_or_duplicate_row(tmp_path):
    path = tmp_path / "runs"
    meta, compact, _ = fixed(path)
    identity = discovery_publication_id(meta.generation_id)
    t = compact.universe_tickers[1]
    sparse = evaluate_discovery_rows(
        meta,
        tickers=compact.universe_tickers,
        rows={r["ticker"]: r for r in compact.result.rows if r["ticker"] != t},
    )
    missing = next(r for r in sparse.result.rows if r["ticker"] == t)
    assert missing["models_recorded"] is False
    assert missing["coordinates"] == []
    assert missing["price"] is None
    assert missing["capital_action"] is None
    store = ScreeningSelectionStore(path)
    assert store.publish(identity, sparse)
    with pytest.raises(ValueError, match="different content"):
        store.publish(identity, compact)
    broken = replace(
        sparse,
        result=replace(sparse.result, rows=sparse.result.rows[:1] * len(sparse.universe_tickers)),
    )
    with pytest.raises(ValueError, match="exact stock universe"):
        store.publish(identity, broken)
    with pytest.raises(ValueError, match="identity"):
        store.publish("wrong", sparse)
    with pytest.raises(ValueError, match="identity"):
        store.publish(identity.removesuffix("v3") + "unknown", sparse)
    with closing(sqlite3.connect(path)) as c, c:
        blob = c.execute(
            "select payload_gzip from screening_selection where selection_id=?", (identity,)
        ).fetchone()[0]
        doc = json.loads(gzip.decompress(blob))
        doc["result"]["rows"].pop(1)
        c.execute(
            "update screening_selection set payload_gzip=? where selection_id=?",
            (gzip.compress(encode_json(doc).encode()), identity),
        )
    with pytest.raises(ValueError, match="differs"):
        discovery_index.read_discovery_index(path=path, selection_id=identity)


@pytest.mark.parametrize(
    ("field", "partial"),
    [
        ("matched_paths", {}),
        ("coordinates", [{"path_id": "earning_power"}]),
        ("capital_action", {"observations": 0}),
    ],
)
def test_writer_rejects_incomplete_evidence_instead_of_publishing_empty_meaning(
    tmp_path, field, partial
):
    path = tmp_path / "runs"
    _, source, identity = fixed(path)
    only = source.result.rows[0]
    altered = replace(
        source,
        result=replace(source.result, rows=({**only, field: partial}, *source.result.rows[1:])),
    )
    with pytest.raises(ValueError, match="Field required"):
        ScreeningSelectionStore(path).publish(identity, altered)
    assert discovery_index.read_discovery_index(path=path).status == "no_publication"


@pytest.mark.parametrize("pinned", [False, True], ids=["implicit-current", "fixed-current"])
@pytest.mark.parametrize("bad", [True, False, "0.50", "NaN", float("nan"), float("inf")])
def test_non_numbers_and_nonfinite_amounts_never_become_observed_value(tmp_path, bad, pinned):
    from pydantic import TypeAdapter, ValidationError

    from baibai_engine.machine_analysis.screening.contracts import ScreeningSelection

    path = tmp_path / "runs"
    _, source, identity = fixed(path)
    coord = {
        "path_id": "earning_power",
        "variant": "annual_ttm",
        "price_group": "synthetic_price",
        "business_group": "synthetic_business",
        "price_value": 0.5,
        "business_value": 4,
    }
    first = {**source.result.rows[0], "coordinates": [coord]}
    source = replace(source, result=replace(source.result, rows=(first, *source.result.rows[1:])))
    store = ScreeningSelectionStore(path)
    assert store.publish(identity, source)
    with closing(sqlite3.connect(path)) as c, c:
        original = json.loads(
            gzip.decompress(c.execute("select payload_gzip from screening_selection").fetchone()[0])
        )
        selected = next(i for i, row in enumerate(original["result"]["rows"]) if row["coordinates"])
        coord = original["result"]["rows"][selected]["coordinates"][0]
        coord["price_value"] = bad
        # Deliberately malformed stored JSON, including non-standard constants from a corrupt source.
        wire = json.dumps(original, allow_nan=True).encode()
        c.execute("update screening_selection set payload_gzip=?", (gzip.compress(wire),))
    with pytest.raises(ValidationError):
        discovery_index.read_discovery_index(path=path, selection_id=identity if pinned else None)
    with pytest.raises(ValidationError):
        TypeAdapter(ScreeningSelection).validate_python(original)
    row = source.result.rows[selected]
    altered = {**row, "coordinates": [{**row["coordinates"][0], "price_value": bad}]}
    require = replace(
        source,
        result=replace(
            source.result,
            rows=tuple(
                altered if i == selected else old for i, old in enumerate(source.result.rows)
            ),
        ),
    )
    with pytest.raises(ValidationError):
        store.publish(identity, require)


@pytest.mark.parametrize("old_format", ["v1", "v2", "unknown"])
@pytest.mark.parametrize("pinned", [False, True])
def test_noncurrent_jp_selection_is_not_read_or_republished(
    tmp_path, monkeypatch, old_format, pinned
):
    path = tmp_path / "runs"
    meta, current, current_id = fixed(path)
    old_id = current_id.removesuffix("v3") + old_format
    seed_retired_header(path, meta.generation_id, old_id, meta.evaluation_time)
    store = ScreeningSelectionStore(path)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="identity"):
        store.publish(old_id, current)
    with monkeypatch.context() as patch:
        patch.setattr(gzip, "decompress", lambda *_: pytest.fail("read retired body"))
        result = discovery_index.read_discovery_index(
            path=path, selection_id=old_id if pinned else None
        )
        assert (result.status, result.rows) == ("noncurrent_index", ())
        assert read_publication(path=path, selection_id=old_id, market="JP") is None
    assert path.read_bytes() == before
    assert store.publish(current_id, current)
    publication = read_publication(path=path, selection_id=current_id, market="JP")
    assert publication is not None
    assert publication.selection == current

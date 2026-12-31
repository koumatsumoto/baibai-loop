"""An exact prior selection reuses the same verified metadata GETs, not its rows."""

import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import timedelta

import pytest
from tests.helpers.margin_alerts_native import AT, DAY
from tests.jobs.integration import test_margin_alerts_native_models as margin
from tests.jobs.integration import test_short_sale_reports_native_models as shorts

from baibai_engine.machine_analysis.generation.full_day_inputs import share_full_day_input_reads
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot


@pytest.fixture(params=["margin", "short-sale"])
def activity(request, tmp_path, monkeypatch):
    if request.param == "margin":
        module = margin
        store, owner, market, mirror = margin.fixture(tmp_path, earlier=DAY - timedelta(days=3))
        contract = margin.MARGIN_ALERTS_INPUT
        projection = margin.MARGIN_ALERTS
        source = "jquants_margin_alerts"
    else:
        module = shorts
        store, owner, market, mirror, _, _ = shorts.fixture(tmp_path)
        contract = shorts.SHORT_SALE_REPORTS_INPUT
        projection = shorts.SHORT_SALE_REPORTS
        source = "jquants_short_sale_reports"

    # Current real-shaped input has a missing final day but every adopted day is
    # normalized. Exercise the partial-manifest proof, not just "complete".
    as_of = DAY + timedelta(days=1)
    fixed = owner.fixed()
    previous_input = module.model_input(
        store, fixed, as_of=as_of, evaluated_at=AT, market=market, mirror_root=mirror
    )
    assert previous_input.descriptor["summary"]["coverage_status"] == "partial"
    assert previous_input.descriptor["summary"]["partial_days"] == 0
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as snapshot:
        manifest = projection.export(
            source_snapshot=snapshot,
            saved=previous_input,
            mirror_root=mirror,
            producer_git_commit="a" * 40,
        ).manifest
    for part in manifest.partitions:
        for obj in part.objects:
            store.store_object(obj.key, (mirror / obj.key).read_bytes(), sha256=obj.sha256)
    selection = previous_input.descriptor["selection_sha256"]
    root_key = f"{contract.prefix}selections/{selection}.json"
    root = json.loads(store.values[root_key].body)
    keys = {root_key} | {f"{contract.prefix}months/{d}.json" for d in root["months"].values()}
    assert len(keys) >= 3

    verified = []

    def get_verified_bytes(key, *, sha256, max_bytes):
        # One response, equivalent to the native bounded read; the real adapter
        # is exercised separately in test_full_day_input_reads.
        verified.append(key)
        found = store.get_bytes_with_metadata(key)
        if found is None:
            return None
        body, receipt = found
        if not (
            0 < receipt.size == len(body) <= max_bytes
            and receipt.metadata.get("sha256") == sha256
            and hashlib.sha256(body).hexdigest() == sha256
        ):
            raise LakePublishError("fixture verified object integrity")
        return body

    monkeypatch.setattr(store, "get_verified_bytes", get_verified_bytes, raising=False)

    def replay(fixed=fixed, previous=manifest):
        with share_full_day_input_reads(store):
            return module.model_input(
                store,
                fixed,
                as_of=as_of,
                evaluated_at=AT + timedelta(hours=2),
                market=market,
                mirror_root=mirror,
                previous=previous,
                previous_input=previous_input,
            )

    store.get_keys.clear()
    store.put_keys.clear()
    store.head_keys.clear()
    return module, store, owner, market, source, keys, verified, replay, previous_input


@pytest.mark.parametrize("cache_damage", [False, True])
def test_same_selection_reads_each_block_once_even_on_projection_fallback(
    tmp_path, activity, cache_damage
):
    module, store, _, market, source, keys, verified, replay, previous = activity
    expected = module.rows(market)
    if cache_damage:
        with closing(sqlite3.connect(market)) as connection, connection:
            connection.execute(f"DELETE FROM {source}")
    saved = replay()
    assert saved.descriptor["selection_sha256"] == previous.descriptor["selection_sha256"]
    assert Counter(verified) == Counter(dict.fromkeys(keys, 1))
    assert Counter(key for key in store.get_keys if key in keys) == Counter(verified)
    assert not (set(store.head_keys) & keys)
    assert not store.put_keys
    assert bool([key for key in store.get_keys if key.startswith(module.PREFIX + "packs/")]) is (
        cache_damage
    )
    assert module.rows(market) == expected

    # A later independent reader must not receive the hot pass's cached bodies.
    store.get_keys.clear()
    cold = tmp_path / "cold.sqlite"
    module.materialize_saved_input(store, saved, output=cold)
    assert module.rows(cold) == expected
    assert set(store.get_keys) >= keys
    with closing(sqlite3.connect(market)) as hot, closing(sqlite3.connect(cold)) as raw:
        query = "SELECT * FROM source_coverage WHERE source=? ORDER BY coverage_key"
        assert hot.execute(query, (source,)).fetchall() == raw.execute(query, (source,)).fetchall()


def test_different_selection_does_not_speculatively_read_all_new_blocks(activity):
    module, store, owner, _, _, old_keys, verified, replay, previous = activity
    # The confirmation itself changed even though the adopted economic row did not.
    owner.commit([module.attempt("recheck", at=AT + timedelta(hours=1))])
    fixed = owner.fixed()
    verified.clear()
    store.get_keys.clear()
    store.head_keys.clear()
    saved = replay(fixed=fixed)
    assert saved.descriptor["selection_sha256"] != previous.descriptor["selection_sha256"]
    assert not verified
    assert set(store.head_keys) & old_keys


@pytest.mark.parametrize("failure", ["missing", "corrupt"])
def test_same_selection_retains_exact_metadata_or_rejects_corrupt_bytes(activity, failure):
    module, store, _, market, _, keys, _, replay, previous = activity
    month = min(key for key in keys if "/months/" in key)
    body = store.values[month].body
    before = module.rows(market)
    if failure == "missing":
        del store.values[month]
        saved = replay()
        assert saved.descriptor["selection_sha256"] == previous.descriptor["selection_sha256"]
        assert store.values[month].body == body
        assert store.put_keys == [month]
    else:
        # Same metadata cannot prove the bytes; never replace a corrupt fixed object.
        store.values[month].body = b"x" * len(body)
        with pytest.raises(LakePublishError, match="integrity"):
            replay()
        assert not store.put_keys
    assert module.rows(market) == before

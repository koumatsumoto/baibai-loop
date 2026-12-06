import gzip
import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.helpers.edinet_native import empty_edinet_input
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing
from tests.jobs.publication.test_calendar_native_objects import attempt, native_dependencies, owner

from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.storage.snapshots.reader import resolve_current_release
from baibai_jobs.integration import models as job
from baibai_jobs.publication import policy
from baibai_jobs.publication import snapshot_publication as publication
from baibai_jobs.publication.lease import _save_handle, acquire, release, verify_held

OPTIONAL = "jquants.source_pages"
DATASETS = ("jquants.daily_bars", "jquants.market_calendar", OPTIONAL)


def test_current_machine_does_not_depend_on_previous_optional_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = date(2026, 10, 30)
    narrow_release_policy(monkeypatch, datasets=DATASETS)
    monkeypatch.setattr(
        publication,
        "LAKE_DATASETS",
        {name: publication.LAKE_DATASETS[name] for name in DATASETS},
    )
    # Exported source fixture has no .git; retain exact identity shape without ref lookup.
    monkeypatch.setattr(publication, "lake_verified_git_commit", lambda: "a" * 40)
    store, source = owner(tmp_path / "native")
    source.commit([attempt("calendar", day, day, rows=[{"Date": str(day), "HolDiv": "1"}])])
    native_dependencies(store, tmp_path, day=day, request_closed=False)
    market = market_store(tmp_path / "market.sqlite", short_sale_reports=())
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "INSERT INTO jquants_source_pages VALUES(?,?,?,?,?,?,?)",
            (
                str(day),
                0,
                "financial_summaries",
                json.dumps({"date": str(day)}),
                f"{day}T00:00:00+00:00",
                str(day),
                gzip.compress(b'{"data":[]}'),
            ),
        )
    economic = tmp_path / "economic.sqlite"
    initialize_database(economic).close()
    runs = tmp_path / "runs.sqlite"
    lease_path = tmp_path / "lease"
    lease, _ = acquire(store, "daily")
    _save_handle(lease_path, lease)
    kwargs = {
        "store": store,
        "edinet_input": empty_edinet_input(store, tmp_path),
        "market": market,
        "economic": economic,
        "runs": runs,
        "mirror": tmp_path / "mirror",
        "as_of": day,
        "current_master": pinned_jp_listing(as_of=day),
        "lease_handle": lease_path,
        "growth_start": None,
    }
    first = job.integrate_models(**kwargs)
    base = job.read_pointer_snapshot(store)
    first_fixed = resolve_current_release(
        SimpleNamespace(read_bytes=store.get_bytes),
        catalog=publication.LAKE_DATASETS,
        policy=policy.release_policy_for_profile("production"),
    )
    assert base.pointer is not None
    assert first["models_ready"] is True
    assert first["company_count"] == 1
    assert first_fixed.dataset_manifest(OPTIONAL).totals.rows == 1
    optional_objects = {
        item.key: store.values[item.key].body
        for part in first_fixed.dataset_manifest(OPTIONAL).partitions
        for item in part.objects
    }
    assert optional_objects
    for key in optional_objects:
        (kwargs["mirror"] / key).unlink()  # optional previous body eviction, not remote deletion
    previous_reads = len(store.get_keys)
    # Fresh working input has the same current native prices, calendar and financial
    # source, but not the optional legacy receipt projection. No removal from remote.
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute("DELETE FROM jquants_source_pages")
        assert connection.execute("SELECT count(*) FROM jquants_source_pages").fetchone() == (0,)
    result = job.integrate_models(**kwargs, base=base)
    assert result["models_ready"] is True
    assert result["company_count"] == first["company_count"]
    fixed = resolve_current_release(
        SimpleNamespace(read_bytes=store.get_bytes),
        catalog=publication.LAKE_DATASETS,
        policy=policy.release_policy_for_profile("production"),
    )
    assert OPTIONAL not in fixed.dataset_manifests
    assert fixed.release_id != base.pointer.release_id
    assert read_publication(path=runs).selection_id == result["selection_id"]
    assert first["screening_price_inputs"] == result["screening_price_inputs"]
    assert {key: store.values[key].body for key in optional_objects} == optional_objects
    assert not set(optional_objects).intersection(store.get_keys[previous_reads:])
    verify_held(store, lease)
    release(store, lease)

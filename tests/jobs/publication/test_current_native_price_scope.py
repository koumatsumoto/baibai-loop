"""Current discovery uses verified native price rows, not an all-history proof."""

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from tests.helpers.edinet_native import empty_edinet_input
from tests.helpers.financial_native import seed_empty_financial
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing
from tests.jobs.publication.test_calendar_native_objects import attempt, configure, owner

from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
from baibai_engine.data_collection.providers.jquants.price_native import PriceAttempt, PriceL1
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.storage.snapshots.reader import resolve_current_release
from baibai_jobs.integration import models
from baibai_jobs.publication.lease import _save_handle, acquire, release
from baibai_jobs.publication.policy import release_policy_for_profile

PRICE = "jquants.daily_bars"


def _price(day: date, close: int) -> PriceAttempt:
    body = json.dumps(
        {
            "data": [
                {
                    "Code": "13010",
                    "Date": day.isoformat(),
                    "O": close,
                    "H": close + 1,
                    "L": close - 1,
                    "C": close,
                    "Vo": 500,
                    "Va": close * 500,
                    "AdjFactor": 1,
                }
            ]
        }
    ).encode()
    stamp = datetime(day.year, day.month, day.day, 8, tzinfo=UTC)
    return PriceAttempt(
        "price-" + day.isoformat(),
        day,
        stamp,
        (JQuantsPage("daily_bars", {"date": day.isoformat()}, stamp, body),),
    )


@pytest.mark.parametrize("current_missing", [False, True], ids=["past-gap", "current-gap"])
def test_verified_price_rows_publish_without_claiming_missing_sessions(
    tmp_path, monkeypatch, current_missing
):
    start, hole, last = date(2026, 10, 28), date(2026, 10, 29), date(2026, 10, 30)
    as_of = last + timedelta(days=3) if current_missing else last
    publication = configure(monkeypatch)
    store, calendar = owner(tmp_path / "calendar")
    days = [start + timedelta(days=i) for i in range((as_of - start).days + 1)]
    calendar.commit(
        [
            attempt(
                "calendar",
                start,
                as_of,
                rows=[
                    {"Date": str(day), "HolDiv": "1" if day.weekday() < 5 else "0"} for day in days
                ],
            )
        ]
    )
    source = PriceL1(store, tmp_path / "price")
    source.initialize()
    source.commit([_price(start, 97), _price(last, 100)])
    seed_empty_financial(store, tmp_path / "financial", last)
    economic = tmp_path / "economic.sqlite"
    initialize_database(economic).close()
    runs, lease_path = tmp_path / "runs.sqlite", tmp_path / "lease"
    lease, _ = acquire(store, "daily")
    _save_handle(lease_path, lease)
    result = models.integrate_models(
        store=store,
        edinet_input=empty_edinet_input(store, tmp_path),
        market=market_store(tmp_path / "market.sqlite", short_sale_reports=()),
        economic=economic,
        runs=runs,
        mirror=tmp_path / "mirror",
        as_of=as_of,
        current_master=pinned_jp_listing(as_of=as_of),
        lease_handle=lease_path,
        growth_start=None,
    )
    assert result["models_ready"] is True
    fixed = resolve_current_release(
        SimpleNamespace(read_bytes=store.get_bytes),
        catalog=publication.LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    assert fixed.dataset_manifest(PRICE).coverage_status == "partial"
    selection = read_publication(path=runs)
    assert selection.selection_id == result["selection_id"]
    price_inputs = selection.selection.price_inputs
    assert price_inputs["price_dates"] == {str(last): 1}
    assert price_inputs["expected_price_dates"] == {str(as_of): 1}
    assert price_inputs["valid_count"] == (0 if current_missing else 1)
    saved = read_generation(result["generation_id"], path=runs)
    summary = saved.inputs["price"].descriptor["summary"]
    assert {"start": str(hole), "end": str(hole)} in summary["unresolved_ranges"]
    technical = saved.result("technical_analysis", "1301")
    assert technical is not None
    assert technical.payload["price_path"]["current_price"] == (None if current_missing else 100)
    assert technical.payload["price_path"]["freshness"] == (
        "missing_expected_close" if current_missing else "current"
    )
    release(store, lease)

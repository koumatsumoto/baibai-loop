from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.alpaca_assets import asset, receipt
from tests.helpers.r2_store import CheckedMemoryR2Store

from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    ListingMarket,
    ObservedListing,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
    decode_current_listing_master,
)
from baibai_engine.storage.objects.json import MAX_PRIVATE_OBJECT_BYTES
from baibai_engine.storage.objects.r2 import CheckedObjectMetadataReader
from baibai_jobs.integration.listing_master_current import (
    LISTING_MASTER_CURRENT_KEY,
    ListingUpdateStatus,
    read_current_listing_master_bytes,
    refresh_current_jp_listing_master,
)
from baibai_jobs.integration.us_market_daily import _refresh_current_master

_JP = ObservedListing(("XTKS", "72030"), "合成自動車", "domestic_share")
_US = ObservedListing(("XNAS", "AAA"), "Synthetic USD Class A", "not_flagged_fund")
_FUND = ObservedListing(("XNYS", "FUND"), "Synthetic listed fund", "fund")
_DAY = date(2026, 11, 27)
_AT = datetime(2026, 11, 27, 23, tzinfo=UTC)


class _Store(CheckedMemoryR2Store):
    def __init__(self) -> None:
        super().__init__()
        self.before_put: Callable[[], None] | None = None
        self.conditions: list[tuple[str | None, bool]] = []

    def put_file(self, key, path, *, if_match=None, if_none_match=False, **fields):
        self.conditions.append((if_match, if_none_match))
        before, self.before_put = self.before_put, None
        if before is not None:
            before()
        return super().put_file(key, path, if_match=if_match, if_none_match=if_none_match, **fields)


def read_current_listing_master(
    store: CheckedObjectMetadataReader,
) -> dict[ListingMarket, CurrentListingMarket]:
    """Check the saved bytes with the production reader and decode both markets."""
    body = read_current_listing_master_bytes(store)
    return decode_current_listing_master(body) if body is not None else {}


def _refresh(
    store: CheckedMemoryR2Store,
    market: ListingMarket,
    observations: Iterable[ObservedListing],
    *,
    day: date = _DAY,
    received: datetime = _AT,
    complete: bool = True,
) -> ListingUpdateStatus:
    if market == "JP":
        return refresh_current_jp_listing_master(
            store,
            session=day,
            received_at=received,
            observations=observations,
            complete=complete,
        )
    assert complete
    exchanges = {"XNAS": "NASDAQ", "XNYS": "NYSE"}
    assets = [
        asset(index, item.key[1], exchanges[item.key[0]], name=item.security_name)
        for index, item in enumerate(sorted(observations, key=lambda row: row.key), 1)
    ]
    inventory = prepare_alpaca_research_inventory(receipt(*assets, received_at=received))
    assert inventory.current.slice.session == day
    return _refresh_current_master(store, inventory)["status"]


def test_bootstraps_and_reads_one_file_including_listings_not_in_screening():
    store = _Store()
    assert read_current_listing_master(store) == {}
    assert _refresh(store, "US", (_US, _FUND)) == "updated"
    assert store.conditions == [(None, True)]
    us = read_current_listing_master(store)["US"]

    assert _refresh(store, "JP", (_JP,), received=_AT - timedelta(hours=12)) == "updated"
    state = read_current_listing_master(store)
    assert state["US"] == us
    assert state["JP"].slice.rows[0].key == _JP.key
    assert state["JP"].received_at < state["US"].received_at
    assert (state["JP"].source, us.source) == ("jquants-equities-master", "alpaca-assets")
    assert us.received_count == 2
    assert {row.key: (row.listing_state, row.issue_type) for row in us.slice.rows} == {
        _US.key: ("listed", None),
        _FUND.key: ("listed", None),
    }
    assert set(store.values) == {LISTING_MASTER_CURRENT_KEY}
    assert not store.delete_keys


def test_stale_and_exact_same_input_never_rewrite_the_file():
    store = _Store()
    another = ObservedListing(("XTKS", "73330"), "別の合成銘柄", "common_stock")
    assert _refresh(store, "JP", (_JP, another)) == "updated"
    body = store.values[LISTING_MASTER_CURRENT_KEY].body
    assert _refresh(store, "JP", (another, _JP)) == "unchanged"
    assert (
        _refresh(
            store, "JP", (_JP,), received=_AT + timedelta(hours=1), day=_DAY - timedelta(days=1)
        )
        == "stale"
    )
    assert _refresh(store, "JP", (_JP,), received=_AT - timedelta(minutes=1)) == "stale"
    with pytest.raises(ValueError, match="same market receipt"):
        _refresh(store, "JP", (_JP,))

    assert store.values[LISTING_MASTER_CURRENT_KEY].body == body
    assert store.put_keys == [LISTING_MASTER_CURRENT_KEY]


def test_partial_market_update_preserves_both_clocks_but_does_not_block_other_market():
    store = _Store()
    # Authenticated publication's unrelated Machine pointer remains exactly untouched.
    machine_key = "lake/pointers/market/current.json"
    store.store_object(machine_key, b"fixture Machine pointer")
    assert _refresh(store, "JP", (_JP,)) == "updated"
    assert _refresh(store, "US", (_US,)) == "updated"
    previous = read_current_listing_master(store)
    next_day = _DAY + timedelta(days=3)
    next_time = _AT + timedelta(days=3)
    with pytest.raises(ValueError, match="incomplete listing capture"):
        _refresh(store, "JP", (), day=next_day, received=next_time, complete=False)
    assert read_current_listing_master(store) == previous
    assert _refresh(store, "US", (_US,), day=next_day, received=next_time) == "updated"
    current = read_current_listing_master(store)
    assert current["JP"] == previous["JP"]
    assert current["US"].slice.session == next_day
    assert current["US"].received_at == next_time
    assert store.values[machine_key].body == b"fixture Machine pointer"
    assert set(store.values) == {machine_key, LISTING_MASTER_CURRENT_KEY}
    persisted = json.loads(store.values[LISTING_MASTER_CURRENT_KEY].body)
    fields = {"slice", "source", "received_at", "received_count"}
    assert set(persisted["JP"]) == fields
    assert set(persisted["US"]) == fields | {"alpaca_assets_sha256", "alpaca"}
    assert "changes" not in persisted["US"]["slice"]


@pytest.mark.parametrize("already_exists", [False, True])
def test_cas_retries_both_old_etag_and_first_create_without_losing_other_market(already_exists):
    store = _Store()
    if already_exists:
        assert (
            _refresh(
                store, "US", (_US,), day=_DAY - timedelta(days=1), received=_AT - timedelta(days=1)
            )
            == "updated"
        )

    def competing_jp_update() -> None:
        assert _refresh(store, "JP", (_JP,)) == "updated"

    store.before_put = competing_jp_update
    assert _refresh(store, "US", (_US, _FUND), received=_AT + timedelta(minutes=1)) == "updated"
    state = read_current_listing_master(store)
    assert state["JP"].slice.rows[0].key == _JP.key
    assert state["US"].received_count == 2
    assert len(store.conditions) == 3 + int(already_exists)
    assert store.conditions[-3] == store.conditions[-2]
    assert store.conditions[-1][0] != store.conditions[-2][0]
    assert not store.conditions[-1][1]
    assert set(store.values) == {LISTING_MASTER_CURRENT_KEY}


def test_same_market_cas_retry_uses_the_latest_jp_capture():
    store = _Store()
    assert read_current_listing_master(store) == {}
    previous_only = ObservedListing(("XTKS", "73330"), "前日だけの銘柄", "common_stock")

    def competing_older_jp_update() -> None:
        assert (
            _refresh(
                store,
                "JP",
                (_JP, previous_only),
                day=_DAY - timedelta(days=1),
                received=_AT - timedelta(days=1),
            )
            == "updated"
        )

    store.before_put = competing_older_jp_update
    assert _refresh(store, "JP", (_JP,)) == "updated"
    winner = read_current_listing_master(store)["JP"]
    assert winner.slice.session == _DAY
    assert winner.received_at == _AT
    assert {row.key for row in winner.slice.rows} == {_JP.key}


def test_shared_object_handles_two_full_sized_master_slices_not_marker_sized():
    store = _Store()
    jp = tuple(
        ObservedListing(("XTKS", str(10000 + index)), f"国内上場合成企業 {index}", "domestic_share")
        for index in range(3800)
    )
    us = tuple(
        ObservedListing(
            ("XNAS" if index < 5600 else "XNYS", f"US{index:04}"),
            f"Synthetic directly listed corporation class A {index}",
            "not_flagged_fund",
        )
        for index in range(8300)
    )
    assert _refresh(store, "JP", jp) == "updated"
    assert _refresh(store, "US", us) == "updated"
    assert set(store.values) == {LISTING_MASTER_CURRENT_KEY}
    assert len(store.values[LISTING_MASTER_CURRENT_KEY].body) > MAX_PRIVATE_OBJECT_BYTES
    current = read_current_listing_master(store)
    assert len(current["JP"].slice.rows) == len(jp)
    assert len(current["US"].slice.rows) == len(us)


def test_in_file_market_mismatch_is_not_repaired_by_overwriting_another_market():
    store = _Store()
    assert _refresh(store, "JP", (_JP,)) == "updated"
    pp = store.values[LISTING_MASTER_CURRENT_KEY]
    native = json.loads(pp.body)
    store.store_object(LISTING_MASTER_CURRENT_KEY, json.dumps({"US": native["JP"]}).encode())
    with pytest.raises(ValueError, match="market sections"):
        _refresh(store, "US", (_US,))
    assert store.put_keys == [LISTING_MASTER_CURRENT_KEY]


def test_unknown_nested_schema_cannot_remove_another_market_field():
    store = _Store()
    assert _refresh(store, "JP", (_JP,)) == "updated"
    body = json.loads(store.values[LISTING_MASTER_CURRENT_KEY].body)
    body["JP"]["slice"]["rows"][0]["future_jp_metadata"] = "fixture"
    native = json.dumps(body).encode()
    store.store_object(LISTING_MASTER_CURRENT_KEY, native)
    with pytest.raises(ValueError, match="future_jp_metadata"):
        _refresh(store, "US", (_US,))
    assert store.values[LISTING_MASTER_CURRENT_KEY].body == native
    assert store.put_keys == [LISTING_MASTER_CURRENT_KEY]


def test_complete_jp_capture_drops_previous_only_rows_without_touching_us():
    store = _Store()
    previous_only = ObservedListing(("XTKS", "73330"), "前回のみの銘柄", "common_stock")
    assert _refresh(store, "US", (_US,)) == "updated"
    assert _refresh(store, "JP", (_JP, previous_only)) == "updated"
    us = read_current_listing_master(store)["US"]

    next_day = _DAY + timedelta(days=3)
    assert (
        _refresh(store, "JP", (_JP,), day=next_day, received=_AT + timedelta(days=3)) == "updated"
    )
    state = read_current_listing_master(store)
    assert state["US"] == us
    assert state["JP"].slice.session == next_day
    assert state["JP"].received_count == 1
    assert {row.key: row.listing_state for row in state["JP"].slice.rows} == {_JP.key: "listed"}
    assert set(store.values) == {LISTING_MASTER_CURRENT_KEY}
    assert not store.delete_keys


def test_latest_jp_native_capture_is_identical_without_earlier_list_state():
    previously_listed = ObservedListing(("XTKS", "73330"), "過去の一覧だけ", "common_stock")
    next_day = _DAY + timedelta(days=3)
    received = _AT + timedelta(days=3)
    next_issue = ObservedListing(("XTKS", "83330"), "新規上場", "common_stock")
    old, fresh = _Store(), _Store()
    for store in (old, fresh):
        assert _refresh(store, "US", (_US,)) == "updated"
        store.store_object("l1/current-price-proof.json", b"separate independently received price")
    assert _refresh(old, "JP", (_JP, previously_listed)) == "updated"
    for store in (old, fresh):
        assert (
            _refresh(store, "JP", (_JP, next_issue), day=next_day, received=received) == "updated"
        )
    assert {row.key for row in read_current_listing_master(old)["JP"].slice.rows} == {
        _JP.key,
        next_issue.key,
    }
    assert (
        old.values[LISTING_MASTER_CURRENT_KEY].body == fresh.values[LISTING_MASTER_CURRENT_KEY].body
    )
    assert (
        old.values["l1/current-price-proof.json"].body
        == fresh.values["l1/current-price-proof.json"].body
    )
    assert not old.delete_keys
    assert not fresh.delete_keys

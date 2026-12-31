"""Only an explicit same-ticker noninheritance notice can constrain both price sources."""

import base64
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from unittest.mock import Mock
from uuid import UUID

import pytest
from tests.jobs.integration.test_listing_master_current import _Store
from tests.jobs.integration.test_us_current_split_archive import _previous_prices
from tests.jobs.integration.test_us_current_split_archive import project as project
from tests.jobs.integration.test_us_split_starter import _acquire, _raw
from tests.jobs.integration.test_us_technical_handoff import _CLOSE, _preclose_test_roster
from tests.jobs.integration.test_us_technical_input import _DAYS

from baibai_engine.data_collection.providers.nasdaq_symbol_reuse import (
    NoticeReceipt,
    parse_symbol_reuse,
)
from baibai_engine.storage.sqlite.read import connect_read_only
from baibai_jobs.acquisition.us_history_boundaries import (
    BOUNDARY_SOURCE_KEY,
    HistoryBoundaries,
    bind_notice,
    read_history_boundaries,
    retain_boundary,
)
from baibai_jobs.integration.us_history_current import CurrentSplitArchive
from baibai_jobs.integration.us_history_projection import read_archive_marks
from baibai_jobs.integration.us_split_current import (
    SPLIT_CURRENT_KEY,
    read_current_us_technical,
    save_current_us_split,
)
from baibai_jobs.integration.us_technical_publication import (
    previous_history_boundaries_sha256,
    seed_us_publication,
)


def _receipt(kind, text, clock):
    body = f"<html><body>{text}</body></html>".encode()
    return NoticeReceipt(
        url=f"https://www.nasdaqtrader.com/TraderNews.aspx?id={kind}2026-1",
        received_at=clock,
        http_status=200,
        sha256=sha256(body).hexdigest(),
        body_base64=base64.b64encode(body).decode(),
    )


def _notices(size, clock, *, wording="NOT", new_name="AAPL - Listing"):
    date = _DAYS[-size].strftime("%B %d, %Y")
    end = _DAYS[-size - 1].strftime("%B %d, %Y")
    dtn = _receipt(
        "DTN",
        f"ECA#2026-1. history should {wording} carry over from the current AAPL to the new "
        f"AAPL effective {date}. The history from NEWX should carry over to AAPL effective {date}",
        clock,
    )
    eca = _receipt(
        "ECA",
        f"Company Name/Issue: Displaced Issuer Common Stock CUSIP#: 123456789 "
        f"Symbol: AAPL Last Trading Date: {end} Marketplace Effective Date for Suspension: {date} "
        "Merger Consideration: 1.5401 shares of Acquirer Common Stock (NEWX) for each share held. "
        f"Current Company Name &amp; Issue Type: Acquirer Common Stock "
        f"New Company Name &amp; Issue Type: {new_name} Common Stock CUSIP: 987654321 "
        f"Current Symbol: NEWX New Symbol: AAPL Marketplace Effective Date for Name/Symbol Change: {date}",
        clock,
    )
    return dtn, eca


def _ready_setup():
    pin = _preclose_test_roster(_CLOSE - timedelta(minutes=5))
    raw = _raw(pin)
    source, *_ = _acquire(pin, raw)
    assert source is not None
    store = _Store()
    assert save_current_us_split(store, source, raw_day=raw) == "updated"
    return raw, source, store


@pytest.mark.parametrize("size", [7, 37])
def test_both_starter_and_archive_obey_only_explicit_noninheritance(project, size, tmp_path):
    raw, source, store = _ready_setup()
    read_at = source.cutoff_at + timedelta(minutes=1)
    prior = project(_previous_prices())

    @contextmanager
    def history():
        with closing(connect_read_only(prior)) as db:
            yield CurrentSplitArchive(
                lambda symbol, first, last: read_archive_marks(db, symbol, first, last), True
            )

    original = read_current_us_technical(store, cutoff=source.cutoff_at, open_archive=history)
    assert original is not None
    original_models = {model.subject: model.payload for model in original.technical.models}
    subject = f"us:alpaca:{UUID(int=1)}"
    assert original_models[subject]["bar_count"] == 253
    dtn, eca = _notices(size, read_at)
    item = bind_notice(dtn=dtn, eca=eca, raw=raw, listing_bytes=source.listing_bytes)
    assert str(item.event.merger_share_ratio) == "1.5401"
    assert item.event.predecessor_symbol == "NEWX"
    original_split = store.values[SPLIT_CURRENT_KEY]
    digest = retain_boundary(store, item)
    assert retain_boundary(store, item) == digest
    assert store.put_keys == [SPLIT_CURRENT_KEY, BOUNDARY_SOURCE_KEY]
    assert store.values[SPLIT_CURRENT_KEY] == original_split
    packet, read_digest = read_history_boundaries(store, cutoff=read_at)
    assert packet.events == (item,)
    assert read_digest == digest
    # A newly proved security boundary must not require the previously admitted
    # history, even if the archive is currently absent.
    prior_history = Mock(return_value=original.technical.admitted_history_sha256)
    daily_only = read_current_us_technical(
        store,
        cutoff=read_at,
        previous_sha256=original.sha256,
        read_prior_admitted_history=prior_history,
    )
    assert daily_only is not None
    assert daily_only.history_boundaries_sha256 == digest
    daily_model = next(m.payload for m in daily_only.technical.models if m.subject == subject)
    assert daily_model["bar_count"] == min(size, 21)
    prior_history.assert_not_called()
    # Receipt is newer than the previously sealed split; no vendor read or mutation.
    ready = read_current_us_technical(
        store, cutoff=read_at, previous_sha256=original.sha256, open_archive=history
    )
    assert ready is not None
    assert ready.sha256 == original.sha256
    assert ready.history_boundaries_sha256 == digest
    assert ready.technical.cutoff_at == original.technical.cutoff_at
    models = {model.subject: model.payload for model in ready.technical.models}
    corrected = models[subject]
    assert corrected["history_start_date"] == _DAYS[-size].isoformat()
    assert corrected["symbol_reuse_effective_session"] == _DAYS[-size].isoformat()
    assert corrected["bar_count"] == size
    assert corrected["moving_averages"]["sma_200bar"]["status"] != "available"
    assert corrected["price_momentum"]["status"] != "available"
    assert (
        corrected["price_path"]["current_price"]
        == original_models[subject]["price_path"]["current_price"]
    )
    # Different securities keep the ordinary price basis and selection unchanged.
    assert {k: v for k, v in models.items() if k != subject} == {
        k: v for k, v in original_models.items() if k != subject
    }
    original_rows = {row.target.instrument_id: row for row in original.technical.rows}
    corrected_rows = {row.target.instrument_id: row for row in ready.technical.rows}
    assert {k: v for k, v in corrected_rows.items() if k != subject} == {
        k: v for k, v in original_rows.items() if k != subject
    }
    first_runs = tmp_path / "first.sqlite"
    second_runs = tmp_path / "second.sqlite"
    assert (
        seed_us_publication(
            first_runs, previous=None, ready=original, source_key=SPLIT_CURRENT_KEY, cutoff=read_at
        )
        == "published"
    )
    assert (
        seed_us_publication(
            second_runs,
            previous=first_runs,
            ready=ready,
            source_key=SPLIT_CURRENT_KEY,
            cutoff=read_at,
        )
        == "published"
    )
    assert previous_history_boundaries_sha256(second_runs) == digest
    assert (
        read_current_us_technical(
            store,
            cutoff=read_at,
            previous_sha256=ready.sha256,
            previous_history_boundaries_sha256=digest,
            open_archive=history,
        )
        is None
    )
    # Missing or not-yet-known receipt must not reactivate old history.
    assert (
        read_current_us_technical(store, cutoff=source.cutoff_at, previous_sha256=ready.sha256)
        is None
    )
    assert (
        read_current_us_technical(
            store,
            cutoff=read_at,
            previous_sha256=ready.sha256,
            previous_history_boundaries_sha256=digest,
        )
        is None
    )
    store.values.pop(BOUNDARY_SOURCE_KEY)
    assert (
        read_current_us_technical(
            store,
            cutoff=read_at,
            previous_sha256=ready.sha256,
            previous_history_boundaries_sha256=digest,
            open_archive=history,
        )
        is None
    )


def test_reuse_requires_same_security_and_explicit_continuity_wording():
    raw, source, _ = _ready_setup()
    dtn, eca = _notices(37, source.cutoff_at, wording="ALSO")
    with pytest.raises(ValueError, match="wording"):
        parse_symbol_reuse(dtn, eca)
    dtn, eca = _notices(37, source.cutoff_at, new_name="Different Company")
    with pytest.raises(ValueError, match="new ECA security"):
        bind_notice(dtn=dtn, eca=eca, raw=raw, listing_bytes=source.listing_bytes)
    from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
        decode_current_listing_market,
    )

    listing = decode_current_listing_market(source.listing_bytes, "US")
    assert listing is not None
    dtn, eca = _notices(37, source.cutoff_at)
    item = bind_notice(dtn=dtn, eca=eca, raw=raw, listing_bytes=source.listing_bytes)
    from tests.helpers.alpaca_assets import asset, receipt

    from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
        prepare_alpaca_research_inventory,
    )

    changed = prepare_alpaca_research_inventory(
        receipt(asset(99, "AAPL", name="Renamed Listing"), received_at=source.cutoff_at),
    ).current
    transferred = prepare_alpaca_research_inventory(
        receipt(
            asset(99, "AAPL", exchange="NYSE", name="Renamed Listing"), received_at=source.cutoff_at
        ),
    ).current
    packet = HistoryBoundaries(events=(item,))
    assert packet.floors(listing, session=source.session) == {"AAPL": _DAYS[-37]}
    assert packet.floors(changed, session=source.session) == {"AAPL": _DAYS[-37]}
    assert packet.floors(transferred, session=source.session) == {"AAPL": _DAYS[-37]}
    assert packet.floors(listing, session=_DAYS[-38]) == {}
    with pytest.raises(ValueError, match="bytes differ"):
        NoticeReceipt.model_validate({**dtn.model_dump(), "sha256": "0" * 64})


def test_boundary_receipt_clock_cannot_replace_newer_same_split_finance(tmp_path):
    from tests.jobs.integration.test_us_financial_publication import _financial_input

    from baibai_engine.machine_analysis.screening.selection_query import read_publication
    from baibai_jobs.integration.us_technical_publication import previous_financial_cutoff

    old = _financial_input()
    assert old.financial is not None
    finance_clock = old.financial.sec.cutoff + timedelta(seconds=1)
    newest = replace(
        old, financial=replace(old.financial, sec=replace(old.financial.sec, cutoff=finance_clock))
    )
    boundary_clock = finance_clock + timedelta(minutes=1)
    first = tmp_path / "finance-first.sqlite"
    second = tmp_path / "finance-second.sqlite"
    third = tmp_path / "finance-third.sqlite"
    assert (
        seed_us_publication(
            first, previous=None, ready=newest, source_key=SPLIT_CURRENT_KEY, cutoff=boundary_clock
        )
        == "published"
    )
    stale_with_notice = replace(
        old, history_boundaries_sha256="d" * 64, history_boundaries_received_at=boundary_clock
    )
    assert (
        seed_us_publication(
            second,
            previous=first,
            ready=stale_with_notice,
            source_key=SPLIT_CURRENT_KEY,
            cutoff=boundary_clock,
        )
        == "retained"
    )
    assert previous_financial_cutoff(second) == finance_clock
    assert previous_history_boundaries_sha256(second) is None
    updated = replace(stale_with_notice, financial=newest.financial)
    assert (
        seed_us_publication(
            third,
            previous=second,
            ready=updated,
            source_key=SPLIT_CURRENT_KEY,
            cutoff=boundary_clock,
        )
        == "published"
    )
    result = read_publication(path=third, market="US")
    assert result is not None
    assert result.generation.evaluation_time == boundary_clock
    assert previous_financial_cutoff(third) == finance_clock
    assert previous_history_boundaries_sha256(third) == "d" * 64


@pytest.mark.parametrize("had_finance", [False, True])
def test_admitted_notice_does_not_hide_intervening_finance(tmp_path, had_finance):
    from tests.jobs.integration.test_us_financial_publication import _financial_input, _read

    from baibai_jobs.integration.us_technical_publication import previous_financial_reference

    ready = _financial_input()
    finance = ready.financial
    assert finance is not None
    first_cutoff = finance.sec.cutoff
    second_cutoff = first_cutoff + timedelta(seconds=1)
    notice = second_cutoff + timedelta(minutes=1)
    fixed = replace(
        ready, history_boundaries_sha256="d" * 64, history_boundaries_received_at=notice
    )

    def seed(name, previous, finance):
        path = tmp_path / name
        status = seed_us_publication(
            path,
            previous=previous,
            ready=replace(fixed, financial=finance),
            source_key=SPLIT_CURRENT_KEY,
            cutoff=notice,
        )
        return path, status

    older = replace(finance, reference="fixture:before", operands_by_instrument={})
    prior, status = seed("prior.sqlite", None, older if had_finance else None)
    assert status == "published"
    if had_finance:
        assert _read(prior)["financial_candidate_count"] == 0
    else:
        assert previous_financial_reference(prior) is None

    # An unchanged notice was already known when Common received a different saved SEC input.
    newer = replace(finance, sec=replace(finance.sec, cutoff=second_cutoff))
    result, status = seed("current.sqlite", prior, newer)
    assert status == "published"
    assert previous_history_boundaries_sha256(result) == fixed.history_boundaries_sha256
    assert previous_financial_reference(result) == newer.reference
    assert _read(result)["financial_candidate_count"] == 1
    assert seed("retry.sqlite", result, newer)[1] == "retained"
    assert seed("stale.sqlite", result, older)[1] == "retained"

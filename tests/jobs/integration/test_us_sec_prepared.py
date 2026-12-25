"""Prepare in the existing US stage; open only one saved object at the Machine freeze."""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

import pytest
from botocore.exceptions import ReadTimeoutError
from compression import zstd
from tests.jobs.integration.test_listing_master_current import _Store
from tests.jobs.integration.test_us_sec_daily_wiring import _saved_finance, _with_finance_reference
from tests.jobs.integration.test_us_sec_daily_wiring import prepared as prepared
from tests.jobs.integration.test_us_split_starter import _acquire
from tests.jobs.integration.test_us_split_starter import capture as capture
from tests.jobs.integration.test_us_technical_handoff import _preclose_test_roster

from baibai_engine.investment_judgment.workflow.us_selection_context import (
    read_us_discovery_context,
)
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.storage.objects.r2 import R2Error, R2OperationStopped
from baibai_jobs.acquisition.us_history_boundaries import BOUNDARY_SOURCE_KEY
from baibai_jobs.integration import us_sec_prepared, us_split_current
from baibai_jobs.integration.us_sec_prepared import (
    CURRENT_PREPARED_US_FINANCIAL_KEY,
    PreparedUSFinancialPin,
    prepare_us_financial,
    read_prepared_us_pair,
    save_prepared_us_financial,
)
from baibai_jobs.integration.us_split_wire import decode_wire
from baibai_jobs.integration.us_technical_publication import (
    previous_financial_reference,
    seed_us_publication,
)


@pytest.mark.parametrize("has_predecessor", [False, True])
def test_lost_prepared_ack_confirms_the_exact_new_current_without_repeating_the_put(
    prepared, monkeypatch, has_predecessor
):
    store, pin, finance, stamp = prepared
    key = CURRENT_PREPARED_US_FINANCIAL_KEY
    previous_etag = None
    if has_predecessor:
        first = prepare_us_financial(pin, finance, prepared_at=stamp)
        assert save_prepared_us_financial(store, first, before_write=lambda: True) == "updated"
        previous_etag = store.values[key].etag
        stamp += timedelta(seconds=2)
        finance = replace(
            _with_finance_reference(finance, "sec:replayed"),
            sec=replace(finance.sec, cutoff=finance.sec.cutoff + timedelta(seconds=2)),
        )
    candidate = prepare_us_financial(pin, finance, prepared_at=stamp)
    put = store.put_file

    def lose_ack(name, path, **kwargs):
        assert name == key
        assert kwargs["if_match"] == previous_etag
        assert kwargs["if_none_match"] is not has_predecessor
        put(name, path, **kwargs)
        raise R2Error("prepared PUT acknowledgement lost") from ReadTimeoutError(
            endpoint_url="https://example.invalid"
        )

    monkeypatch.setattr(store, "put_file", lose_ack)
    store.put_keys.clear()
    store.get_keys.clear()
    store.head_keys.clear()

    assert save_prepared_us_financial(store, candidate, before_write=lambda: True) == "updated"
    assert store.put_keys == [key]
    assert store.get_keys == [key, key]  # Prior version, then the one readback.
    assert store.head_keys == [key]  # Only the in-memory PUT uses HEAD to construct its receipt.
    assert read_prepared_us_pair(store, cutoff=stamp)[2] == finance


@pytest.mark.parametrize(
    ("failure", "http_status", "reads"),
    [
        ("no_commit", None, 2),
        ("invalid_checksum", None, 2),
        ("competing_body", None, 2),
        ("cutoff", None, 1),
        ("stopped_read", None, 2),
        ("unknown", None, 1),
        ("http", 403, 1),
        ("http", 429, 1),
    ],
)
def test_unconfirmed_prepared_write_is_not_retried_or_reported_as_saved(
    prepared, monkeypatch, failure, http_status, reads
):
    store, pin, finance, stamp = prepared
    candidate = prepare_us_financial(pin, finance, prepared_at=stamp)
    key = CURRENT_PREPARED_US_FINANCIAL_KEY
    put, get = store.put_file, store.get_checked_object
    put_error = R2Error("prepared PUT unconfirmed", http_status=http_status)
    stop = R2OperationStopped("budget or quota stopped the readback", http_status=429)
    write_attempts = []
    in_time = True
    committed = failure in {"competing_body", "invalid_checksum", "stopped_read", "cutoff"}

    def lose_ack(name, path, **kwargs):
        nonlocal in_time
        write_attempts.append(name)
        if committed:
            put(name, path, **kwargs)
            if failure == "invalid_checksum":
                store.values[name].metadata["sha256"] = "0" * 64
            elif failure == "competing_body":
                store.store_object(name, b"a different current object")
            elif failure == "cutoff":
                in_time = False
        if failure == "unknown":
            raise put_error
        raise put_error from ReadTimeoutError(endpoint_url="https://example.invalid")

    def readback(name, *, max_bytes):
        if write_attempts and failure == "stopped_read":
            store.get_keys.append(name)
            raise stop
        return get(name, max_bytes=max_bytes)

    monkeypatch.setattr(store, "put_file", lose_ack)
    monkeypatch.setattr(store, "get_checked_object", readback)
    store.get_keys.clear()
    store.head_keys.clear()
    error = stop if failure == "stopped_read" else put_error
    with pytest.raises(type(error)) as caught:
        save_prepared_us_financial(store, candidate, before_write=lambda: in_time)
    assert caught.value is error
    assert write_attempts == [key]
    assert store.get_keys == [key] * reads
    assert store.head_keys == ([key] if committed else [])


def test_same_day_checked_prices_and_finance_preserve_actual_us_evaluation_clock(prepared):
    store, pin, finance, prepared_at = prepared
    artifact = prepare_us_financial(pin, finance, prepared_at=prepared_at)
    assert save_prepared_us_financial(store, artifact, before_write=lambda: True) == "updated"
    freeze = prepared_at + timedelta(seconds=10)
    store.get_keys.clear()
    store.head_keys.clear()
    result = us_split_current.read_current_us_technical(
        store, cutoff=freeze, use_prepared_financial=True
    )
    assert result is not None
    assert result.financial == finance
    assert store.get_keys == [
        BOUNDARY_SOURCE_KEY,
        CURRENT_PREPARED_US_FINANCIAL_KEY,
        us_split_current.SPLIT_CURRENT_KEY,
    ]
    assert store.head_keys == []
    assert result.financial.sec.cutoff < freeze
    assert read_prepared_us_pair(store, cutoff=prepared_at)[1:] == (pin.split_sha256, finance)
    assert read_prepared_us_pair(store, cutoff=finance.sec.cutoff) is None


def test_current_close_finance_has_no_same_roster_prerequisite(prepared, tmp_path):
    store, pin, baseline, stamp = prepared
    cutoff = baseline.sec.cutoff
    receipt = pin.split_cutoff + timedelta(seconds=1)
    refreshed_listing = replace(
        pin.target.listing,
        slice=replace(pin.target.listing.slice, session=receipt.date()),
        received_at=receipt,
    )
    refreshed_target = replace(pin.target, listing=refreshed_listing)
    finance = _saved_finance(refreshed_target, cutoff)
    assert baseline.sec.listing_sha256 != finance.sec.listing_sha256
    assert finance.sec.by_instrument

    pair = prepare_us_financial(pin, finance, prepared_at=stamp)
    assert save_prepared_us_financial(store, pair, before_write=lambda: True) == "updated"
    ready = us_split_current.read_current_us_technical(
        store, cutoff=stamp, use_prepared_financial=True
    )
    assert ready is not None
    assert ready.financial == finance
    runs = tmp_path / "current.sqlite"
    assert (
        seed_us_publication(
            runs,
            previous=None,
            ready=ready,
            source_key=us_split_current.SPLIT_CURRENT_KEY,
            cutoff=stamp,
        )
        == "published"
    )
    published = read_publication(path=runs, market="US")
    assert published is not None
    by_symbol = {row.symbol: row for row in published.selection.result.rows}
    assert by_symbol["BRK.B"].financial.common_stock is True
    assert by_symbol["AAPL"].financial.growth.state == "input_unresolved"


@pytest.mark.parametrize("finance_evaluated_after_latest_split", [False, True])
def test_latest_same_close_split_does_not_wait_for_its_own_prepared_packet(
    capture, prepared, finance_evaluated_after_latest_split
):
    _, raw, source, _, _ = capture
    store, pin, finance, stamp = prepared
    pair = prepare_us_financial(pin, finance, prepared_at=stamp)
    assert save_prepared_us_financial(store, pair, before_write=lambda: True) == "updated"
    offset = -1 if finance_evaluated_after_latest_split else 1
    latest = replace(source, cutoff_at=finance.sec.cutoff + timedelta(seconds=offset))
    assert us_split_current.save_current_us_split(store, latest, raw_day=raw) == "updated"
    current = us_split_current.read_current_us_technical(
        store,
        cutoff=stamp,
        previous_sha256=pin.split_sha256,
        previous_financial_reference=finance.reference,
        use_prepared_financial=True,
    )
    assert current is not None
    assert current.sha256 != pin.split_sha256
    assert current.technical.cutoff_at == latest.cutoff_at
    assert current.financial == (finance if finance_evaluated_after_latest_split else None)


@pytest.mark.parametrize(
    "field", ["split_sha256", "raw_day_sha256", "raw_scope_sha256", "price_close_at", "cutoff"]
)
def test_mismatched_packet_keeps_only_the_valid_split(prepared, field):
    store, pin, finance, stamp = prepared
    artifact = prepare_us_financial(pin, finance, prepared_at=stamp)
    if field in ("price_close_at", "cutoff"):
        anchor = finance.sec.price_close_at if field == "price_close_at" else stamp
        sec = replace(finance.sec, **{field: anchor + timedelta(seconds=1)})
        altered = artifact.packet.model_copy(update={"financial": replace(finance, sec=sec)})
    else:
        altered = artifact.packet.model_copy(update={field: "9" * 64})
    doc = zstd.compress(altered.model_dump_json().encode())
    store.store_object(
        CURRENT_PREPARED_US_FINANCIAL_KEY, len(doc).to_bytes(4, "big") + doc + pin.body
    )
    assert read_prepared_us_pair(store, cutoff=stamp) is None
    ready = us_split_current.read_current_us_technical(
        store, cutoff=stamp, use_prepared_financial=True
    )
    assert ready is not None
    assert ready.financial is None
    assert ready.technical.candidate_targets()


@pytest.mark.parametrize("lost", ["missing", "corrupt"])
def test_missing_prepared_pair_does_not_block_a_newer_actual_split(
    capture, prepared, tmp_path, lost
):
    _, raw, src, _, _ = capture
    store, pin, finance, stamp = prepared
    key = us_split_current.SPLIT_CURRENT_KEY
    assert (
        save_prepared_us_financial(
            store, prepare_us_financial(pin, finance, prepared_at=stamp), before_write=lambda: True
        )
        == "updated"
    )
    current = us_split_current.read_current_us_technical(
        store, cutoff=stamp, use_prepared_financial=True
    )
    before = tmp_path / "before.sqlite"
    assert (
        seed_us_publication(before, previous=None, ready=current, source_key=key, cutoff=stamp)
        == "published"
    )
    newer = replace(src, cutoff_at=src.cutoff_at + timedelta(seconds=1))
    assert us_split_current.save_current_us_split(store, newer, raw_day=raw) == "updated"
    if lost == "missing":
        store.values.pop(CURRENT_PREPARED_US_FINANCIAL_KEY)
    else:
        store.store_object(CURRENT_PREPARED_US_FINANCIAL_KEY, b"damaged")
    # A new/technical-only install keeps the independent baseline behavior.
    initial = us_split_current.read_current_us_technical(
        store, cutoff=stamp, use_prepared_financial=True
    )
    assert initial is not None
    assert initial.financial is None
    waiting = us_split_current.read_current_us_technical(
        store,
        cutoff=stamp,
        use_prepared_financial=True,
        previous_sha256=current.sha256,
        previous_financial_reference=finance.reference,
    )
    assert waiting == initial
    after = tmp_path / "after.sqlite"
    assert (
        seed_us_publication(after, previous=before, ready=waiting, source_key=key, cutoff=stamp)
        == "published"
    )
    old, latest = (read_publication(path=path, market="US") for path in (before, after))
    assert old is not None
    assert latest is not None
    # The split is newer even though the prior optional finance clock was later.
    assert latest.generation.evaluation_time < old.generation.evaluation_time
    assert latest.generation.as_of == old.generation.as_of
    assert latest.generation.inputs["split"].descriptor["cutoff_at"] == newer.cutoff_at.isoformat()
    assert "financial" not in latest.generation.inputs
    assert all(row.financial is None for row in latest.selection.result.rows)


@pytest.mark.parametrize("bad_listing", [False, True])
def test_current_finance_subset_and_conflicts_are_joined_per_symbol(
    prepared, tmp_path, bad_listing
):
    store, pin, finance, stamp = prepared
    key = us_split_current.SPLIT_CURRENT_KEY
    assert (
        save_prepared_us_financial(
            store, prepare_us_financial(pin, finance, prepared_at=stamp), before_write=lambda: True
        )
        == "updated"
    )
    before = tmp_path / "before.sqlite"
    current = us_split_current.read_current_us_technical(
        store, cutoff=stamp, use_prepared_financial=True
    )
    assert current is not None
    assert (
        seed_us_publication(before, previous=None, ready=current, source_key=key, cutoff=stamp)
        == "published"
    )
    ((subject, association),) = finance.sec.by_instrument.items()
    outside = f"us:alpaca:{UUID(int=122)}"
    if bad_listing:
        association = replace(association, listing_key=("XNYS", "OTHER"))
    later = stamp + timedelta(seconds=1)
    partial = _with_finance_reference(finance, "sec:current-subset")
    partial = replace(
        partial,
        sec=replace(
            partial.sec,
            cutoff=later,
            by_instrument={subject: association, outside: association},
            unbound={},
        ),
    )
    assert (
        save_prepared_us_financial(
            store, prepare_us_financial(pin, partial, prepared_at=later), before_write=lambda: True
        )
        == "updated"
    )
    latest = us_split_current.read_current_us_technical(
        store,
        cutoff=later,
        use_prepared_financial=True,
        previous_sha256=current.sha256,
        previous_financial_reference=finance.reference,
    )
    assert latest is not None
    after = tmp_path / "after.sqlite"
    assert (
        seed_us_publication(after, previous=before, ready=latest, source_key=key, cutoff=later)
        == "published"
    )
    saved = read_publication(path=after, market="US")
    assert saved is not None
    assert saved.generation.inputs["financial"].reference == partial.reference
    rows = {row.symbol: row for row in saved.selection.result.rows}
    assert outside not in saved.selection.universe_tickers
    assert rows["AAPL"].technical_state == "matched"
    assert rows["AAPL"].admits_research
    assert rows["AAPL"].financial.growth.state == "input_unresolved"
    assert rows["AAPL"].financial.growth.missing == ("sec_financial_not_supplied",)
    assert rows["AAPL"].financial.common_stock is None
    observed = read_generation(saved.generation.generation_id, path=after, market="US")
    assert observed is not None
    finance_models = [m for m in observed.models if m.model_id == "company_financials"]
    if bad_listing:
        assert not finance_models
        assert rows["BRK.B"].financial.growth.missing == ("sec_association_unverified",)
        assert rows["BRK.B"].financial.common_stock is None
    else:
        (model,) = finance_models
        assert model.subject == subject
        assert model.payload["issuer_cik"] == association.issuer_cik
        assert rows["BRK.B"].financial.common_stock is True


def test_save_is_cas_newer_only_and_a_failed_prepare_does_not_replace_valid_input(prepared):
    store, pin, finance, stamp = prepared
    first = prepare_us_financial(pin, finance, prepared_at=stamp)
    next_cutoff = finance.sec.cutoff + timedelta(seconds=2)
    next_stamp = stamp + timedelta(seconds=2)
    next_finance = replace(
        _with_finance_reference(finance, "sec:new"), sec=replace(finance.sec, cutoff=next_cutoff)
    )
    later = prepare_us_financial(pin, next_finance, prepared_at=next_stamp)
    store.before_put = lambda: save_prepared_us_financial(store, later, before_write=lambda: True)
    assert save_prepared_us_financial(store, first, before_write=lambda: True) == "conflict"
    assert save_prepared_us_financial(store, first, before_write=lambda: True) == "older"
    assert save_prepared_us_financial(store, later, before_write=lambda: False) == "cutoff"
    assert read_prepared_us_pair(store, cutoff=next_stamp)[1:] == (pin.split_sha256, next_finance)
    assert store.put_keys.count(CURRENT_PREPARED_US_FINANCIAL_KEY) == 2  # One rejected CAS.
    assert set(store.values) == {
        us_split_current.SPLIT_CURRENT_KEY,
        CURRENT_PREPARED_US_FINANCIAL_KEY,
    }


def _advance_split(pin):
    newer_data = decode_wire(pin.body).model_copy(
        update={"cutoff": pin.split_cutoff + timedelta(seconds=1)}
    )
    body = zstd.compress(newer_data.model_dump_json().encode())
    return PreparedUSFinancialPin.from_split(newer_data, sha256=sha256(body).hexdigest(), body=body)


def test_late_replay_of_older_split_cannot_replace_newer_same_day_packet(prepared):
    store, pin, finance, stamp = prepared
    newer = _advance_split(pin)
    good = prepare_us_financial(newer, finance, prepared_at=stamp)
    assert save_prepared_us_financial(store, good, before_write=lambda: True) == "updated"
    late = stamp + timedelta(seconds=15)
    stale = prepare_us_financial(
        pin,
        replace(
            _with_finance_reference(finance, "sec:late"), sec=replace(finance.sec, cutoff=late)
        ),
        prepared_at=late,
    )
    assert save_prepared_us_financial(store, stale, before_write=lambda: True) == "older"
    assert read_prepared_us_pair(store, cutoff=late)[1:] == (newer.split_sha256, finance)


@pytest.mark.parametrize(
    ("rotate_split", "partial_transport", "changed_recipe", "prior_after_cutoff"),
    [
        (False, False, False, False),
        (True, False, False, False),
        (False, True, False, False),
        (True, True, False, False),
        (False, True, True, False),
        (False, True, False, True),
    ],
)
def test_same_prepared_basis_survives_only_a_transport_partial_replay(
    prepared, caplog, rotate_split, partial_transport, changed_recipe, prior_after_cutoff
):
    store, pin, finance, stamp = prepared
    complete = _with_finance_reference(
        finance, "sec:fixed:v2:" + "7" * 64 + ":recipe:native-fiscal-v8"
    )
    reference = (
        complete.reference.replace("native-fiscal-v8", "native-fiscal-v9")
        if changed_recipe
        else complete.reference
    )
    partial = replace(
        complete,
        reference=reference + ":incomplete:" + "8" * 64,
        operands_by_instrument={},
    )

    def save(value, now, fixed=pin, *, transport=False, prepared_at=None):
        at = replace(value, sec=replace(value.sec, cutoff=now))
        pair = prepare_us_financial(fixed, at, prepared_at=prepared_at or now)
        return save_prepared_us_financial(
            store, pair, before_write=lambda: True, partial_transport=transport
        )

    later = stamp + timedelta(seconds=1)
    prepared_at = stamp + timedelta(seconds=2)
    old_prepared_at = prepared_at if prior_after_cutoff else stamp
    assert save(complete, stamp, prepared_at=old_prepared_at) == "updated"
    prior = store.values[CURRENT_PREPARED_US_FINANCIAL_KEY]
    successor = _advance_split(pin) if rotate_split else pin
    assert (
        save(partial, later, successor, transport=partial_transport, prepared_at=prepared_at)
        == "partial"
    )
    _, actual_sha, actual = read_prepared_us_pair(store, cutoff=prepared_at)
    keep = partial_transport and not rotate_split and not changed_recipe and not prior_after_cutoff
    if keep:
        assert store.values[CURRENT_PREPARED_US_FINANCIAL_KEY] == prior
        assert actual_sha == pin.split_sha256
        assert actual.reference == complete.reference
        assert actual.operands_by_instrument == complete.operands_by_instrument
        assert actual.sec.cutoff == stamp
        assert "exact prepared input retained" in caplog.text
    else:
        assert actual_sha == successor.split_sha256
        assert actual.reference == partial.reference
        assert not actual.operands_by_instrument
        assert save(complete, stamp) == "older"
        assert save(complete, later + timedelta(seconds=1), successor) == "updated"


@pytest.mark.parametrize("same_bundle", [True, False])
def test_latest_split_publishes_only_the_newly_proved_finance(prepared, tmp_path, same_bundle):
    store, pin, finance, stamp = prepared
    key = us_split_current.SPLIT_CURRENT_KEY
    complete = _with_finance_reference(finance, "sec:fixed:v2:" + "7" * 64)

    def save(value, now, fixed=pin):
        at = replace(value, sec=replace(value.sec, cutoff=now))
        pair = prepare_us_financial(fixed, at, prepared_at=now)
        return save_prepared_us_financial(store, pair, before_write=lambda: True)

    assert save(complete, stamp) == "updated"
    prior = tmp_path / "prior.sqlite"
    ready = us_split_current.read_current_us_technical(
        store, cutoff=stamp, use_prepared_financial=True
    )
    assert ready is not None
    assert (
        seed_us_publication(prior, previous=None, ready=ready, source_key=key, cutoff=stamp)
        == "published"
    )

    # The independent rolling Prepared pointer is not the last admitted Runs.
    intervening = _with_finance_reference(finance, "sec:fixed:v2:" + "8" * 64)
    assert save(intervening, stamp + timedelta(seconds=1)) == "updated"
    base = "sec:fixed:v2:" + ("7" if same_bundle else "9") * 64
    partial = replace(
        complete, reference=base + ":incomplete:" + "0" * 64, operands_by_instrument={}
    )
    if not same_bundle:
        # A genuinely changed bundle can withdraw a prior amount after a witnessed amendment.
        issuers = {
            cik: replace(
                issuer,
                periodic="annual_amendment_unresolved",
                periodic_accession=None,
                periodic_period_end=None,
            )
            for cik, issuer in partial.sec.by_issuer.items()
        }
        partial = replace(partial, sec=replace(partial.sec, by_issuer=issuers))
    later = stamp + timedelta(seconds=2)
    advanced = _advance_split(pin)
    assert save(partial, later, advanced) == "partial"
    proposed = us_split_current.read_current_us_technical(
        store,
        cutoff=later,
        use_prepared_financial=True,
        previous_sha256=pin.split_sha256,
        previous_financial_reference=complete.reference,
    )
    assert proposed is not None
    assert proposed.sha256 == advanced.split_sha256
    after = tmp_path / "after.sqlite"
    assert (
        seed_us_publication(after, previous=prior, ready=proposed, source_key=key, cutoff=later)
        == "published"
    )
    assert previous_financial_reference(after) == partial.reference
    publication = read_publication(path=after, market="US")
    assert publication is not None
    generation = read_generation(publication.generation.generation_id, path=after, market="US")
    assert generation is not None
    (observed,) = (m for m in generation.models if m.model_id == "company_financials")
    assert observed.payload["operands"] is None  # Never copy amounts from a prior Runs.
    assert generation.inputs["split"].descriptor["split_sha256"] == advanced.split_sha256
    if not same_bundle:
        assert observed.payload["issuer_observations"]["periodic"] == "annual_amendment_unresolved"

    inspection = read_us_discovery_context(
        path=after,
        as_of=None,
        known_at=publication.published_at,
        generation_id=None,
        selection_id=None,
        page=0,
        question="input_gap",
    )
    missing = ["common_stock_unverified"]
    if not same_bundle:
        missing.append("annual_amendment_unresolved")
    row = next(r for r in inspection["subjects"] if r["instrument_id"] == observed.subject)
    assert row["financial"]["growth"]["missing"] == missing
    assert inspection["financial_coverage"]["reasons_with_model"] == dict.fromkeys(missing, 1)


def test_same_bundle_new_recipe_keeps_original_until_a_later_evaluation(prepared, tmp_path):
    store, pin, finance, stamp = prepared
    bundle = "sec:fixed:v2:" + "7" * 64
    old_finance = _with_finance_reference(
        replace(finance, operands_by_instrument={}), bundle + ":recipe:native-fiscal-v10"
    )
    fixed = _with_finance_reference(finance, bundle + ":recipe:native-fiscal-v11")
    key = us_split_current.SPLIT_CURRENT_KEY

    def save(data, at):
        return save_prepared_us_financial(
            store, prepare_us_financial(pin, data, prepared_at=at), before_write=lambda: True
        )

    assert save(old_finance, stamp) == "updated"
    old = us_split_current.read_current_us_technical(
        store, cutoff=stamp, use_prepared_financial=True
    )
    assert old is not None
    prior = tmp_path / "prior.sqlite"
    assert seed_us_publication(prior, previous=None, ready=old, source_key=key, cutoff=stamp) == (
        "published"
    )
    original = read_publication(path=prior, market="US")
    assert original is not None
    original_bytes = sha256(prior.read_bytes()).hexdigest()

    assert save(fixed, stamp) == "conflict"
    assert read_prepared_us_pair(store, cutoff=stamp)[2] == old_finance
    retained = tmp_path / "retained.sqlite"
    assert (
        seed_us_publication(
            retained,
            previous=prior,
            ready=replace(old, financial=fixed),
            source_key=key,
            cutoff=stamp,
        )
        == "retained"
    )
    assert read_publication(path=retained, market="US") == original

    later = stamp + timedelta(seconds=1)
    # The same recipe keeps the existing packet, even at a later cutoff.
    obsolete = _with_finance_reference(fixed, old_finance.reference)
    obsolete = replace(obsolete, sec=replace(obsolete.sec, cutoff=later))
    assert save(obsolete, later) == "unchanged"
    assert read_prepared_us_pair(store, cutoff=later)[2] == old_finance

    fixed = replace(fixed, sec=replace(fixed.sec, cutoff=later))
    assert save(fixed, later) == "updated"
    candidate = us_split_current.read_current_us_technical(
        store,
        cutoff=later,
        use_prepared_financial=True,
        previous_sha256=old.sha256,
        previous_financial_reference=old_finance.reference,
    )
    assert candidate is not None
    assert candidate.sha256 == old.sha256
    updated = tmp_path / "updated.sqlite"
    assert (
        seed_us_publication(updated, previous=prior, ready=candidate, source_key=key, cutoff=later)
        == "published"
    )
    latest = read_publication(path=updated, market="US")
    assert latest is not None
    assert latest.selection_id != original.selection_id
    assert latest.generation.generation_id != original.generation.generation_id
    assert latest.generation.evaluation_time == later
    assert latest.generation.inputs["financial"].reference == fixed.reference
    generation = read_generation(latest.generation.generation_id, path=updated, market="US")
    assert generation is not None
    (model,) = (m for m in generation.models if m.model_id == "company_financials")
    assert model.payload["operands"]["common_stock"] is True
    assert sha256(prior.read_bytes()).hexdigest() == original_bytes


def test_corrupt_multiple_or_oversize_frames_are_unavailable_but_r2_stop_escapes(
    prepared, monkeypatch
):
    store, pin, finance, stamp = prepared
    artifact = prepare_us_financial(pin, finance, prepared_at=stamp)
    key = CURRENT_PREPARED_US_FINANCIAL_KEY
    good = us_sec_prepared._encode(artifact)
    store.store_object(key, good + zstd.compress(b"{}"))
    assert read_prepared_us_pair(store, cutoff=stamp) is None
    store.store_object(key, good)
    monkeypatch.setattr(us_sec_prepared, "EXPANDED_LIMIT", 32)
    assert read_prepared_us_pair(store, cutoff=stamp) is None

    def stopped(*_, **__):
        raise R2OperationStopped("configured stop")

    monkeypatch.setattr(store, "get_checked_object", stopped)
    with pytest.raises(R2OperationStopped, match="configured stop"):
        us_split_current.read_current_us_technical(store, cutoff=stamp, use_prepared_financial=True)


def test_prepared_pair_roundtrips_an_actual_current_roster_after_the_price_close(capture):
    _, raw, baseline, _, _ = capture
    rosters = _preclose_test_roster(baseline.cutoff_at - timedelta(seconds=1))
    source, _, _ = _acquire(rosters, raw, failure="mixed_missing")
    assert source is not None
    store = _Store()
    assert us_split_current.save_current_us_split(store, source, raw_day=raw) == "updated"
    body = store.values[us_split_current.SPLIT_CURRENT_KEY].body
    wire = decode_wire(body)
    pin = PreparedUSFinancialPin.from_split(wire, sha256=sha256(body).hexdigest(), body=body)
    assert pin.target.price_session == raw.day.session
    assert pin.target.listing.received_at > pin.target.price_close_at
    stamp = baseline.cutoff_at + timedelta(minutes=1)
    finance = _saved_finance(pin.target, stamp, available_at=stamp)
    assert finance.sec.by_instrument
    pair = prepare_us_financial(pin, finance, prepared_at=stamp)
    assert save_prepared_us_financial(store, pair, before_write=lambda: True) == "updated"
    assert read_prepared_us_pair(store, cutoff=stamp)[2] == finance
    ready = us_split_current.read_current_us_technical(
        store, cutoff=stamp, use_prepared_financial=True
    )
    assert ready is not None
    assert ready.financial == finance

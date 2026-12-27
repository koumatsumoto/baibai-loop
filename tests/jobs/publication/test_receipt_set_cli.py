"""Existing explicit source CLI on the native cold fixed Market (fixture only)."""

from __future__ import annotations

import json
import uuid
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from tests.helpers.external_assessment_html import monex_eps_section, monex_html
from tests.helpers.external_assessment_publication import pair_responses
from tests.helpers.external_assessment_responses import response
from tests.jobs.publication.test_receipt_object_set_lineage import graph as graph
from tests.jobs.publication.test_receipt_set_owner import (
    _append_and_stage,
    _header_db,
    _objects,
    _rehydrate,
    _Source,
)
from tests.jobs.publication.test_receipt_set_owner import native as native

from baibai_engine.cli.external_assessment import main
from baibai_engine.data_collection.receipts.public_pages import receipt_set as owner
from baibai_engine.data_collection.receipts.public_pages.receipts import EquityWebReceiptError
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as HEADER,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW,
)
from baibai_engine.machine_analysis.observations.external_assessments.monex_receipt import (
    project_monex_eps,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization import monex
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)
from baibai_engine.machine_analysis.observations.external_assessments.reader import (
    read_observations,
)
from baibai_engine.machine_analysis.observations.external_assessments.store import save_observations
from baibai_engine.storage.snapshots import objects
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.hydrate import LakeHydrateError
from baibai_engine.storage.snapshots.keys import current_release_pointer_key
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
from baibai_engine.storage.snapshots.retained_rows import proof_path
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.publication import snapshot_write_cli

_AT = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)


def _monex(ticker, *, extra=None, stamp=_AT):
    return response(
        "monex",
        ticker,
        (monex_html(ticker) + (monex_eps_section() if extra is None else extra)).encode(),
        url=monex.public_url(ticker),
        received_at_utc=stamp,
    )


@pytest.fixture
def selected_cli(native, tmp_path, monkeypatch):
    a, b = _monex("7203"), _monex("6758")
    ambiguous = _monex("9432", extra=monex_eps_section() * 2)
    bad = replace(_monex("4567"), body=b"<html>unknown source page</html>")
    page, iframe = pair_responses("rakuten", "1301", received_at_utc=_AT)
    iframe = replace(iframe, received_at_utc=_AT + timedelta(minutes=2))
    incomplete, _ = pair_responses("rakuten", "6501", received_at_utc=_AT)
    old = (a, b, ambiguous, bad, page, iframe, incomplete)
    _, _, prior, _ = _append_and_stage(
        native, tmp_path, responses=old, expected_additions=len(old), build_id="cli-actual-prior"
    )
    later = _rehydrate(native, tmp_path, prior, "cli-later")
    duplicate = _monex("7203")  # exactly same time & typed key, new source receipt
    _, _, fixed, _ = _append_and_stage(
        later, tmp_path, responses=(duplicate,), expected_additions=1, build_id="cli-actual-late"
    )
    store = native["store"]
    monkeypatch.setattr(snapshot_write_cli, "LAKE_DATASETS", native["graph"]["catalog"])
    # Exercise the real native full hydration, then the real read-only CLI
    # using the exact graph & proof retained in its own mirror. Mock only the
    # remote transport with MemoryR2; no alternate receipt or projection owner.
    market = tmp_path / "cli-native-market.sqlite"
    _header_db(market, fixed).close()
    mirror = tmp_path / "cli-native-mirror"
    store.get_keys.clear()
    with lake_session() as session:
        report = snapshot_write_cli.hydrate_release(
            session,
            LakeObjectCache(root=mirror, source=_Source(store)),
            store=market,
            release=fixed,
            bucket=None,
            mode="full",
        )
    raw_objects = _objects(fixed.dataset_manifest(RAW.name))
    assert set(report.rows) == set(fixed.dataset_names()) - {RAW.name}
    assert report.rows[HEADER.name] == fixed.dataset_manifest(RAW.name).totals.rows
    assert not raw_objects.keys() & set(store.get_keys)
    assert not any((mirror / key).exists() for key in raw_objects)
    proof = proof_path(mirror, fixed.manifest_sha256)
    assert proof.is_file()
    with closing(open_connection(market)) as conn:
        locations = dict(
            conn.execute("SELECT receipt_id, object_key FROM equity_web_receipt_headers")
        )
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='equity_web_source_responses'"
            ).fetchone()
            is None
        )
    assert locations[a.receipt_id] == locations[b.receipt_id]
    assert locations[page.receipt_id] != locations[iframe.receipt_id]
    assert locations[duplicate.receipt_id] != locations[a.receipt_id]

    # Only the selected immutable R2 objects can be fetched through the existing
    # cache, with no graph or pointer GET. Local-only still works when retained.
    def source(*, mirror, bucket=None, env=None):
        return nullcontext(_Source(store) if bucket else LocalMirrorSource(mirror))

    monkeypatch.setattr(objects, "open_lake_source", source)
    groups = []
    read_object = owner.iter_receipt_object_rows

    def tracked(session, cache, part, obj, **kwargs):
        groups.append(obj.key)
        yield from read_object(session, cache, part, obj, **kwargs)

    monkeypatch.setattr(owner, "iter_receipt_object_rows", tracked)
    expected = tmp_path / "cli-expected-market.sqlite"
    open_connection(expected).close()
    unrelated = decode_attempt(pair_responses("kabumap", "9501", received_at_utc=_AT))
    incorrect_prices = decode_attempt(
        pair_responses("monex", "7203", received_at_utc=_AT, value="999円")
    )
    save_observations(market, (unrelated, incorrect_prices))
    # Independent expected L2 rows from the exact intended originals.
    save_observations(
        expected,
        (unrelated, decode_attempt((a,)), decode_attempt((b,)), decode_attempt((page, iframe))),
    )
    store.get_keys.clear()
    store.put_keys.clear()
    return locals()


def _show(f, selected, *, ticker=None, cutoff=None, remote=True):
    return [
        "show",
        "--db",
        str(f["market"]),
        "--ticker",
        ticker or selected.requested_ticker,
        "--cutoff",
        (cutoff or selected.received_at_utc).isoformat(),
        "--monex-eps-receipt-id",
        selected.receipt_id,
        "--mirror",
        str(f["mirror"]),
        *(["--bucket", "fixture"] if remote else []),
    ]


def _rebuild(f, originals, *, db=None, remote=True):
    return [
        "rebuild-raw",
        "--db",
        str(db or f["market"]),
        "--mirror",
        str(f["mirror"]),
        *(["--bucket", "fixture"] if remote else []),
        *(arg for original in originals for arg in ("--attempt-id", original.attempt_id)),
    ]


def _assert_no_writes(f, fingerprint, proof):
    assert sha256_file(f["market"]) == fingerprint
    assert f["proof"].read_bytes() == proof
    assert f["store"].put_keys == []
    assert current_release_pointer_key() not in f["store"].get_keys


def test_existing_show_reads_exact_old_receipt_not_late_duplicate(selected_cli, capsys):
    f = selected_cli
    a = f["a"]
    fingerprint, proof = sha256_file(f["market"]), f["proof"].read_bytes()
    assert main(_show(f, a)) == 0
    got = json.loads(capsys.readouterr().out)
    expected = project_monex_eps(a, ticker=a.requested_ticker, cutoff=_AT)
    assert got["selected_monex_eps_receipt"] == expected.model_dump(mode="json")
    assert expected.reference_eps.current_fy.eps_jpy_per_share == -3.5
    assert expected.reference_eps.next_fy.eps_jpy_per_share == 0
    assert f["store"].get_keys == f["groups"] == [f["locations"][a.receipt_id]]
    assert not (f["mirror"] / f["locations"][f["duplicate"].receipt_id]).exists()
    _assert_no_writes(f, fingerprint, proof)

    # The same proof supports repeated read-only use. No transport or current
    # head is required once the exact selected object is in the same mirror.
    f["store"].get_keys.clear()
    assert main(_show(f, a, remote=False)) == 0
    assert json.loads(capsys.readouterr().out) == got
    assert f["store"].get_keys == []
    _assert_no_writes(f, fingerprint, proof)
    assert main(_show(f, f["ambiguous"])) == 0
    assert (
        json.loads(capsys.readouterr().out)["selected_monex_eps_receipt"]["reference_eps"] is None
    )
    _assert_no_writes(f, fingerprint, proof)


def test_show_rejects_invalid_scope_and_unproven_header_before_selected_body(selected_cli, capsys):
    f = selected_cli
    a = f["a"]
    fingerprint, proof = sha256_file(f["market"]), f["proof"].read_bytes()
    for args in (
        _show(f, a, ticker="1301"),
        _show(f, a, cutoff=_AT - timedelta(microseconds=1)),
        _show(f, f["page"]),
        _show(f, replace(a, receipt_id=str(uuid.uuid4()))),
        _show(f, a)[:-4],
    ):
        assert main(args) == 1
        assert capsys.readouterr().out == ""
    assert f["groups"] == f["store"].get_keys == []
    _assert_no_writes(f, fingerprint, proof)
    f["proof"].unlink()
    assert main(_show(f, a)) == 1
    assert capsys.readouterr().out == ""
    assert not f["proof"].exists()
    f["proof"].write_bytes(proof)
    with closing(open_connection(f["market"])) as conn, conn:
        conn.execute(
            "UPDATE equity_web_receipt_headers SET body_sha256=? WHERE receipt_id=?",
            ("a" * 64, a.receipt_id),
        )
    fingerprint = sha256_file(f["market"])
    assert main(_show(f, a)) == 1
    assert capsys.readouterr().out == ""
    assert f["groups"] == f["store"].get_keys == []
    _assert_no_writes(f, fingerprint, proof)


def test_existing_rebuild_is_atomic_grouped_and_matches_exact_selected_originals(
    selected_cli, capsys
):
    f = selected_cli
    selected = (f["a"], f["b"], f["page"])
    proof = f["proof"].read_bytes()
    assert main(_rebuild(f, selected)) == 0
    assert json.loads(capsys.readouterr().out) == {"observations_rebuilt": 3, "status": "rebuilt"}
    selected_keys = {f["locations"][item.receipt_id] for item in (*selected, f["iframe"])}
    assert len(f["groups"]) == len(f["store"].get_keys) == len(selected_keys)
    assert set(f["groups"]) == set(f["store"].get_keys) == selected_keys
    cutoff = _AT + timedelta(days=1)
    for ticker in ("7203", "6758", "1301", "9501", "9432", "4567", "6501"):
        assert read_observations(f["market"], ticker, cutoff) == read_observations(
            f["expected"], ticker, cutoff
        )
    assert read_observations(f["market"], "9501", cutoff).quants_scores[0].latest == f["unrelated"]
    with closing(open_connection(f["market"])) as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='equity_web_source_responses'"
            ).fetchone()
            is None
        )
        assert (
            dict(conn.execute("SELECT receipt_id,object_key FROM equity_web_receipt_headers"))
            == f["locations"]
        )
    assert f["proof"].read_bytes() == proof
    assert not f["store"].put_keys
    assert current_release_pointer_key() not in f["store"].get_keys


def test_rebuild_rejects_missing_incomplete_malformed_duplicate_and_body_failure(
    selected_cli, capsys
):
    f = selected_cli
    a = f["a"]
    fingerprint, proof = sha256_file(f["market"]), f["proof"].read_bytes()
    for selected in (
        (a, replace(a, attempt_id=str(uuid.uuid4()))),
        (a, f["incomplete"]),
        (a, f["bad"]),
        (a, f["duplicate"]),
    ):
        assert main(_rebuild(f, selected)) == 1
        assert capsys.readouterr().out == ""
        _assert_no_writes(f, fingerprint, proof)
    # A previously readable group followed by a missing second object's bytes
    # must not replace either selected L2 row. No fallback to another receipt.
    key = f["locations"][f["iframe"].receipt_id]
    f["store"].values.pop(key)
    f["store"].get_keys.clear()
    assert main(_rebuild(f, (a, f["page"]))) == 1
    assert capsys.readouterr().out == ""
    assert f["store"].get_keys == [key]
    _assert_no_writes(f, fingerprint, proof)


def test_show_selected_corruption_and_old_graph_failure_are_not_new_reads(selected_cli, capsys):
    f = selected_cli
    a = f["a"]
    fingerprint, proof = sha256_file(f["market"]), f["proof"].read_bytes()
    key = f["locations"][a.receipt_id]
    body = f["store"].values[key].body
    f["store"].values[key] = replace(f["store"].values[key], body=body[:-1] + bytes([body[-1] ^ 1]))
    assert main(_show(f, a)) == 1
    assert capsys.readouterr().out == ""
    assert f["store"].get_keys == [key]
    _assert_no_writes(f, fingerprint, proof)
    # No graph fallback even with an explicitly authorized transport.
    (f["mirror"] / f["fixed"].manifest_key).unlink()
    f["store"].get_keys.clear()
    assert main(_show(f, a)) == 1
    assert capsys.readouterr().out == ""
    assert f["store"].get_keys == []
    _assert_no_writes(f, fingerprint, proof)


def test_show_pins_historical_graph_when_current_has_advanced(selected_cli, tmp_path, capsys):
    f = selected_cli
    market = tmp_path / "historical-cli-market.sqlite"
    mirror = tmp_path / "historical-cli-mirror"
    prior = f["prior"]
    assert prior.release_id != f["fixed"].release_id
    pointer = f["store"].values[current_release_pointer_key()].body
    _header_db(market, prior).close()
    with lake_session() as session:
        report = snapshot_write_cli.hydrate_release(
            session,
            LakeObjectCache(root=mirror, source=_Source(f["store"])),
            store=market,
            release=prior,
            bucket=None,
            mode="full",
        )
    assert RAW.name not in report.rows
    f["store"].get_keys.clear()
    historical = {
        **f,
        "market": market,
        "mirror": mirror,
        "proof": proof_path(mirror, prior.manifest_sha256),
    }
    fingerprint, proof = sha256_file(market), historical["proof"].read_bytes()
    assert main(_show(historical, f["a"])) == 0
    assert (
        json.loads(capsys.readouterr().out)["selected_monex_eps_receipt"]["receipt_id"]
        == f["a"].receipt_id
    )
    assert f["store"].get_keys == [f["locations"][f["a"].receipt_id]]
    # A receipt only in the later release cannot be supplied by the live head.
    assert main(_show(historical, f["duplicate"])) == 1
    assert capsys.readouterr().out == ""
    assert f["store"].get_keys == [f["locations"][f["a"].receipt_id]]
    _assert_no_writes(historical, fingerprint, proof)
    assert f["store"].values[current_release_pointer_key()].body == pointer


def test_full_hydration_rejects_legacy_graph_and_native_requires_fixed_origin(
    native, tmp_path, monkeypatch
):
    graph = native["graph"]
    monkeypatch.setattr(snapshot_write_cli, "LAKE_DATASETS", graph["catalog"])
    # Build an explicitly historical fixed raw-only graph; the current
    # production admission and hydrate must never accept it as a live Market.
    from tests.jobs.publication.test_receipt_object_set_lineage import legacy_raw_fixture

    from baibai_engine.storage.snapshots.reader import resolve_release
    from baibai_engine.storage.snapshots.release import create_release

    _, raw_path = legacy_raw_fixture(graph)
    path, release = create_release(
        dataset_manifest_paths=[
            raw_path,
            *(report.manifest_path for report in graph["reports"].values()),
        ],
        mirror_root=graph["mirror"],
        release_id="historical-raw-only",
        catalog=graph["catalog"],
        policy=graph["policy"].model_copy(update={"native_receipt_owner": False}),
    )
    old = resolve_release(
        LocalMirrorSource(graph["mirror"]), release.release_id, manifest_sha256=sha256_file(path)
    )
    store = native["store"]
    old_db = graph["database"]
    old_sha = sha256_file(old_db)
    cache = LakeObjectCache(root=tmp_path / "legacy-full-cache", source=_Source(store))
    destination = tmp_path / "legacy-full-hydration-rejected.sqlite"
    store.get_keys.clear()
    with (
        lake_session() as session,
        pytest.raises(EquityWebReceiptError, match="native receipt/header pair"),
    ):
        snapshot_write_cli.hydrate_release(
            session, cache, store=destination, release=old, bucket=None, mode="full"
        )
    assert not destination.exists()
    assert store.get_keys == []
    assert sha256_file(old_db) == old_sha
    # A native full fill repairs only that exact fixed Market. A genuine v59
    # store carrying a different origin may not be relabelled by this path.
    wrong_origin = tmp_path / "native-wrong-origin.sqlite"
    _header_db(wrong_origin, graph["old"]).close()
    before = sha256_file(wrong_origin)
    with lake_session() as session, pytest.raises(LakeHydrateError, match="partial hydration"):
        snapshot_write_cli.hydrate_release(
            session, cache, store=wrong_origin, release=native["fixed"], bucket=None, mode="full"
        )
    assert sha256_file(wrong_origin) == before

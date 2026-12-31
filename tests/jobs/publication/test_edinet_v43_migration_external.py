"""Temporary cutover must preserve the ordinary native receipt proof owner."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace

import pytest
from tests.jobs.publication.test_receipt_set_owner import _Source
from tests.jobs.publication.test_receipt_set_owner import graph as graph
from tests.jobs.publication.test_receipt_set_owner import native as native

from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.snapshots.retained_rows import proof_path, save_proof
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.integration import sources


@pytest.mark.parametrize("fault", ["release", "key", "sha", "no-origin", "missing-proof", None])
def test_explicit_cutover_predecessor_does_not_bypass_header_proof(native, monkeypatch, fault):
    fixed, mirror, market, store = (
        native["fixed"],
        native["mirror"],
        native["hot"],
        native["store"],
    )
    if fault == "no-origin":
        with closing(open_connection(market)) as connection, connection:
            connection.execute("DELETE FROM lake_store_origin")
    save_proof(mirror, native["proof"])
    path = proof_path(mirror, fixed.manifest_sha256)
    if fault == "missing-proof":
        path.unlink()
    predecessor = fixed
    if fault == "release":
        predecessor = replace(fixed, release_id="different")
    elif fault == "key":
        predecessor = replace(fixed, manifest_key="different")
    elif fault == "sha":
        predecessor = replace(fixed, manifest_sha256="f" * 64)

    def no_current_policy(_source, _pointer):
        pytest.fail("only the explicit old-policy proof may reach the cutover path")

    monkeypatch.setattr(sources, "resolve_machine_lake", no_current_policy)
    monkeypatch.setattr(sources, "verified_git_commit", lambda: "e" * 40)
    before = market.read_bytes()
    store.get_keys.clear()
    store.head_keys.clear()
    store.put_keys.clear()
    store.delete_keys.clear()
    kwargs = dict(
        market=market,
        mirror=mirror,
        receipt_source=_Source(store),
        migration_predecessor=predecessor,
    )
    if fault is None:
        state, handoff = sources._apply_external(store, [], **kwargs)
        assert state is None
        assert handoff is not None
        assert handoff.prior_release_id == fixed.release_id
        assert handoff.prior_release_sha256 == fixed.manifest_sha256
        assert handoff.header_rows == native["proof"].rows
        assert not path.exists()
    else:
        message = (
            "fixed header proof"
            if fault == "missing-proof"
            else "verified Market origin"
            if fault == "no-origin"
            else "predecessor differs from the Market origin"
        )
        with pytest.raises(LakePublishError, match=message):
            sources._apply_external(store, [], **kwargs)
        assert path.exists() == (fault != "missing-proof")
    assert market.read_bytes() == before
    assert not store.get_keys
    assert not store.head_keys
    assert not store.put_keys
    assert not store.delete_keys

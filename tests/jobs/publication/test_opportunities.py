"""The public pointer is replaceable, but never owns a reviewed valuation or its revision."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from tests.helpers.r2_store import CheckedMemoryR2Store

from baibai_engine.opportunities.model import OpportunityAssessment, ReviewedOpportunity
from baibai_engine.opportunities.store import initialize_store, save_reviewed
from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError
from baibai_jobs.cli import main
from baibai_jobs.publication.opportunities import publish_current

NOW = datetime(2026, 12, 10, tzinfo=UTC)
JP_KEY = "opportunities/jp.json"


def _save_finding(db, *, market="JP", ticker="DEMO", when=NOW, reason="Illustrative only."):
    draft = OpportunityAssessment.model_validate(
        dict(
            market=market,
            ticker=ticker,
            share_class="ordinary",
            currency="JPY" if market == "JP" else "USD",
            quote_price="100",
            as_of="2026-12-09",
            quote_date="2026-12-09",
            horizon_end="2027-12-09",
            author="private-author",
            conclusion="undetermined",
            rationale=reason,
            countercase="The cost base may rise.",
            revisit_when="Next filing.",
            evidence=[{"label": "Synthetic filing"}],
        )
    )
    reviewed = ReviewedOpportunity.model_validate(
        {
            "assessment": draft,
            "review": {
                "reviewer": "private-reviewer",
                "reviewed_at": when,
                "assessment_sha256": draft.digest(),
            },
        }
    )
    save_reviewed(db, reviewed)
    return reviewed.public_view()


def test_cli_never_treats_missing_source_as_empty_and_only_publishes_on_request(
    tmp_path, capsys, monkeypatch
):
    db = tmp_path / "evaluations.sqlite"
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    args = ["publish-opportunities", "--store", str(db), "--market", "JP"]
    assert main(args) == 1
    assert not capsys.readouterr().out
    assert not db.exists()
    initialize_store(db)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "empty"

    from baibai_jobs.publication import opportunities

    monkeypatch.setattr(
        opportunities,
        "Boto3R2Store",
        lambda *, bucket: {"baibai-stores": private, "baibai-serving": serving}[bucket],
    )
    monkeypatch.delenv("R2_STORES_BUCKET", raising=False)
    monkeypatch.delenv("R2_SERVING_BUCKET", raising=False)
    assert main([*args, "--stage-reviewed"]) == 1
    capsys.readouterr()
    assert not private.put_keys
    assert not serving.put_keys
    row = _save_finding(db)
    _save_finding(db, market="US")
    assert main([*args, "--stage-reviewed"]) == 0
    digest = capsys.readouterr().out.strip()
    assert len(digest) == 64
    assert private.put_keys == ["opportunities/current/jp.json"]
    assert not serving.put_keys
    release = ["publish-opportunities", "--market", "JP", "--source-sha256", digest]
    assert main(release) == 0
    ready = json.loads(serving.values[JP_KEY].body)
    assert ready["items"] == [row]
    assert ready["generation"] == capsys.readouterr().out.strip()
    assert "private-reviewer" not in serving.values[JP_KEY].body.decode()
    assert main(release) == 0
    assert serving.put_keys == [JP_KEY]
    with pytest.raises(SystemExit):
        main([*args, "--expected-version", "absent"])


def test_partial_stage_preserves_peers_refuses_old_digest_and_conflicting_revision(tmp_path):
    from baibai_jobs.publication.opportunities import publish_staged, stage_reviewed

    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    db, update = tmp_path / "initial", tmp_path / "increment"
    _save_finding(db, ticker="A")
    peer = _save_finding(db, ticker="B")
    _save_finding(db, market="US")
    us = stage_reviewed(db, "US", private=private)
    us_before = private.values["opportunities/current/us.json"].body
    first = stage_reviewed(db, "JP", private=private)
    publish_staged("JP", first, private=private, serving=serving, now=NOW)
    updated = _save_finding(update, ticker="A", when=NOW + timedelta(days=1), reason="Updated.")
    second = stage_reviewed(update, "JP", private=private)
    assert first != second
    assert stage_reviewed(update, "JP", private=private) == second
    assert private.put_keys.count("opportunities/current/jp.json") == 2
    with pytest.raises(ValueError, match="stale"):
        stage_reviewed(db, "JP", private=private)
    conflict = tmp_path / "conflict"
    _save_finding(conflict, ticker="A", when=NOW + timedelta(days=1), reason="Other.")
    with pytest.raises(ValueError, match="conflict"):
        stage_reviewed(conflict, "JP", private=private)
    with pytest.raises(LakeCASConflict):
        publish_staged("JP", first, private=private, serving=serving, now=NOW)
    publish_staged("JP", second, private=private, serving=serving, now=NOW)
    assert json.loads(serving.values[JP_KEY].body)["items"] == [updated, peer]
    assert private.values["opportunities/current/us.json"].body == us_before
    assert us != second
    assert serving.put_keys == [JP_KEY, JP_KEY]


def test_readback_failure_recovers_same_saved_generation_and_stale_retry_cannot_undo_it(
    tmp_path, monkeypatch
):
    old_db, db = tmp_path / "older.sqlite", tmp_path / "latest.sqlite"
    initialize_store(old_db)
    row = _save_finding(db)
    serving = CheckedMemoryR2Store()
    first = publish_current(
        old_db, "JP", serving=serving, expected_version="absent", published_at=NOW
    )
    get = serving.get_checked_object
    with monkeypatch.context() as patch:

        def fail_after_put(key, *, max_bytes):
            if len(serving.put_keys) == 2:
                return None
            return get(key, max_bytes=max_bytes)

        patch.setattr(serving, "get_checked_object", fail_after_put)
        with pytest.raises(LakePublishError, match="readback"):
            publish_current(db, "JP", serving=serving, expected_version=first, published_at=NOW)
    # No second save or object write: the previously unacknowledged value actually arrived.
    latest = publish_current(
        db, "JP", serving=serving, expected_version=first, published_at=NOW + timedelta(minutes=4)
    )
    before = serving.values[JP_KEY].body
    assert json.loads(before)["items"] == [row]
    assert json.loads(before)["generation"] == latest
    assert json.loads(before)["published_at"] == NOW.isoformat()
    with pytest.raises(LakeCASConflict):
        publish_current(
            old_db,
            "JP",
            serving=serving,
            expected_version=first,
            published_at=NOW + timedelta(days=1),
        )
    assert serving.put_keys == [JP_KEY, JP_KEY]
    assert serving.values[JP_KEY].body == before


def test_racing_writer_wins_without_automatic_rebase(tmp_path, monkeypatch):
    previous_db, local_db, winner_db = (tmp_path / name for name in ("previous", "local", "winner"))
    initialize_store(previous_db)
    _save_finding(local_db)
    # A separately reviewed value, not a new local save attempted by either publisher.
    _save_finding(winner_db, ticker="DIFFERENT")
    serving = CheckedMemoryR2Store()
    previous = publish_current(
        previous_db, "JP", serving=serving, expected_version="absent", published_at=NOW
    )
    put = serving.put_file

    def race(key, path, **options):
        monkeypatch.setattr(serving, "put_file", put)
        publish_current(
            winner_db, "JP", serving=serving, expected_version=previous, published_at=NOW
        )
        return put(key, path, **options)

    monkeypatch.setattr(serving, "put_file", race)
    with pytest.raises(LakeCASConflict):
        publish_current(
            local_db, "JP", serving=serving, expected_version=previous, published_at=NOW
        )
    assert [r["ticker"] for r in json.loads(serving.values[JP_KEY].body)["items"]] == ["DIFFERENT"]

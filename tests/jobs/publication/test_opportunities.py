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


def _save_finding(db, *, market="JP", ticker="DEMO"):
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
            rationale="Illustrative only.",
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
                "reviewed_at": NOW,
                "assessment_sha256": draft.digest(),
            },
        }
    )
    save_reviewed(db, reviewed)
    return reviewed.public_view()


def test_cli_never_treats_missing_source_as_empty_and_only_publishes_on_request(
    tmp_path, capsys, monkeypatch
):
    db, serving = tmp_path / "evaluations.sqlite", CheckedMemoryR2Store()
    args = ["publish-opportunities", "--store", str(db), "--market", "JP"]
    assert main(args) == 1
    assert not capsys.readouterr().out
    assert not db.exists()
    initialize_store(db)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "empty"

    from baibai_jobs.publication import opportunities

    monkeypatch.setattr(opportunities, "Boto3R2Store", lambda **_: serving)
    assert main([*args, "--expected-version", "absent"]) == 0
    empty = json.loads(serving.values[JP_KEY].body)
    assert empty["generation"] == capsys.readouterr().out.strip()
    assert empty["market"] == "JP"
    assert empty["items"] == []
    assert empty["status"] == "empty"

    row = _save_finding(db)
    _save_finding(db, market="US")
    assert main([*args, "--expected-version", empty["generation"]]) == 0
    ready = json.loads(serving.values[JP_KEY].body)
    assert ready["items"] == [row]
    assert ready["status"] == "ready"
    assert ready["generation"] == capsys.readouterr().out.strip() != empty["generation"]
    assert set(serving.values) == {JP_KEY}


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

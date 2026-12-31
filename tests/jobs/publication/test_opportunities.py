"""The public pointer is replaceable, but never owns a reviewed valuation or its revision."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import Mock

import pytest
from tests.helpers.r2_store import CheckedMemoryR2Store

from baibai_engine.opportunities.model import OpportunityAssessment, ReviewedOpportunity
from baibai_engine.opportunities.public_view import OpportunityItem, OpportunityView
from baibai_engine.opportunities.store import initialize_store, read_current, save_reviewed
from baibai_engine.primitives.json import encode_json
from baibai_engine.storage.objects.json import put_private
from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError
from baibai_jobs.cli import main
from baibai_jobs.publication.opportunities import project_current, publish_staged, stage_reviewed

NOW = datetime(2026, 12, 10, tzinfo=UTC)
JP_KEY = "opportunities/jp.json"


def _save_finding(
    db,
    *,
    market="JP",
    ticker="DEMO",
    share_class="ordinary",
    when=NOW,
    reason="Illustrative only.",
    current_value_per_share="100",
    has_ex_comparison=True,
    **valuation,
):
    draft = OpportunityAssessment.model_validate(
        dict(
            market=market,
            ticker=ticker,
            share_class=share_class,
            currency="JPY" if market == "JP" else "USD",
            quote_price="100",
            current_value_per_share=current_value_per_share,
            ex_distribution_comparison=(
                {
                    "excluded_eligible_distribution_pv_per_share": "0",
                    "evidence_label": "Synthetic filing",
                }
                if current_value_per_share is not None and has_ex_comparison
                else None
            ),
            as_of="2026-12-09",
            quote_date="2026-12-09",
            horizon_end="2027-12-09",
            author="private-author",
            conclusion="undetermined",
            report_context={
                "company_overview": "Makes inspection equipment for manufacturers.",
                "finance_and_growth": "Maintenance sales lifted operating profit.",
            },
            rationale=reason,
            countercase="The cost base may rise.",
            revisit_when="Next filing.",
            evidence=[{"label": "Synthetic filing"}],
            **valuation,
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
    return reviewed.public_view().model_dump(mode="json")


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

    # Pin the publication receipt independently of the machine running the test.
    monkeypatch.setattr(opportunities, "datetime", Mock(wraps=datetime, now=lambda _: NOW))

    monkeypatch.setattr(
        opportunities,
        "Boto3R2Store",
        lambda *, bucket: {"baibai-stores": private, "baibai-serving": serving}[bucket],
    )
    monkeypatch.delenv("R2_STORES_BUCKET", raising=False)
    monkeypatch.delenv("R2_SERVING_BUCKET", raising=False)
    assert main([*args, "--stage-reviewed"]) == 1
    assert capsys.readouterr().err == "opportunity publication failed: ValueError\n"
    assert not private.put_keys
    assert not serving.put_keys
    unfinished = tmp_path / "unfinished.sqlite"
    draft = _save_finding(
        unfinished,
        current_value_per_share=None,
        scenarios=[{"label": "Recovery", "terminal_value": "120", "distributions": "0"}],
    )
    assert draft["scenarios"][0]["return_fraction"] == "0.2"
    assert draft["scenarios"][0]["price_return_fraction"] == "0.2"
    draft_args = ["publish-opportunities", "--store", str(unfinished), "--market", "JP"]
    assert main(draft_args) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["status"] == "empty"
    assert preview["items"] == []
    assert main([*draft_args, "--stage-reviewed"]) == 1
    failed = capsys.readouterr()
    assert not failed.out
    assert failed.err == (
        "opportunity publication failed: a new or revised opportunity "
        "requires current_value_per_share\n"
    )
    assert not private.put_keys
    assert not serving.put_keys

    row = _save_finding(db, current_value_per_share="0")
    _save_finding(db, market="US")
    source = tmp_path / "staged-source.json"
    with pytest.raises(SystemExit):
        main([*args, "--staged-source-out", str(source)])
    assert not source.exists()
    capsys.readouterr()
    assert main([*args, "--stage-reviewed", "--staged-source-out", str(source)]) == 0
    digest = capsys.readouterr().out.strip()
    assert source.read_bytes() == private.values["opportunities/current/jp.json"].body
    assert sha256(source.read_bytes()).hexdigest() == digest
    assert len(digest) == 64
    assert private.put_keys == ["opportunities/current/jp.json"]
    assert not serving.put_keys
    release = ["publish-opportunities", "--market", "JP", "--source-sha256", digest]
    assert main(release) == 0
    ready = json.loads(serving.values[JP_KEY].body)
    assert ready["items"] == [row]
    typed_preview = project_current(db, "JP", published_at=NOW)
    assert isinstance(typed_preview, OpportunityView)
    assert isinstance(typed_preview.items[0], OpportunityItem)
    assert (
        encode_json(typed_preview.model_dump(mode="json")).encode() == serving.values[JP_KEY].body
    )
    assert row["current_value_per_share"] == "0"
    assert row["value_discount"] is None
    assert row["value_upside"] == "-1"
    assert ready["generation"] == capsys.readouterr().out.strip()
    assert "private-reviewer" not in serving.values[JP_KEY].body.decode()
    assert main(release) == 0
    assert serving.put_keys == [JP_KEY]
    with pytest.raises(SystemExit):
        main([*args, "--expected-version", "absent"])


def test_stage_refuses_a_mismatched_revision_and_keeps_existing_share_classes(tmp_path):
    private = CheckedMemoryR2Store()
    db, mistaken, update = tmp_path / "initial", tmp_path / "mistake", tmp_path / "update"
    _save_finding(db, ticker="6964")
    _save_finding(db, ticker="7544")
    _save_finding(db, ticker="7544", share_class="common")
    stage_reviewed(db, "JP", private=private, now=NOW)
    key = "opportunities/current/jp.json"
    before = private.values[key].body
    private.get_keys.clear()
    private.put_keys.clear()
    updated_at = NOW + timedelta(days=1)
    _save_finding(mistaken, ticker="6964", share_class="common", when=updated_at)
    output = tmp_path / "staged.json"
    with pytest.raises(ValueError, match="6964: existing share class\\(es\\) ordinary"):
        stage_reviewed(mistaken, "JP", private=private, now=updated_at, staged_source_out=output)
    assert private.get_keys == [key]
    assert private.put_keys == []
    assert private.values[key].body == before
    assert not output.exists()

    _save_finding(update, ticker="6964", when=updated_at, reason="Updated.")
    stage_reviewed(update, "JP", private=private, now=updated_at, staged_source_out=output)
    old_rows = json.loads(before)["records"]
    new_rows = json.loads(output.read_bytes())["records"]
    assert len(new_rows) == len(old_rows)
    assert new_rows[0]["assessment"]["ticker"] == "6964"
    assert new_rows[0]["assessment"]["share_class"] == "ordinary"
    assert new_rows[0]["assessment"]["rationale"] == "Updated."
    assert new_rows[1:] == old_rows[1:]


def test_stage_allows_only_the_explicit_distinct_class(tmp_path, capsys, monkeypatch):
    from baibai_jobs.publication import opportunities

    db, update = tmp_path / "initial", tmp_path / "update"
    private = CheckedMemoryR2Store()
    _save_finding(db, market="US", ticker="DUAL", share_class="A")
    stage_reviewed(db, "US", private=private, now=NOW)
    key = "opportunities/current/us.json"
    before = private.values[key].body
    private.get_keys.clear()
    private.put_keys.clear()
    _save_finding(update, market="US", ticker="DUAL", share_class="B")
    _save_finding(update, market="US", ticker="NEW", share_class="common")
    monkeypatch.setattr(opportunities, "Boto3R2Store", lambda *, bucket: private)
    args = ["publish-opportunities", "--store", str(update), "--market", "US"]
    with pytest.raises(SystemExit):
        main([*args, "--allow-new-share-class", "DUAL", "B"])
    assert private.get_keys == []
    capsys.readouterr()
    assert main([*args, "--stage-reviewed"]) == 1
    assert "DUAL: existing share class(es) A; incoming B" in capsys.readouterr().err
    assert private.get_keys == [key]
    assert private.put_keys == []
    assert private.values[key].body == before
    private.get_keys.clear()
    assert main([*args, "--stage-reviewed", "--allow-new-share-class", "DUAL", "C"]) == 1
    assert "does not match an incoming finding" in capsys.readouterr().err
    assert private.get_keys == []
    assert private.put_keys == []
    allowed = [*args, "--stage-reviewed", "--allow-new-share-class", "DUAL", "B"]
    assert main(allowed) == 0
    digest = capsys.readouterr().out.strip()
    assert sha256(private.values[key].body).hexdigest() == digest
    rows = json.loads(private.values[key].body)["records"]
    assert [(r["assessment"]["ticker"], r["assessment"]["share_class"]) for r in rows] == [
        ("DUAL", "A"),
        ("DUAL", "B"),
        ("NEW", "common"),
    ]
    assert rows[0] == json.loads(before)["records"][0]
    assert private.get_keys == [key, key]
    assert private.put_keys == [key]
    assert main(allowed) == 0
    assert capsys.readouterr().out.strip() == digest
    assert private.put_keys == [key]


def test_stage_exports_exact_verified_source_without_another_get(tmp_path, monkeypatch):
    private = CheckedMemoryR2Store()
    db, update = tmp_path / "initial", tmp_path / "increment"
    _save_finding(db, ticker="1001")
    _save_finding(db, ticker="1002")
    stage_reviewed(db, "JP", private=private, now=NOW)
    key = "opportunities/current/jp.json"
    private.get_keys.clear()
    private.put_keys.clear()
    _save_finding(update, ticker="1001", when=NOW + timedelta(days=1), reason="Updated.")
    output = tmp_path / "verified.json"
    digest = stage_reviewed(
        update, "JP", private=private, now=NOW + timedelta(days=1), staged_source_out=output
    )
    assert private.get_keys == [key, key]
    assert private.put_keys == [key]
    assert output.read_bytes() == private.values[key].body
    assert sha256(output.read_bytes()).hexdigest() == digest
    assert len(json.loads(output.read_bytes())["records"]) == 2

    private.get_keys.clear()
    private.put_keys.clear()
    unchanged = tmp_path / "unchanged.json"
    assert (
        stage_reviewed(
            update, "JP", private=private, now=NOW + timedelta(days=1), staged_source_out=unchanged
        )
        == digest
    )
    assert private.get_keys == [key]
    assert private.put_keys == []
    assert unchanged.read_bytes() == output.read_bytes()

    _save_finding(update, ticker="1001", when=NOW + timedelta(days=2), reason="Updated again.")
    private.get_keys.clear()
    with pytest.raises(FileExistsError):
        stage_reviewed(
            update, "JP", private=private, now=NOW + timedelta(days=2), staged_source_out=output
        )
    assert private.get_keys == []
    assert private.put_keys == []

    # A destination may still be created after the preflight, while staging runs.
    from baibai_jobs.publication import opportunities

    raced = tmp_path / "raced.json"
    write = opportunities.write_private_bytes_new

    def race(path, payload):
        path.write_bytes(b"another file")
        write(path, payload)

    monkeypatch.setattr(opportunities, "write_private_bytes_new", race)
    with pytest.raises(FileExistsError):
        stage_reviewed(
            update, "JP", private=private, now=NOW + timedelta(days=2), staged_source_out=raced
        )
    assert raced.read_bytes() == b"another file"
    # A local export failure after readback must not send another remote write or
    # overwrite the previous private copy. Reconcile the existing source instead.
    assert private.get_keys == [key, key]
    assert private.put_keys == [key]
    assert private.values[key].body != output.read_bytes()
    assert output.read_bytes() == unchanged.read_bytes()


def test_stage_does_not_export_an_unconfirmed_readback(tmp_path, monkeypatch):
    private = CheckedMemoryR2Store()
    db = tmp_path / "source.sqlite"
    _save_finding(db)
    read = private.get_checked_object

    def fail_after_put(key, *, max_bytes):
        if private.put_keys:
            return None
        return read(key, max_bytes=max_bytes)

    monkeypatch.setattr(private, "get_checked_object", fail_after_put)
    output = tmp_path / "unconfirmed.json"
    with pytest.raises(LakePublishError, match="readback"):
        stage_reviewed(db, "JP", private=private, now=NOW, staged_source_out=output)
    assert private.put_keys == ["opportunities/current/jp.json"]
    assert not output.exists()


def test_partial_stage_preserves_peers_refuses_old_digest_and_conflicting_revision(tmp_path):
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    db, update = tmp_path / "initial", tmp_path / "increment"
    _save_finding(db, ticker="1001")
    peer = _save_finding(db, ticker="1002")
    _save_finding(db, market="US")
    us = stage_reviewed(db, "US", private=private, now=NOW)
    us_before = private.values["opportunities/current/us.json"].body
    first = stage_reviewed(db, "JP", private=private, now=NOW)
    publish_staged("JP", first, private=private, serving=serving, now=NOW)
    # A Tokyo review stamped 09:00 is complete at midnight UTC, not before.
    updated_at = NOW + timedelta(days=1)
    updated = _save_finding(
        update,
        ticker="1001",
        when=datetime.fromisoformat("2026-12-11T09:00:00+09:00"),
        reason="Updated.",
    )
    with pytest.raises(ValueError, match="precedes the completed review"):
        stage_reviewed(update, "JP", private=private, now=updated_at - timedelta(seconds=1))
    assert private.put_keys.count("opportunities/current/jp.json") == 1
    second = stage_reviewed(update, "JP", private=private, now=updated_at)
    assert first != second
    # A second signature on identical evidence keeps the already-adopted review bytes.
    duplicate = tmp_path / "new-signature"
    _save_finding(duplicate, ticker="1001", when=NOW + timedelta(days=3), reason="Updated.")
    assert stage_reviewed(duplicate, "JP", private=private, now=updated_at) == second
    assert stage_reviewed(update, "JP", private=private, now=updated_at) == second
    assert private.put_keys.count("opportunities/current/jp.json") == 2
    with pytest.raises(ValueError, match="stale"):
        stage_reviewed(db, "JP", private=private, now=NOW)
    conflict = tmp_path / "conflict"
    _save_finding(conflict, ticker="1001", when=NOW + timedelta(days=1), reason="Other.")
    with pytest.raises(ValueError, match="conflict"):
        stage_reviewed(conflict, "JP", private=private, now=updated_at)
    with pytest.raises(LakeCASConflict):
        publish_staged("JP", first, private=private, serving=serving, now=NOW)
    with pytest.raises(ValueError, match="precedes the completed review"):
        publish_staged("JP", second, private=private, serving=serving, now=NOW)
    assert serving.put_keys == [JP_KEY]
    publish_staged("JP", second, private=private, serving=serving, now=updated_at)
    assert json.loads(serving.values[JP_KEY].body)["items"] == [updated, peer]
    assert private.values["opportunities/current/us.json"].body == us_before
    assert us != second
    assert serving.put_keys == [JP_KEY, JP_KEY]


@pytest.mark.parametrize("unvalued_ticker", ["OLD", "ZZZ"], ids=["revision", "new"])
@pytest.mark.parametrize("legacy_value", [None, "110"], ids=["unvalued-peer", "valued-peer"])
def test_only_new_or_revised_findings_require_a_value_in_a_mixed_store(
    tmp_path, unvalued_ticker, legacy_value
):
    db = tmp_path / "mixed.sqlite"
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    source_key, serving_key = "opportunities/current/us.json", "opportunities/us.json"
    old = _save_finding(
        db, market="US", ticker="OLD", current_value_per_share=legacy_value, has_ex_comparison=False
    )
    old_items = [] if legacy_value is None else [old]
    assert old["comparison_quote_price"] is old["value_discount"] is old["value_upside"] is None
    # Older signed rows remain readable without asserting a comparison they did not review.
    old_payload = encode_json(
        {
            "schema_version": 1,
            "market": "US",
            "records": [row.model_dump(mode="json") for row in read_current(db, "US")],
        }
    ).encode()
    put_private(private, source_key, old_payload, previous_etag=None)
    old_digest = sha256(old_payload).hexdigest()
    publish_staged("US", old_digest, private=private, serving=serving, now=NOW)
    old_view = json.loads(serving.values[serving_key].body)
    assert old_view["status"] == ("empty" if legacy_value is None else "ready")
    assert old_view["items"] == old_items
    assert stage_reviewed(db, "US", private=private, now=NOW) == old_digest
    publish_staged("US", old_digest, private=private, serving=serving, now=NOW)
    assert private.put_keys == [source_key]
    assert serving.put_keys == [serving_key]

    later = NOW + timedelta(days=1)
    valued = _save_finding(db, market="US", ticker="AAA", when=later, current_value_per_share="80")
    digest = stage_reviewed(db, "US", private=private, now=later)
    publish_staged("US", digest, private=private, serving=serving, now=later)
    staged, served = private.values[source_key].body, serving.values[serving_key].body
    assert json.loads(served)["items"] == [valued, *old_items]
    records = json.loads(staged)["records"]
    assert [row["assessment"]["ticker"] for row in records] == ["AAA", "OLD"]
    assert records[1] == json.loads(old_payload)["records"][0]
    assert valued["value_discount"] == "-0.25"

    follow_up = later + timedelta(days=1)
    # AAA sorts before OLD / ZZZ; a valid update must not leak through a rejected stage.
    updated = _save_finding(
        db, market="US", ticker="AAA", when=follow_up, current_value_per_share="90"
    )
    unknown = _save_finding(
        db,
        market="US",
        ticker=unvalued_ticker,
        when=follow_up,
        reason="The updated or new assessment lacks substantiated comparison evidence.",
        current_value_per_share=legacy_value,
        has_ex_comparison=False,
    )
    if legacy_value is None:
        with pytest.raises(ValueError, match="requires current_value_per_share"):
            stage_reviewed(db, "US", private=private, now=follow_up)
        assert private.put_keys == [source_key, source_key]
        assert private.values[source_key].body == staged
        publish_staged("US", digest, private=private, serving=serving, now=follow_up)
        assert serving.put_keys == [serving_key, serving_key]
        assert serving.values[serving_key].body == served
    else:
        follow_digest = stage_reviewed(db, "US", private=private, now=follow_up)
        publish_staged("US", follow_digest, private=private, serving=serving, now=follow_up)
        assert unknown["comparison_quote_price"] is unknown["value_discount"] is None
        assert unknown["value_upside"] is None
        assert json.loads(serving.values[serving_key].body)["items"] == [
            updated,
            *([] if unvalued_ticker == "OLD" else old_items),
            unknown,
        ]
        if unvalued_ticker == "ZZZ":
            assert json.loads(private.values[source_key].body)["records"][1] == records[1]


def test_withdrawn_weights_and_neutral_mark_do_not_leak_into_a_revised_report(tmp_path):
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    db = tmp_path / "evaluations.sqlite"
    scenarios = [
        {"label": "recovery", "terminal_value": "105", "distributions": "0"},
        {"label": "slump", "terminal_value": "70", "distributions": "0"},
    ]
    neutral = {
        "model_id": "market_context",
        "strength": 0,
        "confidence": "high",
        "summary": "No material effect on the current price assumptions.",
    }

    def publish(when):
        digest = stage_reviewed(db, "JP", private=private, now=when)
        publish_staged("JP", digest, private=private, serving=serving, now=when)
        [item] = json.loads(serving.values[JP_KEY].body)["items"]
        return item

    _save_finding(
        db,
        scenarios=[scenarios[0] | {"probability": "0.8"}, scenarios[1] | {"probability": "0.2"}],
        probability_kind="subjective",
        probability_basis="Comparable demand cycles.",
        model_assessments=[neutral],
    )
    previous = publish(NOW)
    assert previous["model_assessments"] == [neutral]
    assert previous["probability_of_gain"] == "0.8"
    assert previous["expected_profit_per_share"] == "-2"

    later = NOW + timedelta(hours=1)
    _save_finding(
        db, when=later, reason="No comparable cycles after the policy change.", scenarios=scenarios
    )
    current = publish(later)
    assert "model_assessments" not in current
    assert current["probability_kind"] is current["probability_basis"] is None
    assert current["probability_of_gain"] is current["expected_return"] is None
    assert current["expected_profit_per_share"] is None
    assert [s["profit_per_share"] for s in current["scenarios"]] == ["5", "-30"]
    assert all(s["probability"] is None for s in current["scenarios"])


def test_older_publisher_leaves_another_serving_schema_untouched(tmp_path):
    db = tmp_path / "reviewed.sqlite"
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    _save_finding(db)
    digest = stage_reviewed(db, "JP", private=private, now=NOW)
    content = {"schema_version": 2, "market": "JP", "status": "empty", "items": []}
    payload = encode_json(
        {
            **content,
            "generation": sha256(encode_json(content).encode()).hexdigest(),
            "published_at": NOW.isoformat(),
        }
    ).encode()
    put_private(serving, JP_KEY, payload, previous_etag=None)

    with pytest.raises(LakePublishError, match="invalid opportunity serving object"):
        publish_staged("JP", digest, private=private, serving=serving, now=NOW)
    assert serving.values[JP_KEY].body == payload
    assert serving.put_keys == [JP_KEY]


def test_readback_failure_recovers_same_saved_generation_and_stale_retry_cannot_undo_it(
    tmp_path, monkeypatch
):
    db = tmp_path / "latest.sqlite"
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    _save_finding(db)
    old = stage_reviewed(db, "JP", private=private, now=NOW)
    publish_staged("JP", old, private=private, serving=serving, now=NOW)
    updated_at = NOW + timedelta(days=1)
    row = _save_finding(db, when=updated_at, reason="Updated.")
    digest = stage_reviewed(db, "JP", private=private, now=updated_at)
    get = serving.get_checked_object
    with monkeypatch.context() as patch:

        def fail_after_put(key, *, max_bytes):
            if len(serving.put_keys) == 2:
                return None
            return get(key, max_bytes=max_bytes)

        patch.setattr(serving, "get_checked_object", fail_after_put)
        with pytest.raises(LakePublishError, match="readback"):
            publish_staged("JP", digest, private=private, serving=serving, now=updated_at)
    # Recovery uses the durable source, never the originating local DB.
    db.unlink()
    latest = publish_staged(
        "JP", digest, private=private, serving=serving, now=updated_at + timedelta(minutes=4)
    )
    before = serving.values[JP_KEY].body
    assert json.loads(before)["items"] == [row]
    assert json.loads(before)["generation"] == latest
    assert json.loads(before)["published_at"] == updated_at.isoformat()
    with pytest.raises(LakeCASConflict):
        publish_staged("JP", old, private=private, serving=serving, now=NOW + timedelta(days=1))
    assert serving.put_keys == [JP_KEY, JP_KEY]
    assert serving.values[JP_KEY].body == before


def test_racing_writer_wins_without_automatic_rebase(tmp_path, monkeypatch):
    db = tmp_path / "reviewed.sqlite"
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    _save_finding(db)
    old = stage_reviewed(db, "JP", private=private, now=NOW)
    put = serving.put_file

    def race(key, path, **options):
        monkeypatch.setattr(serving, "put_file", put)
        _save_finding(db, ticker="1002")
        newer = stage_reviewed(db, "JP", private=private, now=NOW)
        publish_staged("JP", newer, private=private, serving=serving, now=NOW)
        return put(key, path, **options)

    monkeypatch.setattr(serving, "put_file", race)
    with pytest.raises(LakeCASConflict):
        publish_staged("JP", old, private=private, serving=serving, now=NOW)
    tickers = [r["ticker"] for r in json.loads(serving.values[JP_KEY].body)["items"]]
    assert tickers == ["1002", "DEMO"]


def test_normal_publication_bytes_keep_fixed_previous_generation_and_signatures(tmp_path):
    """Independent baseline from the unmodified d8c9fde native publication."""
    db = tmp_path / "source.sqlite"
    _save_finding(db, ticker="1000", current_value_per_share="0")
    _save_finding(db, ticker="1001", current_value_per_share="100")
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    digest = stage_reviewed(db, "JP", private=private, now=NOW)
    assert digest == "026e48c356b0e287df02c46c808ba8bc7e6a523cfe707f53e1d4f5a138c062a2"
    generation = publish_staged("JP", digest, private=private, serving=serving, now=NOW)
    assert generation == "8c5c93f252b95608036b6735f68b6b96999bc3a06b05f916193d60446754cf40"
    body = serving.values[JP_KEY].body
    assert sha256(body).hexdigest() == (
        "954de78d50faa5d060a86056d6bbec292af9c850c0bd341b448b2cca60eec659"
    )
    assert [row["assessment_id"] for row in json.loads(body)["items"]] == [
        "69858a853a481b303040619bec276c3e4f25264ab878974721b63fbf2dd65ed1",
        "ea7c00b75b4fe7af315e6b64a99ebf014639e06b16674ac45c0a8fbc2cdd07ef",
    ]
    assert (
        publish_staged(
            "JP", digest, private=private, serving=serving, now=NOW + timedelta(minutes=1)
        )
        == generation
    )
    assert serving.values[JP_KEY].body == body
    assert serving.put_keys == [JP_KEY]


@pytest.mark.parametrize(
    "kind",
    [
        "market",
        "records",
        "quote_price",
        "version_bool_stage",
        "version_float_stage",
        "version_bool_publish",
        "version_float_publish",
    ],
)
def test_private_ambiguous_json_never_stages_or_publishes(tmp_path, kind):
    db = tmp_path / "original.sqlite"
    revision = tmp_path / "revision.sqlite"
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    _save_finding(db, ticker="1000")
    stage_reviewed(db, "JP", private=private, now=NOW)
    key = "opportunities/current/jp.json"
    original = private.values[key].body
    if kind == "market":
        bad = b'{"market":"US",' + original[1:]
    elif kind == "records":
        bad = b'{"records":[],' + original[1:]
    elif kind.startswith("version_"):
        bad = original.replace(
            b'"schema_version":1',
            b'"schema_version":true' if "bool" in kind else b'"schema_version":1.0',
        )
    else:
        bad = original.replace(b'"quote_price":"100"', b'"quote_price":"999","quote_price":"100"')
    assert bad != original
    assert json.loads(bad) == json.loads(original)
    put_private(private, key, bad, previous_etag=private.values[key].etag)
    private.put_keys.clear()
    later = NOW + timedelta(days=1)
    _save_finding(revision, ticker="1000", when=later, reason="New evidence.")
    output = tmp_path / "staged-source.json"

    def stage():
        stage_reviewed(revision, "JP", private=private, now=later, staged_source_out=output)

    def publish():
        publish_staged("JP", sha256(bad).hexdigest(), private=private, serving=serving, now=later)

    # Each invalid version exercises both actual entry points independently on the old reader.
    actions = (publish, stage) if kind.endswith("_publish") else (stage, publish)
    for action in actions:
        with pytest.raises(LakePublishError, match="invalid reviewed opportunity source"):
            action()
    assert private.values[key].body == bad
    assert not private.put_keys
    assert not serving.values
    assert not serving.put_keys
    assert not output.exists()


@pytest.mark.parametrize("kind", ["market", "quote_price"])
def test_ambiguous_serving_body_fails_before_source_read_or_generation_noop(tmp_path, kind):
    db = tmp_path / "original.sqlite"
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    _save_finding(db, ticker="1000")
    digest = stage_reviewed(db, "JP", private=private, now=NOW)
    publish_staged("JP", digest, private=private, serving=serving, now=NOW)
    original = serving.values[JP_KEY].body
    if kind == "market":
        bad = b'{"market":"US",' + original[1:]
    else:
        bad = original.replace(b'"quote_price":"100"', b'"quote_price":"999","quote_price":"100"')
    assert bad != original
    assert json.loads(bad) == json.loads(original)
    put_private(serving, JP_KEY, bad, previous_etag=serving.values[JP_KEY].etag)
    private.get_keys.clear()
    serving.put_keys.clear()
    with pytest.raises(LakePublishError, match="invalid opportunity serving object"):
        publish_staged("JP", digest, private=private, serving=serving, now=NOW)
    assert private.get_keys == []
    assert not serving.put_keys
    assert serving.values[JP_KEY].body == bad

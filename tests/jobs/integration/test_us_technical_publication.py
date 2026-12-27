"""Use the real admitted split models and missing rows with one shared Runs file."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID

import pytest
from pydantic import TypeAdapter
from tests.helpers.model_generation import (
    empty_selection,
    publish_machine_generation,
    saved_selection_wire,
)
from tests.jobs.integration import test_us_market_daily as daily_owner_tests
from tests.jobs.integration.test_model_integration import integration as integration
from tests.jobs.integration.test_us_split_starter import capture as capture
from tests.jobs.integration.test_us_technical_handoff import (
    _CLOSE,
    _CUTOFF,
    _preclose_test_roster,
)
from tests.jobs.integration.test_us_technical_handoff import (
    run as run,
)
from tools.experiments.us_technical_check import check_packet

from baibai_engine.machine_analysis.generation.contracts import (
    GenerationMetadata,
    GenerationSubject,
    InputSnapshot,
    ModelGenerationStream,
)
from baibai_engine.machine_analysis.generation.query import (
    read_generation,
    read_model_inputs,
    read_research_model_inputs,
    stream_generation_subjects,
)
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.screening import selection_store
from baibai_engine.machine_analysis.screening.contracts import (
    SELECTION_CODECS,
    ScreeningSelection,
    USDiscoverySelection,
    USSelectionRow,
    USTechnicalPolicy,
    us_technical_publication_id,
)
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.discovery_index import read_discovery_index
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.sqlite.machine_analysis import connect_read_only
from baibai_engine.storage.sqlite.snapshot import create_snapshot

us_daily = daily_owner_tests.run

_US_ID = "models-us-fixture"
_JP_ID = "models-jp-fixture"


def test_real_split_replay_publishes_and_reads_only_its_own_market(run, tmp_path, monkeypatch):
    status, _, packet, listing, *_ = run(
        pin_bytes=_preclose_test_roster(_CLOSE - timedelta(minutes=5)),
        cutoff=_CUTOFF,
        closed_session_pin=True,
        failure="mixed_missing",
    )
    assert status == 0
    admitted = check_packet(packet, listing, closed_session_pin=True)
    assert admitted is not None
    rows = tuple(
        USSelectionRow(
            instrument_id=row.target.instrument_id,
            primary_mic=row.target.listing_key[0],
            symbol=row.target.listing_key[1],
            technical_state=row.technical.state,
            price_ready=row.technical.price_ready,
            missing_current=row.missing_current,
        )
        for row in admitted.rows
    )
    subjects = tuple(row.instrument_id for row in rows)
    source = {
        "split_packet_sha256": sha256((packet / "result.json").read_bytes()).hexdigest(),
        "listing_sha256": admitted.listing_sha256,
    }
    header = GenerationMetadata(
        schema_version=2,
        generation_id=_US_ID,
        market="US",
        as_of=admitted.price_session,
        evaluation_time=admitted.cutoff_at,
        inputs={
            "split": InputSnapshot(
                kind="native_l1",
                reference="fixture-closed-us/receipt",
                descriptor=source,
                sha256=sha256(canonical_json(source).encode()).hexdigest(),
            )
        },
        subject_plan={
            subject: GenerationSubject(scope="stock", model_ids=("technical_analysis",))
            for subject in subjects
        },
    )
    us_result = USDiscoverySelection(USTechnicalPolicy(), rows)
    us_selection = ScreeningSelection(_US_ID, subjects, us_result)
    us_publication_id = us_technical_publication_id(_US_ID)
    (target,) = admitted.candidate_targets()
    assert target.instrument_id == f"us:alpaca:{UUID(int=1)}"
    assert [row.instrument_id for row in us_result.rows if row.admits_research] == [
        target.instrument_id
    ]
    assert len(admitted.missing_current) == 2

    jp_publication_id = discovery_publication_id(_JP_ID)
    runs = tmp_path / "next-runs.sqlite"
    publish_machine_generation(
        runs,
        release_id="jp-fixture",
        release_sha256="f" * 64,
        as_of=admitted.price_session - timedelta(days=1),
    )
    before_jp = read_publication(path=runs)
    assert before_jp is not None
    before_jp_wire = saved_selection_wire(runs, jp_publication_id)
    assert "market" not in before_jp.generation.model_dump()
    assert (
        ModelGenerationStore(runs)
        .publish_stream(ModelGenerationStream(header, subjects, iter(admitted.models)))
        .model_count
        == 1
    )

    class PublicationClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (admitted.cutoff_at + timedelta(seconds=1)).astimezone(tz)

    monkeypatch.setattr(selection_store, "datetime", PublicationClock)
    store = ScreeningSelectionStore(runs)
    with pytest.raises(ValueError, match="generation market"):
        store.publish(discovery_publication_id(_US_ID), empty_selection(_US_ID))
    wrong_jp = replace(us_selection, generation_id=_JP_ID)
    with pytest.raises(ValueError, match="generation market"):
        store.publish(us_technical_publication_id(_JP_ID), wrong_jp)
    with pytest.raises(ValueError, match="identity differs"):
        store.publish("wrong-id", us_selection)
    narrower = replace(us_selection, universe_tickers=subjects[:-1])
    with pytest.raises(ValueError, match="exact listing universe"):
        store.publish(us_publication_id, narrower)
    missing = next(row for row in rows if row.missing_current)
    wrong_rows = tuple(
        row.model_copy(update={"missing_current": False}) if row is missing else row for row in rows
    )
    with pytest.raises(ValueError, match="saved technical models"):
        store.publish(
            us_publication_id, replace(us_selection, result=replace(us_result, rows=wrong_rows))
        )
    assert read_publication(path=runs, selection_id=us_publication_id, market="US") is None
    # 保存は採用候補を再計算せず、全行をそのまま市場の母集団と照合する。
    with monkeypatch.context() as patch:
        patch.setattr(
            USSelectionRow,
            "admits_research",
            property(lambda self: pytest.fail("storage recomputed candidates")),
        )
        patch.setattr(
            SELECTION_CODECS["JP"],
            "dump_python",
            lambda *_args, **_kwargs: pytest.fail("US serialization used the JP codec"),
        )
        assert store.publish(us_publication_id, us_selection)
        assert not store.publish(us_publication_id, us_selection)

    copy = tmp_path / "sealed-runs.sqlite"
    create_snapshot(runs, copy, compact=True)
    assert _persisted_generation_ids(copy) == {_JP_ID, _US_ID}
    assert read_publication(path=copy) == before_jp
    assert saved_selection_wire(copy, jp_publication_id) == before_jp_wire
    assert read_discovery_index(path=copy).selection_id == jp_publication_id
    assert (
        read_discovery_index(path=copy, selection_id=us_publication_id).status == "no_publication"
    )
    assert read_publication(path=copy, selection_id=jp_publication_id, market="US") is None
    assert read_publication(path=copy, selection_id=us_publication_id, market="JP") is None

    # A pinned US publication never validates all listing rows against unrelated JP policies.
    with monkeypatch.context() as patch:
        patch.setattr(
            SELECTION_CODECS["JP"],
            "validate_python",
            lambda *_args, **_kwargs: pytest.fail("US selection used the JP policy codec"),
        )
        result = read_publication(path=copy, market="US")
    assert result is not None
    assert result.generation == header
    assert result.selection == us_selection
    assert result.selection_id == us_publication_id
    assert (
        read_publication(path=copy, market="US", selection_id=us_publication_id, as_of=header.as_of)
        == result
    )
    assert (
        read_publication(
            path=copy, market="US", known_at=result.published_at - timedelta(microseconds=1)
        )
        is None
    )
    expected_wire = canonical_json(
        TypeAdapter(ScreeningSelection).dump_python(us_selection, mode="json")
    ).encode()
    assert saved_selection_wire(copy, us_publication_id) == expected_wire
    assert (
        read_publication(path=copy, selection_id=us_publication_id, known_at=result.published_at)
        is None
    )

    assert read_generation(_US_ID, path=copy) is None
    assert read_generation(_JP_ID, path=copy, market="US") is None
    assert read_model_inputs(_US_ID, path=copy, subjects=subjects) is None
    assert read_research_model_inputs(_US_ID, path=copy, targets=subjects) is None
    assert read_research_model_inputs(_JP_ID, path=copy, targets=("1234",), market="US") is None
    model_slice = read_research_model_inputs(
        _US_ID, path=copy, targets=(target.instrument_id,), market="US"
    )
    assert model_slice is not None
    assert model_slice.models == admitted.models
    assert (
        model_slice.models[0].payload["primary_mic"],
        model_slice.models[0].payload["ticker"],
    ) == target.listing_key
    with stream_generation_subjects(_US_ID, path=copy, subjects=subjects) as hidden:
        assert hidden is None
    with stream_generation_subjects(_US_ID, path=copy, subjects=subjects, market="US") as visible:
        assert visible is not None
        assert visible[0] == header
        assert tuple(visible[1]) == ((target.instrument_id, admitted.models),)


@pytest.fixture
def ready_us_split(capture, monkeypatch):
    from tests.jobs.integration.test_listing_master_current import _Store

    from baibai_jobs.integration.us_split_current import (
        SPLIT_CURRENT_KEY,
        read_current_us_technical,
        save_current_us_split,
    )

    _, raw, source, *_ = capture
    store = _Store()
    assert save_current_us_split(store, source, raw_day=raw) == "updated"
    ready = read_current_us_technical(store, cutoff=source.cutoff_at)
    assert ready is not None

    class PublicationClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (source.cutoff_at + timedelta(minutes=30)).astimezone(tz)

    monkeypatch.setattr(selection_store, "datetime", PublicationClock)
    return SPLIT_CURRENT_KEY, ready


def _persisted_generation_ids(path):
    with closing(connect_read_only(path)) as conn:
        return {row[0] for row in conn.execute("SELECT generation_id FROM model_generation")}


def _us_wire(path):
    with closing(connect_read_only(path)) as conn:
        return tuple(
            tuple(
                tuple(row)
                for row in conn.execute(
                    f"SELECT * FROM {table} WHERE generation_id IN "
                    "(SELECT generation_id FROM model_generation WHERE "
                    "json_extract(header,'$.market')='US') ORDER BY 1,2,3"
                )
            )
            for table in ("model_generation", "generated_model", "screening_selection")
        )


@pytest.mark.parametrize("next_input", ["absent", "duplicate", "old", "future", "rejected", "zero"])
def test_private_owner_replacement_keeps_exact_last_us_unless_valid_new_input(
    ready_us_split, tmp_path, next_input
):
    from baibai_jobs.integration.models import _unchanged_us
    from baibai_jobs.integration.us_technical_publication import seed_us_publication

    key, ready = ready_us_split
    cutoff = ready.technical.cutoff_at
    prior = tmp_path / "prior.sqlite"
    assert (
        seed_us_publication(prior, previous=None, ready=ready, source_key=key, cutoff=cutoff)
        == "published"
    )
    prior_result = read_publication(path=prior, market="US")
    assert prior_result is not None
    assert [
        row.instrument_id for row in prior_result.selection.result.rows if row.admits_research
    ] == [member.instrument_id for member in ready.technical.candidate_targets()]
    assert len(ready.technical.models) == 1
    publish_machine_generation(prior, release_id="obsolete-jp", release_sha256="0" * 64)
    before = _us_wire(prior)
    next_runs = tmp_path / "next.sqlite"
    next_ready = ready_us_split
    freeze = cutoff + timedelta(days=1)
    if next_input == "absent":
        next_ready = None
    elif next_input == "old":
        next_ready = (
            key,
            replace(
                ready, technical=replace(ready.technical, cutoff_at=cutoff - timedelta(minutes=5))
            ),
        )
    elif next_input == "future":
        next_ready = (
            key,
            replace(
                ready, technical=replace(ready.technical, cutoff_at=freeze + timedelta(seconds=1))
            ),
        )
    elif next_input in ("rejected", "zero"):
        # Rejection happens after the temporary generation write: saved rows disagree
        # with model membership. In contrast, valid zero matches *must* replace yesterday.
        rows = ready.technical.rows
        if next_input == "zero":
            rows = tuple(
                replace(
                    r,
                    technical=replace(r.technical, state="unavailable", price_ready=False),
                    missing_current=True,
                )
                for r in rows
            )
        tech = replace(
            ready.technical, rows=rows, models=(), cutoff_at=cutoff + timedelta(minutes=5)
        )
        next_ready = key, replace(ready, technical=tech, sha256="b" * 64)
    disposition = seed_us_publication(
        next_runs,
        previous=prior,
        ready=next_ready[1] if next_ready else None,
        source_key=key,
        cutoff=freeze,
    )
    assert read_publication(path=next_runs) is None
    assert _us_wire(prior) == before
    assert _unchanged_us(prior, next_runs, disposition) is (next_input != "zero")
    if next_input == "zero":
        assert disposition == "published"
        latest = read_publication(path=next_runs, market="US")
        assert not any(row.admits_research for row in latest.selection.result.rows)
        assert latest.generation.generation_id != prior_result.generation.generation_id
        assert _persisted_generation_ids(next_runs) == {latest.generation.generation_id}
    else:
        assert disposition == "retained"
        assert _us_wire(next_runs) == before
        assert read_publication(path=next_runs, market="US") == prior_result
        assert (
            read_publication(
                path=next_runs,
                market="US",
                known_at=prior_result.published_at - timedelta(microseconds=1),
            )
            is None
        )
    # No prior JP history, source clock or publication clock is relabelled by today's JP seal.
    publish_machine_generation(next_runs, release_id="next-jp", release_sha256="1" * 64)
    sealed = tmp_path / "sealed.sqlite"
    create_snapshot(next_runs, sealed, compact=True)
    assert _us_wire(sealed) == _us_wire(next_runs)
    saved_us = read_publication(path=sealed, market="US")
    assert saved_us is not None
    assert _persisted_generation_ids(sealed) == {
        "models-next-jp",
        saved_us.generation.generation_id,
    }


@pytest.mark.parametrize("prepared_financial", [False, True])
def test_daily_jobs_retain_exact_prior_when_current_split_is_unusable(
    us_daily, integration, tmp_path, monkeypatch, capsys, caplog, prepared_financial
):
    import json
    import sqlite3

    from botocore.exceptions import EndpointConnectionError
    from tests.jobs.integration.test_us_market_daily import (
        _FRI,
        _MON,
        _MON_ORIGIN,
        _native_split_fixture,
    )
    from tests.jobs.integration.test_us_sec_daily_wiring import _saved_finance

    from baibai_engine.data_collection.providers.alpaca_sip_native import read_alpaca_sip_day
    from baibai_engine.storage.objects.r2 import R2Error
    from baibai_engine.storage.snapshots.keys import (
        current_release_pointer_key,
        release_manifest_key,
    )
    from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
    from baibai_engine.storage.snapshots.release import (
        LakeReleasePointer,
        MachineMember,
        MachineMembers,
        machine_member_key,
    )
    from baibai_engine.storage.sqlite.source_cache.lake_origin import (
        LakeStoreOrigin,
        write_lake_store_origin,
    )
    from baibai_jobs.acquisition.us_history_boundaries import BOUNDARY_SOURCE_KEY
    from baibai_jobs.integration import models as job
    from baibai_jobs.integration.us_history_current import CURRENT_US_SPLIT_HISTORY
    from baibai_jobs.integration.us_sec_prepared import (
        CURRENT_PREPARED_US_FINANCIAL_KEY,
        PreparedUSFinancialPin,
        prepare_us_financial,
        save_prepared_us_financial,
    )
    from baibai_jobs.integration.us_split_current import (
        SPLIT_CURRENT_KEY,
        read_current_us_split_wire,
        save_current_us_split,
    )
    from baibai_jobs.integration.us_split_wire import source_from_wire

    # No old US roster exists: Friday's prices remain Friday's, while the daily
    # entry selects the current Monday inventory and carries both exact clocks.
    code, report, _, store = us_daily(
        quoted=("AAPL",),
        received_at=None,
        split_reply=_native_split_fixture([], expect_master=_MON),
    )
    assert code == 0
    assert report["split_technical"] == "updated"
    assert report["sip_prices"]["listing_session"] == _MON.isoformat()
    assert report["sip_prices"]["session"] == _FRI.isoformat()
    raw = read_alpaca_sip_day(store, session=_FRI)
    assert raw is not None
    kwargs, _ = integration
    store.values.update(kwargs["store"].values)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (_MON_ORIGIN + timedelta(minutes=1)).astimezone(tz)

    monkeypatch.setattr(job, "datetime", Clock)
    monkeypatch.setattr(selection_store, "datetime", Clock)

    us_reads = []
    archive_reads = []
    split_read_interrupted = False

    class OptionalReader:
        def head(self, key):
            assert key == CURRENT_US_SPLIT_HISTORY
            archive_reads.append(key)
            return store.head(key)

        def get_checked_object(self, key, *, max_bytes):
            assert key in {
                BOUNDARY_SOURCE_KEY,
                SPLIT_CURRENT_KEY,
                CURRENT_PREPARED_US_FINANCIAL_KEY,
            }
            us_reads.append(key)
            if split_read_interrupted and key == SPLIT_CURRENT_KEY:
                raise R2Error("current split read interrupted") from EndpointConnectionError(
                    endpoint_url="https://r2.test.invalid"
                )
            return store.get_checked_object(key, max_bytes=max_bytes)

        def close(self):
            return None

    class Factory:
        def __new__(cls, **options):
            if "socket_timeout_seconds" in options:
                assert options["socket_timeout_seconds"] == 5
                return OptionalReader()
            return store

    monkeypatch.setattr(job, "Boto3R2Store", Factory)
    from contextlib import nullcontext

    from baibai_engine.storage.snapshots.objects import LocalMirrorSource

    monkeypatch.setattr(
        job, "open_lake_source", lambda *, mirror, bucket: nullcontext(LocalMirrorSource(mirror))
    )
    monkeypatch.setattr(job, "pin_current_jp_generation_master", lambda _: kwargs["current_master"])

    def fix_base(release_id, digest):
        with closing(sqlite3.connect(kwargs["market"])) as connection, connection:
            write_lake_store_origin(connection, LakeStoreOrigin(release_id, digest))
        members = {}
        for role in ("market", "runs"):
            key = machine_member_key("a" * 32, role)
            body = kwargs[role].read_bytes()
            store.store_object(key, body)
            value = store.values[key]
            members[role] = MachineMember(key=key, etag=value.etag, size=len(body))
        ptr = LakeReleasePointer(
            pointer_version=2,
            release_id=release_id,
            manifest_key=release_manifest_key(release_id=release_id),
            manifest_sha256=digest,
            machine=MachineMembers(**members),
        )
        store.store_object(current_release_pointer_key(), canonical_lake_model_bytes(ptr))

    publish_machine_generation(kwargs["runs"], release_id="seed", release_sha256="b" * 64)
    fix_base("seed", "b" * 64)

    report = tmp_path / "applied.json"
    report.write_text(
        json.dumps(
            {
                "asof": str(kwargs["as_of"]),
                "edinet_input": kwargs["edinet_input"].model_dump(mode="json"),
            }
        )
    )
    notice = tmp_path / "notice.json"
    args = [
        "--asof",
        str(kwargs["as_of"]),
        "--market",
        str(kwargs["market"]),
        "--economic",
        str(kwargs["economic"]),
        "--runs",
        str(kwargs["runs"]),
        "--mirror",
        str(kwargs["mirror"]),
        "--lease-handle",
        str(kwargs["lease_handle"]),
        "--notice-output",
        str(notice),
        "--current-listing-master",
        "same-run-pinned",
        "--integration-report",
        str(report),
        "--growth-start",
        str(kwargs["growth_start"]),
    ]

    original = read_current_us_split_wire(store)
    assert original is not None
    split, split_sha, split_body = original
    fin_cutoff = split.cutoff + timedelta(seconds=15)
    if prepared_financial:
        pin = PreparedUSFinancialPin.from_split(split, sha256=split_sha, body=split_body)
        assert pin.target.price_session == _FRI
        assert pin.target.listing.slice.session == _MON
        assert pin.target.listing.received_at == _MON_ORIGIN > pin.target.price_close_at
        finance = _saved_finance(pin.target, fin_cutoff, symbol="AAPL", venue="Nasdaq")
        packet = prepare_us_financial(pin, finance, prepared_at=fin_cutoff + timedelta(seconds=5))
        assert save_prepared_us_financial(store, packet, before_write=lambda: True) == "updated"

    store.get_keys.clear()
    assert job.main(args) == 0
    expected_us_reads = [BOUNDARY_SOURCE_KEY, CURRENT_PREPARED_US_FINANCIAL_KEY, SPLIT_CURRENT_KEY]
    assert us_reads == expected_us_reads
    assert archive_reads == [CURRENT_US_SPLIT_HISTORY]
    published_notice = json.loads(notice.read_text())
    assert published_notice["us_technical_publication"] == "published"
    result = read_publication(path=kwargs["runs"], market="US")
    assert result is not None
    assert result.generation.as_of == _FRI
    assert [row.instrument_id for row in result.selection.result.rows if row.admits_research] == [
        f"us:alpaca:{UUID(int=1)}"
    ]
    assert result.generation.inputs["split"].descriptor["listing_session"] == _MON.isoformat()
    assert (
        result.generation.inputs["split"].descriptor["listing_received_at"]
        == _MON_ORIGIN.isoformat()
    )
    assert result.generation.inputs["split"].descriptor["max_split_history_sessions"] == 21
    assert result.generation.inputs["split"].descriptor["raw_day_sha256"] == raw.sha256
    assert (
        result.generation.inputs["split"].descriptor["split_sha256"]
        == store.values[SPLIT_CURRENT_KEY].metadata["sha256"]
    )
    jp = read_publication(path=kwargs["runs"])
    assert jp.generation.generation_id == "models-new-release"
    expected = {
        market: {
            "selection_id": saved.selection_id,
            "generation_id": saved.generation.generation_id,
            "model_as_of": saved.generation.as_of.isoformat(),
            "evaluation_time": saved.generation.evaluation_time.isoformat(),
            "published_at": saved.published_at.isoformat(),
        }
        for market, saved in (("JP", jp), ("US", result))
    }
    assert published_notice["screening_publications"] == expected
    assert expected["JP"]["model_as_of"] != expected["US"]["model_as_of"]
    from baibai_engine.cli.investment_judgment import main as research

    scope = [
        "selection-context",
        "--market",
        "US",
        "--request",
        "Inspect the observed US candidate",
        "--scope",
        "discover_new",
        "--known-at",
        result.published_at.isoformat(),
        "--screening-selection-id",
        result.selection_id,
        "--generation-id",
        result.generation.generation_id,
        "--runs-path",
        str(kwargs["runs"]),
        "--db",
        str(tmp_path / "no-app.sqlite"),
    ]
    capsys.readouterr()
    assert research(scope, now=result.published_at) == 0
    research_context = json.loads(capsys.readouterr().out)
    assert research_context["matched_count"] == 1
    assert research_context["screening_selection_id"] == result.selection_id
    assert research_context["price_session"] == _FRI.isoformat()
    (candidate,) = research_context["candidates"]
    assert candidate["instrument_id"] == f"us:alpaca:{UUID(int=1)}"
    assert (candidate["primary_mic"], candidate["symbol"]) == ("XNAS", "AAPL")
    assert candidate["technical_model"]["payload"]["max_split_history_sessions"] == 21
    if prepared_financial:
        assert result.generation.evaluation_time == fin_cutoff
        assert research_context["purpose"] == "multi_path_discovery_only"
        assert candidate["financial_model"]["payload"]["source"] == "sec_edgar"
    else:
        assert research_context["purpose"] == "technical_discovery_only"
    assert not (tmp_path / "no-app.sqlite").exists()
    retained = _us_wire(kwargs["runs"])
    fix_base("new-release", "a" * 64)
    with monkeypatch.context() as unchanged:
        from baibai_jobs.integration import us_split_current

        unchanged.setattr(
            us_split_current,
            "replay_us_split_starter",
            lambda *_, **__: pytest.fail("identical fixed input must not recompute the US models"),
        )
        us_reads.clear()
        assert job.main(args) == 0
        assert us_reads == expected_us_reads
        assert archive_reads == [CURRENT_US_SPLIT_HISTORY]
        assert json.loads(notice.read_text())["us_technical_publication"] == "retained"
        assert _us_wire(kwargs["runs"]) == retained
    if prepared_financial:
        # A new actual split can publish immediately with already verified same-close finance.
        newer = replace(source_from_wire(split), cutoff_at=split.cutoff + timedelta(seconds=1))
        assert save_current_us_split(store, newer, raw_day=raw) == "updated"
        fix_base("new-release", "a" * 64)
        us_reads.clear()
        assert job.main(args) == 0
        assert us_reads == expected_us_reads
        published_notice = json.loads(notice.read_text())
        assert published_notice["us_technical_publication"] == "published"
        result = read_publication(path=kwargs["runs"], market="US")
        assert result is not None
        assert result.generation.inputs["financial"].reference == finance.reference
        assert result.generation.evaluation_time == fin_cutoff
        assert (
            result.generation.inputs["split"].descriptor["cutoff_at"] == newer.cutoff_at.isoformat()
        )
        assert read_publication(path=kwargs["runs"]) == jp
        expected["US"] = published_notice["screening_publications"]["US"]
        retained = _us_wire(kwargs["runs"])

    def verify_retained():
        fix_base("new-release", "a" * 64)
        us_reads.clear()
        assert job.main(args) == 0
        assert us_reads == expected_us_reads
        retained_notice = json.loads(notice.read_text())
        assert retained_notice["us_technical_publication"] == "retained"
        assert retained_notice["screening_publications"]["US"] == expected["US"]
        assert _us_wire(kwargs["runs"]) == retained
        assert read_publication(path=kwargs["runs"], market="US") == result
        assert read_publication(path=kwargs["runs"]) == jp

    if prepared_financial:
        # This is a failed optional read with the split still present, not a missing input.
        caplog.clear()
        split_read_interrupted = True
        verify_retained()
        assert "current US split input could not be read or admitted" in caplog.text
        split_read_interrupted = False
    store.values.pop(SPLIT_CURRENT_KEY)
    if prepared_financial:
        store.values.pop(CURRENT_PREPARED_US_FINANCIAL_KEY)
    verify_retained()

    if prepared_financial:
        # The base can physically contain an unreadable optional US row without
        # invalidating its JP authority. Do not promote that row via the report.
        with closing(sqlite3.connect(kwargs["runs"])) as conn, conn:
            conn.execute(
                "UPDATE model_generation SET evaluation_time='2026-11-27T19:00:00' "
                "WHERE generation_id=?",
                (result.generation.generation_id,),
            )
        fix_base("new-release", "a" * 64)
        us_reads.clear()
        assert job.main(args) == 0
        no_us_notice = json.loads(notice.read_text())
        assert no_us_notice["models_ready"] is True
        assert no_us_notice["us_technical_publication"] == "absent"
        assert no_us_notice["screening_publications"] == {"JP": expected["JP"], "US": None}
        assert read_publication(path=kwargs["runs"], market="US") is None
        assert read_publication(path=kwargs["runs"]) == jp


@pytest.mark.parametrize(
    "damaged", ["descriptor", "header_json", "evaluation_clock", "publication_clock"]
)
def test_invalid_prior_us_does_not_block_the_actual_jp_owner_or_suppress_new_evidence(
    ready_us_split, tmp_path, damaged
):
    import sqlite3

    from baibai_jobs.integration.us_technical_publication import (
        previous_source_sha256,
        seed_us_publication,
    )

    key, ready = ready_us_split
    prior = tmp_path / "prior.sqlite"
    cutoff = ready.technical.cutoff_at
    seed_us_publication(prior, previous=None, ready=ready, source_key=key, cutoff=cutoff)
    publish_machine_generation(prior, release_id="jp", release_sha256="2" * 64)
    original_jp = read_publication(path=prior, selection_id=discovery_publication_id("models-jp"))
    assert original_jp is not None
    original_us = read_publication(path=prior, market="US")
    assert original_us is not None
    identity = original_us.generation.generation_id
    statements = {
        "descriptor": "UPDATE model_generation SET header=json_set(header,'$.inputs.split.sha256','broken') WHERE generation_id=?",
        "header_json": "UPDATE model_generation SET header='not-json' WHERE generation_id=?",
        "evaluation_clock": "UPDATE model_generation SET evaluation_time='invalid' WHERE generation_id=?",
        "publication_clock": "UPDATE screening_selection SET published_at='invalid' WHERE generation_id=?",
    }
    with closing(sqlite3.connect(prior)) as conn, conn:
        conn.execute(statements[damaged], (identity,))
    assert read_publication(path=prior, selection_id=original_jp.selection_id) == original_jp
    assert previous_source_sha256(prior, key) is None
    # The same verified current split would be replayed rather than skipped as a duplicate.
    next_runs = tmp_path / "next.sqlite"
    assert (
        seed_us_publication(next_runs, previous=None, ready=ready, source_key=key, cutoff=cutoff)
        == "published"
    )


def test_missing_shared_schema_or_disk_error_is_not_an_optional_us_data_gap(
    ready_us_split, monkeypatch, tmp_path
):
    import sqlite3

    from baibai_jobs.integration import us_technical_publication as publisher

    key, ready = ready_us_split
    db = tmp_path / "empty.sqlite"
    db.touch()
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        publisher.previous_source_sha256(db, key)

    def disk_failure(*_):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(publisher, "_publish", disk_failure)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        publisher.seed_us_publication(
            tmp_path / "next.sqlite",
            previous=None,
            ready=ready,
            source_key=key,
            cutoff=ready.technical.cutoff_at,
        )

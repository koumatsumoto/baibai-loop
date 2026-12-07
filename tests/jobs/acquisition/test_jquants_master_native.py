"""Master raw receipt completion is independent of downstream snapshot usability."""

import json
from datetime import UTC, date, datetime, timedelta

from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
from baibai_engine.data_collection.providers.jquants.master_native import HEAD_KEY, PREFIX, MasterL1
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_jobs.acquisition.jquants_master_native import acquire_master_native

DAY = date(2026, 11, 5)
AT = datetime(2026, 11, 5, tzinfo=UTC)


class Client:
    def __init__(self, records, at=AT):
        self.records, self.at, self.calls = records, at, []

    def pages(self, source, params):
        self.calls.append((source, params))
        yield JQuantsPage(source, params, self.at, json.dumps({"data": self.records}).encode())


def test_empty_then_nonempty_receipt_retries_without_l2_and_stops_when_fulfilled(tmp_path):
    store = MemoryR2Store()
    MasterL1(store, tmp_path / "init").initialize()
    empty = Client([])
    first = acquire_master_native(
        MasterL1(store, tmp_path / "empty"), start=DAY, end=DAY, client=empty, clock=lambda: AT
    )
    assert first.report["changed"] == first.report["incomplete"] == 1
    assert first.exact_receipt is None
    nonempty = Client([{"Code": "13010"}], AT + timedelta(hours=1))
    second = acquire_master_native(
        MasterL1(store, tmp_path / "nonempty"),
        start=DAY,
        end=DAY,
        client=nonempty,
        clock=lambda: AT + timedelta(hours=1),
    )
    assert second.report["changed"] == 1
    assert second.report["incomplete"] == 0
    assert second.exact_receipt is not None
    assert second.exact_receipt.original.last_received_at == AT + timedelta(hours=1)
    unused = Client([])
    store.get_keys.clear()
    third = acquire_master_native(
        MasterL1(store, tmp_path / "fulfilled"), start=DAY, end=DAY, client=unused
    )
    assert third.report["changed"] == third.report["incomplete"] == 0
    assert third.exact_receipt == second.exact_receipt
    assert unused.calls == []
    assert store.get_keys.count(HEAD_KEY) == 2  # initial planning and final handoff
    assert len([key for key in store.get_keys if key.startswith(PREFIX + "packs/")]) == 1


def test_explicit_force_rechecks_same_day_for_tradingview_backfill(tmp_path):
    store = MemoryR2Store()
    MasterL1(store, tmp_path / "init").initialize()
    for index, force in enumerate((False, True)):
        at = AT + timedelta(hours=index)
        client = Client([{"Code": f"130{index}0"}], at)
        previous_packs = {key for key in store.values if key.startswith(PREFIX + "packs/")}
        store.get_keys.clear()
        result = acquire_master_native(
            MasterL1(store, tmp_path / str(index)),
            start=DAY,
            end=DAY,
            client=client,
            force=force,
            clock=lambda at=at: at,
        )
        assert result.report["changed"] == 1
        assert len(client.calls) == 1
        assert not previous_packs.intersection(store.get_keys)


def test_fulfilled_master_handoff_uses_the_current_receipt_if_head_changes(tmp_path, monkeypatch):
    import baibai_jobs.acquisition.jquants_master_native as command

    store = MemoryR2Store()
    owner = MasterL1(store, tmp_path / "initial")
    owner.initialize()
    acquire_master_native(
        owner, start=DAY, end=DAY, client=Client([{"Code": "13010"}]), clock=lambda: AT
    )
    run = command.acquire_full_day_native
    later = AT + timedelta(hours=1)

    def during_run(owner, **kwargs):
        result = run(owner, **kwargs)
        # Another writer adopted a correction after planning; keep the handoff on its real receipt.
        assert not kwargs["planned_days"]
        from baibai_engine.data_collection.providers.jquants.master_native import MasterAttempt

        (page,) = Client([{"Code": "13320"}], later).pages("master", {"date": DAY.isoformat()})
        owner.commit([MasterAttempt("correction", DAY, later, (page,))])
        return result

    monkeypatch.setattr(command, "acquire_full_day_native", during_run)
    unused = Client([])
    updated = acquire_master_native(
        MasterL1(store, tmp_path / "rerun"), start=DAY, end=DAY, client=unused
    )
    assert unused.calls == []
    assert updated.exact_receipt.original.request_id == "correction"
    assert updated.exact_receipt.original.last_received_at == later


def test_commit_work_does_not_turn_saved_empty_into_fulfilled_master(tmp_path, monkeypatch, capsys):
    import baibai_jobs.acquisition.jquants_master_native as command

    class Store(MemoryR2Store):
        def close(self):
            pass

    store = Store()
    owner = MasterL1(store, tmp_path)
    owner.initialize()
    acquire_master_native(owner, start=DAY, end=DAY, client=Client([]), clock=lambda: AT)
    monkeypatch.setattr(command, "Boto3R2Store", lambda **_: store)
    assert command.main(["commit-work", "--directory", str(tmp_path)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["unresolved"] == {DAY.isoformat(): ["nonempty_master_required"]}
    assert len(result["retried"]) == 1


def test_commit_work_reads_selected_shared_pack_once(tmp_path, monkeypatch, capsys):
    import baibai_jobs.acquisition.jquants_master_native as command
    from baibai_engine.data_collection.providers.jquants.master_native import (
        HEAD_KEY,
        PREFIX,
        MasterAttempt,
    )

    class Store(MemoryR2Store):
        def close(self):
            pass

    store = Store()
    owner = MasterL1(store, tmp_path)
    owner.initialize()
    days = [DAY + timedelta(days=offset) for offset in range(5)]

    def attempt(identity, day, rows):
        pages = (
            tuple(Client(rows).pages("master", {"date": day.isoformat()}))
            if rows is not None
            else ()
        )
        return MasterAttempt(identity, day, AT, pages, None if pages else "interrupted")

    # A sparse saved directory must not consult the unrelated intervening pack.
    owner.commit([attempt("unrelated", days[1], [{"Code": "13320"}])])
    unrelated = next(key for key in store.values if key.startswith(PREFIX + "packs/"))
    originals = [
        attempt("current", days[0], [{"Code": "13010"}]),
        attempt("empty", days[2], []),
        attempt("failed", days[3], None),
        attempt("adopted", days[4], [{"Code": "13010"}]),
    ]
    owner.commit(originals)
    pack = next(
        key for key in store.values if key.startswith(PREFIX + "packs/") and key != unrelated
    )
    held = attempt("held", days[4], [{"Code": "13020"}])
    assert owner.commit([held])["held"] == ["held"]
    for item in [*originals, held]:
        (tmp_path / f"attempt-{item.request_id}.json").write_text(json.dumps(item.value()))
    fixed = owner.fixed()
    writes = store.put_keys.copy()
    get = store.get_bytes_with_metadata

    def read_selected(key):
        assert key != unrelated
        return get(key)

    monkeypatch.setattr(store, "get_bytes_with_metadata", read_selected)
    monkeypatch.setattr(command, "Boto3R2Store", lambda **_: store)
    store.get_keys.clear()
    args = ["commit-work", "--directory", str(tmp_path)]
    assert command.main(args) == 1
    report = json.loads(capsys.readouterr().out)
    assert report == {
        "changed": [],
        "equal": [],
        "failed": [],
        "held": [],
        "retried": ["adopted", "current", "empty", "failed", "held"],
        "unresolved": {
            days[offset].isoformat(): ["nonempty_master_required"] for offset in (2, 3, 4)
        },
    }
    assert [key for key in store.get_keys if key.startswith(PREFIX + "packs/")] == [pack]
    assert store.put_keys == writes
    assert owner.fixed().payload == fixed.payload

    # Both pack members and their fingerprints still verify, but neither one
    # fulfills a scope that points to the other date's request.
    swapped = fixed.value()
    first, last = (swapped["scopes"][days[offset].isoformat()] for offset in (0, 4))
    first["adopted"], last["adopted"] = last["adopted"], first["adopted"]
    store.store_object(HEAD_KEY, json.dumps(swapped).encode())
    assert command.main(args) == 1
    assert json.loads(capsys.readouterr().out)["unresolved"] == {
        **report["unresolved"],
        days[0].isoformat(): ["nonempty_master_required"],
    }
    assert store.put_keys == writes
    store.store_object(HEAD_KEY, fixed.payload)

    # A missing selected pack is still an integrity failure, not an empty result.
    def missing_selected(key):
        return None if key == pack else read_selected(key)

    monkeypatch.setattr(store, "get_bytes_with_metadata", missing_selected)
    assert command.main(args) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "LakePublishError" in output.err
    assert store.put_keys == writes
    assert owner.fixed().payload == fixed.payload


def test_native_acquire_recovers_failed_publication_without_refetch(tmp_path, monkeypatch, capsys):
    from baibai_jobs.acquisition import jquants_master_native as command

    store = MemoryR2Store()
    store.close = lambda: None
    MasterL1(store, tmp_path / "init").initialize()
    monkeypatch.setattr(command, "Boto3R2Store", lambda **_: store)

    class ClosingClient(Client):
        def close(self):
            pass

    client = ClosingClient([{"Code": "13010", "Date": DAY.isoformat()}], datetime.now(UTC))
    monkeypatch.setattr(command, "JQuantsHTTP", lambda *_: client)
    monkeypatch.chdir(tmp_path)
    original_put = store.put_file

    def refuse_head(key, path, **kwargs):
        if key == HEAD_KEY:
            raise LakePublishError("unpublished")
        return original_put(key, path, **kwargs)

    monkeypatch.setattr(store, "put_file", refuse_head)
    work = tmp_path / "operator-work"
    acquire_day = ["acquire", "--start", DAY.isoformat(), "--end", DAY.isoformat(), "--directory"]
    assert command.main([*acquire_day, str(work)]) == 1
    assert "LakePublishError" in capsys.readouterr().err
    (attempt,) = work.glob("attempt-*.json")
    saved = json.loads(attempt.read_bytes())
    assert saved["day"] == DAY.isoformat()
    monkeypatch.setattr(store, "put_file", original_put)
    assert command.main(["commit-work", "--directory", str(work)]) == 0
    assert json.loads(capsys.readouterr().out)["unresolved"] == {}
    assert set(MasterL1(store, tmp_path / "reader").fixed().value()["receipts"]) == {
        saved["request_id"]
    }
    assert command.main([*acquire_day, str(tmp_path / "next")]) == 0
    assert len(client.calls) == 1
    assert not (tmp_path / "stores/market/market.sqlite").exists()

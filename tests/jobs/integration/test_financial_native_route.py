"""通常の財務取得はnative原本だけを使い、旧取得planへ戻らない。"""

import json
from datetime import date

import pytest

import baibai_jobs.integration.source_handoff as handoff


def test_daily_financial_secures_current_disclosure_before_retrying_older_days(
    tmp_path, monkeypatch, capsys
):
    from datetime import UTC, datetime

    from tests.helpers.r2_store import MemoryR2Store

    import baibai_engine.data_collection.providers.jquants.http as http
    import baibai_engine.storage.snapshots.objects as objects
    from baibai_engine.data_collection.providers.jquants.contracts import (
        JQuantsPage,
        JQuantsRateLimitError,
    )
    from baibai_engine.data_collection.providers.jquants.financial_native import FinancialL1
    from baibai_jobs.integration.financial_native import model_input

    target = date(2026, 11, 4)
    calls = []
    before_stop = []
    store = MemoryR2Store()
    FinancialL1(store, tmp_path / "init").initialize()

    class Client:
        def close(self):
            pass

        def pages(self, source, params):
            day = params["date"]
            calls.append(day)
            if day == "20261102" and not before_stop:
                before_stop.append(FinancialL1(store, tmp_path / "checkpoint").resume())
                raise JQuantsRateLimitError("synthetic quota stop")
            body = b'{"data":[]}'
            if day == "20261104":
                body = (
                    b'{"data":[{"Code":"13010","DiscDate":"2026-11-04","DiscNo":"1","Sales":42}]}'
                )
            yield JQuantsPage(source, params, datetime.now(UTC), body)

    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("BAIBAI_FINANCIAL_NATIVE", "false")
    monkeypatch.setattr(handoff, "FINANCIAL_HISTORY_DAYS", 2)
    monkeypatch.setattr(handoff, "Boto3R2Store", lambda **kw: store)
    monkeypatch.setattr(http, "JQuantsHTTP", lambda *a: Client())
    monkeypatch.setattr(
        objects, "open_lake", lambda **kw: pytest.fail("legacy release was resolved")
    )
    monkeypatch.setattr(
        handoff, "save_handoff", lambda *a, **kw: pytest.fail("native L1 became a stage copy")
    )
    args = ["acquire", "--source", "jquants-financial", "--asof", str(target), "--directory"]
    assert handoff.main([*args, str(tmp_path / "work")]) == 1
    captured = capsys.readouterr()
    assert "synthetic quota stop" not in captured.out + captured.err
    assert json.loads(captured.out.splitlines()[-1]) == {
        "source": "jquants-financial",
        "asof": str(target),
        "outcomes": {"changed": 1, "equal": 0, "failed": 1, "held": 0, "retried": 0, "halted": 1},
    }
    assert calls == ["20261104", "20261102"]
    assert output.read_text().splitlines() == ["stage_ready=false", "native_l1=true"]
    assert not (tmp_path / "work" / "receipts.sqlite").exists()
    fixed = FinancialL1(store, tmp_path / "reader").resume()
    adopted = before_stop[0].value()["scopes"][str(target)]["adopted"]
    assert fixed.value()["scopes"][str(target)]["adopted"] == adopted
    partial = model_input(store, fixed, as_of=target, evaluated_at=datetime.now(UTC))
    assert [doc.sales for doc in partial.documents] == [42]
    assert partial.identity.descriptor["summary"]["failed_days"] == 1

    assert handoff.main([*args, str(tmp_path / "retry")]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {
        "source": "jquants-financial",
        "asof": str(target),
        "outcomes": {"changed": 2, "equal": 1, "failed": 0, "held": 0, "retried": 0, "halted": 0},
    }
    assert calls[2:] == ["20261104", "20261102", "20261103"]
    recovered = FinancialL1(store, tmp_path / "next-reader").resume()
    assert recovered.value()["scopes"][str(target)]["adopted"] == adopted
    complete = model_input(store, recovered, as_of=target, evaluated_at=datetime.now(UTC))
    assert complete.documents == partial.documents
    assert complete.identity.descriptor["summary"]["unresolved_ranges"] == []


@pytest.mark.parametrize("failure_point", ["pack", "head"])
def test_new_runner_resumes_only_durable_head_after_failed_native_publication(
    tmp_path, monkeypatch, failure_point
):
    from datetime import UTC, datetime

    from tests.helpers.r2_store import MemoryR2Store

    import baibai_engine.data_collection.providers.jquants.http as http
    import baibai_jobs.integration.source_handoff as windows
    from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
    from baibai_engine.data_collection.providers.jquants.financial_native import (
        HEAD_KEY,
        PREFIX,
        FinancialL1,
    )
    from baibai_engine.storage.objects.r2 import R2Error

    class Store(MemoryR2Store):
        fail = False

        def close(self):
            pass

        def put_file(self, key, path, **kwargs):
            target = (
                key.startswith(PREFIX + "packs/") if failure_point == "pack" else key == HEAD_KEY
            )
            if self.fail and target:
                raise R2Error("synthetic write failure")
            return super().put_file(key, path, **kwargs)

    calls = []

    class Client:
        def close(self):
            pass

        def pages(self, source, params):
            calls.append(params)
            yield JQuantsPage(source, params, datetime(2026, 11, 3, tzinfo=UTC), b'{"data":[]}')

    store = Store()
    initial = FinancialL1(store, tmp_path / "init").initialize()
    monkeypatch.setattr(windows, "FINANCIAL_HISTORY_DAYS", 0)
    monkeypatch.setattr(windows, "FINANCIAL_REVISION_OVERLAP_DAYS", 0)
    monkeypatch.setattr(handoff, "Boto3R2Store", lambda **kw: store)
    monkeypatch.setattr(http, "JQuantsHTTP", lambda *a: Client())
    arguments = ["acquire", "--source", "jquants-financial", "--asof", "2026-11-02", "--directory"]
    store.fail = True
    assert handoff.main([*arguments, str(tmp_path / "runner-1")]) == 1
    assert FinancialL1(store, tmp_path / "inspect").fixed().payload == initial.payload
    store.fail = False
    assert handoff.main([*arguments, str(tmp_path / "runner-2")]) == 0
    assert len(calls) == 2
    fixed = FinancialL1(store, tmp_path / "runner-3").resume()
    assert len(fixed.value()["receipts"]) == 1
    assert next(fixed.requests(store, days=[date(2026, 11, 2)])).request.records() == []


def test_new_plan_omits_financial_mode_and_old_financial_stages(tmp_path, monkeypatch):
    from tests.helpers.edinet_native import empty_edinet_input
    from tests.helpers.r2_store import MemoryR2Store

    import baibai_jobs.integration.sources as integration

    store = MemoryR2Store()
    empty_edinet_input(store, tmp_path / "native")
    monkeypatch.setenv("BAIBAI_FINANCIAL_NATIVE", "false")
    monkeypatch.setattr(integration, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(integration, "available_ready", lambda _: ([], []))
    monkeypatch.setattr(
        integration,
        "available_handoffs",
        lambda *_, **__: [{"source": "jquants-financial"}, {"source": "jpx-earnings"}],
    )
    directory = tmp_path / "plan"
    assert integration.main(["plan", "--directory", str(directory)]) == 0
    plan = json.loads((directory / "plan.json").read_text())
    assert "financial_native" not in plan
    assert plan["handoffs"] == [{"source": "jpx-earnings"}]
    assert plan["edinet_input"]["kind"] == "native_l1"


@pytest.mark.parametrize("command", ["export", "stage", "replay-copy"])
def test_financial_stage_commands_are_rejected_before_store_or_sqlite_access(
    tmp_path, monkeypatch, command
):
    monkeypatch.setattr(
        handoff, "Boto3R2Store", lambda **_: pytest.fail("retired financial stage accessed store")
    )
    assert (
        handoff.main(
            [command, "--source", "jquants-financial", "--directory", str(tmp_path / "unopened")]
        )
        == 1
    )
    assert not (tmp_path / "unopened").exists()

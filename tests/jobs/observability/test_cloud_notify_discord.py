from __future__ import annotations

import json
import urllib.error
from pathlib import Path

import pytest

from baibai_jobs.observability import discord
from baibai_jobs.observability.discord import (
    DeliveryError,
    decide_outcome,
    deliver,
    derive_failed_steps,
    load_notice,
    prepare_webhook_url,
    render_message,
    sanitize_one_line,
)

WEBHOOK = "https://discord.com/api/webhooks/123/abc"
RUN_URL = "https://github.com/example/baibai-loop/actions/runs/1/attempts/1"


@pytest.fixture(autouse=True)
def local_executor_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


class FakeTransport:
    def __init__(self, status: int = 204, error: Exception | None = None) -> None:
        self.status = status
        self.error = error
        self.calls: list[tuple[str, bytes, float]] = []

    def __call__(self, url: str, body: bytes, timeout: float) -> int:
        self.calls.append((url, body, timeout))
        if self.error is not None:
            raise self.error
        return self.status


def _notice(path: Path, **overrides: object) -> Path:
    payload: dict[str, object] = {
        "asof": "2026-08-26",
        "failed_stage": None,
        "models_ready": True,
        "company_count": 3686,
        "model_count": 18431,
        "screening_summary": {"planned_stocks": 3686},
    }
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


# --- webhook URL validation -----------------------------------------------


def test_prepare_webhook_url_accepts_https_discord_webhook_and_adds_wait() -> None:
    assert prepare_webhook_url(WEBHOOK) == WEBHOOK + "?wait=true"


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        ("", "not configured"),
        ("http://discord.com/api/webhooks/1/a", "https"),
        ("https://example.com/api/webhooks/1/a", "Discord endpoint"),
        ("https://discord.com/api/other/1/a", "Discord webhook"),
        ("https://discord.com/api/webhooks/1/a b", "control character or space"),
    ],
)
def test_prepare_webhook_url_rejects_invalid(raw: str, match: str) -> None:
    with pytest.raises(DeliveryError, match=match):
        prepare_webhook_url(raw)


def test_prepare_webhook_url_error_never_leaks_the_url() -> None:
    secret = "https://evil.example/api/webhooks/1/SECRETTOKEN"
    with pytest.raises(DeliveryError) as info:
        prepare_webhook_url(secret)
    assert "SECRETTOKEN" not in str(info.value)


def test_delivery_of_a_url_with_stray_whitespace_never_reveals_the_token() -> None:
    transport = FakeTransport()

    failure = deliver(WEBHOOK + "SECRET TOKEN", "hello", transport=transport)

    assert failure is not None
    assert "SECRET" not in failure
    assert transport.calls == []


def test_no_redirect_handler_refuses_redirects() -> None:
    handler = discord._NoRedirect()
    request = discord.urllib.request.Request(WEBHOOK)
    assert handler.redirect_request(request, None, 302, "Found", {}, "https://x/") is None


# --- delivery -------------------------------------------------------------


def test_deliver_returns_none_on_2xx_and_posts_the_message_once() -> None:
    transport = FakeTransport(status=200)

    assert deliver(WEBHOOK, "hello", transport=transport) is None

    ((url, body, _timeout),) = transport.calls
    assert url == WEBHOOK + "?wait=true"
    assert json.loads(body) == {"content": "hello", "allowed_mentions": {"parse": []}}


def test_deliver_reports_the_status_code_of_an_http_error_without_the_url() -> None:
    error = urllib.error.HTTPError(WEBHOOK, 429, "rate limited", None, None)  # type: ignore[arg-type]

    failure = deliver(WEBHOOK, "hello", transport=FakeTransport(error=error))

    assert failure == "delivery failed: http 429"


def test_deliver_reports_only_the_type_of_an_unlisted_transport_exception() -> None:
    class Leaky(Exception):
        def __str__(self) -> str:
            return WEBHOOK + "/SECRETTOKEN"

    failure = deliver(WEBHOOK, "hello", transport=FakeTransport(error=Leaky()))

    assert failure == "delivery failed: Leaky"


def test_deliver_returns_failed_on_non_2xx_without_body() -> None:
    assert deliver(WEBHOOK, "hello", transport=FakeTransport(status=500)) == (
        "delivery failed: http 500"
    )


def test_urllib_transport_identifies_itself_instead_of_the_default_urllib_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    class Response:
        status = 204

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class Opener:
        def open(self, request: discord.urllib.request.Request, *, timeout: float) -> Response:
            seen["agent"] = request.get_header("User-agent")
            return Response()

    monkeypatch.setattr(discord.urllib.request, "build_opener", lambda *_: Opener())

    assert discord._urllib_transport(WEBHOOK, b"{}", 1.0) == 204
    assert seen["agent"] == "baibai-loop-notify/1.0"


# --- outcome and failed step ----------------------------------------------


def test_derive_failed_steps_keeps_every_unsuccessful_step_in_order() -> None:
    outcomes = {"setup": "success", "pull": "failure", "hydrate": "failure"}
    assert derive_failed_steps(outcomes) == ["pull", "hydrate"]


def test_derive_failed_steps_keeps_cancelled_steps_but_not_skipped_steps() -> None:
    assert derive_failed_steps({"machine-publication": "cancelled"}) == ["machine-publication"]
    assert derive_failed_steps({"machine-publication": "skipped"}) == []


@pytest.mark.parametrize(
    ("exit_code", "failed_steps", "cancelled", "expected"),
    [
        ("0", [], False, "ok"),
        ("3", [], False, "failed"),
        ("1", ["model-integration"], False, "failed"),
        ("0", ["machine-publication"], False, "failed"),
        ("3", ["source-seal"], False, "failed"),
        ("", ["pre-batch"], False, "failed"),
        ("0", [], True, "cancelled"),
        ("1", ["portfolio-views"], False, "failed"),
        ("0", ["portfolio-views", "lease-release"], True, "cancelled"),
    ],
)
def test_decide_outcome_table(
    exit_code: str, failed_steps: list[str], cancelled: bool, expected: str
) -> None:
    assert (
        decide_outcome(batch_exit_code=exit_code, failed_steps=failed_steps, cancelled=cancelled)
        == expected
    )


# --- message --------------------------------------------------------------


def test_render_message_is_one_headline_generation_counts_and_the_run(tmp_path: Path) -> None:
    notice = load_notice(_notice(tmp_path / "n.json"))

    message = render_message(
        outcome="ok", asof="2026-08-26", failed_steps=[], notice=notice, url=RUN_URL
    )

    assert message.splitlines() == [
        "**[OK] 共通統合（cloud-daily-batch）**",
        "対象日: 2026-08-26",
        "Executor: Local",
        "",
        "- 日本株のモデル生成: 3686社 / 18431件 / 探索母集団3686社",
        "",
        f"Run: <{RUN_URL}>",
    ]


@pytest.mark.parametrize(
    ("status", "us_day", "detail"),
    [
        ("published", "2026-12-07", "この世代で更新 / 価格立会日: 2026-12-07"),
        ("retained", "2026-12-04", "前回分を保持（更新なし） / 価格立会日: 2026-12-04"),
        ("retained", None, "前回分を保持（更新なし）"),
        ("retained", "invalid", "前回分を保持（更新なし）"),
        ("absent", None, "この世代には未採用"),
        ("absent", "2026-12-04", "この世代には未採用"),
    ],
)
def test_daily_notice_separates_us_runs_adoption_from_jp_success(tmp_path, status, us_day, detail):
    notice = load_notice(
        _notice(
            tmp_path / "notice.json",
            us_technical_publication=status,
            screening_publications={
                "JP": {"model_as_of": "2026-12-08"},
                "US": {"model_as_of": us_day, "selection_id": "not-for-notification"}
                if us_day is not None
                else None,
            },
        )
    )

    message = render_message(
        outcome="ok",
        asof="2026-12-08",
        failed_steps=[],
        notice=notice,
        url=RUN_URL,
        step_outcomes={"machine-publication": "success"},
    )

    assert message.startswith("**[OK]")
    assert "- 工程結果: Machine・Lake公開 成功" in message
    assert f"- 米国株選抜（Runs）: {detail}" in message.splitlines()
    assert "価格立会日: 2026-12-08" not in message
    assert "not-for-notification" not in message


@pytest.mark.parametrize("status", [None, "failed", "unknown-value", {"untrusted": "payload"}])
def test_daily_notice_does_not_infer_us_adoption_from_an_unknown_status(tmp_path, status):
    notice = load_notice(_notice(tmp_path / "notice.json", us_technical_publication=status))
    assert not any("米国株選抜（Runs）" in line for line in discord.render_generation(notice))


def test_known_us_adoption_does_not_depend_on_jp_model_counts():
    assert discord.render_generation(
        {"models_ready": True, "us_technical_publication": "absent"}
    ) == ["日本株のモデル生成: 完了 / 件数未確認", "米国株選抜（Runs）: この世代には未採用"]


@pytest.mark.parametrize(
    ("outcome", "machine_outcome"), [("failed", "failure"), ("cancelled", "cancelled")]
)
def test_unconfirmed_machine_publication_does_not_report_us_adoption(
    tmp_path, outcome, machine_outcome
):
    notice = load_notice(_notice(tmp_path / "notice.json", us_technical_publication="published"))
    assert "米国株選抜（Runs）" not in render_message(
        outcome=outcome,
        asof="2026-08-26",
        failed_steps=[],
        notice=notice,
        url=RUN_URL,
        step_outcomes={"machine-publication": machine_outcome},
    )


def test_render_message_names_the_failed_step_separately() -> None:
    message = render_message(
        outcome="failed", asof="", failed_steps=["hydrate"], notice={}, url=RUN_URL
    )

    assert message.splitlines() == [
        "**[FAILED] 共通統合（cloud-daily-batch）**",
        "対象日: 未確定",
        "Executor: Local",
        "",
        "- 要確認工程: hydrate",
        "",
        f"Run: <{RUN_URL}>",
    ]


@pytest.mark.parametrize(
    ("github_actions", "expected"), [("true", "GitHub Actions"), (None, "Local")]
)
def test_render_message_executor_comes_from_runner(monkeypatch, github_actions, expected) -> None:
    if github_actions is None:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    else:
        monkeypatch.setenv("GITHUB_ACTIONS", github_actions)
    message = render_message(
        outcome="ok", asof="2026-09-26", failed_steps=[], notice={}, url=RUN_URL
    )
    assert message.splitlines()[2] == f"Executor: {expected}"
    assert message.count("Executor:") == 1


def test_render_message_does_not_invent_generation_or_delta_without_a_notice() -> None:
    message = render_message(
        outcome="failed", asof="", failed_steps=["pre-batch"], notice={}, url=RUN_URL
    )
    assert "候補入り" not in message
    assert "候補退出" not in message
    assert "モデル生成" not in message


def test_load_notice_reads_anything_unreadable_as_absent(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    (tmp_path / "list.json").write_text("[]", encoding="utf-8")

    assert load_notice(None) == {}
    assert load_notice(tmp_path / "missing.json") == {}
    assert load_notice(broken) == {}
    assert load_notice(tmp_path / "list.json") == {}


def test_sanitize_one_line_collapses_whitespace_and_strips_braces() -> None:
    assert sanitize_one_line("  a\n b\t{c}  ", 5) == "a b c"


# --- main -----------------------------------------------------------------


def _run_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *extra: str,
    notice: Path | None = None,
    webhook: str = WEBHOOK,
    transport: FakeTransport | None = None,
) -> tuple[int, FakeTransport]:
    used = transport if transport is not None else FakeTransport()
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/baibai-loop")
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    if webhook:
        monkeypatch.setenv(discord.WEBHOOK_ENV_VAR, webhook)
    else:
        monkeypatch.delenv(discord.WEBHOOK_ENV_VAR, raising=False)
    argv = list(extra)
    if notice is not None:
        argv += ["--notice-path", str(notice)]
    return discord.main(argv, transport=used), used


def _sent(transport: FakeTransport) -> str:
    assert len(transport.calls) == 1
    return str(json.loads(transport.calls[0][1].decode("utf-8"))["content"])


def test_main_delivers_the_ok_message_with_generation_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notice = _notice(tmp_path / "notice.json")
    argv = ["--batch-exit-code", "0"]
    for step in discord.STEP_ORDER:
        argv += [f"--{step}-outcome", "success"]

    exit_code, transport = _run_main(tmp_path, monkeypatch, *argv, notice=notice)

    assert exit_code == 0
    message = _sent(transport)
    assert message.startswith("**[OK] 共通統合（cloud-daily-batch）**")
    assert "対象日: 2026-08-26" in message
    assert "- 工程結果: Machine・Lake公開 成功" in message
    assert "- 日本株のモデル生成: 3686社 / 18431件 / 探索母集団3686社" in message
    assert message.endswith(f"Run: <{RUN_URL}>")
    # The message is also printed so the run log carries it.
    assert message in capsys.readouterr().out


def test_main_names_the_batch_stage_when_the_batch_itself_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notice = _notice(tmp_path / "notice.json", failed_stage="model-integration")

    _exit_code, transport = _run_main(
        tmp_path, monkeypatch, "--batch-exit-code", "1", notice=notice
    )

    assert _sent(transport).startswith("**[FAILED]")
    assert "要確認工程: model-integration" in _sent(transport)


@pytest.mark.parametrize(
    "step", discord.STEP_ORDER[: discord.STEP_ORDER.index("machine-publication")]
)
def test_main_names_the_workflow_step_that_failed_before_the_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    _, transport = _run_main(tmp_path, monkeypatch, f"--{step}-outcome", "failure")
    message = _sent(transport)
    assert message.startswith("**[FAILED]")
    assert "対象日: 未確定" in message
    assert f"- 要確認工程: {step}" in message.splitlines()
    assert "Machine・Lake公開 未実行" in message
    assert "モデル生成" not in message


def test_main_blames_pre_batch_when_no_tracked_step_failed_and_the_batch_never_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _exit_code, transport = _run_main(tmp_path, monkeypatch, "--setup-outcome", "success")

    assert "要確認工程: pre-batch" in _sent(transport)


def test_main_reports_cancelled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _exit_code, transport = _run_main(tmp_path, monkeypatch, "--cancelled", "true")

    assert _sent(transport).startswith("**[CANCELLED]")


def test_main_exits_0_when_delivery_fails_and_says_so_on_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, transport = _run_main(
        tmp_path, monkeypatch, "--batch-exit-code", "0", transport=FakeTransport(status=500)
    )

    assert exit_code == 0
    assert len(transport.calls) == 1
    assert "discord notification failed: delivery failed: http 500" in capsys.readouterr().err


def test_main_exits_0_without_a_webhook_and_never_calls_the_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, transport = _run_main(tmp_path, monkeypatch, "--batch-exit-code", "0", webhook="")

    assert exit_code == 0
    assert transport.calls == []
    assert "not configured" in capsys.readouterr().err


@pytest.mark.parametrize(
    "url",
    ["https://[private-token/api/webhooks/1/a", "https://private-token／host/api/webhooks/1/a"],
)
def test_malformed_url_is_a_sanitized_delivery_failure(url):
    transport = FakeTransport()
    assert deliver(url, "hello", transport=transport) == "webhook URL is malformed"
    assert transport.calls == []


@pytest.mark.parametrize(
    ("remaining", "suffix"),
    [([], ""), (["economic-yahoo", "economic-other"], " / 後続2グループ未試行")],
)
def test_next_economic_acquisition_input_defer_preserves_current_publication(remaining, suffix):
    report = discord.combined_integration_report(
        {},
        {
            "l1_published": True,
            "inputs_publication_deferred": {
                "unconfirmed_group": "economic-fred_csv",
                "reason": "http_503",
                "not_attempted": remaining,
            },
        },
    )
    message = render_message(
        outcome=discord.OUTCOME_OK,
        asof="2026-12-07",
        failed_steps=[],
        notice={
            "models_ready": True,
            "company_count": 2,
            "model_count": 11,
            "screening_summary": {"planned_stocks": 2},
        },
        url=RUN_URL,
        integration_report=report,
        step_outcomes={"machine-publication": "success", "portfolio-views": "success"},
    )
    assert "[DEGRADED]" in message
    assert "経済L1: 正本を読戻し確認" in message
    assert (
        f"- 次回の経済取得入力: 発行未確認 / economic-fred_csv / http_503{suffix}"
        in message.splitlines()
    )
    assert "Machine・Lake公開 成功" in message
    assert "日本株のモデル生成: 2社 / 11件 / 探索母集団2社" in message


@pytest.mark.parametrize(
    ("state", "outcome", "label", "blocked"),
    [
        ("verified_successor", "ok", "[OK]", False),
        ("advance_blocked", "ok", "[DEGRADED]", True),
        ("advance_blocked", "failed", "[FAILED]", True),
        ("advance_blocked", "cancelled", "[CANCELLED]", True),
    ],
)
def test_economic_next_input_only_reports_a_blocked_advance(state, outcome, label, blocked):
    report = discord.combined_integration_report(
        {}, {"l1_published": True, "inputs_retirement_pending": {"economic-boj": state}}
    )
    message = render_message(
        outcome=outcome,
        asof="2026-12-11",
        failed_steps=[],
        notice={"models_ready": True},
        url=RUN_URL,
        integration_report=report,
        step_outcomes={"machine-publication": "success"},
    )
    assert message.startswith(f"**{label}")
    assert "経済L1: 正本を読戻し確認" in message
    assert "Machine・Lake公開 成功" in message
    assert ("1グループの切替を保留" in message) is blocked
    assert "economic-boj" not in message


def test_daily_notice_separates_the_run_from_retained_price_and_metric_dates(tmp_path, monkeypatch):
    notice = _notice(
        tmp_path / "notice.json",
        asof="2026-12-11",
        company_count=3690,
        model_count=18451,
        screening_summary={"planned_stocks": 3690},
        screening_price_inputs={
            "valid_count": 3660,
            "universe_count": 3690,
            "expected_price_dates": {"2026-12-10": 3690},
        },
    )
    metrics = {
        "status": "deferred_input",
        "input_asof": "2026-12-11",
        "snapshot_asof": "2026-12-10",
        "deferred_inputs": ["csv_archives_unavailable"],
        "missing_archive_count": 1,
        "quarantined_events": [{"doc_id": "not-for-notification"}],
    }
    report = tmp_path / "applied.json"
    report.write_text(json.dumps({"extractions": {"edinet-metrics": metrics}}))
    _, transport = _run_main(
        tmp_path,
        monkeypatch,
        "--batch-exit-code",
        "0",
        "--integration-report-path",
        str(report),
        "--machine-publication-outcome",
        "success",
        "--portfolio-views-outcome",
        "success",
        notice=notice,
    )
    message = _sent(transport)
    assert "[OK]" in message
    assert "対象日: 2026-12-11" in message
    assert "適格3660/3690社 / 価格照合基準日: 2026-12-10" in message
    assert "入力延期: edinet-metrics / 抽出保留 / CSV原本不足1件" in message
    assert "csv_archives_unavailable" not in message
    assert "保存一覧日=2026-12-11 / 保存指標の基準日=2026-12-10" in message
    assert "not-for-notification" not in message


@pytest.mark.parametrize(
    ("status", "label"),
    [
        ("partial", "一部処理"),
        ("failed", "抽出失敗"),
        ("deferred_input", "抽出保留"),
        (None, "抽出状態未確認"),
    ],
)
def test_same_missing_archive_does_not_determine_extraction_status(status, label):
    facts = {
        "status": status,
        "deferred_inputs": ["xbrl_archives_unavailable", "latest_document_list_delayed"],
        "input_asof": "2026-12-10",
        "missing_archive_count": 1,
    }
    assert discord.render_deferred_inputs({"extractions": {"edinet-facts": facts}}) == [
        (
            f"入力延期: edinet-facts / {label} / XBRL原本不足1件・当日一覧なし"
            " / 保存一覧日=2026-12-10"
        )
    ]


@pytest.mark.parametrize(
    ("status", "label"), [("unchanged", "変更なし"), ("completed", "抽出完了")]
)
def test_successful_integration_notice_keeps_deferred_input_and_real_source_day(status, label):
    message = render_message(
        outcome=discord.OUTCOME_OK,
        asof="2026-10-24",
        failed_steps=[],
        notice={
            "models_ready": True,
            "company_count": 2,
            "model_count": 11,
            "screening_summary": {"planned_stocks": 2},
        },
        url=RUN_URL,
        integration_report={
            "extractions": {
                "edinet-metrics": {
                    "status": status,
                    "input_asof": "2026-10-23",
                    "deferred_inputs": ["latest_document_list_delayed"],
                }
            }
        },
    )
    assert "[OK]" in message
    assert f"入力延期: edinet-metrics / {label} / 当日一覧なし" in message
    assert "保存一覧日=2026-10-23" in message
    assert "日本株のモデル生成: 2社 / 11件 / 探索母集団2社" in message


@pytest.mark.parametrize(
    ("view_outcome", "lease_outcome", "seal", "label", "failed_steps"),
    [
        ("failure", "success", "success", "DEGRADED", "portfolio-views"),
        ("failure", "success", "skipped", "DEGRADED", "portfolio-views"),
        ("success", "failure", "success", "FAILED", "lease-release"),
        ("failure", "failure", "success", "FAILED", "portfolio-views / lease-release"),
    ],
)
def test_main_reports_all_post_publication_failures_without_losing_core_success(
    tmp_path, monkeypatch, view_outcome, lease_outcome, seal, label, failed_steps
):
    notice = _notice(tmp_path / "notice.json")
    _, transport = _run_main(
        tmp_path,
        monkeypatch,
        "--batch-exit-code",
        "0",
        "--machine-publication-outcome",
        "success",
        "--source-seal-outcome",
        seal,
        "--portfolio-views-outcome",
        view_outcome,
        "--lease-release-outcome",
        lease_outcome,
        notice=notice,
    )
    message = _sent(transport)
    assert message.startswith(f"**[{label}]")
    assert f"- 要確認工程: {failed_steps}" in message.splitlines()
    assert "工程結果: Machine・Lake公開 成功" in message
    assert f"保有・運用画面更新 {discord.step_label(view_outcome)}" in message
    assert "日本株のモデル生成: 3686社 / 18431件 / 探索母集団3686社" in message
    assert ("cloud-materialize.yml" in message) == (label == "DEGRADED" and seal == "success")


@pytest.mark.parametrize("source_check", ["success", "failure"])
def test_view_recovery_does_not_dismiss_an_independent_source_failure(
    tmp_path, monkeypatch, source_check
):
    report = tmp_path / "applied.json"
    report.write_text(
        json.dumps(
            {
                "handoffs": [
                    {
                        "entry": {"source": "jpx-earnings"},
                        "result": {"acquisition_failures": [{"http_status": 503}]},
                    }
                ]
            }
        )
    )
    _, transport = _run_main(
        tmp_path,
        monkeypatch,
        "--batch-exit-code",
        "0",
        "--machine-publication-outcome",
        "success",
        "--source-seal-outcome",
        "success",
        "--source-check-outcome",
        source_check,
        "--integration-report-path",
        str(report),
        "--portfolio-views-outcome",
        "failure",
        "--lease-release-outcome",
        "success",
        notice=_notice(tmp_path / "notice.json"),
    )
    message = _sent(transport)
    assert "要確認: jpx-earnings / 取得失敗1件" in message
    if source_check == "failure":
        assert "[FAILED]" in message
        assert "source-check / portfolio-views" in message
        assert "cloud-materialize.yml" not in message
    else:
        assert "[DEGRADED]" in message
        assert "保有・運用画面だけを復旧" in message
        assert "この表示更新に日次の再実行" in message


@pytest.mark.parametrize(
    ("readback", "lease", "cancelled", "label", "failed"),
    [
        ("failure", "success", "false", "FAILED", "source-seal"),
        (
            "failure",
            "failure",
            "false",
            "FAILED",
            "source-seal / lease-release",
        ),
        ("cancelled", "success", "true", "CANCELLED", "source-seal"),
        ("skipped", "success", "false", "OK", None),
        ("success", "success", "false", "OK", None),
    ],
)
def test_explicit_readback_outcome_does_not_erase_completed_core_publication(
    tmp_path, monkeypatch, readback, lease, cancelled, label, failed
):
    _, transport = _run_main(
        tmp_path,
        monkeypatch,
        "--batch-exit-code",
        "0",
        "--machine-publication-outcome",
        "success",
        "--source-seal-outcome",
        readback,
        "--lease-release-outcome",
        lease,
        "--cancelled",
        cancelled,
        notice=_notice(tmp_path / "notice.json"),
    )
    message = _sent(transport)
    assert message.startswith(f"**[{label}]")
    assert "Machine・Lake公開 成功" in message
    if failed is None:
        assert "要確認工程" not in message
    else:
        assert f"- 要確認工程: {failed}" in message.splitlines()
    assert ("日本株のモデル生成: 3686社 / 18431件 / 探索母集団3686社" in message) == (
        cancelled == "false"
    )


def test_long_details_keep_a_complete_preview_suppressed_run_link() -> None:
    message = discord.render_run_notice(
        label="[FAILED]", batch="test", asof="2026-10-25", details=["x" * 4000], url=RUN_URL
    )
    assert len(message) <= discord.MESSAGE_MAX_CHARS
    assert "…" in message
    assert message.endswith(f"Run: <{RUN_URL}>")


def test_local_execution_without_run_identity_does_not_invent_a_github_url() -> None:
    assert discord.run_url({}) == ""
    message = discord.render_run_notice(
        label="[OK]", batch="test", asof="2026-10-25", details=[], url=""
    )
    assert "Run: なし" in message
    assert "local/local" not in message


@pytest.mark.parametrize("field", ["company_count", "model_count", "screening_summary"])
@pytest.mark.parametrize("value", [None, True, -1, "35", 35.0, [], {}])
def test_invalid_generation_count_is_unknown_not_zero(field, value):
    notice = {
        "models_ready": True,
        "company_count": 3686,
        "model_count": 18431,
        "screening_summary": {"planned_stocks": 3686},
    }
    notice[field] = value
    assert discord.render_generation(notice) == ["日本株のモデル生成: 完了 / 件数未確認"]


def test_generation_readiness_does_not_reuse_stale_counts_or_legacy_delta():
    notice = {"models_ready": False, "company_count": 2, "model_count": 11, "candidate_count": 1}
    assert discord.render_generation(notice) == ["モデル統合: 未完了"]
    assert (
        discord.render_generation({"delta_measured": True, "entered": ["old"], "exited": []}) == []
    )
    assert discord.render_generation({"models_ready": "true"}) == []


@pytest.mark.parametrize(("outcome", "label"), [("ok", "[DEGRADED]"), ("cancelled", "[CANCELLED]")])
def test_retirement_failure_leaves_confirmed_publication_and_shows_cleanup_pending(outcome, label):
    notice = {
        "models_ready": True,
        "company_count": 2,
        "model_count": 11,
        "screening_summary": {"planned_stocks": 2},
        "machine": {"superseded_members_removed": False},
    }
    message = render_message(
        outcome=outcome,
        asof="2026-10-25",
        failed_steps=[],
        notice=notice,
        url=RUN_URL,
        step_outcomes={"machine-publication": "success"},
    )
    assert label in message
    assert "Machine・Lake公開 成功" in message
    assert "旧Machine転送ファイル: 削除未完了" in message
    assert ("日本株のモデル生成: 2社 / 11件 / 探索母集団2社" in message) == (outcome == "ok")


def test_unrecognized_nonzero_batch_exit_is_failure_not_legacy_degraded(tmp_path, monkeypatch):
    notice = _notice(tmp_path / "notice.json", models_ready=False, failed_stage="model-integration")
    _, transport = _run_main(tmp_path, monkeypatch, "--batch-exit-code", "3", notice=notice)
    assert "[FAILED]" in _sent(transport)
    assert "モデル統合: 未完了" in _sent(transport)


@pytest.mark.parametrize(
    ("exit_code", "machine_outcome", "models_ready", "reason", "dataset", "expected"),
    [
        ("1", "failure", False, "incomplete_coverage", "jquants.daily_bars", True),
        ("1", "failure", True, "incomplete_coverage", "jquants.daily_bars", False),
        ("1", "failure", False, "private-reason", "jquants.daily_bars", False),
        ("1", "failure", False, "incomplete_coverage", "private-dataset", False),
        ("", "failure", False, "incomplete_coverage", "jquants.daily_bars", False),
        ("1", "skipped", False, "incomplete_coverage", "jquants.daily_bars", False),
        ("1", "cancelled", False, "incomplete_coverage", "jquants.daily_bars", False),
    ],
)
def test_machine_failure_notice_adds_only_the_known_coverage_diagnostic(
    tmp_path, monkeypatch, exit_code, machine_outcome, models_ready, reason, dataset, expected
):
    control = _notice(
        tmp_path / "suppressed.json", failed_stage="model-integration", models_ready=False
    )
    mixed = _notice(
        tmp_path / "mixed.json",
        failed_stage="model-integration",
        models_ready=models_ready,
        error_type="ReleasePolicyError",
        error="private-message",
        screening_summary={"planned_stocks": 490},
        machine={"superseded_members_removed": False},
        us_technical_publication="published",
        release_acceptance={"reason": reason, "dataset": dataset, "source": "private-source"},
    )
    args = ("--batch-exit-code", exit_code, "--machine-publication-outcome", machine_outcome)
    _, actual = _run_main(tmp_path, monkeypatch, *args, notice=mixed)
    _, reference = _run_main(tmp_path, monkeypatch, *args, notice=control)
    message = _sent(actual)
    diagnostic = "- 公開受入: incomplete_coverage / jquants.daily_bars\n"
    assert message.count(diagnostic) == int(expected)
    assert message.replace(diagnostic, "") == _sent(reference)


@pytest.mark.parametrize("exit_code", ["", "1", "2", "3"])
def test_failed_or_unstarted_batch_does_not_replay_a_successful_notice(
    tmp_path, monkeypatch, exit_code
):
    notice = _notice(tmp_path / "stale.json")
    _, transport = _run_main(tmp_path, monkeypatch, "--batch-exit-code", exit_code, notice=notice)
    message = _sent(transport)
    assert "18431" not in message
    assert "モデル統合: 未完了" in message


def test_cancelled_batch_does_not_claim_success_from_stale_notice(tmp_path, monkeypatch):
    notice = _notice(tmp_path / "stale.json", machine={"superseded_members_removed": False})
    _, transport = _run_main(
        tmp_path, monkeypatch, "--batch-exit-code", "0", "--cancelled", "true", notice=notice
    )
    assert "モデル生成" not in _sent(transport)
    assert "モデル統合" not in _sent(transport)
    assert "現行は公開済み" not in _sent(transport)


def test_failed_lake_stage_suppresses_stale_success_count():
    message = render_message(
        outcome="failed",
        asof="2026-10-25",
        failed_steps=["machine-publication"],
        url=RUN_URL,
        notice={
            "models_ready": True,
            "company_count": 2,
            "model_count": 11,
            "screening_summary": {"planned_stocks": 2},
            "machine": {"superseded_members_removed": False},
        },
        step_outcomes={"machine-publication": "failure"},
    )
    assert "モデル統合: 未完了" in message
    assert "11件" not in message
    assert "現行は公開済み" not in message


def test_deferred_input_text_is_single_line_and_keeps_the_run_link():
    message = render_message(
        outcome="ok",
        asof="2026-10-25",
        failed_steps=[],
        notice={},
        url=RUN_URL,
        integration_report={
            "extractions": {
                "edinet\n{extra}": {
                    "deferred_inputs": ["x" * 4000],
                    "input_asof": "2026-10-23\n{date}",
                }
            }
        },
    )
    assert len(message) <= discord.MESSAGE_MAX_CHARS
    assert message.count("入力延期:") == 1
    assert "抽出状態未確認 / 理由未確認" in message
    assert "xxxx" not in message
    assert "edinet extra" in message
    assert "2026-10-23 date" in message
    assert message.endswith(f"Run: <{RUN_URL}>")


@pytest.mark.parametrize(
    ("valid", "expected", "suffix"),
    [
        (0, {}, ""),
        (0, {"missing": 2}, ""),
        (1, {"2026-12-10": 1, "missing": 1}, ""),
        (0, {"2026-12-10": 2}, " / 価格照合基準日: 2026-12-10"),
    ],
)
def test_price_observations_do_not_decide_the_discovery_population(valid, expected, suffix):
    notice = {
        "models_ready": True,
        "company_count": 2,
        "model_count": 10,
        "screening_summary": {"planned_stocks": 2},
        "screening_price_inputs": {
            "valid_count": valid,
            "universe_count": 2,
            "expected_price_dates": expected,
        },
    }
    lines = discord.render_generation(notice)
    assert lines[0] == "日本株のモデル生成: 2社 / 10件 / 探索母集団2社"
    assert lines[1] == f"日本株の価格観測: 適格{valid}/2社{suffix}"
    assert len(lines) == 2


@pytest.mark.parametrize(
    ("valid", "mismatched", "suffix"),
    [
        (3672, 16, " / 価格日不一致: 16社"),
        (3671, 16, " / 価格日不一致: 16社"),
        (3672, 17, ""),
        (3672, 0, ""),
        (3672, -1, ""),
        (3672, True, ""),
        (3672, 16.0, ""),
        (3672, "16", ""),
    ],
)
def test_price_notice_reports_known_date_mismatches_separately(valid, mismatched, suffix):
    notice = {
        "models_ready": True,
        "company_count": 3688,
        "model_count": 10000,
        "screening_summary": {"planned_stocks": 3688},
        "screening_price_inputs": {
            "valid_count": valid,
            "universe_count": 3688,
            "expected_price_dates": {"2026-12-15": 3688},
            "date_mismatch_count": mismatched,
        },
    }
    assert discord.render_generation(notice)[1] == (
        f"日本株の価格観測: 適格{valid}/3688社 / 価格照合基準日: 2026-12-15{suffix}"
    )


@pytest.mark.parametrize(("valid", "universe"), [(True, 2), (3, 2), (-1, 2), (0, "2")])
def test_invalid_price_diagnostics_are_not_reported_as_verified(valid, universe):
    notice = {
        "models_ready": True,
        "company_count": 2,
        "model_count": 10,
        "screening_summary": {"planned_stocks": 2},
        "screening_price_inputs": {"valid_count": valid, "universe_count": universe},
    }
    assert discord.render_generation(notice) == ["日本株のモデル生成: 2社 / 10件 / 探索母集団2社"]


def test_source_failure_notice_separates_acquisition_projection_and_extraction():
    report = {
        "handoffs": [
            {
                "failed": True,
                "entry": {"source": "synthetic"},
                "result": {
                    "acquisition_failures": [{"receipt_id": "one", "http_status": 403}],
                    "projection_failures": ["two"],
                    "extraction_failures": [],
                },
            },
            {
                "failed": True,
                "entry": {"source": "synthetic"},
                "result": {
                    "acquisition_failures": [{"receipt_id": "three", "http_status": 301}],
                    "projection_failures": [],
                    "extraction_failures": ["four"],
                },
            },
        ]
    }
    assert discord.render_source_failures(report) == [
        "要確認: synthetic / 取得失敗2件・投影失敗1件・意味抽出失敗1件 / 統合要確認"
    ]


@pytest.mark.parametrize("overflow", [False, True])
def test_daily_notice_keeps_every_failing_group_that_fits_and_the_deferred_input(
    tmp_path, monkeypatch, overflow
):
    economic = tmp_path / "economic.json"
    groups = ["boj", "cftc", "ecb_fx", "multpl", "nikkei_indexes", "boj"]
    handoffs = [
        {
            "failed": False,
            "entry": {"source": f"economic-{group}"},
            "result": {"acquisition_failures": [{"http_status": 403}]},
        }
        for group in groups
    ]
    if overflow:
        handoffs[0]["result"]["acquisition_issues"] = [
            f"series-{i}:history_recovery_required" for i in range(80)
        ]
    economic.write_text(json.dumps({"handoffs": handoffs}))
    market = tmp_path / "market.json"
    pending = {"status": "deferred_input", "deferred_inputs": ["latest_document_list_delayed"]}
    market.write_text(json.dumps({"extractions": {"edinet-metrics": pending}}))
    _, transport = _run_main(
        tmp_path,
        monkeypatch,
        "--batch-exit-code",
        "0",
        "--machine-publication-outcome",
        "success",
        "--economic-report-path",
        str(economic),
        "--integration-report-path",
        str(market),
        notice=_notice(tmp_path / "notice.json"),
    )
    message = _sent(transport)
    assert message.startswith("**[DEGRADED]")
    assert "[OK]" not in message
    assert "Machine・Lake公開 成功" in message
    assert "入力延期: edinet-metrics / 抽出保留 / 当日一覧なし" in message
    assert len(message) <= discord.MESSAGE_MAX_CHARS
    assert ("…" in message) is overflow
    assert message.endswith(f"Run: <{RUN_URL}>")
    if not overflow:
        assert message.count("要確認: economic-") == len(set(groups))
        for group in set(groups):
            assert (
                f"- 要確認: economic-{group} / 取得失敗{groups.count(group)}件"
                in message.splitlines()
            )


def test_non_http_acquisition_issue_is_not_lost_after_successful_raw_integration():
    report = {
        "handoffs": [
            {
                "failed": False,
                "entry": {"source": "synthetic"},
                "result": {
                    "acquisition_issues": ["document_redirect_cycle"],
                    "acquisition_failures": [],
                },
            }
        ]
    }
    assert discord.render_source_failures(report) == ["要確認: synthetic / document_redirect_cycle"]


def test_l1_success_and_fixed_date_survive_a_later_l2_failure(tmp_path, monkeypatch):
    economic = tmp_path / "economic.json"
    economic.write_text(json.dumps({"asof": "2026-11-05", "l1_published": True, "handoffs": []}))
    _, transport = _run_main(
        tmp_path,
        monkeypatch,
        "--economic-report-path",
        str(economic),
        "--economic-l1-outcome",
        "success",
        "--hydrate-outcome",
        "failure",
    )
    message = _sent(transport)
    assert "対象日: 2026-11-05" in message
    assert "経済L1: 正本を読戻し確認" in message
    assert "[FAILED]" in message
    assert "日本株のモデル生成: 3686社" not in message


@pytest.mark.parametrize(
    ("source", "codes", "projection", "notified"),
    [
        ("economic-spglobal_pmi", [403], [], False),
        ("economic-spglobal_pmi", [403, 500], [], True),
        ("economic-spglobal_pmi", [429], [], True),
        ("economic-spglobal_pmi", [None], [], True),
        ("economic-fred_csv", [403], [], True),
        ("economic-spglobal_pmi", [403], ["parse-failure"], True),
    ],
)
def test_daily_keeps_expected_pmi_refusal_notice_policy(source, codes, projection, notified):
    report = {
        "handoffs": [
            {
                "entry": {"source": source},
                "result": {
                    "acquisition_failures": [{"http_status": code} for code in codes],
                    "acquisition_issues": ["history_recovery_required"],
                    "projection_failures": projection,
                },
            }
        ]
    }
    before = json.dumps(report)
    assert bool(discord.render_source_failures(report)) is notified
    assert json.dumps(report) == before


@pytest.mark.parametrize("blocking_status", [403, 429, 500, None])
def test_daily_resolves_unattempted_pmi_siblings_to_the_actual_refusal(blocking_status):
    failures = [
        {"source_id": "first", "http_status": blocking_status},
        {"source_id": "sibling", "blocked_by_source_id": "first"},
    ]
    assert discord.is_expected_pmi_refusal("economic-spglobal_pmi", failures) is (
        blocking_status == 403
    )


@pytest.mark.parametrize(
    "failures",
    [
        [{"source_id": "sibling", "blocked_by_source_id": "missing"}],
        [{"source_id": "self", "blocked_by_source_id": "self", "http_status": 403}],
        [
            {"source_id": "first", "http_status": 403},
            {"source_id": "sibling", "blocked_by_source_id": "first", "http_status": 500},
        ],
        [{"source_id": "sibling", "blocked_by_source_id": []}],
    ],
)
def test_unresolved_or_contradictory_pmi_stop_is_not_quieted(failures):
    assert not discord.is_expected_pmi_refusal("economic-spglobal_pmi", failures)


@pytest.mark.parametrize("summary", [None, {}, {"planned_stocks": False}])
def test_unknown_discovery_population_does_not_fall_back_to_old_candidate_count(summary):
    assert discord.render_generation(
        {
            "models_ready": True,
            "company_count": 2,
            "model_count": 5,
            "candidate_count": 2,
            "screening_summary": summary,
            "selection_method": "opportunity-discovery-v4",
        }
    ) == ["日本株のモデル生成: 完了 / 件数未確認"]


def test_late_current_retention_does_not_report_a_new_machine_or_hide_failure():
    from baibai_jobs.observability.discord import OUTCOME_DEGRADED, render_message

    text = render_message(
        outcome=OUTCOME_DEGRADED,
        asof="2026-12-25",
        failed_steps=["source-check"],
        notice={
            "asof": "2026-12-25",
            "requested_asof": "2026-12-24",
            "models_ready": True,
            "retained_current": True,
        },
        url="https://example.test/run",
        step_outcomes={
            "machine-publication": "success",
            "source-seal": "success",
            "source-check": "failure",
            "portfolio-views": "success",
            "lease-release": "success",
        },
    )
    assert "対象日: 2026-12-25" in text
    assert "元の統合対象日: 2026-12-24" in text
    assert "Machine・Lake公開 現行保持" in text
    assert "source-check" in text
    assert "生成・公開を省略" in text
    assert "日本株のモデル生成: 完了" not in text

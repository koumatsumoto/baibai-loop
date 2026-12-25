"""Report daily-batch outcomes without exposing the Discord webhook.

Uses the system Python standard library; delivery failure does not change the batch outcome.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import date
from pathlib import Path

WEBHOOK_ENV_VAR = "DISCORD_WEBHOOK_URL"
DEFAULT_TIMEOUT_SECONDS = 10.0
PMI_SOURCE = "economic-spglobal_pmi"
MESSAGE_MAX_CHARS = 2000
_SCALAR_MAX_CHARS = 120

OUTCOME_OK = "ok"
OUTCOME_DEGRADED = "degraded"
OUTCOME_FAILED = "failed"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_LABELS = {
    OUTCOME_OK: "[OK]",
    OUTCOME_DEGRADED: "[DEGRADED]",
    OUTCOME_FAILED: "[FAILED]",
    OUTCOME_CANCELLED: "[CANCELLED]",
}
# Tracked workflow steps in execution order. Keep every unsuccessful step so an
# optional view failure cannot hide a later publication-lease release failure.
STEP_ORDER = (
    "validate-input",
    "setup",
    "setup-uv",
    "sync",
    "clock",
    "source-plan",
    "lease-acquire",
    "pull",
    "economic-l1",
    "market-plan",
    "hydrate",
    "source-integration",
    "edinet-metrics-acceptance",
    "listing-master",
    "machine-publication",
    "source-seal",
    "economic-check",
    "source-check",
    "portfolio-views",
    "lease-release",
)

_DISCORD_HOSTS = ("discord.com", "discordapp.com")
_WEBHOOK_PATH_PREFIX = "/api/webhooks/"
# Any C0 control, space, or DEL: a webhook secret pasted with stray whitespace
# would otherwise reach http.client and be quoted (token included) in its error.
_FORBIDDEN_URL_CHARS = re.compile(r"[\x00-\x20\x7f]")


class DeliveryError(RuntimeError):
    """Delivery failed; the message is sanitized (no URL, no response body)."""


Transport = Callable[[str, bytes, float], int]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the validated webhook cannot leave Discord."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


# Cloudflare in front of discord.com rejects urllib's default "Python-urllib/x.y"
# User-Agent with 403 (bot filtering), so the adapter identifies itself explicitly.
_REQUEST_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "baibai-loop-notify/1.0",
}


def _urllib_transport(url: str, body: bytes, timeout: float) -> int:
    request = urllib.request.Request(url, data=body, headers=_REQUEST_HEADERS, method="POST")
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(request, timeout=timeout) as response:  # nosec B310
        return int(response.status)


def sanitize_one_line(value: object, max_chars: int = _SCALAR_MAX_CHARS) -> str:
    """Bound text and remove newlines and format placeholders."""

    text = re.sub(r"\s+", " ", str(value)).strip()
    text = text.replace("{", "").replace("}", "")
    return text[:max_chars]


def prepare_webhook_url(raw_url: str) -> str:
    """Validate the Discord endpoint without including its token in errors."""

    url = raw_url.strip()
    if not url:
        raise DeliveryError("webhook URL is not configured")
    if _FORBIDDEN_URL_CHARS.search(url):
        raise DeliveryError("webhook URL contains a control character or space")
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        raise DeliveryError("webhook URL is malformed") from None
    if parsed.scheme != "https":
        raise DeliveryError("webhook URL must use https")
    if parsed.hostname not in _DISCORD_HOSTS:
        raise DeliveryError("webhook URL host is not a Discord endpoint")
    if not parsed.path.startswith(_WEBHOOK_PATH_PREFIX):
        raise DeliveryError("webhook URL path is not a Discord webhook")
    query = urllib.parse.urlencode(
        {**urllib.parse.parse_qs(parsed.query), "wait": "true"}, doseq=True
    )
    return urllib.parse.urlunparse(parsed._replace(query=query))


def executor_label(env: Mapping[str, str]) -> str:
    return "GitHub Actions" if env.get("GITHUB_ACTIONS") == "true" else "Local"


def run_url(env: Mapping[str, str]) -> str:
    server = env.get("GITHUB_SERVER_URL", "https://github.com")
    repository = env.get("GITHUB_REPOSITORY", "local/local")
    run_id = env.get("GITHUB_RUN_ID", "")
    if not run_id or not env.get("GITHUB_REPOSITORY"):
        return ""
    attempt = env.get("GITHUB_RUN_ATTEMPT", "1")
    return f"{server}/{repository}/actions/runs/{run_id}/attempts/{attempt}"


def load_notice(path: Path | None) -> dict[str, object]:
    """Read an optional notice; absence does not establish where the batch stopped."""

    if path is None:
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def derive_failed_steps(step_outcomes: Mapping[str, str]) -> list[str]:
    """Name every step requiring attention, including cancelled steps, in order."""

    return [
        step
        for step in STEP_ORDER
        if step_outcomes.get(step, "skipped") not in {"success", "skipped"}
    ]


def decide_outcome(
    *,
    batch_exit_code: str,
    failed_steps: list[str],
    cancelled: bool,
) -> str:
    """Map the observable workflow state to the one label the message carries."""

    if cancelled:
        return OUTCOME_CANCELLED
    if failed_steps == ["portfolio-views"] and batch_exit_code == "0":
        return OUTCOME_DEGRADED
    if failed_steps:
        return OUTCOME_FAILED
    if batch_exit_code == "0":
        return OUTCOME_OK
    return OUTCOME_FAILED


def _notice_date(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def render_generation(notice: Mapping[str, object]) -> list[str]:
    """Report only results from a confirmed joint Machine/Lake publication."""

    if notice.get("models_ready") is False:
        return ["モデル統合: 未完了"]
    if notice.get("models_ready") is not True:
        return []
    if notice.get("retained_current") is True:
        return ["モデル統合: 現行と同一の固定入力を確認したため生成・公開を省略"]
    # This is the already-frozen Runs result, not the sibling acquisition job's outcome.
    us_status = notice.get("us_technical_publication")
    us_adoption = (
        {
            "published": "この世代で更新",
            "retained": "前回分を保持（更新なし）",
            "absent": "この世代には未採用",
        }.get(us_status)
        if isinstance(us_status, str)
        else None
    )
    if us_adoption is not None and us_status != "absent":
        publications = notice.get("screening_publications")
        header = publications.get("US") if isinstance(publications, Mapping) else None
        day = _notice_date(header.get("model_as_of")) if isinstance(header, Mapping) else None
        if day:
            us_adoption += f" / 価格立会日: {day}"
    us_lines = [] if us_adoption is None else [f"米国株選抜（Runs）: {us_adoption}"]
    summary = notice.get("screening_summary")
    pool = summary.get("planned_stocks") if isinstance(summary, dict) else None
    counts = (notice.get("company_count"), notice.get("model_count"), pool)
    if any(type(value) is not int or value < 0 for value in counts):
        return ["日本株のモデル生成: 完了 / 件数未確認", *us_lines]
    companies, models, pool = counts
    basis = summary.get("universe_basis") if isinstance(summary, dict) else None
    if basis == "market_context_only":
        return [f"日本株のモデル生成: {models}件（市場環境のみ。個別株は未評価）", *us_lines]
    scope = "（財務と終値を確認できた企業のみ）" if basis == "priced_company_financials" else ""
    lines = [f"日本株のモデル生成: {companies}社 / {models}件 / 探索母集団{pool}社{scope}"]
    coverage = notice.get("screening_price_inputs")
    if isinstance(coverage, dict):
        valid, universe = coverage.get("valid_count"), coverage.get("universe_count")
        if type(valid) is int and type(universe) is int and 0 <= valid <= universe:
            price_line = f"日本株の価格観測: 適格{valid}/{universe}社"
            # 照合基準日はモデル対象日とも、個別銘柄の終値を取得できた日とも限らない。
            expected = coverage.get("expected_price_dates")
            if isinstance(expected, dict) and len(expected) == 1:
                session, count = next(iter(expected.items()))
                day = _notice_date(session)
                if day and type(count) is int and count == universe:
                    price_line += f" / 価格照合基準日: {day}"
            mismatched = coverage.get("date_mismatch_count")
            if type(mismatched) is int and 0 < mismatched <= universe - valid:
                price_line += f" / 価格日不一致: {mismatched}社"
            lines.append(price_line)
    return [*lines, *us_lines]


_EXTRACTION_LABELS = {
    "deferred_input": "抽出保留",
    "partial": "一部処理",
    "completed": "抽出完了",
    "unchanged": "変更なし",
    "failed": "抽出失敗",
}


def _deferred_reasons(pending: object, missing: object) -> str:
    if not isinstance(pending, list):
        return "理由未確認"
    count = f"{missing}件" if type(missing) is int and missing > 0 else ""
    labels = {
        "document_list_unavailable": "保存一覧なし",
        "document_window_incomplete": "一覧の対象期間に欠落",
        "document_list_behind_saved_snapshot": "一覧が保存指標より古い",
        "no_selected_filings": "対象書類なし",
        "csv_archives_unavailable": f"CSV原本不足{count}",
        "xbrl_archives_unavailable": f"XBRL原本不足{count}",
        "latest_document_list_delayed": "当日一覧なし",
        "current_document_list_unavailable": "当日一覧未提供",
    }
    return "・".join(labels.get(str(reason), "理由未確認") for reason in pending)[:180]


def render_deferred_inputs(report: Mapping[str, object]) -> list[str]:
    extractions = report.get("extractions")
    if not isinstance(extractions, Mapping):
        return []
    lines = []
    for source, result in extractions.items():
        if not isinstance(result, Mapping) or not result.get("deferred_inputs"):
            continue
        # 同じ原本不足でも、抽出できた分があるのか、失敗したのかは処理結果で決まる。
        status = _EXTRACTION_LABELS.get(str(result.get("status")), "抽出状態未確認")
        reasons = _deferred_reasons(result["deferred_inputs"], result.get("missing_archive_count"))
        input_date = sanitize_one_line(result.get("input_asof") or "未取得")
        line = (
            f"入力延期: {sanitize_one_line(source)} / {status} / {reasons}"
            f" / 保存一覧日={input_date}"
        )
        if "snapshot_asof" in result:
            line += f" / 保存指標の基準日={_notice_date(result['snapshot_asof']) or '未確認'}"
        lines.append(line)
    return lines


def is_expected_pmi_refusal(source: str, failures: object) -> bool:
    """Keep the existing notice policy without counting stopped siblings as HTTP replies."""
    if source != PMI_SOURCE or not isinstance(failures, list) or not failures:
        return False
    refusals = {
        row["source_id"]
        for row in failures
        if isinstance(row, dict)
        and isinstance(row.get("source_id"), str)
        and row.get("blocked_by_source_id") is None
        and row.get("http_status") == 403
    }
    return all(
        isinstance(row, dict)
        and (
            row.get("http_status") == 403
            if row.get("blocked_by_source_id") is None
            else isinstance(row["blocked_by_source_id"], str)
            and row["blocked_by_source_id"] in refusals
            and "http_status" not in row
        )
        for row in failures
    )


def render_source_failures(report: Mapping[str, object]) -> list[str]:
    """受領・native投影・意味抽出の故障箇所を分け、原文やURLは通知へ出さない。"""
    grouped: dict[str, Counter[str]] = {}
    issues: dict[str, set[str]] = {}
    handoffs = report.get("handoffs")
    for item in handoffs if isinstance(handoffs, list) else []:
        if not isinstance(item, dict):
            continue
        entry, result = item.get("entry"), item.get("result")
        if not isinstance(entry, dict) or not isinstance(result, dict):
            continue
        source = sanitize_one_line(entry.get("source", "不明"))
        counts = grouped.setdefault(source, Counter())
        if item.get("failed"):
            issues.setdefault(source, set()).add("統合要確認")
        acquisition_failures = result.get("acquisition_failures")
        expected_unavailable = is_expected_pmi_refusal(source, acquisition_failures)
        codes = result.get("acquisition_issues")
        if isinstance(codes, list) and not expected_unavailable:
            issues.setdefault(source, set()).update(sanitize_one_line(code) for code in codes)
        if isinstance(acquisition_failures, list) and not expected_unavailable:
            for row in acquisition_failures:
                blocked = (
                    isinstance(row, dict)
                    and isinstance(row.get("blocked_by_source_id"), str)
                    and "http_status" not in row
                )
                counts["unattempted" if blocked else "acquisition"] += 1
        for field in ("projection_failures", "extraction_failures"):
            failures = result.get(field)
            if isinstance(failures, list):
                counts[field] += len(failures)
    labels = {
        "acquisition": "取得失敗",
        "unattempted": "未試行",
        "projection_failures": "投影失敗",
        "extraction_failures": "意味抽出失敗",
    }
    lines = []
    for source, counts in sorted(grouped.items()):
        summary = "・".join(
            f"{label}{counts[key]}件" for key, label in labels.items() if counts[key]
        )
        reasons = ",".join(sorted(issues.get(source, ())))
        if summary or reasons:
            lines.append(" / ".join(filter(None, (f"要確認: {source}", summary, reasons))))
    return lines


def render_run_notice(
    *,
    label: str,
    batch: str,
    asof: str,
    details: list[str],
    url: str,
) -> str:
    """Use one compact layout and keep the Run link when details need trimming."""

    header = (
        f"**{label} {sanitize_one_line(batch)}**\n"
        f"対象日: {sanitize_one_line(asof) or '未確定'}\n"
        f"Executor: {executor_label(os.environ)}"
    )
    footer = f"\n\nRun: <{url}>" if url else "\n\nRun: なし"
    body = "\n\n" + "\n".join(f"- {line}" for line in details) if details else ""
    budget = max(0, MESSAGE_MAX_CHARS - len(header) - len(footer))
    if len(body) > budget:
        body = body[: max(0, budget - 1)].rstrip() + "…"
    return header + body + footer


def step_label(value: str) -> str:
    return {
        "success": "成功",
        "failure": "失敗",
        "cancelled": "取消",
        "skipped": "未実行",
    }.get(value, "未確認")


def render_message(
    *,
    outcome: str,
    asof: str,
    failed_steps: list[str],
    notice: Mapping[str, object],
    url: str,
    integration_report: Mapping[str, object] | None = None,
    step_outcomes: Mapping[str, str] | None = None,
    jp_daily_bars_incomplete: bool = False,
) -> str:
    """Separate workflow outcome, publication steps and generated-model counts."""

    details = []
    requested = _notice_date(notice.get("requested_asof"))
    if requested and requested != asof:
        details.append(f"元の統合対象日: {requested}（現在の基準日を優先）")
    if failed_steps:
        details.append(
            "要確認工程: " + " / ".join(sanitize_one_line(step) for step in failed_steps)
        )
    if step_outcomes is not None:
        details.append(
            "工程結果: "
            + " / ".join(
                f"{name} "
                + (
                    "現行保持"
                    if step == "machine-publication"
                    and notice.get("retained_current") is True
                    and step_outcomes.get(step) == "success"
                    else step_label(step_outcomes.get(step, "unknown"))
                )
                for step, name in (
                    ("machine-publication", "Machine・Lake公開"),
                    ("portfolio-views", "保有・運用画面更新"),
                )
            )
        )
        if (
            outcome == OUTCOME_DEGRADED
            and step_outcomes.get("portfolio-views") == "failure"
            and all(
                step_outcomes.get(step) == "success"
                for step in ("machine-publication", "source-seal", "lease-release")
            )
        ):
            details.append(
                "保有・運用画面だけを復旧するには、原因を解消後、最新の main で "
                "cloud-materialize.yml を新規実行。"
                "この表示更新に日次の再実行・App の再送は不要です。"
            )
    # Generation and old-file cleanup both describe the same publication.
    publication = (step_outcomes or {}).get("machine-publication")
    if publication in {"failure", "cancelled"} or (
        outcome == OUTCOME_CANCELLED and publication != "success"
    ):
        notice = {"models_ready": False}
    if outcome != OUTCOME_CANCELLED:
        details.extend(render_generation(notice))
        if jp_daily_bars_incomplete:
            details.append("公開受入: incomplete_coverage / jquants.daily_bars")
    if (integration_report or {}).get("economic_l1_published") is True:
        details.append("経済L1: 正本を読戻し確認（新規受領の有無とは別）")
    source_failures = render_source_failures(integration_report or {})
    machine = notice.get("machine")
    retirement_failed = (
        notice.get("models_ready") is True
        and isinstance(machine, dict)
        and machine.get("superseded_members_removed") is False
    )
    economic_deferred = (integration_report or {}).get("economic_inputs_publication_deferred")
    if isinstance(economic_deferred, Mapping) and economic_deferred:
        group = sanitize_one_line(economic_deferred.get("unconfirmed_group", ""))
        reason = sanitize_one_line(economic_deferred.get("reason", ""))
        remaining = economic_deferred.get("not_attempted")
        suffix = (
            f" / 後続{len(remaining)}グループ未試行"
            if isinstance(remaining, list) and remaining
            else ""
        )
        details.append(f"次回の経済取得入力: 発行未確認 / {group} / {reason}{suffix}")
        if outcome == OUTCOME_OK:
            outcome = OUTCOME_DEGRADED
    pending = (integration_report or {}).get("economic_inputs_retirement_pending")
    blocked = (
        sum(state == "advance_blocked" for state in pending.values())
        if isinstance(pending, Mapping)
        else 0
    )
    if blocked:
        details.append(f"次回の経済取得入力: {blocked}グループの切替を保留（前回分を維持）")
    if outcome == OUTCOME_OK and (source_failures or retirement_failed or blocked):
        outcome = OUTCOME_DEGRADED
    if retirement_failed:
        details.append("旧Machine転送ファイル: 削除未完了（現行は公開済み）")
    # 再取得先が多い日も延期理由を残し、省略はRunリンク付きの通知全体で行う。
    details.extend(render_deferred_inputs(integration_report or {}))
    details.extend(source_failures)
    return render_run_notice(
        label=OUTCOME_LABELS[outcome],
        batch="共通統合（cloud-daily-batch）",
        asof=asof,
        details=details,
        url=url,
    )


def deliver(
    raw_url: str,
    message: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: Transport = _urllib_transport,
) -> str | None:
    """POST the message once; return None when delivered, else a sanitized reason."""

    try:
        url = prepare_webhook_url(raw_url)
    except DeliveryError as exc:
        return str(exc)
    body = json.dumps(
        {"content": message, "allowed_mentions": {"parse": []}}, ensure_ascii=False
    ).encode("utf-8")
    try:
        status = transport(url, body, timeout)
    except urllib.error.HTTPError as exc:
        # The HTTP status code is a safe scalar and the one fact that separates a
        # revoked webhook (401/404) from rate limiting (429); nothing else from
        # the response crosses the redaction boundary.
        return f"delivery failed: http {exc.code}"
    except Exception as exc:
        # Deliberately broad: only the exception's *type name* is ever reported, so
        # widening costs no information and closes the redaction boundary. An
        # allowlist of exception types would be fail-open here — anything not
        # listed escapes as a traceback carrying the URL (and its token).
        return f"delivery failed: {type(exc).__name__}"
    if 200 <= status < 300:
        return None
    return f"delivery failed: http {status}"


def combined_integration_report(
    market: dict[str, object], economic: dict[str, object]
) -> dict[str, object]:
    handoffs = []
    for report in (economic, market):
        entries = report.get("handoffs")
        if isinstance(entries, list):
            handoffs.extend(entries)
    return {
        **market,
        "handoffs": handoffs,
        "economic_l1_published": economic.get("l1_published"),
        "economic_inputs_publication_deferred": economic.get("inputs_publication_deferred"),
        "economic_inputs_retirement_pending": economic.get("inputs_retirement_pending"),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="notify_discord",
        description="notify Discord #batch-runs once about the terminal state of a run",
    )
    parser.add_argument("--notice-path", type=Path, default=None)
    parser.add_argument("--integration-report-path", type=Path, default=None)
    parser.add_argument("--economic-report-path", type=Path, default=None)
    parser.add_argument("--batch-exit-code", type=str, default="")
    for step in STEP_ORDER:
        parser.add_argument(f"--{step}-outcome", type=str, default="skipped")
    parser.add_argument("--cancelled", type=str, default="false")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    return parser


def main(argv: list[str] | None = None, *, transport: Transport = _urllib_transport) -> int:
    args = build_parser().parse_args(argv)
    env = os.environ
    notice = load_notice(args.notice_path)
    market_report = load_notice(args.integration_report_path)
    economic_report = load_notice(args.economic_report_path)
    step_outcomes = {
        step: getattr(args, f"{step.replace('-', '_')}_outcome") for step in STEP_ORDER
    }
    failed_steps = derive_failed_steps(step_outcomes)
    if not failed_steps:
        if args.batch_exit_code == "":
            # The batch was never reached and no tracked step failed: an untracked
            # one (such as checkout) did.
            failed_steps = ["pre-batch"]
        elif args.batch_exit_code != "0":
            failed_steps = [sanitize_one_line(notice.get("failed_stage") or "batch")]
    outcome = decide_outcome(
        batch_exit_code=args.batch_exit_code,
        failed_steps=failed_steps,
        cancelled=args.cancelled == "true",
    )
    acceptance = notice.get("release_acceptance")
    message = render_message(
        outcome=outcome,
        asof=sanitize_one_line(
            notice.get("asof") or economic_report.get("asof") or market_report.get("asof") or ""
        ),
        failed_steps=failed_steps,
        notice=notice if args.batch_exit_code == "0" or not notice else {"models_ready": False},
        url=run_url(env),
        integration_report=combined_integration_report(market_report, economic_report),
        step_outcomes=step_outcomes,
        # Pass one recognized failure independently of the suppressed notice.
        jp_daily_bars_incomplete=(
            args.batch_exit_code == "1"
            and step_outcomes["machine-publication"] == "failure"
            and notice.get("models_ready") is False
            and notice.get("failed_stage") == "model-integration"
            and isinstance(acceptance, dict)
            and acceptance.get("reason") == "incomplete_coverage"
            and acceptance.get("dataset") == "jquants.daily_bars"
        ),
    )
    print(message, flush=True)
    failure = deliver(
        env.get(WEBHOOK_ENV_VAR, ""), message, timeout=args.timeout, transport=transport
    )
    if failure is not None:
        print(f"error: discord notification failed: {failure}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

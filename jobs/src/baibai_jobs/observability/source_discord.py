"""Source acquisition/receipt notice; canonical and serving integration are separate."""

from __future__ import annotations

import json
import os
import sys

from .discord import (
    DEFAULT_TIMEOUT_SECONDS,
    PMI_SOURCE,
    deliver,
    render_run_notice,
    run_url,
    sanitize_one_line,
    step_label,
)


def _external_receipt(source: str, raw: str) -> list[str]:
    try:
        receipt = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(receipt, dict) or source != f"external-{receipt.get('source')}":
        return []
    status = receipt.get("status")
    if status == "already_published":
        return ["同じ取得分の統合: 確定済み"]
    if status == "already_partially_published":
        return ["同じ取得分の統合: 部分確定済み"]
    counts = receipt.get("state_counts")
    if status != "ready_for_integration" or not isinstance(counts, dict):
        return []
    labels = {
        "success": "取得成功",
        "normal_null": "正常欠測",
        "failure": "取得失敗",
        "unattempted": "未試行",
    }
    if not all(type(counts.get(key)) is int and counts[key] >= 0 for key in labels):
        return []
    summary = "・".join(f"{label}{counts[key]}件" for key, label in labels.items())
    return [f"統合用に保存済み（{summary}）"]


def main() -> int:
    source = sanitize_one_line(os.environ.get("SOURCE_GROUP", "unknown"))
    asof = sanitize_one_line(os.environ.get("ASOF", "unknown"))
    acquired = os.environ.get("ACQUIRE_RESULT", "unknown")
    staged = os.environ.get("STAGE_RESULT", "unknown")
    stage_complete = staged in {"success", "native"}
    expected_unavailable = (
        source == PMI_SOURCE
        and os.environ.get("EXPECTED_UNAVAILABLE") == "true"
        and acquired == "failure"
        and staged == "success"
    )
    if expected_unavailable:
        label = "[UNAVAILABLE]"
    elif "failure" in {acquired, staged}:
        label = "[FAILED]"
    elif "cancelled" in {acquired, staged}:
        label = "[CANCELLED]"
    elif acquired == "success" and stage_complete:
        label = "[OK]"
    else:
        label = "[SKIPPED]" if acquired == "skipped" else "[UNKNOWN]"
    stage_label = "対象外（native L1を直接処理）" if staged == "native" else step_label(staged)
    receipt = os.environ.get("EXTERNAL_RECEIPT")
    message = render_run_notice(
        label=label,
        batch=f"情報取得（{source}）",
        asof=asof if asof != "unknown" else "",
        details=[
            f"取得ジョブ: {step_label(acquired)} / private受領: {stage_label}",
            *(_external_receipt(source, receipt) if staged == "success" and receipt else []),
            *(
                ["既知のPMI HTTP 403。取得不達を保持し、繰返し通知のみ省略"]
                if expected_unavailable
                else []
            ),
            "この通知は情報源の取得・受領結果です。L2候補の生成や割安評価の公開を示しません。",
        ],
        url=run_url(os.environ),
    )
    print(message, flush=True)
    if not expected_unavailable and (
        acquired in {"failure", "cancelled"}
        or staged in {"failure", "cancelled"}
        or (acquired == "success" and not stage_complete)
    ):
        failure = deliver(
            os.environ.get("DISCORD_WEBHOOK_URL", ""), message, timeout=DEFAULT_TIMEOUT_SECONDS
        )
        if failure is not None:
            print(f"source notification failed: {failure}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

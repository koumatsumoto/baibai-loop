"""Reduce private history CLI results to aggregates safe for public Actions logs."""

from __future__ import annotations

import json
import sys
from datetime import date
from typing import Final

_MAX_REPORT_BYTES: Final = 16_384
_ERRORS = frozenset(
    [
        "ValueError",
        "ValidationError",
        "OSError",
        "TimeoutError",
        "AcquisitionDeadlineExceeded",
        "AlpacaTransportReadError",
        "LakePublishError",
        "LakeCASConflict",
        "R2Error",
        "R2OperationStopped",
    ]
)
_CHECKPOINT_WRITES = frozenset({"checkpoint_create", "checkpoint_readback", "checkpoint_reconcile"})
_STATUSLESS_R2_KINDS = frozenset({"transport_uncertain", "unclassified"})
_LABELS = {
    "storage_failure_kind": _STATUSLESS_R2_KINDS,
    "checkpoint_failure_kind": _STATUSLESS_R2_KINDS,
    "status": frozenset(
        [
            "saved",
            "already_saved",
            "assets_unavailable",
            "calendar_unavailable",
            "session_not_closed",
            "capture_incomplete",
            "no_priced_observations",
            "budget_exhausted",
            "failed",
        ]
    ),
    "reason": frozenset(
        [
            "http_status",
            "no_receipt",
            "transport_error",
            "invalid_envelope",
            "receipt_time_order",
            "scope_mismatch",
            "invalid_cursor",
            "pagination_cycle",
            "page_limit",
            "unsupported_window",
            "unverified_response",
            "invalid_calendar",
            "through_not_closed_at_run_start",
            "through_ny_day_not_completed",
            "empty_month",
            "shard_limit_exceeded",
            "verified_no_usable_prices",
        ]
    ),
    "checkpoint_storage_stage": _CHECKPOINT_WRITES,
    "storage_stage": _CHECKPOINT_WRITES
    | frozenset(
        [
            "shard_probe",
            "shard_create",
            "shard_readback",
            "shard_reconcile",
            "shard_verify_head",
            "checkpoint_probe",
            "manifest_probe",
            "manifest_create",
            "manifest_readback",
            "manifest_reconcile",
        ]
    ),
    "error_type": _ERRORS,
    "checkpoint_error_type": _ERRORS,
    "scope": frozenset({"current_alpaca_roster"}),
    "adjustment": frozenset({"split"}),
}
_COUNTS = [
    "year",
    "pages",
    "eligible_symbols",
    "sessions",
    "shards_planned",
    "dense_page_estimate",
    "source_requests",
    "shards_verified",
    "shards_verified_by_head",
    "shards_saved_this_run",
    "pages_verified",
    "expected",
    "priced",
    "zero_volume",
    "missing",
    "unverified",
]

type _PublicValue = str | int | bool | None


def _is_iso_date(value: str) -> bool:
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _safe_summary(result: object) -> dict[str, _PublicValue] | None:
    """Copy known scalar values, never private records, even under a familiar field name."""
    if not isinstance(result, dict):
        return None
    public: dict[str, _PublicValue] = {
        key: label
        for key, allowed in _LABELS.items()
        if isinstance(label := result.get(key), str) and label in allowed
    }
    if "status" not in public:
        return None
    for key in _COUNTS:
        count = result.get(key)
        if type(count) is int and count >= 0:
            public[key] = count
        elif key in ("expected", "unverified") and key in result and count is None:
            public[key] = None
    for key in ("first_session", "last_session", "through"):
        day = result.get(key)
        if isinstance(day, str) and _is_iso_date(day):
            public[key] = day
        elif key == "through" and key in result and day is None:
            public[key] = None
    for key in ("historical_listing_identity_verified", "historical_availability_proven"):
        flag = result.get(key)
        if type(flag) is bool:
            public[key] = flag
    for key in ("http_status", "checkpoint_http_status"):
        http_status = result.get(key)
        if type(http_status) is int and 100 <= http_status <= 599:
            public[key] = http_status
    coverage = result.get("coverage")
    if isinstance(coverage, dict):
        counts = []
        for observation in coverage.values():
            count = observation.get("count") if isinstance(observation, dict) else None
            if type(count) is not int or count < 0:
                break
            counts.append(count)
        else:
            public.update(symbols_observed=len(counts), observations=sum(counts))
    return public


def main() -> int:
    stream = sys.stdin.buffer
    raw = stream.read(_MAX_REPORT_BYTES + 1)
    if len(raw) > _MAX_REPORT_BYTES:
        # Drain unexpected output without keeping it in memory or stopping the writer.
        while stream.read(_MAX_REPORT_BYTES):
            pass
        public = None
    else:
        try:
            public = _safe_summary(json.loads(raw))
        except (ValueError, RecursionError):
            public = None
    print(json.dumps(public if public is not None else {"status": "failed"}))
    return int(public is None)


if __name__ == "__main__":
    raise SystemExit(main())

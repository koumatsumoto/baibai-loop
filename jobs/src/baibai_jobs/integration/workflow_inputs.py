"""Validate privileged workflow dispatch inputs before credentials are exposed."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date


class WorkflowInputError(ValueError):
    """A dispatch input does not satisfy the workflow contract."""


def _validate_optional_date(value: str, *, label: str) -> None:
    if not value:
        return
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise WorkflowInputError(f"{label} must use YYYY-MM-DD") from exc
    if parsed.isoformat() != value:
        raise WorkflowInputError(f"{label} must use YYYY-MM-DD")


def daily_acceptance_date(raw: str) -> str:
    """Use the already validated comparison date; normal dispatch has no date."""
    if not raw:
        return ""
    from baibai_jobs.integration.edinet_metric_acceptance import decode_acceptance

    try:
        return str(decode_acceptance(raw)["as_of"])
    except (ValueError, TypeError) as exc:
        raise WorkflowInputError("EDINET metric acceptance input is invalid") from exc


def validate_jpx_regulation_transition(raw: str, *, edinet_acceptance: str = "") -> None:
    """One-time transition is an explicit exact predecessor manifest commitment."""
    if raw and (not re.fullmatch(r"[0-9a-f]{64}", raw) or edinet_acceptance):
        raise WorkflowInputError("JPX regulation transition requires one predecessor SHA-256")


def daily_effective_date(requested: str, manual: str, pulled: str) -> str:
    """Use the verified current paired model date, not a Lake data watermark."""
    try:
        value = json.loads(pulled)["model_as_of"]
        if not isinstance(value, str):
            raise ValueError
        _validate_optional_date(requested, label="requested")
        _validate_optional_date(value, label="current")
        if not requested or not value or manual not in {"", requested}:
            raise ValueError
    except (TypeError, KeyError, ValueError) as exc:
        raise WorkflowInputError("invalid current paired model date") from exc
    if manual and requested < value:
        raise WorkflowInputError("Explicit EDINET acceptance predates current Models")
    return max(requested, value)


def validate_watchdog_input(*, check_date: str) -> None:
    """Validate the optional date whose scheduled watchdog window to evaluate."""
    _validate_optional_date(check_date, label="check_date")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    daily = subparsers.add_parser("daily")
    daily.add_argument("--edinet-metrics-acceptance", default="")
    daily.add_argument("--jpx-regulation-transition", default="")

    effective = subparsers.add_parser("daily-effective")
    effective.add_argument("--requested-asof", required=True)
    effective.add_argument("--manual-asof", default="")

    watchdog = subparsers.add_parser("watchdog")
    watchdog.add_argument("--check-date", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "daily":
            validate_jpx_regulation_transition(
                args.jpx_regulation_transition,
                edinet_acceptance=args.edinet_metrics_acceptance,
            )
            print(daily_acceptance_date(args.edinet_metrics_acceptance))
        elif args.command == "daily-effective":
            print(daily_effective_date(args.requested_asof, args.manual_asof, sys.stdin.read()))
        else:
            validate_watchdog_input(check_date=args.check_date)
    except WorkflowInputError as exc:
        print(f"invalid workflow input: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

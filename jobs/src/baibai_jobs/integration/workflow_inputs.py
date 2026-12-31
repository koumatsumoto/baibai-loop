"""Validate privileged workflow dispatch inputs before credentials are exposed."""

from __future__ import annotations

import argparse
import json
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


def daily_acceptance_date(raw: str, *, required_revision: str | None = None) -> str:
    """Use the already validated comparison date; normal dispatch has no date."""
    if not raw:
        if required_revision is not None:
            raise WorkflowInputError("EDINET cutover acceptance is required")
        return ""
    from baibai_jobs.integration.edinet_metric_acceptance import decode_acceptance

    try:
        expected = decode_acceptance(raw)
        if required_revision is not None and expected["extractor_revision"] != required_revision:
            raise ValueError("cutover revision differs")
        return str(expected["as_of"])
    except (ValueError, TypeError) as exc:
        raise WorkflowInputError("EDINET metric acceptance input is invalid") from exc


def daily_effective_date(
    requested: str,
    manual: str,
    pulled: str,
    *,
    required_incumbent: tuple[str, str] | None = None,
) -> str:
    """Use the verified current paired model date, not a Lake data watermark."""
    try:
        pair = json.loads(pulled)
        value = pair["model_as_of"]
        if not isinstance(value, str):
            raise ValueError
        _validate_optional_date(requested, label="requested")
        _validate_optional_date(value, label="current")
        if not requested or not value or manual not in {"", requested}:
            raise ValueError
    except (TypeError, KeyError, ValueError) as exc:
        raise WorkflowInputError("invalid current paired model date") from exc
    if required_incumbent is not None and (
        (pair.get("release_id"), pair.get("release_manifest_sha256")) != required_incumbent
        or value != manual
    ):
        raise WorkflowInputError("EDINET cutover incumbent differs from the reviewed pair")
    if manual:
        from baibai_jobs.integration.edinet_metric_acceptance import validate_acceptance_asof

        try:
            validate_acceptance_asof(date.fromisoformat(manual))
        except ValueError as exc:
            raise WorkflowInputError(str(exc)) from exc
        if requested < value:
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
    # Temporary one-use v43 workflow; remove with the cutover route.
    daily.add_argument("--require-edinet-revision")

    effective = subparsers.add_parser("daily-effective")
    effective.add_argument("--requested-asof", required=True)
    effective.add_argument("--manual-asof", default="")
    effective.add_argument("--require-incumbent", nargs=2, metavar=("RELEASE", "MANIFEST_SHA256"))

    watchdog = subparsers.add_parser("watchdog")
    watchdog.add_argument("--check-date", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "daily":
            print(
                daily_acceptance_date(
                    args.edinet_metrics_acceptance, required_revision=args.require_edinet_revision
                )
            )
        elif args.command == "daily-effective":
            print(
                daily_effective_date(
                    args.requested_asof,
                    args.manual_asof,
                    sys.stdin.read(),
                    required_incumbent=(
                        (args.require_incumbent[0], args.require_incumbent[1])
                        if args.require_incumbent is not None
                        else None
                    ),
                )
            )
        else:
            validate_watchdog_input(check_date=args.check_date)
    except WorkflowInputError as exc:
        print(f"invalid workflow input: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

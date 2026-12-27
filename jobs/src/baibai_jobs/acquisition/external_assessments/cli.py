"""Limited private acquisition; ordinary adoption is through the ready owner."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from baibai_engine.data_collection.receipts.public_pages.models import EquityWebSourceResponse
from baibai_jobs.acquisition.external_assessments.collection import SOURCES


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs external-assessment")
    commands = parser.add_subparsers(dest="command", required=True)
    add_acquisition_commands(commands)
    return parser


def add_acquisition_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    acquisition = commands.add_parser(
        "collect", help="collect a bounded set into a private local source capture"
    )
    acquisition.add_argument("--output", type=Path, required=True)
    acquisition.add_argument("--tickers", nargs="+")
    acquisition.add_argument("--source", choices=SOURCES, action="append")
    acquisition.add_argument("--request-budget", type=int, default=9)
    acquisition.add_argument("--time-limit-seconds", type=float, default=60)
    acquisition.add_argument("--request-timeout-seconds", type=float, default=10)


def main(argv: list[str] | None = None, /) -> int:
    args = build_parser().parse_args(argv)
    from baibai_engine.data_collection.receipts.public_pages.capture import (
        EquityWebCapture,
        save_capture,
    )
    from baibai_jobs.acquisition.external_assessments.collection import (
        DEFAULT_TICKERS,
        collect,
    )

    try:
        try:
            args.output.lstat()
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError
        received: list[EquityWebSourceResponse] = []
        result = collect(
            args.tickers or DEFAULT_TICKERS,
            sources=args.source or SOURCES,
            request_budget=args.request_budget,
            time_limit_seconds=args.time_limit_seconds,
            request_timeout_seconds=args.request_timeout_seconds,
            on_received_html=received.append,
        )
        selected = tuple(
            outcome.attempt_id
            for outcome in result.outcomes
            if outcome.status == "observed" and outcome.attempt_id is not None
        )
        save_capture(args.output, EquityWebCapture(tuple(received), selected))
        print(json.dumps({"status": "captured", **result.summary()}, sort_keys=True))
        return (
            0
            if result.stop_reason is None
            and all(item.status == "observed" for item in result.outcomes)
            else 1
        )
    except FileExistsError:
        print(
            json.dumps({"status": "failed", "category": "staging_destination_exists"}),
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError):
        # Exception messages can contain provider data, paths or input values.
        print(
            json.dumps({"status": "failed", "category": "invalid_input_or_storage"}),
            file=sys.stderr,
        )
        return 1

"""Explicit maintenance of retained TradingView receipts; no provider connection."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from baibai_jobs.maintenance.tradingview_capture import retain_capture
from baibai_jobs.observability.tradingview import failure_line


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs tradingview-source")
    sub = parser.add_subparsers(dest="command", required=True)
    receive = sub.add_parser("receive", help="retain one explicitly captured native MCP result")
    receive.add_argument("--sqlite", type=Path, required=True)
    receive.add_argument("--capture", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None, /) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = retain_capture(args.sqlite, args.capture)
    except Exception as exc:
        # OAuth / HTTP exceptions may embed credential-bearing responses. Never
        # print their body, exception chain, environment, or serialized state.
        print(
            failure_line(exc),
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

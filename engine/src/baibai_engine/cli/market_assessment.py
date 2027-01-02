"""AIが作成した市場全体の評価を発行し、保存履歴・時点別入力として読み出すCLI。"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

from baibai_engine.investment_judgment.draft_files import parse_authored_yaml
from baibai_engine.investment_judgment.market_assessment.models import MarketContextAssessment
from baibai_engine.investment_judgment.market_assessment.query import (
    assessment_by_id,
    assessment_history,
    latest_assessment,
)
from baibai_engine.investment_judgment.market_assessment.service import AssessmentService
from baibai_engine.primitives.time import JST


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-engine investment-judgment market-context")
    parser.add_argument("--db", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    publish = commands.add_parser("publish", help="check or publish one explicit assessment")
    publish.add_argument("draft", type=Path)
    publish.add_argument("--expected-head")
    publish.add_argument("--check", action="store_true")
    commands.add_parser("head", help="read the immutable publication head for CAS")
    show = commands.add_parser("show", help="read an exact historical publication")
    show.add_argument("--context-id", required=True)
    commands.add_parser(
        "history", help="read all saved publication bodies without new-writer validation"
    )
    latest = commands.add_parser("latest", help="select an eligible analytical input")
    latest.add_argument("--asof", type=date.fromisoformat, required=True)
    latest.add_argument("--known-at", type=datetime.fromisoformat)
    world = commands.add_parser("world-input", help="verify one fixed world observation input")
    world.add_argument("--view", type=Path, required=True)
    world.add_argument("--receipt", type=Path, required=True)
    world.add_argument("--asof", type=date.fromisoformat, required=True)
    world.add_argument("--known-at", type=datetime.fromisoformat, required=True)
    world.add_argument(
        "--macro", action="append", nargs=3, default=[], metavar=("AREA", "METRIC", "START")
    )
    world.add_argument(
        "--capital", action="append", nargs=3, default=[], metavar=("AREA", "CATEGORY", "START")
    )
    world.add_argument(
        "--policy", action="append", nargs=2, default=[], metavar=("EVENT_ID", "FACT_LABEL")
    )
    world.add_argument(
        "--trade",
        action="append",
        nargs=5,
        default=[],
        metavar=("REPORTER", "PARTNER", "DIRECTION", "COMMODITY", "START"),
    )
    world.add_argument(
        "--trade-index",
        action="append",
        nargs=4,
        default=[],
        metavar=("REPORTER", "PARTNER", "DIRECTION", "START"),
    )
    world.add_argument("--tic", action="append", nargs=2, default=[], metavar=("SERIES", "START"))
    world.add_argument("--fx", action="append", nargs=2, default=[], metavar=("CURRENCY", "DATE"))
    world.add_argument("--credit", action="append", nargs=2, default=[], metavar=("SERIES", "DATE"))
    world.add_argument("--orders", action="append", nargs=2, default=[], metavar=("SERIES", "DATE"))
    world.add_argument("--wage", action="append", nargs=2, default=[], metavar=("BASIS", "DATE"))
    world.add_argument(
        "--personal-amount", action="append", nargs=2, default=[], metavar=("BASIS", "DATE")
    )
    world.add_argument("--market", action="append", nargs=2, default=[], metavar=("KEY", "DATE"))
    return parser


def main(argv: list[str] | None = None, *, now: datetime | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result: Any
        service = AssessmentService(args.db, clock=(lambda: now) if now is not None else None)
        if args.command == "publish":
            document = MarketContextAssessment.model_validate(
                parse_authored_yaml(
                    args.draft.read_text(encoding="utf-8"), label="market assessment"
                )
            )
            if args.check:
                if args.expected_head is not None:
                    raise ValueError("--check does not inspect or change the head")
                document.validate_new_change_evidence()
                result = {"check": "ok", "context_id": document.context_id}
            else:
                result = service.publish(document, expected_head=args.expected_head).payload()
        elif args.command == "head":
            result = {"context_id": service.head_id()}
        elif args.command == "show":
            result = assessment_by_id(args.db, context_id=args.context_id).document
        elif args.command == "history":
            result = [record.document for record in assessment_history(args.db)]
        elif args.command == "world-input":
            from baibai_engine.investment_judgment.market_assessment.world_input import (
                world_assessment_input,
                world_research_input,
            )
            from baibai_engine.primitives.json import unique_json_object
            from baibai_engine.storage.objects.json import MAX_PRIVATE_OBJECT_BYTES
            from baibai_engine.world_economy.publication_receipt import WorldViewReceipt
            from baibai_engine.world_economy.view import WORLD_VIEW_MAX_BYTES

            def fixed_body(path: Path, *, max_bytes: int = MAX_PRIVATE_OBJECT_BYTES) -> bytes:
                with path.open("rb") as file:
                    body = file.read(max_bytes + 1)
                if not 0 < len(body) <= max_bytes:
                    raise ValueError("invalid fixed world evidence size")
                return body

            receipt = WorldViewReceipt.model_validate(
                json.loads(fixed_body(args.receipt), object_pairs_hook=unique_json_object)
            )
            body = fixed_body(args.view, max_bytes=WORLD_VIEW_MAX_BYTES)
            if (
                args.macro
                or args.capital
                or args.policy
                or args.trade
                or args.trade_index
                or args.tic
                or args.fx
                or args.credit
                or args.orders
                or args.wage
                or args.personal_amount
                or args.market
            ):
                result = world_research_input(
                    body,
                    receipt,
                    as_of=args.asof,
                    known_at=args.known_at,
                    macro=tuple((area, metric, start) for area, metric, start in args.macro),
                    capital=tuple(
                        (area, category, start) for area, category, start in args.capital
                    ),
                    policy=tuple((event_id, label) for event_id, label in args.policy),
                    trade=tuple(
                        (reporter, partner, direction, commodity, start)
                        for reporter, partner, direction, commodity, start in args.trade
                    ),
                    trade_index=tuple(
                        (reporter, partner, direction, start)
                        for reporter, partner, direction, start in args.trade_index
                    ),
                    tic=tuple((series, start) for series, start in args.tic),
                    fx=tuple((currency, observed) for currency, observed in args.fx),
                    credit=tuple((series, observed) for series, observed in args.credit),
                    orders=tuple((series, observed) for series, observed in args.orders),
                    wage=tuple((basis, observed) for basis, observed in args.wage),
                    personal_amount=tuple(
                        (basis, observed) for basis, observed in args.personal_amount
                    ),
                    market=tuple((key, observed) for key, observed in args.market),
                )
            else:
                result = world_assessment_input(
                    body, receipt, as_of=args.asof, known_at=args.known_at
                ).model_dump(mode="json")
        else:
            known_at = args.known_at or now or datetime.now(JST)
            record = latest_assessment(args.db, as_of=args.asof, known_at=known_at)
            result = None if record is None else record.document
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, sqlite3.Error, KeyError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

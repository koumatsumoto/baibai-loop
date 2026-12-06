"""照合済みのAppコピーと取得済みの提案表示を読む。取得・配備や新しい提案は行わない。"""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Never

from baibai_engine.investment_judgment.trade_proposal.contracts import TradeProposal
from baibai_engine.investment_judgment.trade_proposal.query import (
    ProposalRecordReader,
    load_investment_proposal,
)
from baibai_engine.investment_judgment.workflow.operation.progress import (
    fixed_proposal_scope,
    progress_binding,
    selection_binding,
)
from baibai_engine.investment_judgment.workflow.operation.research_binding import (
    load_scope_operation,
)
from baibai_engine.primitives.json import encode_json
from baibai_engine.storage.sqlite.application.read import connect_read_only
from baibai_web.sources.proposal import read_saved_proposal_view
from baibai_web.sources.us_proposal import read_latest_us_proposal_view


def _fixed_case_completed(connection: sqlite3.Connection, proposal: TradeProposal) -> bool:
    published = proposal.research_scope
    case = load_scope_operation(connection, published.operation_id)
    selected = selection_binding(case.payload)
    progress = progress_binding(case.payload)
    if (
        selected is None
        or selected.request.scope != proposal.request_scope
        or case.started_at > proposal.published_at
        or (case.completed_at is not None and case.completed_at < proposal.published_at)
    ):
        raise ValueError
    actual = fixed_proposal_scope(case.operation_id, selected, progress)
    if actual != published:
        raise ValueError
    ref = progress.proposal_ref
    return (
        case.status == "completed"
        and ref is not None
        and ref.proposal_id == proposal.proposal_id
        and ref.draft_sha256 == proposal.review.draft_sha256
    )


def _check_us_view(args: argparse.Namespace) -> int:
    stage = "captured_us_clock"
    try:
        captured = json.loads(args.latest_json.read_bytes())
        generation = datetime.fromisoformat(captured["generated_at"])
        if generation.utcoffset() is None:
            raise ValueError
        stage = "app_us_publication"
        with closing(connect_read_only(args.db)) as connection:
            connection.execute("BEGIN")
            latest = read_latest_us_proposal_view(connection)
            if (
                latest is None
                or latest.published_at > generation
                or (args.proposal_id is not None and args.proposal_id != latest.proposal_id)
            ):
                raise ValueError
        print(f"PASS {stage}")

        stage = "captured_us_proposal"
        if not (
            set(captured) - {"history"} == {"generated_at", "status", "error", "proposal"}
            and captured["status"] == "ready"
            and captured["error"] is None
            and encode_json(captured["proposal"]) == encode_json(latest.model_dump(mode="json"))
        ):
            raise ValueError
        print(f"PASS {stage}")
    except Exception:
        # Never print the captured proposal, path or validation details.
        print(f"FAIL {stage}")
        return 1
    return 0


class _Arguments(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "FAIL arguments\n")


def build_parser() -> argparse.ArgumentParser:
    parser = _Arguments(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--market", choices=("JP", "US"), default="JP")
    parser.add_argument("--latest-json", required=True, type=Path)
    parser.add_argument("--proposal-id", help="require this exact latest proposal")
    parser.add_argument(
        "--require-completed",
        action="store_true",
        help="also require this publication to be the Case completion reference",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.market == "US":
        if args.require_completed:
            parser.error("US does not use JP Case completion")
        return _check_us_view(args)
    stage = "app_publication"
    try:
        with closing(connect_read_only(args.db)) as connection:
            connection.execute("BEGIN")
            records = ProposalRecordReader(connection)
            fixed = records.latest_id()
            if fixed is None or (args.proposal_id is not None and fixed != args.proposal_id):
                raise ValueError
            expected = read_saved_proposal_view(connection, fixed, records)
            print(f"PASS {stage}")
            stage = "captured_latest"
            latest = json.loads(args.latest_json.read_bytes())
            generated_at = datetime.fromisoformat(latest["generated_at"])
            if not (
                latest["status"] == "ready"
                and latest["error"] is None
                and generated_at.utcoffset() is not None
                and expected.published_at <= generated_at
                and all(row.recorded_at <= generated_at for row in expected.corrections)
                and all(row.recorded_at <= generated_at for row in expected.human_reports)
                and encode_json(latest["proposal"]) == encode_json(expected.model_dump(mode="json"))
            ):
                raise ValueError
            print(f"PASS {stage}")
            if args.require_completed:
                stage = "fixed_case"
                proposal = load_investment_proposal(connection, fixed)
                completed = _fixed_case_completed(connection, proposal)
                print(f"PASS {stage}")
                stage = "completed_case"
                if not completed:
                    raise ValueError
                print(f"PASS {stage}")
    except Exception:
        # Validation errors can contain private report data, hashes and paths.
        print(f"FAIL {stage}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Check that the exact App snapshot to publish holds the requested current decision."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from baibai_engine.investment_judgment.trade_proposal.query import (
    ProposalRecordReader,
    load_investment_proposal,
)
from baibai_engine.investment_judgment.us_proposal import load_latest_us_proposal
from baibai_engine.storage.sqlite.application.read import connect_read_only


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("proposal_id")
    args = parser.parse_args()
    try:
        with closing(connect_read_only(args.snapshot)) as db:
            db.execute("BEGIN")
            # The two signed proposal ID contracts have disjoint prefixes.
            if args.proposal_id.startswith("us-proposal-"):
                latest = load_latest_us_proposal(db)
                latest_id = None if latest is None else latest.decision.proposal_id
            elif args.proposal_id.startswith("investment-proposal-"):
                latest_id = ProposalRecordReader(db).latest_id()
                if latest_id == args.proposal_id:
                    load_investment_proposal(db, args.proposal_id)
            else:
                raise FileNotFoundError
            if latest_id != args.proposal_id:
                print(
                    "requested proposal is not the current decision for its market", file=sys.stderr
                )
                return 1
    except FileNotFoundError:
        print("requested proposal was not found in the App snapshot", file=sys.stderr)
        return 1
    except (sqlite3.Error, ValueError, RuntimeError):
        print("requested proposal could not be verified in the App snapshot", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

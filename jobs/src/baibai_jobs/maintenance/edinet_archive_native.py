"""独立archive/scopeの明示取得と、失敗した原本公開の回復。"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import date
from pathlib import Path

from baibai_engine.data_collection.providers.edinet.archive_native import (
    EdinetArchiveL1,
    FixedEdinetArchives,
    NativeArchive,
)
from baibai_engine.data_collection.providers.edinet.facts_scope import read_scope
from baibai_engine.data_collection.providers.edinet.http import EDINETHTTP
from baibai_engine.data_collection.providers.edinet.list_native import EdinetListL1
from baibai_engine.storage.json import write_json_atomic
from baibai_engine.storage.objects.r2 import Boto3R2Store
from baibai_jobs.acquisition.edinet_archive_native import (
    acquire_archives,
    acquire_capital_action_candidate,
)
from baibai_jobs.acquisition.receipts import (
    ReceiptStore,
    available_handoffs,
    download_fixed,
    seal_integrated,
)


def commit_stage(owner: EdinetArchiveL1, store: ReceiptStore, stage_id: str) -> dict[str, object]:
    entries = [
        entry
        for source in ("edinet-metrics", "edinet-facts")
        for entry in available_handoffs(store, source=source, include_integrated=True)
        if entry["stage_id"] == stage_id
    ]
    if len(entries) != 1 or entries[0].get("invalid"):
        raise ValueError("native EDINET archive failure stage is missing or invalid")
    entry = entries[0]
    packet = owner.directory / "stage"
    download_fixed(store, entry, packet)
    report = json.loads((packet / "result.json").read_bytes())
    if report.get("source") != entry["source"] or report.get("native_l1_pending") is not True:
        raise ValueError("legacy EDINET stage is not a native archive recovery stage")
    fixed = FixedEdinetArchives(store, report["native_archive_head"])
    originals = []
    with closing(
        sqlite3.connect((packet / "receipts.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
    ) as connection:
        for doc_id, kind, stored_on, body in connection.execute(
            "SELECT * FROM edinet_source_archives"
        ):
            metadata = fixed.metadata(doc_id, kind)
            if metadata is None or stored_on != metadata.stored_on.isoformat():
                raise ValueError("native archive stage metadata differs from originals")
            originals.append(NativeArchive(metadata, bytes(body)))
        if read_scope(connection) != fixed.scope:
            raise ValueError("native archive stage scope differs from its declaration")
    if {item.metadata.key for item in originals} != fixed.archive_keys or sorted(
        report["archives"]
    ) != [list(key) for key in sorted(fixed.archive_keys)]:
        raise ValueError("native archive stage declarations differ from originals")
    published = owner.publish(originals, scope=fixed.scope)
    seal_integrated(
        store,
        entry,
        generations={"edinet_archive_head_sha256": published.identity},
        recovery=False,
    )
    return {"status": "committed", "stage_id": stage_id, "l1_identity": published.identity}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs edinet-archives-native", description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "initialize",
            "acquire",
            "acquire-capital-action",
            "freeze",
            "commit-work",
            "commit-stage",
        ),
    )
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--stage-id")
    parser.add_argument("--group", choices=("edinet-metrics", "edinet-facts"))
    parser.add_argument("--asof", type=date.fromisoformat)
    parser.add_argument("--lookback-days", type=int, default=540)
    parser.add_argument("--initialize-facts", action="store_true")
    parser.add_argument("--ticker", action="append", default=[])
    parser.add_argument("--doc-id", action="append", default=[])
    parser.add_argument("--list-day", type=date.fromisoformat)
    parser.add_argument("--list-receipt-id")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "acquire" and (args.asof is None or args.group is None):
            raise ValueError("acquire requires --group and --asof")
        candidate_args = (args.list_day, args.list_receipt_id)
        if args.command == "acquire-capital-action":
            if (
                len(args.doc_id) != 1
                or any(value is None for value in candidate_args)
                or args.asof is not None
                or args.group is not None
                or args.ticker
                or args.initialize_facts
                or args.stage_id is not None
            ):
                raise ValueError(
                    "acquire-capital-action requires one docID and its list receipt only"
                )
        elif args.doc_id or any(value is not None for value in candidate_args):
            raise ValueError("capital action candidate inputs require acquire-capital-action")
        with closing(Boto3R2Store(bucket=args.bucket)) as store:
            owner = EdinetArchiveL1(store, args.directory)
            if args.command == "commit-stage":
                if args.stage_id is None:
                    raise ValueError("commit-stage requires --stage-id")
                print(json.dumps(commit_stage(owner, store, args.stage_id), sort_keys=True))
                return 0
            if args.command == "acquire-capital-action":
                lists = EdinetListL1(store, args.directory / "lists").freeze()
                with closing(EDINETHTTP(os.environ.get("EDINET_API_KEY", ""))) as client:
                    report = acquire_capital_action_candidate(
                        owner,
                        client,
                        lists,
                        doc_id=args.doc_id[0],
                        list_day=args.list_day,
                        list_receipt_id=args.list_receipt_id,
                    )
                print(json.dumps(report, sort_keys=True))
                return 0
            if args.command == "acquire":
                lists = EdinetListL1(store, args.directory / "lists").freeze()
                with closing(EDINETHTTP(os.environ.get("EDINET_API_KEY", ""))) as client:
                    report = acquire_archives(
                        owner,
                        client,
                        lists,
                        group=args.group,
                        asof=args.asof,
                        lookback_days=args.lookback_days,
                        initialize_facts=args.initialize_facts,
                        tickers=tuple(args.ticker),
                    )
                print(json.dumps(report, sort_keys=True))
                return int(report["status"] == "failed")
            fixed = (
                owner.initialize()
                if args.command == "initialize"
                else owner.resume_work()
                if args.command == "commit-work"
                else owner.freeze()
            )
            args.directory.mkdir(parents=True, exist_ok=True)
            write_json_atomic(args.directory / "archive-head.json", fixed.value())
            print(json.dumps({"l1_identity": fixed.identity, "archives": len(fixed.archive_keys)}))
            return 0
    except Exception as error:
        print(f"EDINET archive L1 failed: {type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

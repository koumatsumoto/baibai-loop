"""Read US primary evidence and prepare reviewed USD research."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Never
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

from httpx2 import HTTPTransport
from tools.experiments.sec_filing_fact_fragments import read_fact_fragments
from tools.experiments.us_research_mvp import _adjacent_loader, _fixed_alpaca_capture

from baibai_engine.data_collection.provider_contracts import SEC_ORIGINAL_MAX_BYTES
from baibai_engine.data_collection.providers.alpaca import BarsCapture
from baibai_engine.data_collection.providers.alpaca_auctions import (
    NasdaqOfficialCloseQuery,
    SipAuctionReceipt,
)
from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarReading,
    AlpacaCalendarResponse,
    read_paper_us_calendar,
)
from baibai_engine.data_collection.providers.alpaca_http import AlpacaCredentials
from baibai_engine.data_collection.providers.alpaca_sip_native import (
    SavedAlpacaSIPDay,
    read_alpaca_sip_day,
    read_fixed_alpaca_sip_day,
)
from baibai_engine.data_collection.providers.nasdaq_symbols import US_PRIMARY_VENUES
from baibai_engine.data_collection.providers.sec_filing_archive import SecFilingDocumentQuery
from baibai_engine.investment_judgment.independent_review.lifecycle import review_is_in_order
from baibai_engine.investment_judgment.us_research import (
    CloseProof,
    ReportDraft,
    ReportReview,
    ReviewedReport,
    SipCloseProof,
    SIPRetainedCloseUnavailable,
    admit_new_us_report,
    draft_digest,
    render_reviewed_report,
    require_close_receipt,
    retained_sip_daily_close,
    retained_sip_daily_observation,
    reviewed_report,
)
from baibai_engine.machine_analysis.observations.prices.alpaca_normalization import (
    valid_alpaca_daily_range,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.filesystem import write_private_bytes_new
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakePublishError,
    R2Error,
    R2OperationStopped,
)
from baibai_jobs.integration.us_daily_handoff import receive_us_daily_calendar, write_calendar_proof
from baibai_jobs.integration.us_sec_source import (
    RetainedSecFilingUnavailable,
    read_retained_sec_filing,
)
from baibai_jobs.integration.us_sip_request_window import SIP_DAILY_DELAY


def _unique_fields(fields: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError("duplicate JSON field")
    return result


def _decode(body: bytes) -> object:
    return json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields, parse_float=Decimal)


def _read(path: Path) -> object:
    return _decode(path.read_bytes())


def _transfer_time(stamp: object) -> datetime:
    if (
        not isinstance(stamp, str)
        or stamp.endswith("-00:00")
        or re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
            stamp,
        )
        is None
    ):
        raise ValueError("receipt requires an exact transfer time")
    return datetime.fromisoformat(stamp)


def _local_filing_facts(
    path: Path,
    *,
    concepts: tuple[str, ...],
    period_start: date | None,
    period_end: date,
    checked_at: datetime,
) -> dict[str, object]:
    # A local packet previously written by sec-filing. Recheck its exact body;
    # this read cannot establish a new source receipt or consult the provider.
    if path.stat().st_size > 6 * SEC_ORIGINAL_MAX_BYTES + 16384:
        raise ValueError("local SEC filing packet exceeds its size bound")
    packet = _read(path)
    expected = {
        "issuer_cik",
        "accession",
        "period_end",
        "source_url",
        "accepted_at",
        "received_at",
        "body_sha256",
        "original_html",
    }
    if (
        not isinstance(packet, dict)
        or set(packet) != expected
        or any(not isinstance(value, str) for value in packet.values())
    ):
        raise ValueError("invalid local SEC filing packet")
    accepted, received = (
        _transfer_time(packet["accepted_at"]),
        _transfer_time(packet["received_at"]),
    )
    query = SecFilingDocumentQuery(
        packet["issuer_cik"], packet["accession"], packet["source_url"].rsplit("/", 1)[-1]
    )
    body = packet["original_html"].encode("utf-8")
    if (
        query.issuer_cik != packet["issuer_cik"]
        or query.url != packet["source_url"]
        or date.fromisoformat(packet["period_end"]).isoformat() != packet["period_end"]
        or not accepted <= received <= checked_at
        or sha256(body).hexdigest() != packet["body_sha256"]
    ):
        raise ValueError("local SEC filing identity or original mismatch")
    return {
        "source": {key: value for key, value in packet.items() if key != "original_html"},
        "selection": {
            "qnames": concepts,
            "period_start": period_start,
            "period_end": period_end,
            "period_kind": "instant" if period_start is None else "duration",
        },
        "reported_fragments": read_fact_fragments(
            body,
            issuer_cik=query.issuer_cik,
            concepts=concepts,
            period_start=period_start,
            period_end=period_end,
        ),
    }


def _sip_proof(draft: ReportDraft, paths: list[Path] | None) -> SipCloseProof | None:
    if paths is None:
        return None
    metadata, original = paths
    receipt = _read(metadata)
    if not isinstance(receipt, dict):
        raise ValueError("invalid SIP receipt metadata")
    url, response = receipt.get("request_url"), receipt.get("response_url")
    received_at, digest = receipt.get("received_at"), receipt.get("sha256")
    status, complete, redirected = (
        receipt.get("status"),
        receipt.get("complete"),
        receipt.get("redirected"),
    )
    if (
        not isinstance(url, str)
        or not isinstance(response, str)
        or not isinstance(digest, str)
        or type(status) is not int
        or type(complete) is not bool
        or type(redirected) is not bool
    ):
        raise ValueError("SIP receipt requires exact transfer metadata")
    # Decode only the bounds. The provider owner still requires both full captured
    # URLs to equal its reconstruction for this report's literal ticker and SIP scope.
    bounds = dict(parse_qsl(urlsplit(url).query, strict_parsing=True, max_num_fields=6))
    if not {"start", "end"} <= bounds.keys():
        raise ValueError("SIP receipt has no fixed query bounds")
    return SipCloseProof(
        query=NasdaqOfficialCloseQuery(
            draft.ticker,
            datetime.fromisoformat(bounds["start"]),
            datetime.fromisoformat(bounds["end"]),
        ),
        receipt=SipAuctionReceipt(
            request_url=url,
            response_url=response,
            status_code=status,
            received_at=_transfer_time(received_at),
            body_sha256=digest,
            complete=complete,
            redirected=redirected,
            body=original.read_bytes(),
        ),
    )


_HANDOFF_SOURCE = "alpaca-us-daily"
_HANDOFF_REQUEST = re.compile(
    r"us-daily-(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-[1-9][0-9]*"
)


def _is_committed_daily_handoff(
    manifest: Path, *, spec: dict[str, object], body: bytes, price_session: date
) -> bool:
    # Stand-alone receipts have no acquisition-run commit marker. A reserved
    # request ID cannot silently turn into a stand-alone receipt if its marker is lost.
    request_id = spec.get("request_id")
    generated = isinstance(request_id, str) and _HANDOFF_REQUEST.fullmatch(request_id) is not None
    if "source_handoff" not in spec and not generated:
        return False
    proof = f"{manifest.parent.name}/{manifest.name}"
    day = price_session.isoformat()
    if (
        not generated
        or spec.get("source_handoff") != _HANDOFF_SOURCE
        or re.fullmatch(r"batch-[0-9]{3,}/capture\.json", proof) is None
        or (spec.get("start"), spec.get("end")) != (day, day)
    ):
        raise ValueError("invalid generated US price handoff proof")
    report = _read(manifest.parent.parent / "result.json")
    if (
        not isinstance(report, dict)
        or report.get("source") != _HANDOFF_SOURCE
        or report.get("status") not in ("complete", "partial")
        or report.get("asof") != day
        or not isinstance(batches := report.get("batches"), list)
    ):
        raise ValueError("invalid US price handoff result")
    matches = [row for row in batches if isinstance(row, dict) and row.get("proof") == proof]
    if len(matches) != 1 or matches[0].get("proof_sha256") != sha256(body).hexdigest():
        raise ValueError("US price proof does not belong to the committed handoff")
    return True


def _daily_close_proof(draft: ReportDraft, manifest: Path) -> tuple[BarsCapture, bool]:
    body = manifest.read_bytes()
    spec = _decode(body)
    if not isinstance(spec, dict) or not isinstance(symbols := spec.get("symbols"), list):
        raise ValueError("daily close manifest requires the fixed request symbols")
    committed = _is_committed_daily_handoff(
        manifest, spec=spec, body=body, price_session=draft.expected_session_et
    )
    end_at = _transfer_time(spec["end_at"]) if "end_at" in spec else None
    capture = _fixed_alpaca_capture(
        spec,
        tuple(symbols),
        _adjacent_loader(manifest),
        draft.cutoff_at,
        feed="sip",
        adjustment="raw",
        end_at=end_at,
    )
    if isinstance(capture, str):
        raise ValueError("daily close manifest is not a complete raw SIP capture")
    if end_at is not None and (
        capture.query.start != draft.expected_session_et
        or capture.query.end != draft.expected_session_et
        or not draft.session_close_at
        <= end_at
        <= capture.pages[0].response.received_at - SIP_DAILY_DELAY
    ):
        raise ValueError("timed SIP close does not match the fixed session and receipt window")
    return capture, committed


CALENDAR_PROOF_MAX_BYTES = 32 * 1024


def _calendar_proof(path: Path) -> AlpacaCalendarReading:
    # This is a run-local capture, not a new live request or a calendar store.
    with path.open("rb") as stream:
        return calendar_proof_from_bytes(stream.read(CALENDAR_PROOF_MAX_BYTES + 1))


def calendar_proof_from_bytes(data: bytes) -> AlpacaCalendarReading:
    if len(data) > CALENDAR_PROOF_MAX_BYTES:
        raise ValueError("US calendar receipt exceeds its size bound")
    spec = json.loads(data, object_pairs_hook=_unique_fields)
    if not isinstance(spec, dict) or set(spec) != {
        "start",
        "end",
        "request_url",
        "response_url",
        "received_at",
        "status",
        "complete",
        "redirected",
        "body",
        "sha256",
    }:
        raise ValueError("invalid US calendar receipt fields")
    if (
        not isinstance(body := spec["body"], str)
        or spec["redirected"] is not False
        or type(spec["status"]) is not int
        or spec["complete"] is not True
    ):
        raise ValueError("unverified US calendar receipt")
    payload = body.encode("utf-8")
    if sha256(payload).hexdigest() != spec["sha256"]:
        raise ValueError("US calendar receipt body differs")

    def fixed_response(url: str) -> AlpacaCalendarResponse:
        if spec["request_url"] != url:
            raise ValueError("US calendar receipt request does not match its window")
        return AlpacaCalendarResponse(
            response_url=spec["response_url"],
            status_code=spec["status"],
            received_at=_transfer_time(spec["received_at"]),
            body=payload,
            complete=True,
        )

    return read_paper_us_calendar(
        date.fromisoformat(spec["start"]),
        date.fromisoformat(spec["end"]),
        get_authorized=fixed_response,
    )


def _current_calendar(args: argparse.Namespace) -> AlpacaCalendarReading:
    if args.calendar_proof is None:
        raise ValueError("US research requires the US trading calendar")
    return _calendar_proof(args.calendar_proof)


def _read_native_day(session: date) -> SavedAlpacaSIPDay:
    with closing(Boto3R2Store(bucket="baibai-stores")) as store:
        day = read_alpaca_sip_day(store, session=session)
    if day is None:
        raise SIPRetainedCloseUnavailable("not_saved")
    return day


def _proof(draft: ReportDraft, args: argparse.Namespace) -> CloseProof | None:
    if args.native_daily_close:
        if (
            draft.daily_close is None
            or draft.daily_close.basis != "retained_l1_daily_aggregate_unadjusted"
        ):
            raise ValueError("native daily close requires an L1 citation")
        return _read_native_day(draft.expected_session_et)
    if args.daily_close_proof is not None:
        capture, committed = _daily_close_proof(draft, args.daily_close_proof)
        if draft.requires_daily_handoff and not committed:
            raise ValueError("this US listing venue requires a committed daily handoff")
        return capture
    return _sip_proof(draft, args.sip_proof)


def _save(
    path: Path,
    draft: ReportDraft,
    review: ReportReview,
    *,
    sip_proof: CloseProof | None,
    checked_at: datetime,
) -> None:
    if not review_is_in_order(draft.prepared_at, review.reviewed_at, by=checked_at):
        raise ValueError("US Research review is after the admission instant")
    saved = reviewed_report(draft, review, sip_proof=sip_proof)
    content = canonical_json(saved.model_dump(mode="json")).encode() + b"\n"
    write_private_bytes_new(path, content)


def _capture_calendar(output: Path, clock: Callable[[], datetime]) -> None:
    if os.path.lexists(output):
        raise FileExistsError("use a new private output")
    credentials = AlpacaCredentials(
        os.environ.get("APCA_API_KEY_ID", ""), os.environ.get("APCA_API_SECRET_KEY", "")
    )
    with HTTPTransport(trust_env=False, retries=0) as transport:
        reading, wire = receive_us_daily_calendar(
            credentials=credentials, transport=transport, clock=clock
        )
    checked_at = clock()
    if (
        wire is None
        or reading.problem is not None
        or reading.received_at is None
        or reading.received_at > checked_at
        or reading.is_open(checked_at.astimezone(ZoneInfo("America/New_York")).date()) is None
    ):
        raise ValueError("no current verified US trading calendar")
    with TemporaryDirectory() as directory:
        receipt = Path(directory) / "calendar.json"
        write_calendar_proof(receipt, wire=wire, start=reading.start, end=reading.end)
        payload = receipt.read_bytes()
        if calendar_proof_from_bytes(payload) != reading:
            raise ValueError("US trading calendar receipt differs")
        write_private_bytes_new(output, payload)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "FAIL arguments\n")


def build_parser() -> _Parser:
    parser = _Parser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    calendar = commands.add_parser(
        "calendar-proof", help="fetch only the current Paper US calendar"
    )
    calendar.add_argument("--output", type=Path, required=True, help="new private calendar JSON")
    close = commands.add_parser("retained-close", help="print saved L1 daily_close citations")
    close.add_argument("--session", type=date.fromisoformat, required=True)
    close.add_argument("--instrument-id")
    close.add_argument("--venue", choices=sorted(US_PRIMARY_VENUES))
    close.add_argument("--ticker")
    close.add_argument(
        "--listing",
        nargs=3,
        action="append",
        default=[],
        metavar=("INSTRUMENT_ID", "VENUE", "TICKER"),
        help="repeat exact listing triples from the same retained day",
    )
    close.add_argument(
        "--retained-day",
        nargs=2,
        metavar=("PATH", "SHA256"),
        help="use a previously verified local native day instead of R2",
    )
    close.add_argument("--cutoff", required=True)
    filing = commands.add_parser(
        "sec-filing", help="read one retained SEC filing with separate acceptance and receipt times"
    )
    filing.add_argument("--cik", required=True)
    filing.add_argument("--accession", required=True)
    filing.add_argument("--period-end", type=date.fromisoformat, required=True)
    filing.add_argument("--cutoff", required=True)
    filing.add_argument(
        "--output",
        type=Path,
        required=True,
        help="new private JSON with the original HTML and citation",
    )
    fragments = commands.add_parser(
        "sec-filing-facts", help="read literal iXBRL facts from a previously saved private filing"
    )
    fragments.add_argument("--filing", required=True, type=Path)
    fragments.add_argument("--concept", required=True, action="append")
    fragments.add_argument("--period-end", required=True, type=date.fromisoformat)
    fragments.add_argument("--period-start", type=date.fromisoformat)
    fragments.add_argument("--output", required=True, type=Path)
    peer_guidance = "同業比較の手順: docs/reference/stock-assessment.md#peer-valuation"
    draft_digest_command = commands.add_parser("draft-digest", epilog=peer_guidance)
    draft_digest_command.add_argument("draft", type=Path)
    save = commands.add_parser("save", epilog=peer_guidance)
    save.add_argument("draft", type=Path)
    save.add_argument("review", type=Path)
    save.add_argument("--output", type=Path, required=True)
    for command in (draft_digest_command, save):
        command.add_argument(
            "--checked-calendar-proof",
            type=Path,
            metavar="RECEIPT",
            help="optional: later calendar for this check, not the draft cutoff",
        )
    commands.add_parser("render").add_argument("saved", type=Path)
    check = commands.add_parser("check-render")
    check.add_argument("saved", type=Path)
    check.add_argument("rendered", type=Path)
    for authoring in (draft_digest_command, save):
        authoring.add_argument(
            "--runs-path", type=Path, help="pinned local Runs for a screening-based report"
        )
        authoring.add_argument(
            "--calendar-proof",
            type=Path,
            metavar="RECEIPT",
            help="required: retained US calendar receipt (daily handoff: calendar.json)",
        )
        sources = authoring.add_mutually_exclusive_group()
        sources.add_argument(
            "--sip-proof",
            nargs=2,
            type=Path,
            metavar=("RECEIPT", "ORIGINAL"),
            help="private authorized SIP auction receipt for a relayed official close",
        )
        sources.add_argument(
            "--daily-close-proof",
            type=Path,
            metavar="CAPTURE_JSON",
            help="fixed raw SIP capture JSON (handoff: batch-*/capture.json; checks result.json)",
        )
        sources.add_argument(
            "--native-daily-close",
            action="store_true",
            help="use the saved current L1 SIP day",
        )
    return parser


def main(argv: list[str] | None = None, *, now: datetime | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "retained-close":
        single = (args.instrument_id, args.venue, args.ticker)
        if args.listing:
            if (
                any(item is not None for item in single)
                or any(venue not in US_PRIMARY_VENUES for _, venue, _ in args.listing)
                or len({instrument for instrument, _, _ in args.listing}) != len(args.listing)
            ):
                parser.error("choose unique exact listing triples or one instrument/venue/ticker")
        elif not all(item is not None for item in single):
            parser.error("one instrument/venue/ticker or listing triples required")
    stage = "draft"

    def checked_time() -> datetime:
        return now if now is not None else datetime.now(UTC)

    try:
        if args.command == "calendar-proof":
            stage = "US calendar proof"
            _capture_calendar(args.output, checked_time)
        elif args.command == "retained-close":
            stage = "US native daily close"
            cutoff = _transfer_time(args.cutoff)
            if cutoff > checked_time():
                raise ValueError("use the actual Research cutoff")
            day = (
                read_fixed_alpaca_sip_day(
                    Path(args.retained_day[0]),
                    session=args.session,
                    expected_sha256=args.retained_day[1],
                )
                if args.retained_day is not None
                else _read_native_day(args.session)
            )
            if not args.listing:
                quote = retained_sip_daily_close(
                    day,
                    instrument_id=args.instrument_id,
                    venue=args.venue,
                    ticker=args.ticker,
                    cutoff=cutoff,
                )
                print(canonical_json(quote.model_dump(mode="json")))
            else:
                observations = []
                for instrument_id, venue, ticker in args.listing:
                    row = {"instrument_id": instrument_id, "venue": venue, "ticker": ticker}
                    try:
                        quote, bar = retained_sip_daily_observation(
                            day,
                            instrument_id=instrument_id,
                            venue=venue,
                            ticker=ticker,
                            cutoff=cutoff,
                        )
                        # Research context only: retain the exact raw day's opening,
                        # range and share volume separately from the signed price.
                        valid_range = valid_alpaca_daily_range(
                            bar.open, bar.high, bar.low, bar.close
                        )
                        observations.append(
                            {
                                **row,
                                "quote": quote.model_dump(mode="json"),
                                "reported_daily_aggregate": {
                                    "open_usd": bar.open if valid_range else None,
                                    "low_usd": bar.low if valid_range else None,
                                    "high_usd": bar.high if valid_range else None,
                                    "volume_shares": bar.volume,
                                },
                            }
                        )
                    except SIPRetainedCloseUnavailable as error:
                        observations.append({**row, "quote": None, "reason": error.reason})
                print(
                    canonical_json(
                        {
                            "session_et": day.day.session.isoformat(),
                            "retained_day_sha256": day.sha256,
                            "observations": observations,
                        }
                    )
                )
        elif args.command == "sec-filing":
            stage = "retained SEC filing"
            cutoff = _transfer_time(args.cutoff)
            if cutoff > checked_time():
                raise ValueError("use the actual Research cutoff")
            if os.path.lexists(args.output):
                stage = "retained SEC output"
                raise FileExistsError("use a new private output")
            stage = "retained SEC storage setup"
            store = Boto3R2Store(bucket="baibai-stores")
            stage = "retained SEC filing"
            try:
                with closing(store):
                    raw, accepted_at = read_retained_sec_filing(
                        store,
                        cik=args.cik,
                        accession=args.accession,
                        period_end=args.period_end,
                        cutoff=cutoff,
                    )
            except RetainedSecFilingUnavailable as error:
                print(f"FAIL retained SEC filing: {error.reason}", file=sys.stderr)
                return 2
            except R2Error:
                # A read failure says nothing about whether the issuer filed.
                stage = "retained SEC storage read"
                raise
            filing_json = canonical_json(
                {
                    "issuer_cik": raw.query.issuer_cik,
                    "accession": raw.query.accession,
                    "period_end": args.period_end,
                    "source_url": raw.query.url,
                    "accepted_at": accepted_at,
                    "received_at": raw.received_at,
                    "body_sha256": raw.body_sha256,
                    "original_html": raw.body.decode("utf-8"),
                }
            )
            stage = "retained SEC output"
            write_private_bytes_new(args.output, (filing_json + "\n").encode())
        elif args.command == "sec-filing-facts":
            stage = "local SEC filing facts"
            if os.path.lexists(args.output):
                raise FileExistsError("use a new private output")
            found = _local_filing_facts(
                args.filing,
                concepts=tuple(args.concept),
                period_start=args.period_start,
                period_end=args.period_end,
                checked_at=checked_time(),
            )
            write_private_bytes_new(args.output, (canonical_json(found) + "\n").encode())
        elif args.command in {"draft-digest", "save"}:
            draft = ReportDraft.model_validate(_read(args.draft))
            # 暦の入力不備を、保存した日足の読取障害と取り違えないようにする。
            current = _current_calendar(args)
            checked_calendar = (
                _calendar_proof(args.checked_calendar_proof)
                if args.checked_calendar_proof is not None
                else None
            )
            proof = _proof(draft, args)
            checked_at = checked_time()
            draft = admit_new_us_report(
                draft,
                current,
                checked_at=checked_at,
                runs_path=args.runs_path,
                checked_calendar=checked_calendar,
            )
            if args.command == "save":
                stage = "review/save"
                _save(
                    args.output,
                    draft,
                    ReportReview.model_validate(_read(args.review)),
                    sip_proof=proof,
                    checked_at=checked_at,
                )
            else:
                require_close_receipt(draft, proof)
                print(
                    canonical_json(
                        {"report_id": draft.report_id, "draft_sha256": draft_digest(draft)}
                    )
                )
        elif args.command in {"render", "check-render"}:
            stage = "saved report"
            saved = ReviewedReport.model_validate(_read(args.saved))
            content = render_reviewed_report(saved)
            if args.command == "render":
                sys.stdout.buffer.write(content)
            else:
                stage = "rendered file"
                if args.rendered.read_bytes() != content:
                    raise ValueError("rendered content differs")
                print("PASS exact private analytical report render")
    except R2OperationStopped:
        print("FAIL R2 reads stopped", file=sys.stderr)
        return 2
    except SIPRetainedCloseUnavailable as error:
        print(f"FAIL US native daily close: {error.reason}", file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, ArithmeticError, RuntimeError, sqlite3.Error) as error:
        if isinstance(error, LakePublishError) and (
            args.command == "retained-close" or getattr(args, "native_daily_close", False)
        ):
            stage = "US native daily close storage"
        print(f"FAIL {stage}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

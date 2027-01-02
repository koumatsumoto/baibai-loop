"""Read US primary evidence without creating or publishing valuations."""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Never
from zoneinfo import ZoneInfo

from httpx2 import HTTPTransport
from tools.experiments.sec_companyfacts_history import read_companyfacts_history
from tools.experiments.sec_filing_fact_fragments import read_fact_fragments
from tools.experiments.sip_retained_history import read_retained_history

from baibai_engine.data_collection.provider_contracts import SEC_ORIGINAL_MAX_BYTES
from baibai_engine.data_collection.providers.alpaca import BarsCapture
from baibai_engine.data_collection.providers.alpaca_http import AlpacaCredentials
from baibai_engine.data_collection.providers.alpaca_sip_native import (
    SavedAlpacaSIPDay,
    read_alpaca_sip_day,
    read_fixed_alpaca_sip_day,
)
from baibai_engine.data_collection.providers.nasdaq_symbols import US_PRIMARY_VENUES
from baibai_engine.data_collection.providers.sec_filing_archive import SecFilingDocumentQuery
from baibai_engine.data_collection.receipts.fixed_us import (
    adjacent_body_loader,
    calendar_proof_from_bytes,
    decode_fixed_json,
    read_calendar_proof_file,
    read_fixed_alpaca_capture,
    read_transfer_time,
)
from baibai_engine.machine_analysis.observations.prices.alpaca_normalization import (
    valid_alpaca_daily_range,
)
from baibai_engine.machine_analysis.observations.prices.us_price_session import (
    require_us_price_session,
)
from baibai_engine.machine_analysis.observations.prices.us_sip_close import (
    SIPRetainedCloseUnavailable,
    retained_sip_daily_close,
    retained_sip_daily_observation,
    sip_daily_close_fields,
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
    read_local_retained_sec_filing,
    read_retained_sec_filing,
)
from baibai_jobs.integration.us_sip_request_window import SIP_DAILY_DELAY


def _read(path: Path) -> object:
    return decode_fixed_json(path.read_bytes())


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
        read_transfer_time(packet["accepted_at"]),
        read_transfer_time(packet["received_at"]),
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


def _daily_close_proof(
    manifest: Path, *, session_et: date, session_close_at: datetime, cutoff_at: datetime
) -> tuple[BarsCapture, bool]:
    body = manifest.read_bytes()
    spec = decode_fixed_json(body)
    if not isinstance(spec, dict) or not isinstance(symbols := spec.get("symbols"), list):
        raise ValueError("daily close manifest requires the fixed request symbols")
    committed = _is_committed_daily_handoff(
        manifest, spec=spec, body=body, price_session=session_et
    )
    end_at = read_transfer_time(spec["end_at"]) if "end_at" in spec else None
    capture = read_fixed_alpaca_capture(
        spec,
        tuple(symbols),
        adjacent_body_loader(manifest),
        cutoff_at,
        feed="sip",
        adjustment="raw",
        end_at=end_at,
    )
    if isinstance(capture, str):
        raise ValueError("daily close manifest is not a complete raw SIP capture")
    if end_at is not None and (
        capture.query.start != session_et
        or capture.query.end != session_et
        or not session_close_at <= end_at <= capture.pages[0].response.received_at - SIP_DAILY_DELAY
    ):
        raise ValueError("timed SIP close does not match the fixed session and receipt window")
    return capture, committed


def _read_native_day(session: date) -> SavedAlpacaSIPDay:
    with closing(Boto3R2Store(bucket="baibai-stores")) as store:
        day = read_alpaca_sip_day(store, session=session)
    if day is None:
        raise SIPRetainedCloseUnavailable("not_saved")
    return day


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
    retained_history = commands.add_parser(
        "retained-history", help="read one literal ticker in a sealed local SIP history period"
    )
    retained_history.add_argument("--sip-mirror", required=True, type=Path)
    retained_history.add_argument("--year", required=True, type=int)
    retained_history.add_argument("--history-through", type=date.fromisoformat)
    retained_history.add_argument("--manifest-sha256", required=True)
    retained_history.add_argument("--venue", required=True, choices=sorted(US_PRIMARY_VENUES))
    retained_history.add_argument("--ticker", required=True)
    retained_history.add_argument("--instrument-id", required=True)
    retained_history.add_argument("--from", dest="start", required=True, type=date.fromisoformat)
    retained_history.add_argument("--to", dest="end", required=True, type=date.fromisoformat)
    retained_history.add_argument("--cutoff", required=True)
    retained_history.add_argument("--output", required=True, type=Path)
    filing = commands.add_parser(
        "sec-filing", help="read one retained SEC filing with separate acceptance and receipt times"
    )
    filing.add_argument("--cik", required=True)
    filing.add_argument("--accession", required=True)
    filing.add_argument("--period-end", type=date.fromisoformat, required=True)
    filing.add_argument("--cutoff", required=True)
    filing.add_argument(
        "--sec-mirror",
        nargs=2,
        metavar=("ROOT", "CHECKPOINT_SHA256"),
        help="read only this private local mirror and its independently fixed SEC checkpoint",
    )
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
    history = commands.add_parser(
        "sec-companyfacts-history",
        help="read original annual-filing USD durations from one saved edition",
    )
    history.add_argument("--cik", required=True)
    history.add_argument("--concept", action="append", required=True)
    history.add_argument("--period-end-from", required=True, type=date.fromisoformat)
    history.add_argument("--period-end-through", required=True, type=date.fromisoformat)
    history.add_argument(
        "--sec-mirror", nargs=2, required=True, metavar=("ROOT", "CHECKPOINT_SHA256")
    )
    history.add_argument("--cutoff", required=True)
    history.add_argument("--output", required=True, type=Path)
    captured = commands.add_parser(
        "captured-close", help="verify one current raw SIP close from a fixed local capture"
    )
    captured.add_argument("--capture", type=Path, required=True)
    captured.add_argument("--calendar-proof", type=Path, required=True)
    captured.add_argument("--checked-calendar-proof", type=Path)
    captured.add_argument("--session", type=date.fromisoformat, required=True)
    captured.add_argument("--ticker", required=True)
    captured.add_argument("--venue", choices=sorted(US_PRIMARY_VENUES), required=True)
    captured.add_argument("--cutoff", required=True)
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
    stage = "US evidence"

    def checked_time() -> datetime:
        return now if now is not None else datetime.now(UTC)

    try:
        if args.command == "calendar-proof":
            stage = "US calendar proof"
            _capture_calendar(args.output, checked_time)
        elif args.command == "retained-close":
            stage = "US native daily close"
            cutoff = read_transfer_time(args.cutoff)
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
        elif args.command == "retained-history":
            stage = "retained SIP history"
            cutoff = read_transfer_time(args.cutoff)
            if cutoff > checked_time() or os.path.lexists(args.output):
                raise ValueError("use the actual cutoff and a new private output")
            found = read_retained_history(
                args.sip_mirror,
                year=args.year,
                through=args.history_through,
                manifest_sha256=args.manifest_sha256,
                venue=args.venue,
                ticker=args.ticker,
                instrument_id=args.instrument_id,
                start=args.start,
                end=args.end,
                cutoff=cutoff,
            )
            write_private_bytes_new(args.output, (canonical_json(found) + "\n").encode())
        elif args.command == "sec-filing":
            stage = "retained SEC filing"
            cutoff = read_transfer_time(args.cutoff)
            if cutoff > checked_time():
                raise ValueError("use the actual Research cutoff")
            if os.path.lexists(args.output):
                stage = "retained SEC output"
                raise FileExistsError("use a new private output")
            try:
                if args.sec_mirror is not None:
                    raw, accepted_at = read_local_retained_sec_filing(
                        Path(args.sec_mirror[0]),
                        checkpoint_sha256=args.sec_mirror[1],
                        cik=args.cik,
                        accession=args.accession,
                        period_end=args.period_end,
                        cutoff=cutoff,
                    )
                else:
                    stage = "retained SEC storage setup"
                    store = Boto3R2Store(bucket="baibai-stores")
                    stage = "retained SEC filing"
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
                if stage != "retained SEC storage setup":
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
        elif args.command == "sec-companyfacts-history":
            stage = "retained SEC CompanyFacts history"
            cutoff = read_transfer_time(args.cutoff)
            if cutoff > checked_time() or os.path.lexists(args.output):
                raise ValueError("use the actual cutoff and a new private output")
            found = read_companyfacts_history(
                Path(args.sec_mirror[0]),
                checkpoint_sha256=args.sec_mirror[1],
                cik=args.cik,
                concepts=tuple(args.concept),
                period_end_from=args.period_end_from,
                period_end_through=args.period_end_through,
                cutoff=cutoff,
            )
            write_private_bytes_new(args.output, (canonical_json(found) + "\n").encode())
        elif args.command == "captured-close":
            stage = "US captured daily close"
            cutoff = read_transfer_time(args.cutoff)
            calendar = read_calendar_proof_file(args.calendar_proof)
            session = calendar.session(args.session)
            if session is None:
                raise ValueError("US captured close requires the verified regular session")
            checked_calendar = (
                read_calendar_proof_file(args.checked_calendar_proof)
                if args.checked_calendar_proof is not None
                else None
            )
            capture, committed = _daily_close_proof(
                args.capture,
                session_et=args.session,
                session_close_at=session.close_at,
                cutoff_at=cutoff,
            )
            if args.venue not in {"XNAS", "XNYS"} and not committed:
                raise ValueError("this US listing venue requires a committed daily handoff")
            require_us_price_session(
                calendar,
                cutoff=cutoff,
                checked_at=checked_time(),
                price_session=args.session,
                session_close_at=session.close_at,
                checked_calendar=checked_calendar,
            )
            print(
                canonical_json(
                    sip_daily_close_fields(
                        capture,
                        ticker=args.ticker,
                        session_et=args.session,
                        session_close_at=session.close_at,
                        cutoff_at=cutoff,
                    )
                )
            )
    except R2OperationStopped:
        print("FAIL R2 reads stopped", file=sys.stderr)
        return 2
    except SIPRetainedCloseUnavailable as error:
        print(f"FAIL US native daily close: {error.reason}", file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, ArithmeticError, RuntimeError) as error:
        if isinstance(error, LakePublishError) and args.command == "retained-close":
            stage = "US native daily close storage"
        print(f"FAIL {stage}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Read one closed US SIP day by today's Alpaca symbols, not historical identities."""

from __future__ import annotations

import json
import os
from collections import Counter
from datetime import UTC, date, datetime
from time import time
from uuid import uuid4

from httpx2 import HTTPTransport

from baibai_engine.data_collection.providers.alpaca import capture_daily_bars
from baibai_engine.data_collection.providers.alpaca_http import (
    receive_paper_calendar,
    receive_paper_us_assets,
)
from baibai_engine.data_collection.transport.http import AcquisitionDeadlineExceeded
from baibai_engine.machine_analysis.observations.prices.us_sip_coverage import (
    inspect_alpaca_sip_daily_batch,
    plan_alpaca_sip_daily_batches,
)
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_jobs.integration.us_daily_handoff import (
    alpaca_paper_credentials_from_env,
    paced_sip_bar_reader,
)

from baibai_engine.machine_analysis.observations.prices.alpaca_normalization import (
    normalize_alpaca_daily_bars,
)

SESSION = date(2026, 11, 27)
DEADLINE = "BAIBAI_ACQUISITION_DEADLINE"


def now() -> datetime:
    return datetime.now(UTC)


def coverage(transport: HTTPTransport, report: dict[str, object]) -> None:
    credentials = alpaca_paper_credentials_from_env()
    calendar, wire = receive_paper_calendar(
        SESSION, SESSION, credentials=credentials, transport=transport, clock=now
    )
    session = calendar.session(SESSION)
    if calendar.problem is not None or session is None or session.close_at > now():
        report.update(status="no_verified_close", calendar_problem=calendar.problem)
        if wire is not None:
            report["calendar_http_status"] = wire.response.status_code
        return
    report["closed_at"] = session.close_at.isoformat()
    report["status"] = "assets_unavailable"
    assets = receive_paper_us_assets(credentials=credentials, transport=transport, clock=now)
    inventory = prepare_alpaca_research_inventory(assets)
    keys = tuple(row.key for row in inventory.current.slice.rows)
    report.update(
        current_assets_received_at=assets.received_at.isoformat(),
        current_assets=len(assets.assets),
        current_assets_by_exchange=inventory.observed_by_exchange,
        excluded=inventory.excluded,
        status="no_price_targets",
    )
    if not keys:
        return
    batches = plan_alpaca_sip_daily_batches(keys, session_dates=(SESSION,), adjustment="raw")
    read, retry = paced_sip_bar_reader(credentials=credentials, transport=transport, clock=now)
    venues = {symbol: venue for venue, symbol in keys}
    totals = {venue: Counter(requested=0, received=0, confirmed_missing=0, unverified=0)
              for venue in sorted(set(venues.values()))}
    for venue in venues.values():
        totals[venue]["requested"] += 1
    run_id = uuid4()
    report["status"] = "checking_sip"
    stop = None
    failures: Counter[str] = Counter()
    last_http_errors: Counter[int] = Counter()
    invalid_reasons = Counter()
    untried = 0
    attempted = 0
    consecutive_transport_failures = 0
    for seq, batch in enumerate(batches, 1):
        capture = None
        if stop is None:
            attempted += 1
            tag = f"us-current-coverage-{run_id}-{seq}"
            try:
                capture = capture_daily_bars(batch.query, request_id=tag, transport=read)
                if retry(capture):
                    capture = capture_daily_bars(
                        batch.query, request_id=f"{tag}-retry", transport=read
                    )
            except AcquisitionDeadlineExceeded:
                stop = "budget_or_retry_wait"
        else:
            untried += 1
        checked = inspect_alpaca_sip_daily_batch(batch, capture)
        for outcome, pairs in (
            ("received", checked.received),
            ("confirmed_missing", checked.missing),
            ("unverified", checked.unverified),
        ):
            for symbol, _ in pairs:
                totals[venues[symbol]][outcome] += 1
        if checked.failure == "invalid_capture" and capture is not None:
            try:
                normalized = normalize_alpaca_daily_bars(capture)
            except (ValueError, ArithmeticError) as error:
                # Production parser uses fixed reason messages; never log provider symbols/rows.
                invalid_reasons[str(error).split(":")[0]] += 1
            else:
                zero = sum(row.volume == 0 for row in normalized)
                invalid_reasons["zero_volume" if zero else "other"] += 1
                invalid_reasons["zero_volume_rows"] += zero
            if sum(failures.values()) >= 9:
                stop = "diagnostic_10_invalid_batches"
        if checked.failure is not None:
            failures[checked.failure] += 1
        if capture is not None and capture.pages and capture.failure == "http_status":
            status = capture.pages[-1].response.status_code
            last_http_errors[status] += 1
            if status in {401, 403, 429}:
                stop = f"http_{status}"
        consecutive_transport_failures = (
            consecutive_transport_failures + 1 if checked.failure == "transport_error" else 0
        )
        if consecutive_transport_failures == 3:
            stop = "transport_unavailable"

    sums: Counter[str] = Counter()
    for counts in totals.values():
        sums.update(counts)
    if sums["requested"] != sum(sums[key] for key in ("received", "confirmed_missing", "unverified")):
        raise AssertionError("coverage count mismatch")
    report.update(
        status=("partial" if sums["unverified"] else "complete" if sums["received"] else "no_bars"),
        coverage=dict(sums),
        coverage_by_current_venue={venue: dict(counts) for venue, counts in totals.items()},
        planned_batches=len(batches),
        attempted_batches=attempted,
        unattempted_batches=untried,
        batch_failures=dict(failures),
        sampled_invalid_details=dict(invalid_reasons),
        last_http_status_by_failed_batch=dict(last_http_errors),
        stopped_on=stop,
    )


def main() -> int:
    report: dict[str, object] = {
        "status": "checking_calendar",
        "scope": "current_alpaca_assets_symbol_coverage_only",
        "price_session_ny": SESSION.isoformat(),
        "feed": "sip",
        "adjustment": "raw",
        "historical_listing_identity_verified": False,
        "production_written": False,
    }
    try:
        local_deadline = time() + 8 * 60
        prior_deadline = os.environ.get(DEADLINE)
        os.environ[DEADLINE] = str(
            min(local_deadline, float(prior_deadline)) if prior_deadline else local_deadline
        )
        with HTTPTransport(trust_env=False, retries=0) as transport:
            coverage(transport, report)
    except Exception as error:
        report["error_type"] = type(error).__name__
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())

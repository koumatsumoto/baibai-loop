"""Reconstruct prices from one fixed native selection, never a previous L2."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing, contextmanager, nullcontext
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import batched, groupby
from operator import itemgetter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pyarrow.parquet as pq  # type: ignore[import-untyped]

from baibai_engine.data_collection.providers.jquants.contracts import JQuantsRequest
from baibai_engine.data_collection.providers.jquants.full_day_native import (
    full_day_request_packs,
    require_visible_full_day_scopes,
)
from baibai_engine.data_collection.providers.jquants.price_native import (
    FixedPriceL1,
    PriceL1,
    prefetch_price_packs,
    price_pack_read_order,
    read_price_requests,
)
from baibai_engine.machine_analysis.generation.calendar_inputs import (
    VerifiedCalendarInput,
    calendar_day_session,
)
from baibai_engine.machine_analysis.generation.contracts import GenerationMetadata, InputSnapshot
from baibai_engine.machine_analysis.generation.price_inputs import (
    PRICE_PROJECTION_REVISION,
    SavedPriceProjectionRevisionMismatch,
    read_closed_price_days,
    read_price_input,
    rehydrate_price_input,
    retain_price_input,
    with_calendar_closures,
)
from baibai_engine.machine_analysis.generation.query import stream_generation_subjects
from baibai_engine.machine_analysis.observations.normalization import code_quality
from baibai_engine.machine_analysis.observations.prepared_day_rows import PreparedDayRows
from baibai_engine.machine_analysis.observations.prices.from_l1 import (
    PRICE_BAR_SCHEMA,
    PriceDay,
    PriceReceiptRow,
    price_bars_to_arrow,
    price_receipts_to_arrow,
    rebuild_price_days,
)
from baibai_engine.machine_analysis.observations.prices.jquants_normalization import (
    normalize_daily_bars,
)
from baibai_engine.machine_analysis.observations.prices.price_observation import classify_price_day
from baibai_engine.primitives.jquants_calendar import cash_equity_close_at
from baibai_engine.primitives.json import canonical_json
from baibai_engine.primitives.stocks import normalize_ticker
from baibai_engine.storage.json import write_json_atomic
from baibai_engine.storage.objects.r2 import Boto3R2Store, ObjectStore
from baibai_engine.storage.snapshots.models import CoverageStatus
from baibai_engine.storage.sqlite.source_cache.coverage import record_source_coverage
from baibai_jobs.integration.calendar_native import read_verified_saved_calendar, saved_interval
from baibai_jobs.integration.native_projection_cache import require_native_source_layout

_PRICE_PACK_PREFETCH = 3


def _days(start: date, end: date) -> tuple[date, ...]:
    if start > end:
        raise ValueError("invalid price rebuild interval")
    return tuple(start + timedelta(days=i) for i in range((end - start).days + 1))


def _months(days: Sequence[date]) -> Iterator[tuple[date, ...]]:
    months: dict[str, list[date]] = defaultdict(list)
    for day in sorted(days):
        months[day.strftime("%Y-%m")].append(day)
    yield from (tuple(group) for group in months.values())


def _native_batches(
    days: Sequence[date],
    *,
    scopes: dict[str, Any],
    receipts: dict[str, Any],
    reuse_adjacent_packs: bool = False,
) -> list[tuple[date, ...]]:
    """Avoid extra reads of any pack or extra batches; keep the existing 31-day bound."""
    monthly = list(_months(days))
    by_day = {
        day: frozenset(
            pack for _, pack in full_day_request_packs(scopes.get(day.isoformat(), {}), receipts)
        )
        for day in days
    }
    candidate: list[tuple[date, ...]] = []
    pending: tuple[date, ...] = ()
    for _, run in groupby(days, key=by_day.__getitem__):
        for part in batched(run, 31, strict=False):
            if len(pending) + len(part) > 31:
                candidate.append(pending)
                pending = ()
            pending += part
    if pending:
        candidate.append(pending)

    def decodes(batches: Sequence[tuple[date, ...]]) -> Counter[str]:
        return Counter(
            pack for batch in batches for pack in set().union(*(by_day[d] for d in batch))
        )

    if len(candidate) > len(monthly):
        return monthly
    planned_decodes, monthly_decodes = decodes(candidate), decodes(monthly)
    if not reuse_adjacent_packs:
        # Independent cold batches fetch and decode each pack afresh.
        return candidate if planned_decodes < monthly_decodes else monthly
    if not planned_decodes <= monthly_decodes:
        # Warm prefetch shares compressed bytes, but each batch still decodes them.
        return monthly

    def reads(batches: Sequence[tuple[date, ...]]) -> Counter[str]:
        return Counter(price_pack_read_order(scopes=scopes, receipts=receipts, batches=batches))

    # A split correction pack can weigh much more than several other packs.
    return candidate if reads(candidate) < reads(monthly) else monthly


def price_day_unresolved(item: PriceDay, scope: dict[str, Any]) -> bool:
    return bool(
        item.status in {"unavailable", "partial"}
        or item.incomplete_requests
        or scope.get("failure")
        or scope.get("held")
    )


def _retained_sql_text(raw: bytes) -> str | bytes:
    # A malformed TEXT value in this disposable projection cannot match native text.
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw


def _same_price_day(
    connection: sqlite3.Connection, day: str, rebuilt: tuple[tuple[Any, ...], ...]
) -> bool:
    retained = connection.execute(
        "SELECT * FROM jquants_daily_bars WHERE traded_at=? ORDER BY ticker", (day,)
    ).fetchall()
    # Bound this comparison to one day. Missing, extra or changed values require a rewrite.
    return len(retained) == len(rebuilt) and retained == sorted(rebuilt, key=itemgetter(0))


def model_input(
    store: ObjectStore,
    fixed: FixedPriceL1,
    *,
    as_of: date,
    evaluated_at: datetime,
    market: Path,
    calendar_input: InputSnapshot | VerifiedCalendarInput | None = None,
) -> InputSnapshot:
    """Replace the disposable SQLite projection and retain its exact native identity."""
    head = fixed.value()
    retained = [date.fromisoformat(day) for day in head["scopes"]]
    if not retained:
        raise ValueError("native price L1 has no retained source days")
    days = _days(min(retained), max(as_of, max(retained)))
    scopes = {day.isoformat(): head["scopes"].get(day.isoformat(), {}) for day in days}
    require_visible_full_day_scopes(scopes.values(), evaluated_at)
    scopes = with_calendar_closures(store, scopes, calendar_input, evaluated_at=evaluated_at)
    closed = {
        date.fromisoformat(day) for day, scope in scopes.items() if "closed_calendar" in scope
    }
    identities = {
        identity
        for scope in scopes.values()
        for field in ("adopted", "failure", "held")
        if (identity := scope.get(field))
    }
    selected = {
        "head_sha256": fixed.content_id,
        "as_of": as_of.isoformat(),
        "scopes": scopes,
        "receipts": {identity: head["receipts"][identity] for identity in sorted(identities)},
    }
    summary: dict[str, Any] = {
        "projection_revision": PRICE_PROJECTION_REVISION,
        "head_sha256": fixed.content_id,
        "retained_source_days": {
            "start": min(retained).isoformat(),
            "end": max(retained).isoformat(),
        },
        "selection_start": days[0].isoformat(),
        "selection_end": days[-1].isoformat(),
        "as_of": as_of.isoformat(),
        "adopted_requests": sum(bool(s.get("adopted")) for s in scopes.values()),
        "normal_empty_days": 0,
        "unavailable_days": 0,
        "partial_days": 0,
        "incomplete_days": 0,
        "failed_days": sum(bool(s.get("failure")) for s in scopes.values()),
        "held_days": sum(bool(s.get("held")) for s in scopes.values()),
        "closed_unrequested_days": len(closed),
    }
    ranges: list[dict[str, str]] = []
    required_unresolved = False
    uri = market.resolve().as_uri() + "?mode=rw"
    batches = _native_batches(
        days,
        scopes=head["scopes"],
        receipts=head["receipts"],
        reuse_adjacent_packs=True,
    )
    pack_reads = prefetch_price_packs(
        store,
        scopes=head["scopes"],
        receipts=head["receipts"],
        batches=batches,
        width=_PRICE_PACK_PREFETCH,
    )
    with closing(sqlite3.connect(uri, uri=True)) as connection, connection, pack_reads as read_pack:
        # Day-ordered inserts revisit ticker-first index pages. Bound the larger
        # cache to this disposable projection connection, not the stored schema.
        connection.execute("PRAGMA cache_size=-32768")
        connection.text_factory = _retained_sql_text
        # The disposable execution store is the staging area. Readers see the old
        # projection until every native page and the fixed selection have succeeded.
        connection.execute("BEGIN IMMEDIATE")
        require_native_source_layout(connection, source=FixedPriceL1.contract.source)
        prefilled = connection.execute("SELECT 1 FROM jquants_daily_bars LIMIT 1").fetchone()
        if prefilled:
            # Remove obsolete dates inside SQLite, even ill-formed TEXT in an old store.
            connection.execute("CREATE TEMP TABLE native_price_days(day TEXT PRIMARY KEY)")
            connection.executemany(
                "INSERT INTO native_price_days VALUES(?)", ((day.isoformat(),) for day in days)
            )
            connection.execute(
                "DELETE FROM jquants_daily_bars WHERE traded_at IN ("
                "SELECT traded_at FROM jquants_daily_bars GROUP BY traded_at "
                "EXCEPT SELECT day FROM native_price_days)"
            )
        connection.execute("DELETE FROM source_coverage WHERE source='jquants_daily_bars'")
        for batch in batches:
            prepared = PreparedDayRows("daily_bars", normalize_daily_bars)
            requests = tuple(
                read_price_requests(
                    store,
                    scopes=head["scopes"],
                    receipts=head["receipts"],
                    days=batch,
                    consume=prepared.consume,
                    read_pack=read_pack,
                )
            )
            if any(
                item.last_received_at is not None and item.last_received_at > evaluated_at
                for item in requests
            ):
                raise ValueError("price input contains receipts later than the evaluation clock")
            received_at = {
                r.request_id: r.request.received_at.isoformat() for r in requests if r.request
            }
            results = rebuild_price_days(requests, days=batch, prepared=prepared)
            for day, item in results.items():
                key = day.isoformat()
                if not prefilled or not _same_price_day(connection, key, item.rows):
                    if prefilled:
                        connection.execute(
                            "DELETE FROM jquants_daily_bars WHERE traded_at=?", (key,)
                        )
                    connection.executemany(
                        "INSERT INTO jquants_daily_bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        item.rows,
                    )
                scope = scopes[key]
                failed = bool(scope.get("failure") or scope.get("held") or item.incomplete_requests)
                record_source_coverage(
                    connection,
                    source="jquants_daily_bars",
                    coverage_key="native:" + key,
                    coverage_start=key,
                    coverage_end=key,
                    record_count=item.received_row_count,
                    status="partial" if failed and item.status == "ok" else item.status,
                    fetched_at_utc=received_at.get(item.request_id or "")
                    or scope.get("confirmed_at")
                    or scope.get("last_attempt_at")
                    or evaluated_at.isoformat(),
                    error="native acquisition unresolved" if failed else None,
                )
                unresolved = price_day_unresolved(item, scope)
                required_unresolved = required_unresolved or (unresolved and day not in closed)
                summary["normal_empty_days"] += int(
                    not unresolved
                    and not item.received_row_count
                    and item.request_id is not None
                    and not item.rejected_count
                    and not item.excluded_count
                )
                summary["unavailable_days"] += int(item.status == "unavailable")
                summary["partial_days"] += int(item.status == "partial")
                summary["incomplete_days"] += int(bool(item.incomplete_requests))
                if unresolved:
                    if ranges and date.fromisoformat(ranges[-1]["end"]) + timedelta(days=1) == day:
                        ranges[-1]["end"] = day.isoformat()
                    else:
                        ranges.append({"start": day.isoformat(), "end": day.isoformat()})
            # Release raw pages and normalized rows before loading the next batch.
            del requests, prepared, results
        for name, field, operation in (
            ("oldest_confirmed_at", "confirmed_at", min),
            ("latest_confirmed_at", "confirmed_at", max),
            ("latest_changed_at", "changed_at", max),
        ):
            stamps = [s[field] for s in scopes.values() if s.get(field)]
            summary[name] = operation(stamps) if stamps else None
        summary["unresolved_ranges"] = ranges[:12]
        summary["additional_unresolved_ranges"] = max(0, len(ranges) - 12)
        summary["raw_coverage_status"] = "partial" if ranges else "complete"
        summary["coverage_status"] = "partial" if required_unresolved else "complete"
        selected["summary"] = summary
        descriptor = retain_price_input(store, selected)
        digest = hashlib.sha256(canonical_json(descriptor).encode()).hexdigest()
        identity = InputSnapshot(
            kind="native_l1",
            reference="jquants-price-" + digest,
            sha256=digest,
            descriptor=descriptor,
        )
    return identity


@contextmanager
def _cold_price_output(output: Path, *, include_head: bool = False) -> Iterator[Path]:
    if output.exists(follow_symlinks=False):
        raise FileExistsError(f"price rebuild output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".price-rebuild-", dir=output.parent) as directory:
        staged = Path(directory)
        yield staged
        # mkdir must not replace even an empty directory claimed by another rebuild.
        output.mkdir()
        names = ("daily_bars.parquet", "price_receipt_status.parquet")
        for name in (*names, "head.json") if include_head else names:
            (staged / name).rename(output / name)
        (staged / "input.json").rename(output / "input.json")


def _write_cold_price_parquet(
    store: ObjectStore,
    *,
    scopes: dict[str, Any],
    receipts: dict[str, Any],
    batches: Iterable[Sequence[date]],
    staged: Path,
    saved_selection: bool,
) -> dict[str, Any]:
    counts: dict[str, Any] = {
        "days": 0,
        "rows": 0,
        "unavailable": 0,
        "partial": 0,
        "incomplete": 0,
    }
    if saved_selection:
        counts.update(failed=0, held=0, closed_unrequested=0)
    complete = raw_complete = True
    status_rows: list[PriceReceiptRow] = []
    with pq.ParquetWriter(staged / "daily_bars.parquet", PRICE_BAR_SCHEMA) as writer:
        for batch in batches:
            closed = (
                read_closed_price_days(
                    store, {day.isoformat(): scopes[day.isoformat()] for day in batch}
                )
                if saved_selection
                else set()
            )
            requests = read_price_requests(store, scopes=scopes, receipts=receipts, days=batch)
            results = rebuild_price_days(requests, days=batch)
            bars = price_bars_to_arrow(results.values())
            if bars.num_rows:
                writer.write_table(bars)
            counts["rows"] += bars.num_rows
            counts["days"] += len(batch)
            for day, item in results.items():
                scope = scopes.get(day.isoformat(), {})
                unresolved = price_day_unresolved(item, scope)
                raw_complete = raw_complete and not unresolved
                complete = complete and (not unresolved or day in closed)
                counts["unavailable"] += int(item.status == "unavailable")
                counts["partial"] += int(item.status == "partial")
                counts["incomplete"] += int(bool(item.incomplete_requests))
                if saved_selection:
                    counts["failed"] += int(bool(scope.get("failure")))
                    counts["held"] += int(bool(scope.get("held")))
                    counts["closed_unrequested"] += int(day in closed)
                status_rows.append(item.receipt_row())
    counts["coverage_status"] = "complete" if complete else "partial"
    raw_coverage: CoverageStatus = "complete" if raw_complete else "partial"
    if saved_selection:
        counts["raw_coverage_status"] = raw_coverage
    pq.write_table(
        price_receipts_to_arrow(status_rows, l1_coverage_status=raw_coverage),
        staged / "price_receipt_status.parquet",
    )
    return counts


def rebuild_saved_input(
    store: ObjectStore, saved: InputSnapshot | bytes, *, start: date, end: date, output: Path
) -> dict[str, Any]:
    """Cold rebuild from immutable selection metadata and packs, without latest or L2."""
    fixed, _ = rehydrate_price_input(saved)
    days = _days(start, end)
    record = fixed.as_saved_record()
    descriptor = record["descriptor"]
    with _cold_price_output(output) as staged:
        selected = read_price_input(store, descriptor, days=days)
        scopes, receipts = selected["scopes"], selected["receipts"]
        # Keep closure proofs with their month: a failed price read must not fetch later proofs.
        batches = (
            _months(days)
            if any("closed_calendar" in scope for scope in scopes.values())
            else _native_batches(days, scopes=scopes, receipts=receipts)
        )
        result = _write_cold_price_parquet(
            store,
            scopes=scopes,
            receipts=receipts,
            batches=batches,
            staged=staged,
            saved_selection=True,
        )
        write_json_atomic(
            staged / "input.json",
            {
                "saved_input": record,
                "source_head_sha256": descriptor["head_sha256"],
                "start": start.isoformat(),
                "end": end.isoformat(),
                **selected,
            },
        )
    return result


def rebuild(
    store: ObjectStore, fixed: FixedPriceL1, *, start: date, end: date, output: Path
) -> dict[str, Any]:
    """Rebuild an explicit interval directly from exact head bytes, without an execution DB."""
    days = _days(start, end)
    head = fixed.value()
    scopes = head["scopes"]
    receipts = head["receipts"]
    with _cold_price_output(output, include_head=True) as staged:
        result = _write_cold_price_parquet(
            store,
            scopes=scopes,
            receipts=receipts,
            batches=_native_batches(days, scopes=scopes, receipts=receipts),
            staged=staged,
            saved_selection=False,
        )
        (staged / "head.json").write_bytes(fixed.payload)
        write_json_atomic(
            staged / "input.json",
            {
                "head_sha256": fixed.content_id,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "acquisition": {day.isoformat(): scopes.get(day.isoformat(), {}) for day in days},
            },
        )
    return result


# Only explicitly requested native fields, including absent-vs-null and source code.
_SELECTED_PRICE_FIELDS = ("Code", "Date", "O", "H", "L", "C", "Vo", "Va", "AdjFactor", "ExRT")


def _selected_rows(
    records: Sequence[dict[str, Any]], projection: PriceDay | None, tickers: Sequence[str]
) -> list[dict[str, Any]]:
    by_ticker: dict[str, list[dict[str, Any]]] = {ticker: [] for ticker in tickers}
    for raw in records:
        ticker, status = code_quality(raw.get("Code"), require_text=True)
        if status == "ok" and ticker is not None and ticker in by_ticker:
            by_ticker[ticker].append(raw)
    projected = {} if projection is None else {row[0]: row for row in projection.rows}
    rows = []
    for ticker, originals in by_ticker.items():
        row = projected.get(ticker)
        if projection is None:
            state = "unavailable"
        elif row is None:
            state = "invalid" if originals else "missing"
        elif len(originals) > 1 and normalize_daily_bars(originals).rejected_count:
            # An invalid competing row for this very ticker is not a proven
            # unique observation. Unrelated rejected rows do not erase a valid one.
            state = "invalid"
        else:
            state = classify_price_day(row[2:8])
        rows.append(
            {
                "ticker": ticker,
                "state": state,
                "reported_rows": [
                    {field: raw[field] for field in _SELECTED_PRICE_FIELDS if field in raw}
                    for raw in originals
                ],
            }
        )
    return rows


def _unavailable_rows(tickers: Sequence[str]) -> list[dict[str, Any]]:
    return [{"ticker": ticker, "state": "unavailable", "reported_rows": []} for ticker in tickers]


def _buy_limit_argument(value: str) -> tuple[str, Decimal]:
    try:
        ticker, price = value.split("=", 1)
        limit = Decimal(price)
        if limit.is_finite() and limit > 0:
            return normalize_ticker(ticker), limit
    except (ValueError, InvalidOperation):
        pass
    raise argparse.ArgumentTypeError("buy limit must be TICKER=positive finite JPY price")


def _reported_decimal(value: object) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _has_reported_action_basis(raw: dict[str, Any]) -> bool:
    factor = _reported_decimal(raw.get("AdjFactor"))
    if "ExRT" not in raw or factor is None or factor <= 0:
        return False
    kind = raw["ExRT"]
    return factor == 1 if kind is None else str(kind).strip() in {"1", "2", "3"}


def _selected_buy_limit_summaries(
    days: Sequence[dict[str, Any]], limits: Sequence[tuple[str, Decimal]]
) -> list[dict[str, Any]]:
    """Count literal saved opens and lows, not fills, in the verified window."""
    result = []
    calendar = Counter(day["calendar"]["state"] for day in days)
    for ticker, limit in limits:
        prices: Counter[str] = Counter()
        comparisons = {"below": 0, "equal": 0, "above": 0}
        opening_comparisons = {"below": 0, "equal": 0, "above": 0}
        incomplete, share_actions, rights, unproved = [], [], [], []
        for day in days:
            if day["calendar"]["state"] != "open":
                continue
            session = day["date"]
            price = day["price"]
            row = next(row for row in price["rows"] if row["ticker"] == ticker)
            prices[row["state"]] += 1
            if not price["complete"]:
                incomplete.append(session)
            originals = row["reported_rows"]
            kinds = {str(raw.get("ExRT")).strip() for raw in originals}
            if kinds & {"1", "2"}:
                share_actions.append(session)
            if "3" in kinds:
                rights.append(session)
            # A missing factor/event, unknown action kind or other adjustment
            # does not prove that one nominal buy limit is comparable over the window.
            if not originals or not all(_has_reported_action_basis(raw) for raw in originals):
                unproved.append(session)
                continue
            if row["state"] == "priced":
                lows = {_reported_decimal(raw.get("L")) for raw in originals}
                if len(lows) != 1 or None in lows:
                    unproved.append(session)
                    continue
                low = lows.pop()
                assert low is not None
                comparisons["below" if low < limit else "equal" if low == limit else "above"] += 1
                openings = {_reported_decimal(raw.get("O")) for raw in originals}
                if len(openings) == 1 and None not in openings:
                    opening = openings.pop()
                    assert opening is not None
                    if opening >= low:
                        opening_comparisons[
                            "below" if opening < limit else "equal" if opening == limit else "above"
                        ] += 1
        comparable = (
            calendar["open"] > 0
            and not calendar["unknown"]
            and not (incomplete or share_actions or rights or unproved)
            and prices["priced"] + prices["no_trade"] == calendar["open"]
        )
        result.append(
            {
                "ticker": ticker,
                "limit_yen": str(limit),
                "calendar_days": {
                    state: calendar[state] for state in ("open", "closed", "unknown")
                },
                "open_price_rows": {
                    state: prices[state]
                    for state in (
                        "priced",
                        "no_trade",
                        "missing",
                        "mixed",
                        "invalid",
                        "unavailable",
                    )
                },
                "incomplete_source_dates": incomplete,
                "reported_share_action_dates": share_actions,
                "reported_rights_action_dates": rights,
                "unproved_comparison_dates": unproved,
                # Explicit no-trade sessions are known not to touch a price, and
                # remain in the exchange-open denominator. Unknowns never disappear.
                "reported_low_comparison": (
                    {
                        **comparisons,
                        "no_trade": prices["no_trade"],
                        "open_sessions": calendar["open"],
                    }
                    if comparable
                    else None
                ),
                "reported_open_comparison": (
                    {
                        **opening_comparisons,
                        "no_trade": prices["no_trade"],
                        "open_sessions": calendar["open"],
                    }
                    if comparable and sum(opening_comparisons.values()) == prices["priced"]
                    else None
                ),
            }
        )
    return result


def selected_price_window(
    store: ObjectStore | Path,
    metadata: GenerationMetadata,
    *,
    tickers: Sequence[str],
    start: date,
    end: date,
    known_at: datetime,
    buy_limits: Sequence[tuple[str, Decimal]] = (),
) -> dict[str, Any]:
    """Read literal prices from one fixed JP generation, not a new price projection."""
    tickers = tuple(normalize_ticker(ticker) for ticker in tickers)
    if not tickers or len(set(tickers)) != len(tickers):
        raise ValueError("selected price window requires distinct tickers")
    if any(
        ticker not in tickers or not value.is_finite() or value <= 0 for ticker, value in buy_limits
    ) or len(set(buy_limits)) != len(buy_limits):
        raise ValueError("buy limits require distinct selected ticker/positive price pairs")
    if (
        metadata.market != "JP"
        or known_at.utcoffset() is None
        or metadata.evaluation_time > known_at
        or end > metadata.as_of
    ):
        raise ValueError("selected price window is outside its fixed JP evaluation")
    days = _days(start, end)
    price, calendar = metadata.inputs.get("price"), metadata.inputs.get("calendar")
    if price is None or calendar is None:
        raise ValueError("selected price window requires saved price and calendar inputs")
    fixed, (first, last) = rehydrate_price_input(price)
    calendar_first, calendar_last = saved_interval(calendar)
    descriptor = fixed.as_saved_record()["descriptor"]
    price_as_of = descriptor.get("as_of")
    if not isinstance(price_as_of, str) or not max(first, calendar_first) <= start <= end <= min(
        last, calendar_last, date.fromisoformat(price_as_of)
    ):
        raise ValueError("selected price window is outside its saved input intervals")

    # Both descriptors and the requested range are fixed before any original read.
    calendar_clocks: dict[str, datetime | None] = {}
    calendar_selection = read_verified_saved_calendar(
        store,
        calendar,
        days=days,
        through=metadata.evaluation_time,
        received_at_by_request=calendar_clocks,
    )
    selection = read_price_input(store, descriptor, days=days)
    scopes, receipts = selection["scopes"], selection["receipts"]
    require_visible_full_day_scopes(scopes.values(), metadata.evaluation_time)
    identities: dict[str, str] = {}
    for day, scope in scopes.items():
        for role in ("adopted", "failure", "held"):
            if (identity := scope.get(role)) and identities.setdefault(identity, day) != day:
                raise ValueError("price receipt belongs to multiple selected days")
    projections: dict[str, dict[str, Any]] = {
        day.isoformat(): {
            "projection_status": "unavailable",
            "complete": False,
            "rows": _unavailable_rows(tickers),
        }
        for day in days
    }
    price_receipts: dict[str, Any] = {}

    # The existing reader groups every requested identity by its immutable pack in
    # one walk. Rebuild a single adopted request at a time, keeping only requested
    # rows, not a year's worth of decoded all-market bodies. For ordinary small
    # requests reuse the decoded records supplied by the native owner.
    pending: tuple[str, JQuantsRequest, list[dict[str, Any]]] | None = None

    def capture(identity: str, request: JQuantsRequest, records: list[dict[str, Any]]) -> None:
        nonlocal pending
        pending = identity, request, records

    for item in read_price_requests(
        store, scopes=scopes, receipts=receipts, days=days, consume=capture
    ):
        identity = item.request_id
        raw_day = identities.get(identity)
        if raw_day is None or item.first_query != {"date": raw_day}:
            raise ValueError("price receipt differs from its selected day")
        if item.last_received_at is None or item.last_received_at > metadata.evaluation_time:
            raise ValueError("price receipt is later than its selected evaluation")
        scope = scopes[raw_day]
        request = item.request
        held = identity == scope.get("held")
        price_receipts[identity] = {
            **receipts[identity],
            "status": "held" if held else "complete" if request is not None else "incomplete",
            "raw_verified": not held,
            # An unsuccessful attempt can have no page receipt. Do not manufacture
            # an observed HTTP clock from its attempt time.
            "last_observed_at": item.last_received_at.isoformat(),
            "received_at": request.received_at.isoformat() if request is not None else None,
        }
        decoded, pending = pending, None
        if identity != scope.get("adopted") or request is None:
            continue
        day = date.fromisoformat(raw_day)
        records = (
            decoded[2]
            if decoded is not None and decoded[0] == identity and decoded[1] is request
            else request.records()
        )
        if request.received_at < cash_equity_close_at(day):
            projections[raw_day]["projection_status"] = "provisional"
            projections[raw_day]["rows"] = _selected_rows(records, None, tickers)
            continue
        prepared = PreparedDayRows("daily_bars", normalize_daily_bars)
        prepared.consume(identity, request, records)
        projection = rebuild_price_days((item,), days=(day,), prepared=prepared)[day]
        if projection.request_id != identity:
            raise ValueError("price projection differs from its selected receipt")
        projections[raw_day] = {
            "projection_status": projection.status,
            "complete": not price_day_unresolved(projection, scope),
            "rejected_count": projection.rejected_count,
            "excluded_count": projection.excluded_count,
            "rows": _selected_rows(records, projection, tickers),
        }
    if price_receipts.keys() != identities.keys():
        raise ValueError("price receipt evidence omits selected identities")

    rows = []
    for day in days:
        key = day.isoformat()
        calendar_scope = calendar_selection["scopes"][key]
        session = calendar_day_session(calendar_scope)
        rows.append(
            {
                "date": key,
                "calendar": {
                    "state": "open"
                    if session is True
                    else "closed"
                    if session is False
                    else "unknown",
                    "scope": calendar_scope,
                },
                "price": {**projections[key], "scope": scopes[key]},
            }
        )
    return {
        "market": "JP",
        "generation_id": metadata.generation_id,
        "as_of": metadata.as_of.isoformat(),
        "evaluation_time": metadata.evaluation_time.isoformat(),
        "known_at": known_at.isoformat(),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "tickers": tickers,
        "price_basis": "unadjusted_jquants_daily",
        "inputs": {
            "price": price.model_dump(mode="json"),
            "calendar": calendar.model_dump(mode="json"),
        },
        "price_receipts": price_receipts,
        "calendar_receipts": {
            identity: {
                **receipt,
                "raw_verified": identity in calendar_clocks,
                "received_at": (
                    stamp.isoformat()
                    if (stamp := calendar_clocks.get(identity)) is not None
                    else None
                ),
            }
            for identity, receipt in calendar_selection["receipts"].items()
        },
        "days": rows,
        **(
            {"buy_limit_comparisons": _selected_buy_limit_summaries(rows, buy_limits)}
            if buy_limits
            else {}
        ),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs rebuild-price-native", description=__doc__)
    parser.add_argument(
        "--saved-input",
        type=Path,
        help="Rebuild a preserved InputSnapshot without reading the current price head.",
    )
    parser.add_argument(
        "--work-directory",
        type=Path,
        help=(
            "Work path, not an archived head. If saved input is omitted, "
            "capture the current L1 head at startup."
        ),
    )
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--generation-id", help="Read a selected historical window from this exact JP generation."
    )
    parser.add_argument("--runs-path", type=Path, help="Fixed local Runs for the selected read.")
    parser.add_argument(
        "--native-mirror",
        type=Path,
        help="read only the fixed price/calendar originals in this local mirror (selected mode)",
    )
    parser.add_argument(
        "--ticker", action="append", default=[], help="Selected primary issue code; repeat."
    )
    parser.add_argument(
        "--buy-limit",
        type=_buy_limit_argument,
        action="append",
        default=[],
        help="Optional reported-low comparison, TICKER=JPY price; repeat in selected mode.",
    )
    parser.add_argument(
        "--known-at", type=datetime.fromisoformat, help="Explicit cutoff for the selected read."
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    selected = bool(
        args.generation_id
        or args.runs_path
        or args.ticker
        or args.known_at
        or args.buy_limit
        or args.native_mirror
    )
    if selected:
        if not (args.generation_id and args.runs_path and args.ticker and args.known_at) or (
            args.saved_input is not None
            or args.work_directory is not None
            or args.output is not None
        ):
            parser.error(
                "selected window requires --generation-id, --runs-path, --ticker and --known-at "
                "only with --start/--end"
            )
    elif args.work_directory is None or args.output is None:
        parser.error("whole rebuild requires --work-directory and --output")
    try:
        metadata = None
        if selected:
            with stream_generation_subjects(
                args.generation_id, subjects=(), model_ids=(), path=args.runs_path, market="JP"
            ) as saved:
                if saved is None:
                    raise ValueError("selected JP generation is unavailable")
                metadata = saved[0]
        with (
            nullcontext(args.native_mirror)
            if args.native_mirror is not None
            else closing(Boto3R2Store(bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores"))
        ) as store:
            if metadata is not None:
                result = selected_price_window(
                    store,
                    metadata,
                    tickers=args.ticker,
                    start=args.start,
                    end=args.end,
                    known_at=args.known_at,
                    buy_limits=args.buy_limit,
                )
            else:
                assert not isinstance(store, Path)
                assert args.work_directory is not None
                assert args.output is not None
                if args.saved_input is not None:
                    result = rebuild_saved_input(
                        store,
                        args.saved_input.read_bytes(),
                        start=args.start,
                        end=args.end,
                        output=args.output,
                    )
                else:
                    fixed = PriceL1(store, args.work_directory).fixed()
                    result = rebuild(
                        store, fixed, start=args.start, end=args.end, output=args.output
                    )
            print(json.dumps(result, allow_nan=False) if selected else json.dumps(result))
    except SavedPriceProjectionRevisionMismatch as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception as error:
        print(f"price native rebuild failed: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

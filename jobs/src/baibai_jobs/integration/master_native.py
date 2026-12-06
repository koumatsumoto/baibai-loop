"""Select and validate retained J-Quants listing inputs for active consumers."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from typing import Any

from pydantic import JsonValue

from baibai_engine.data_collection.providers.jquants.contracts import RetainedRequest
from baibai_engine.data_collection.providers.jquants.full_day_native import (
    require_visible_full_day_scopes,
)
from baibai_engine.data_collection.providers.jquants.master_native import (
    FixedMasterL1,
    read_master_requests,
)
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.generation.full_day_inputs import EmptyFullDayInput
from baibai_engine.machine_analysis.generation.master_inputs import (
    INPUT_FORMAT,
    read_master_input,
    retain_master_input,
)
from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.prices.calendar_context import (
    confirmed_closed_master_bases,
)
from baibai_engine.machine_analysis.observations.stocks.master_snapshot import (
    MASTER_SOURCE,
    MASTER_VALIDATION_ERROR_PREFIX,
    master_coverage_key,
    validate_master_snapshot,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.r2 import ObjectStore
from baibai_engine.storage.sqlite.source_cache.coverage import (
    covered_intervals,
    record_source_coverage,
)
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only


def _project(
    projection: sqlite3.Connection,
    requests: Iterable[RetainedRequest],
    *,
    scopes: dict[str, Any],
    evaluated_at: datetime | None = None,
    required_snapshot: str | None = None,
) -> dict[str, Any]:
    """Validate each adopted whole snapshot before exposing any replacement rows."""
    projection.execute(
        "CREATE TEMP TABLE master_receipt_status("
        "day TEXT PRIMARY KEY, request_id TEXT, status TEXT NOT NULL, row_count INTEGER NOT NULL,"
        "failed INTEGER NOT NULL, held INTEGER NOT NULL, confirmed_at TEXT, last_attempt_at TEXT,"
        "error TEXT)"
    )
    adopted = {scope["adopted"]: day for day, scope in scopes.items() if scope.get("adopted")}
    existing = projection.execute("SELECT 1 FROM jquants_master_snapshots LIMIT 1").fetchone()
    insert = "INSERT INTO jquants_master_snapshots VALUES (?,?,?)"
    if existing:
        insert += (
            " ON CONFLICT(snapshot_date,security_code) DO UPDATE"
            " SET record_json=excluded.record_json"
            " WHERE record_json IS NOT excluded.record_json"
        )
    counts: dict[str, int] = {}
    invalid: dict[str, str] = {}
    for item in requests:
        if (
            evaluated_at is not None
            and item.last_received_at is not None
            and item.last_received_at > evaluated_at
        ):
            raise ValueError("master input contains receipts later than the evaluation clock")
        day = adopted.get(item.request_id)
        if day is None:
            continue  # Failure and held receipts never replace the retained adopted snapshot.
        if item.request is None or item.error is not None:
            raise ValueError("adopted master request is incomplete")
        if (
            item.request.source != "master"
            or set(item.request.params) != {"date"}
            or date.fromisoformat(item.request.params["date"]) != date.fromisoformat(day)
        ):
            raise ValueError("adopted master request differs from its fixed date")
        try:
            snapshot = validate_master_snapshot(item.request.records(), date.fromisoformat(day))
        except JQuantsProviderError as error:
            # An old bad receipt must not poison all later current-date acquisitions.
            # It remains an explicit unavailable boundary, never a valid empty snapshot.
            closed = scopes[day].get("closed_basis")
            if day == required_snapshot and not closed:
                raise
            prefix = "closed master request: " if closed else MASTER_VALIDATION_ERROR_PREFIX
            invalid[day] = prefix + str(error)
            continue
        if day in counts:
            raise ValueError("duplicate adopted master request")
        if existing:
            # The native snapshot includes non-common securities and unknown fields.
            # Old codes absent from that whole snapshot cannot remain in this day.
            projection.execute(
                "DELETE FROM jquants_master_snapshots WHERE snapshot_date=? "
                "AND security_code NOT IN (SELECT value FROM json_each(?))",
                (day, json.dumps([code for _, code, _ in snapshot.rows])),
            )
        projection.executemany(insert, snapshot.rows)
        counts[day] = snapshot.persisted_count
    if set(counts) | set(invalid) != set(adopted.values()):
        raise ValueError("native master selection lacks an adopted request")
    selected_snapshot = required_snapshot
    if required_snapshot in invalid and scopes[required_snapshot].get("closed_basis"):
        # A verified closed request is not a new usable universe. Preserve a
        # valid holiday snapshot on later business days, but skip closed failures.
        selected_snapshot = max(
            (
                day
                for day in adopted.values()
                if day <= required_snapshot
                and not (day in invalid and scopes[day].get("closed_basis"))
            ),
            default=None,
        )
        if selected_snapshot in invalid:
            raise JQuantsProviderError(invalid[selected_snapshot])
    invalid_dates = sorted(day for day in invalid if not scopes[day].get("closed_basis"))
    summary: dict[str, Any] = {
        "snapshot_days": len(scopes),
        "adopted_requests": len(adopted),
        "rows": sum(counts.values()),
        "selected_snapshot_date": selected_snapshot,
        "unavailable_days": 0,
        "partial_days": 0,
        "failed_days": 0,
        "held_days": 0,
        "invalid_days": len(invalid_dates),
        "invalid_snapshot_dates": invalid_dates[:12],
        "additional_invalid_snapshot_dates": max(0, len(invalid_dates) - 12),
        "closed_snapshot_days": sum(bool(scope.get("closed_basis")) for scope in scopes.values()),
    }
    for day, scope in sorted(scopes.items()):
        failed, held = bool(scope.get("failure")), bool(scope.get("held"))
        status = "unavailable" if day not in counts else "partial" if failed or held else "ok"
        projection.execute(
            "INSERT INTO master_receipt_status VALUES (?,?,?,?,?,?,?,?,?)",
            (
                day,
                scope.get("adopted"),
                status,
                counts.get(day, 0),
                int(failed),
                int(held),
                scope.get("confirmed_at"),
                scope.get("last_attempt_at"),
                invalid.get(day),
            ),
        )
        summary["unavailable_days"] += int(status == "unavailable")
        summary["partial_days"] += int(status == "partial")
        summary["failed_days"] += int(failed)
        summary["held_days"] += int(held)
    summary["coverage_status"] = (
        "partial" if summary["unavailable_days"] or summary["partial_days"] else "complete"
    )
    return summary


def fixed_input(
    store: ObjectStore,
    fixed: FixedMasterL1,
    *,
    as_of: date,
    evaluated_at: datetime,
    days: Sequence[date] | None = None,
    closed_bases: Mapping[date, date] | None = None,
    immediate_full_replay: bool = False,
) -> InputSnapshot:
    """Retain acquisition membership and state without decoding any source pack."""
    head = fixed.value()
    scopes = head["scopes"]
    if not isinstance(scopes, dict):
        raise ValueError("native master L1 scopes must be an object")
    if days is not None:
        if any(day.isoformat() not in scopes for day in days):
            raise ValueError("native master has no retained requested snapshot date")
        scopes = {day.isoformat(): scopes[day.isoformat()] for day in days}
    if not scopes:
        raise EmptyFullDayInput("native master L1 has no retained snapshot dates")
    closed_bases = closed_bases or {}
    scopes = {
        day: {**scope, "closed_basis": closed_bases[date.fromisoformat(day)].isoformat()}
        if date.fromisoformat(day) in closed_bases
        else dict(scope)
        for day, scope in scopes.items()
    }
    require_visible_full_day_scopes(scopes.values(), evaluated_at)
    basis = closed_bases.get(as_of, as_of)
    retained_days = sorted(scopes)
    identities = {
        identity
        for scope in scopes.values()
        for field in ("adopted", "failure", "held")
        if (identity := scope.get(field))
    }
    adopted = [day for day, scope in scopes.items() if scope.get("adopted")]
    current = max((day for day in adopted if day <= basis.isoformat()), default=None)
    summary: dict[str, Any] = {
        "selection_start": retained_days[0],
        "selection_end": retained_days[-1],
        "as_of": as_of.isoformat(),
        "evaluated_at": evaluated_at.isoformat(),
        "master_basis_date": basis.isoformat(),
        "snapshot_days": len(scopes),
        "adopted_requests": len(adopted),
        "snapshot_date": current,
        "snapshot_status": "unavailable"
        if current is None
        else "exact_date"
        if current == as_of.isoformat()
        else "prior_snapshot",
        "unavailable_days": sum(not scope.get("adopted") for scope in scopes.values()),
        "partial_days": sum(
            bool(scope.get("adopted") and (scope.get("failure") or scope.get("held")))
            for scope in scopes.values()
        ),
        "failed_days": sum(bool(scope.get("failure")) for scope in scopes.values()),
        "held_days": sum(bool(scope.get("held")) for scope in scopes.values()),
    }
    summary["coverage_status"] = (
        "partial" if summary["unavailable_days"] or summary["partial_days"] else "complete"
    )
    for name, field, operation in (
        ("oldest_confirmed_at", "confirmed_at", min),
        ("latest_confirmed_at", "confirmed_at", max),
        ("latest_changed_at", "changed_at", max),
    ):
        stamps = [scope[field] for scope in scopes.values() if scope.get(field)]
        summary[name] = operation(stamps) if stamps else None
    descriptor = retain_master_input(
        store,
        {
            "head_sha256": fixed.content_id,
            "as_of": as_of.isoformat(),
            "scopes": scopes,
            "receipts": {identity: head["receipts"][identity] for identity in identities},
            "summary": summary,
        },
        immediate_full_replay=immediate_full_replay,
    )
    digest = hashlib.sha256(canonical_json(descriptor).encode()).hexdigest()
    return InputSnapshot(
        kind="native_l1", reference="jquants-master-" + digest, sha256=digest, descriptor=descriptor
    )


def model_input(
    store: ObjectStore,
    fixed: FixedMasterL1,
    *,
    as_of: date,
    evaluated_at: datetime,
    market: Path,
) -> InputSnapshot:
    """Replace disposable master history, preserving all native records and sparse dates."""
    with closing(connect_read_only(market)) as connection:
        connection.execute("BEGIN")
        closed_bases = confirmed_closed_master_bases(
            {
                date.fromisoformat(str(day)): str(division)
                for day, division in connection.execute(
                    "SELECT day,holiday_division FROM jquants_market_calendar"
                )
            },
            coverage=covered_intervals(connection, "jquants_market_calendar"),
        )
    saved = fixed_input(
        store,
        fixed,
        as_of=as_of,
        evaluated_at=evaluated_at,
        closed_bases=closed_bases,
        immediate_full_replay=True,
    )
    days = tuple(date.fromisoformat(day) for day in sorted(fixed.value()["scopes"]))
    result = materialize_saved_input(store, saved, market=market, days=days, replace_all=True)
    descriptor = dict(_descriptor(saved))
    summary = descriptor["summary"]
    assert isinstance(summary, dict)
    selected = result.pop("selected_snapshot_date")
    descriptor["summary"] = {
        **summary,
        **result,
        "snapshot_date": selected,
        "snapshot_status": "unavailable"
        if selected is None
        else "exact_date"
        if selected == as_of.isoformat()
        else "prior_snapshot",
    }
    digest = hashlib.sha256(canonical_json(descriptor).encode()).hexdigest()
    return InputSnapshot(
        kind="native_l1", reference="jquants-master-" + digest, sha256=digest, descriptor=descriptor
    )


def materialize_saved_input(
    store: ObjectStore,
    saved: InputSnapshot,
    *,
    market: Path,
    days: Sequence[date],
    replace_all: bool = False,
    require_resolved: bool = False,
) -> dict[str, Any]:
    """Project fixed requested snapshots for preflight or the whole normal generation."""
    saved_interval(saved)
    selected = read_master_input(store, _descriptor(saved), days=days)
    scopes = selected["scopes"]
    if require_resolved and any(
        not (scope := scopes.get(day.isoformat(), {})).get("adopted")
        or scope.get("failure")
        or scope.get("held")
        for day in days
    ):
        raise ValueError("native master replay acquisition is unresolved")
    if any(day.isoformat() not in scopes for day in days):
        raise ValueError("native master has no retained requested snapshot date")
    summary = _descriptor(saved)["summary"]
    assert isinstance(summary, dict)
    clock = summary["evaluated_at"]
    if not isinstance(clock, str):
        raise ValueError("native master selection requires its evaluation clock")
    evaluated_at = datetime.fromisoformat(clock)
    require_visible_full_day_scopes(scopes.values(), evaluated_at)
    # This execution copy is the staging area. No reader sees any replacement
    # or coverage change until every fixed request has been checked.
    uri = market.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        result = _project(
            connection,
            read_master_requests(store, scopes=scopes, receipts=selected["receipts"], days=days),
            scopes=scopes,
            evaluated_at=evaluated_at,
            required_snapshot=_required_snapshot(saved),
        )
        if replace_all:
            connection.execute(
                "DELETE FROM jquants_master_snapshots WHERE snapshot_date NOT IN "
                "(SELECT day FROM master_receipt_status WHERE row_count>0)"
            )
            connection.execute("DELETE FROM jquants_source_pages WHERE source='master'")
            connection.execute("DELETE FROM source_coverage WHERE source=?", (MASTER_SOURCE,))
        else:
            connection.execute(
                "DELETE FROM jquants_master_snapshots WHERE snapshot_date IN "
                "(SELECT day FROM master_receipt_status WHERE row_count=0)"
            )
            for day in scopes:
                connection.execute(
                    "DELETE FROM source_coverage WHERE source=? "
                    "AND coverage_start=? AND coverage_end=?",
                    (MASTER_SOURCE, day, day),
                )
        for (
            day,
            _,
            status,
            count,
            failed,
            held,
            confirmed,
            attempted,
            error,
        ) in connection.execute("SELECT * FROM master_receipt_status ORDER BY day"):
            record_source_coverage(
                connection,
                source=MASTER_SOURCE,
                coverage_key=master_coverage_key(date.fromisoformat(day)),
                coverage_start=day,
                coverage_end=day,
                record_count=count,
                status=status,
                fetched_at_utc=confirmed or attempted or evaluated_at.isoformat(),
                error=error or ("native acquisition unresolved" if failed or held else None),
            )
    return result


def _descriptor(saved: InputSnapshot) -> dict[str, JsonValue]:
    saved = InputSnapshot.model_validate_json(saved.model_dump_json())
    if (
        saved.kind != "native_l1"
        or saved.descriptor is None
        or saved.descriptor.get("format") != INPUT_FORMAT
    ):
        raise ValueError("a digest-verified native master input is required")
    return saved.descriptor


def saved_interval(saved: InputSnapshot) -> tuple[date, date]:
    summary = _descriptor(saved)["summary"]
    if not isinstance(summary, dict):
        raise ValueError("native master input requires a selection summary")
    start, end = summary.get("selection_start"), summary.get("selection_end")
    if not isinstance(start, str) or not isinstance(end, str):
        raise ValueError("native master input requires its selected interval")
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first > last:
        raise ValueError("invalid native master selection interval")
    return first, last


def _required_snapshot(saved: InputSnapshot) -> str | None:
    summary = _descriptor(saved)["summary"]
    assert isinstance(summary, dict)
    value = summary.get("snapshot_date")
    if value is not None and not isinstance(value, str):
        raise ValueError("native master selection has an invalid as-of snapshot date")
    return value

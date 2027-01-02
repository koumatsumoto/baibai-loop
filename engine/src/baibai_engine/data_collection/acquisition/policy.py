"""Recent revision checks and outage recovery for economic source receipts.

Keep the existing windows until a source's publication/revision contract justifies
a change. A recent check is not a history rebuild or a bound on outage recovery.
"""

from __future__ import annotations

import calendar
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

from baibai_engine.data_collection.catalog import (
    WORLD_DOCUMENT_PROVIDERS,
    SourceDefinition,
    load_sources,
)
from baibai_engine.data_collection.provider_registry import provider_spec
from baibai_engine.data_collection.receipts.native_sources.documents import read_document_metadata
from baibai_engine.data_collection.receipts.native_sources.records import stored_days

DEFAULT_LATEST_LOOKBACK_DAYS = 370
LATEST_FETCH_LOOKBACK_DAYS = {"daily": 14, "weekly": 60, "monthly": 370, "quarterly": 370}

# Providers sharing credentials/rate limits stay in one sequential acquisition.
_GROUPS = {
    "boj_timeseries": "boj",
    "estat_dashboard": "estat",
    "jquants_options": "jquants",
    "jquants_flows": "jquants",
    "jquants_indices": "jquants",
}


@dataclass(frozen=True, slots=True)
class RefreshPolicy:
    acquisition_group: str
    current_only: bool
    lookback_days: int


def source_policy(source: SourceDefinition) -> RefreshPolicy:
    return RefreshPolicy(
        acquisition_group=_GROUPS.get(source.provider, source.provider),
        current_only=source.provider == "matsui_margin",
        lookback_days=LATEST_FETCH_LOOKBACK_DAYS.get(
            source.frequency, DEFAULT_LATEST_LOOKBACK_DAYS
        ),
    )


def _daily_sources() -> tuple[SourceDefinition, ...]:
    return tuple(source for source in load_sources().values() if source.acquisition == "daily")


def acquisition_groups() -> tuple[str, ...]:
    return tuple(sorted({source_policy(source).acquisition_group for source in _daily_sources()}))


def acquisition_group_sources(group: str) -> tuple[SourceDefinition, ...]:
    """Only ordinary scheduled-group sources; named on-demand refresh is independent."""
    return tuple(
        sorted(
            (
                source
                for source in _daily_sources()
                if source_policy(source).acquisition_group == group
            ),
            key=lambda source: source.source_id,
        )
    )


def selected_sources(group: str, source_id: str = "") -> list[str]:
    """Resolve a scheduled group or the explicitly on-demand world document scope."""
    if group == "world":
        # This group is deliberately absent from acquisition_groups() and daily inputs.
        members = sorted(
            source.source_id
            for source in load_sources().values()
            if source.acquisition == "on_demand" and source.provider in WORLD_DOCUMENT_PROVIDERS
        )
    else:
        members = [source.source_id for source in acquisition_group_sources(group)]
    if not members or (source_id and source_id not in members):
        raise ValueError("source must belong to the selected acquisition group")
    return [source_id] if source_id else members


def recent_start(source: SourceDefinition, end: date) -> date:
    """The revision-check window never implicitly resumes a failed history rebuild."""
    policy = source_policy(source)
    if policy.current_only:
        return end
    return end - timedelta(days=policy.lookback_days)


def retains_all_returned_periods(source: SourceDefinition) -> bool:
    """A single request retains every returned period; date-gap retries cannot select others."""
    return provider_spec(source.provider).retains_all_returned_periods or (
        source.provider == "boj_timeseries" and source.frequency == "quarterly"
    )


def recovery_ranges(
    connection: sqlite3.Connection, source: SourceDefinition, end: date
) -> tuple[tuple[date, date], ...]:
    """Recover unreceived intervals in the established ongoing collection range.

    A successful range establishes coverage and an ongoing collection anchor. A
    failed ordinary-size range can anchor an initial outage too. A failed broad
    backfill never extends that anchor; its failure remains recorded for explicit
    recovery. Individual committed native days/PDF months cover partial successes,
    so a failed range does not imply that all its originals are missing.
    """
    policy = source_policy(source)
    if policy.current_only or retains_all_returned_periods(source):
        return ()
    last = end - timedelta(days=policy.lookback_days + 1)
    first = _ongoing_start(connection, source.source_id, end, policy.lookback_days)
    return () if first is None or first > last else _missing_ranges(connection, source, first, last)


def explicit_recovery_ranges(
    connection: sqlite3.Connection, source: SourceDefinition, end: date
) -> tuple[tuple[date, date], ...]:
    """Expose unfinished broad acquisitions without restarting them in a daily run."""
    if retains_all_returned_periods(source):
        return ()
    pending: list[tuple[date, date]] = []
    window = source_policy(source).lookback_days
    anchor = _ongoing_start(connection, source.source_id, end, window)
    for start_raw, end_raw in connection.execute(
        "SELECT DISTINCT range_start, range_end FROM economic_source_runs "
        "WHERE source_id = ? AND status = 'failed' AND range_start <= ?",
        (source.source_id, end.isoformat()),
    ):
        first, finish = date.fromisoformat(start_raw), date.fromisoformat(end_raw)
        if (finish - first).days <= window:
            continue
        last = min(end, finish)
        if anchor is not None:
            last = min(last, anchor - timedelta(days=1))
        if first <= last:
            pending.extend(_missing_ranges(connection, source, first, last))
    return tuple(sorted(set(pending)))


def _ongoing_start(
    connection: sqlite3.Connection, source_id: str, end: date, lookback_days: int
) -> date | None:
    """Earliest success or ordinary-sized attempt on or before the requested date."""
    (first,) = connection.execute(
        "SELECT MIN(range_start) FROM economic_source_runs "
        "WHERE source_id = ? AND range_start <= ? "
        "AND (status = 'ok' OR julianday(range_end) - julianday(range_start) <= ?)",
        (source_id, end.isoformat(), lookback_days),
    ).fetchone()
    return date.fromisoformat(first) if first is not None else None


def _missing_ranges(
    connection: sqlite3.Connection,
    source: SourceDefinition,
    first: date,
    last: date,
) -> tuple[tuple[date, date], ...]:
    covered: list[tuple[date, date]] = []
    if source.provider != "spglobal_pmi":
        covered.extend(
            (date.fromisoformat(start), date.fromisoformat(end))
            for start, end in connection.execute(
                "SELECT range_start, range_end FROM economic_source_runs "
                "WHERE source_id = ? AND status = 'ok' AND range_start <= ? AND range_end >= ?",
                (source.source_id, last.isoformat(), first.isoformat()),
            )
        )
    else:
        for document in read_document_metadata(connection, source.source_id):
            identity = document.metadata
            if "observed_at" not in identity or identity.get("phase", "final") != "final":
                continue
            month = date.fromisoformat(str(identity["observed_at"]))
            covered.append(
                (month, month.replace(day=calendar.monthrange(month.year, month.month)[1]))
            )
    # Partial receipts can fill gaps, but cannot change already covered intervals.
    # Avoid expanding years of completed history into individual days on every run.
    missing: list[tuple[date, date]] = []
    for start, finish in _gaps(first, last, covered):
        days = stored_days(connection, start, finish, source_id=source.source_id)
        missing.extend(_gaps(start, finish, ((day, day) for day in days)))
    return tuple(missing)


def _gaps(first: date, last: date, covered: Iterable[tuple[date, date]]) -> list[tuple[date, date]]:
    cursor = first
    missing: list[tuple[date, date]] = []
    for start, finish in sorted(covered):
        if finish < cursor:
            continue
        if start > last:
            break
        if start > cursor:
            missing.append((cursor, min(last, start - timedelta(days=1))))
        cursor = max(cursor, finish + timedelta(days=1))
        if cursor > last:
            break
    if cursor <= last:
        missing.append((cursor, last))
    return missing

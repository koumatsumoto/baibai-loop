"""Atomic append of immutable observations to the existing market SQLite."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from baibai_engine.machine_analysis.observations.external_assessments.models import Observation
from baibai_engine.machine_analysis.observations.external_assessments.rows import observation_row


class ObservationConflictError(ValueError):
    """A replay changed an observation at the same immutable received-time key."""


def insert_observations(conn: sqlite3.Connection, observations: Sequence[Observation]) -> int:
    """Insert exact observations in the caller's transaction."""
    if not conn.in_transaction:
        raise ValueError("external observation insertion requires a transaction")
    inserted = 0
    for observation in observations:
        table, names, values = observation_row(observation)
        # Identifiers are leaf contract constants; observation values are bound.
        existing = conn.execute(
            f"SELECT {','.join(names)} FROM {table} WHERE ticker=? AND fetched_at_utc=?",  # nosec B608
            values[:2],
        ).fetchone()
        if existing is not None:
            if existing != values:
                raise ObservationConflictError(
                    f"conflicting immutable observation: {table}/{values[0]}/{values[1]}"
                )
            continue
        conn.execute(
            f"INSERT INTO {table}({','.join(names)}) VALUES "  # nosec B608
            f"({','.join('?' for _ in names)})",
            values,
        )
        inserted += 1
    return inserted

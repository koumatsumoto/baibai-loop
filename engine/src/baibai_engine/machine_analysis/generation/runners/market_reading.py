"""保存済み指標からReadingを計算する読取。取得・判断・公開・UI合成へ依存しない。"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import cast

from baibai_engine.machine_analysis.generation.runners.reading_rules import (
    DEFAULT_RULES_PATH as READING_RULES_PATH,
)
from baibai_engine.machine_analysis.generation.runners.reading_rules import (
    load_reading_rules,
    rules_revision,
)
from baibai_engine.machine_analysis.models.market_context.reading.compute import (
    compute_reading,
    required_observation_range,
)
from baibai_engine.machine_analysis.models.market_context.reading.models import (
    ReadingSnapshot,
    snapshot_payload,
)
from baibai_engine.machine_analysis.models.market_context.reading.rules import ReadingRules
from baibai_engine.machine_analysis.observations.economic_indicators.contracts import (
    SeriesDefinition,
)
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_engine.machine_analysis.observations.economic_indicators.observations import (
    ObservationRecord,
)
from baibai_engine.machine_analysis.observations.economic_indicators.read_contracts import (
    point_in_time_providers,
)
from baibai_engine.machine_analysis.observations.economic_indicators.reader import (
    build_store_observation_reader,
    latest_acquisition_failure_notes,
)
from baibai_engine.machine_analysis.observations.economic_indicators.validation import (
    UnavailableObservationError,
)
from baibai_engine.storage.sqlite.read import connect_read_only, is_unwritten_store


def reading_snapshot(
    path: Path,
    *,
    asof: date,
    rules_path: Path = READING_RULES_PATH,
) -> dict[str, object] | None:
    """Compute the L2 reading from the indicator store, or None when it is unavailable.

    The reading is a pure function of the store, the rules revision and the as-of date,
    so a read-only consumer recomputes it instead of depending on a stored snapshot. A
    store that has not been written yields None so a consumer can hide the panel.
    Rules are trusted configuration: read or validation failures propagate and stop
    materialization, because publishing a fresh generation with the reading silently
    absent is unsafe.
    """

    if not path.is_file():
        return None
    connection = connect_read_only(path)
    try:
        connection.execute("BEGIN")
        snapshot = store_snapshot_payload(
            read_store_snapshot(connection, asof=asof, rules_path=rules_path)
        )
    except sqlite3.OperationalError as error:
        if not is_unwritten_store(error, path):
            raise
        return None
    finally:
        connection.close()
    return snapshot


def store_snapshot_payload(snapshot: ReadingSnapshot) -> dict[str, object]:
    """Describe store-reader selection; the arbitrary-reader pure serializer makes no PIT claim."""
    payload = snapshot_payload(snapshot)
    semantics: dict[str, object] = {
        "mode": "recomputed_from_current_store",
        "point_in_time_guaranteed": False,
        "known_at_applied": False,
        "limitation": (
            "as_ofは観測の対象日です。公表vintageを持つ提供元だけを対象日で制限します。"
            "公表日はAPIでの利用可能時刻や改定履歴の完全性を保証するものではありません。"
            "その他は現在の保存履歴から後日取得・改定済みの値を含めて再計算するため、"
            "当時知り得た値の再現を保証しません。Researchのknown_atも適用しません。"
        ),
    }
    payload["read_semantics"] = semantics
    payload["read_semantics_inheritance"] = (
        "Each series inherits the reading's read_semantics; its read_semantics keys override."
    )
    providers = {item.series_id: item.provider for item in load_definitions().series}
    publication_providers = point_in_time_providers()
    rows = cast(list[dict[str, object]], payload["series"])
    for row in rows:
        publication = providers[str(row["series_id"])] in publication_providers
        row["read_semantics"] = {
            "vintage_selection": "publication_vintage_cutoff"
            if publication
            else "latest_stored_history",
            "vintage_cutoff": snapshot.asof.isoformat() if publication else None,
        }
    return payload


def reading_observation_ranges(
    *, series: Sequence[SeriesDefinition], rules: ReadingRules, asof: date
) -> dict[str, tuple[date, date]]:
    """The same requested model windows drive current reads and fixed native selection."""
    return {
        definition.series_id: required_observation_range(definition, rules=rules, asof=asof)
        for definition in sorted(series, key=lambda item: item.series_id)
    }


def read_store_snapshot(
    connection: sqlite3.Connection, *, asof: date, rules_path: Path
) -> ReadingSnapshot:
    definitions = load_definitions()
    rules = load_reading_rules(rules_path)
    fixed: dict[tuple[str, date, date], tuple[ObservationRecord, ...]] = {}
    unavailable: dict[str, UnavailableObservationError] = {}
    ranges = reading_observation_ranges(series=definitions.series, rules=rules, asof=asof)
    source_reader = build_store_observation_reader(
        connection,
        series=definitions.series,
        selected=fixed if connection.in_transaction else None,
        requested=ranges if connection.in_transaction else None,
    )
    # Resolve the underlying series before formulas, regardless of registry order.
    for item in sorted(definitions.series, key=lambda item: item.provider == "derived"):
        key = item.series_id, *ranges[item.series_id]
        if key in fixed:
            continue
        try:
            fixed[key] = tuple(source_reader(*key))
        except UnavailableObservationError as error:
            unavailable[item.series_id] = error

    def fixed_reader(series_id: str, start: date, end: date) -> tuple[ObservationRecord, ...]:
        if series_id in unavailable:
            raise unavailable[series_id]
        return fixed[series_id, start, end]

    snapshot = compute_reading(
        series=definitions.series,
        reader=fixed_reader,
        rules=rules,
        rules_revision=rules_revision(rules_path),
        asof=asof,
    )
    # The recursive reader can outlive this call until cyclic garbage collection.
    fixed.clear()
    failure_notes = latest_acquisition_failure_notes(connection, series=definitions.series)
    return replace(
        snapshot,
        series=tuple(
            replace(reading, notes=(*reading.notes, *failure_notes[reading.series_id]))
            for reading in snapshot.series
        ),
    )


__all__ = [
    "READING_RULES_PATH",
    "read_store_snapshot",
    "reading_observation_ranges",
    "reading_snapshot",
    "store_snapshot_payload",
]

"""現行の公表索引を読む。旧形式から現在の候補を作らない。"""

from __future__ import annotations

import gzip
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from baibai_engine.machine_analysis.screening.contracts import (
    JP_DISCOVERY_CODEC,
    validate_selection_source,
)
from baibai_engine.machine_analysis.screening.discovery_contract import (
    DiscoveryIndexRead,
    discovery_publication_id,
)
from baibai_engine.machine_analysis.screening.selection_query import (
    find_publication_header,
    parse_selection_json,
)
from baibai_engine.storage.sqlite.machine_analysis import connect_read_only


def read_discovery_index(
    *,
    path: Path,
    selection_id: str | None = None,
    as_of: date | None = None,
    known_at: datetime | None = None,
) -> DiscoveryIndexRead:
    if not path.is_file():
        return read_discovery_index_from_connection(None)
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        return read_discovery_index_from_connection(
            connection, selection_id=selection_id, as_of=as_of, known_at=known_at
        )


def read_discovery_index_from_connection(
    connection: sqlite3.Connection | None,
    *,
    selection_id: str | None = None,
    as_of: date | None = None,
    known_at: datetime | None = None,
    expected_generation_id: str | None = None,
) -> DiscoveryIndexRead:
    """呼出元の読取transactionで公表物を一度だけ選ぶ。Noneは未作成。"""
    if (
        connection is None
        or (
            header := find_publication_header(
                connection,
                selection_id=selection_id,
                as_of=as_of,
                known_at=known_at,
                expected_generation_id=expected_generation_id,
            )
        )
        is None
    ):
        return DiscoveryIndexRead("no_publication")
    identity, published, generation, day, evaluation = header
    clocks = (
        identity,
        generation,
        date.fromisoformat(day),
        datetime.fromisoformat(evaluation),
        datetime.fromisoformat(published),
    )
    if identity != discovery_publication_id(generation):
        return DiscoveryIndexRead("noncurrent_index", *clocks)
    (wire,) = connection.execute(
        "SELECT payload_gzip FROM screening_selection WHERE selection_id=?", (identity,)
    ).fetchone()
    saved = JP_DISCOVERY_CODEC.validate_python(parse_selection_json(gzip.decompress(wire)))
    validate_selection_source(saved, selection_id=identity, generation_id=generation)
    return DiscoveryIndexRead("indexed", *clocks, saved.result.rows, saved.universe_tickers)

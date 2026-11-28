"""保存候補の読取専用入口。候補の再計算・保存は行わない。"""

from __future__ import annotations

import gzip
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter

from baibai_engine.machine_analysis.generation.contracts import (
    GenerationMarket,
    GenerationMetadata,
    InputSnapshot,
)
from baibai_engine.machine_analysis.screening.contracts import (
    ScreeningSelection,
    validate_selection_source,
)
from baibai_engine.storage.sqlite.machine_analysis import connect_read_only

_CODEC = TypeAdapter(ScreeningSelection)


class ScreeningGenerationMismatch(ValueError):
    """発行済みの選抜が、呼び出し側で固定したGenerationに属さない。"""


def _load_selection_json(wire: bytes) -> object:
    return json.loads(wire.decode("utf-8"))


def _decode_selection(payload: bytes) -> ScreeningSelection:
    # 全社結果の直接JSON型検証による一時メモリ増を避ける。検証schemaは同じ。
    return _CODEC.validate_python(_load_selection_json(gzip.decompress(payload)))


def read_latest_publication_input(
    path: Path, *, market: GenerationMarket, name: str
) -> InputSnapshot | None:
    """固定済み発行物から一入力だけ読む。13,000社のSelectionやモデルを展開しない。"""
    with closing(connect_read_only(path)) as conn:
        conn.execute("BEGIN")
        header = find_publication_header(conn, market=market)
        if header is None:
            return None
        _, published, _, session, evaluated = header
        date.fromisoformat(session)
        if any(
            datetime.fromisoformat(value).utcoffset() is None for value in (published, evaluated)
        ):
            raise ValueError("the publication clock must include an offset")
        row = conn.execute(
            "SELECT i.value FROM model_generation g,json_each(g.header,'$.inputs') i "
            "WHERE g.generation_id=? AND i.key=?",
            (header[2], name),
        ).fetchone()
    return InputSnapshot.model_validate_json(row[0]) if row is not None else None


def read_selection(
    selection_id: str,
    *,
    path: Path | None = None,
    market: GenerationMarket = "JP",
) -> ScreeningSelection | None:
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        row = _publication_data(connection, selection_id=selection_id, market=market)
    if row is None:
        return None
    identity, _, generation, compressed = row
    selection = _decode_selection(compressed)
    validate_selection_source(
        selection, selection_id=identity, generation_id=generation.generation_id, market=market
    )
    return selection


@dataclass(frozen=True, slots=True)
class ScreeningPublication:
    selection_id: str
    published_at: datetime
    generation: GenerationMetadata
    selection: ScreeningSelection


def read_publication(
    *,
    path: Path,
    selection_id: str | None = None,
    before_as_of: date | None = None,
    as_of: date | None = None,
    known_at: datetime | None = None,
    market: GenerationMarket = "JP",
) -> ScreeningPublication | None:
    """基準日の新しさを優先し、同日は実際の発行時刻で選ぶ。再発行は不変。"""
    if not path.is_file():
        return None
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        row = _publication_data(
            connection,
            selection_id=selection_id,
            before_as_of=before_as_of,
            as_of=as_of,
            known_at=known_at,
            market=market,
        )
    if row is None:
        return None
    identity, published_at, generation, compressed = row
    selection = _decode_selection(compressed)
    validate_selection_source(
        selection,
        selection_id=identity,
        generation_id=generation.generation_id,
        market=market,
    )
    return ScreeningPublication(identity, published_at, generation, selection)


def read_case_publication(
    *,
    path: Path,
    selection_id: str,
    known_at: datetime,
    market: GenerationMarket = "JP",
) -> tuple[datetime, str, ScreeningSelection] | None:
    """有限Caseを固定する原本の時計・保存JSONの指紋・同一本文を一回の読取から返す。"""
    if not path.is_file():
        return None
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        return read_case_publication_from_connection(
            connection, selection_id=selection_id, known_at=known_at, market=market
        )


def read_case_publication_from_connection(
    connection: sqlite3.Connection,
    *,
    selection_id: str,
    known_at: datetime,
    market: GenerationMarket = "JP",
    expected_generation_id: str | None = None,
) -> tuple[datetime, str, ScreeningSelection] | None:
    row = _publication_data(
        connection,
        selection_id=selection_id,
        known_at=known_at,
        market=market,
        expected_generation_id=expected_generation_id,
    )
    if row is None:
        return None
    _, actual_time, generation, compressed = row
    wire = gzip.decompress(compressed)
    digest = sha256(wire).hexdigest()
    parsed = _load_selection_json(wire)
    del wire
    selection = _CODEC.validate_python(parsed)
    validate_selection_source(
        selection,
        selection_id=selection_id,
        generation_id=generation.generation_id,
        market=market,
    )
    return actual_time, digest, selection


def _publication_data(
    connection: sqlite3.Connection,
    *,
    selection_id: str | None = None,
    before_as_of: date | None = None,
    as_of: date | None = None,
    known_at: datetime | None = None,
    market: GenerationMarket = "JP",
    expected_generation_id: str | None = None,
) -> tuple[str, datetime, GenerationMetadata, bytes] | None:
    header = find_publication_header(
        connection,
        selection_id=selection_id,
        before_as_of=before_as_of,
        as_of=as_of,
        known_at=known_at,
        market=market,
        expected_generation_id=expected_generation_id,
    )
    if header is None:
        return None
    identity, published, generation, _, _ = header
    metadata, payload = connection.execute(
        "SELECT g.header,s.payload_gzip FROM screening_selection s "
        "JOIN model_generation g USING(generation_id) WHERE s.selection_id=?",
        (identity,),
    ).fetchone()
    saved_header = GenerationMetadata.model_validate_json(metadata)
    if saved_header.generation_id != generation or saved_header.market != market:
        raise ValueError("publication differs from the chosen generation header")
    return (
        identity,
        datetime.fromisoformat(published),
        saved_header,
        payload,
    )


def find_publication_header(
    connection: sqlite3.Connection,
    *,
    selection_id: str | None = None,
    before_as_of: date | None = None,
    as_of: date | None = None,
    known_at: datetime | None = None,
    market: GenerationMarket = "JP",
    expected_generation_id: str | None = None,
) -> tuple[str, str, str, str, str] | None:
    """一覧と明示詳細で同じ時計・同じ発行物を選ぶ。本文は読まない。"""
    if known_at is not None and known_at.utcoffset() is None:
        raise ValueError("publication cutoff requires a UTC offset")
    row = connection.execute(
        "SELECT s.selection_id,s.published_at,g.generation_id,g.as_of,g.evaluation_time "
        "FROM screening_selection s JOIN model_generation g USING(generation_id) "
        "WHERE CASE WHEN json_valid(g.header) "
        "THEN coalesce(json_extract(g.header,'$.market'),'JP') END=:market "
        "AND (:id IS NULL OR s.selection_id=:id) AND (:before IS NULL OR g.as_of<:before) "
        "AND (:as_of IS NULL OR g.as_of<=:as_of) "
        "AND (:cutoff IS NULL OR (run_clock(g.evaluation_time)<=run_clock(:cutoff) "
        "AND run_clock(s.published_at)<=run_clock(:cutoff))) "
        "ORDER BY g.as_of DESC,run_clock(s.published_at) DESC,s.selection_id DESC LIMIT 1",
        {
            "id": selection_id,
            "market": market,
            "before": before_as_of.isoformat() if before_as_of else None,
            "as_of": as_of.isoformat() if as_of else None,
            "cutoff": known_at.isoformat() if known_at else None,
        },
    ).fetchone()
    if row is None:
        return None
    if expected_generation_id is not None and row[2] != expected_generation_id:
        raise ScreeningGenerationMismatch("screening selection differs from the chosen generation")
    return row[0], row[1], row[2], row[3], row[4]

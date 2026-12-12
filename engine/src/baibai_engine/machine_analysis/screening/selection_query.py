"""保存候補の読取専用入口。候補の再計算・保存は行わない。"""

from __future__ import annotations

import gzip
import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path

from baibai_engine.machine_analysis.generation.contracts import (
    GenerationMarket,
    GenerationMetadata,
    InputSnapshot,
)
from baibai_engine.machine_analysis.screening.contracts import (
    SELECTION_CODECS,
    ScreeningSelection,
    validate_selection_source,
)
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.storage.sqlite.machine_analysis import connect_read_only


class ScreeningGenerationMismatch(ValueError):
    """発行済みの選抜が、呼び出し側で固定したGenerationに属さない。"""


def parse_selection_json(wire: bytes) -> object:
    return json.loads(wire.decode("utf-8"))


@dataclass(frozen=True, slots=True)
class ScreeningPublicationHeader:
    """One stored Generation/Selection pair, without reading model or selection bodies."""

    selection_id: str
    generation_id: str
    model_as_of: date
    evaluation_time: datetime
    published_at: datetime

    def as_dict(self) -> dict[str, str]:
        return {
            "selection_id": self.selection_id,
            "generation_id": self.generation_id,
            "model_as_of": self.model_as_of.isoformat(),
            "evaluation_time": self.evaluation_time.isoformat(),
            "published_at": self.published_at.isoformat(),
        }


type _StoredHeader = tuple[str, str, str, str, str]


def parse_publication_header(
    row: _StoredHeader,
) -> ScreeningPublicationHeader:
    """Read the saved publication date and aware clocks without interpreting its body."""
    selection, published, generation, day, evaluated = row
    applied = datetime.fromisoformat(evaluated)
    saved = datetime.fromisoformat(published)
    if applied.utcoffset() is None or saved.utcoffset() is None:
        raise ValueError("the publication clock must include an offset")
    return ScreeningPublicationHeader(
        selection, generation, date.fromisoformat(day), applied, saved
    )


def read_publication_headers(
    path: Path, *, selection_ids: Mapping[GenerationMarket, str | None]
) -> dict[GenerationMarket, ScreeningPublicationHeader | None]:
    """Read explicit selections or the saved market heads in one read-only Runs transaction."""
    headers: dict[GenerationMarket, ScreeningPublicationHeader | None] = {}
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        for market, selection in selection_ids.items():
            raw = find_publication_header(connection, selection_id=selection, market=market)
            headers[market] = parse_publication_header(raw) if raw is not None else None
    return headers


def read_latest_publication_input(
    path: Path, *, market: GenerationMarket, name: str
) -> InputSnapshot | None:
    """固定済み発行物から一入力だけ読む。13,000社のSelectionやモデルを展開しない。"""
    with closing(connect_read_only(path)) as conn:
        conn.execute("BEGIN")
        header = find_publication_header(conn, market=market)
        if header is None:
            return None
        pinned = parse_publication_header(header)
        row = conn.execute(
            "SELECT i.value FROM model_generation g,json_each(g.header,'$.inputs') i "
            "WHERE g.generation_id=? AND i.key=?",
            (pinned.generation_id, name),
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
        header = find_publication_header(connection, selection_id=selection_id, market=market)
        row = _publication_data(connection, header, market=market)
    return _decode_publication(row).selection if row is not None else None


@dataclass(frozen=True, slots=True)
class ScreeningPublication:
    selection_id: str
    published_at: datetime
    generation: GenerationMetadata
    selection: ScreeningSelection


def _decode_publication(
    row: tuple[str, datetime, GenerationMetadata, bytes],
) -> ScreeningPublication:
    identity, published_at, generation, compressed = row
    parsed = parse_selection_json(gzip.decompress(compressed))
    return ScreeningPublication(
        identity, published_at, generation, _checked_selection(parsed, identity, generation)
    )


def _checked_selection(
    parsed: object, identity: str, generation: GenerationMetadata
) -> ScreeningSelection:
    selection = SELECTION_CODECS[generation.market].validate_python(parsed)
    validate_selection_source(
        selection,
        selection_id=identity,
        generation_id=generation.generation_id,
        market=generation.market,
    )
    return selection


def read_publication(
    *,
    path: Path,
    selection_id: str | None = None,
    as_of: date | None = None,
    known_at: datetime | None = None,
    market: GenerationMarket = "JP",
) -> ScreeningPublication | None:
    """基準日の新しさを優先し、同日は実際の発行時刻で選ぶ。再発行は不変。"""
    if not path.is_file():
        return None
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        header = find_publication_header(
            connection,
            selection_id=selection_id,
            as_of=as_of,
            known_at=known_at,
            market=market,
        )
        row = _publication_data(connection, header, market=market)
    return _decode_publication(row) if row is not None else None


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
    header = find_publication_header(
        connection,
        selection_id=selection_id,
        known_at=known_at,
        market=market,
        expected_generation_id=expected_generation_id,
    )
    saved = read_case_for_header(connection, header, market=market)
    if saved is None:
        return None
    publication, digest = saved
    return publication.published_at, digest, publication.selection


def read_case_for_header(
    connection: sqlite3.Connection, header: _StoredHeader | None, *, market: GenerationMarket
) -> tuple[ScreeningPublication, str] | None:
    """同じ読取transactionで絞り込んだ選抜と、検証済みの生成世代を対で返す。"""
    row = _publication_data(connection, header, market=market)
    if row is None:
        return None
    identity, actual_time, generation, compressed = row
    wire = gzip.decompress(compressed)
    digest = sha256(wire).hexdigest()
    parsed = parse_selection_json(wire)
    del wire
    selection = _checked_selection(parsed, identity, generation)
    return ScreeningPublication(identity, actual_time, generation, selection), digest


def _publication_data(
    connection: sqlite3.Connection, header: _StoredHeader | None, *, market: GenerationMarket
) -> tuple[str, datetime, GenerationMetadata, bytes] | None:
    if header is None:
        return None
    identity, published, generation, _, _ = header
    if market == "JP" and identity != discovery_publication_id(generation):
        return None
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
    as_of: date | None = None,
    known_at: datetime | None = None,
    market: GenerationMarket = "JP",
    expected_generation_id: str | None = None,
) -> _StoredHeader | None:
    """一覧と明示詳細で同じ時計・同じ発行物を選ぶ。本文は読まない。"""
    if known_at is not None and known_at.utcoffset() is None:
        raise ValueError("publication cutoff requires a UTC offset")
    sql = (
        "SELECT s.selection_id,s.published_at,g.generation_id,g.as_of,g.evaluation_time "
        "FROM screening_selection s JOIN model_generation g USING(generation_id) "
        "WHERE CASE WHEN json_valid(g.header) "
        "THEN coalesce(json_extract(g.header,'$.market'),'JP') END=:market "
        "AND (:as_of IS NULL OR g.as_of<=:as_of) "
        "AND (:cutoff IS NULL OR (run_clock(g.evaluation_time)<=run_clock(:cutoff) "
        "AND run_clock(s.published_at)<=run_clock(:cutoff))) "
    )
    if selection_id is not None:
        sql += "AND s.selection_id=:id"
    else:
        sql += "ORDER BY g.as_of DESC,run_clock(s.published_at) DESC,s.selection_id DESC LIMIT 1"
    row = connection.execute(
        sql,
        {
            "id": selection_id,
            "market": market,
            "as_of": as_of.isoformat() if as_of else None,
            "cutoff": known_at.isoformat() if known_at else None,
        },
    ).fetchone()
    if row is None:
        return None
    if expected_generation_id is not None and row[2] != expected_generation_id:
        raise ScreeningGenerationMismatch("screening selection differs from the chosen generation")
    return row[0], row[1], row[2], row[3], row[4]

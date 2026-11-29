"""候補政策の実行済み結果を保持する。保存時に再選定・丸め・補充しない。"""

from __future__ import annotations

import gzip
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

from pydantic import TypeAdapter

from baibai_engine.machine_analysis.generation.contracts import GenerationMarket, GenerationMetadata
from baibai_engine.machine_analysis.screening.contracts import (
    ScreeningSelection,
    USDiscoverySelection,
    USMultiPathPolicy,
    USSelectionRow,
    validate_selection_source,
)
from baibai_engine.machine_analysis.screening.discovery_contract import (
    DiscoverySelection,
    require_discovery_stock_plan,
    require_publishable_rows,
)
from baibai_engine.primitives.json import encode_json
from baibai_engine.storage.sqlite.machine_analysis import (
    connect_read_only,
    connect_rw,
    initialize_run_store,
)

from .selection_query import find_publication_header, read_selection

_CODEC = TypeAdapter(ScreeningSelection)


class ScreeningSelectionStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path

    def publish(self, selection_id: str, selection: ScreeningSelection) -> bool:
        """本DBの運用結果として発行する。比較実験は別の作業DBへ保存する。"""
        if not selection_id:
            raise ValueError("selection_id must not be empty")
        if isinstance(selection.result, DiscoverySelection):
            require_publishable_rows(selection.result)
        if isinstance(selection.result, USDiscoverySelection):
            for member in selection.result.rows:
                # Model copies can bypass row validation, just as they can for policies.
                USSelectionRow.model_validate(member.model_dump(mode="python"))
        # model_copyは制約を迂回する。全社snapshotを再構築せず政策設定だけ再検証する。
        policy = selection.result.policy
        type(policy).model_validate(policy.model_dump(mode="python"))
        if not set(selection.result.tickers).issubset(selection.universe_tickers):
            raise ValueError("selected companies must belong to the explicit universe")
        validate_selection_source(
            selection, selection_id=selection_id, generation_id=selection.generation_id
        )
        payload = encode_json(_CODEC.dump_python(selection, mode="json")).encode()
        initialize_run_store(self._path)
        with closing(connect_rw(self._path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                header = connection.execute(
                    "SELECT header FROM model_generation WHERE generation_id=?",
                    (selection.generation_id,),
                ).fetchone()
                metadata = GenerationMetadata.model_validate_json(header[0]) if header else None
                if metadata is not None:
                    validate_selection_source(
                        selection,
                        selection_id=selection_id,
                        generation_id=metadata.generation_id,
                        market=metadata.market,
                    )
                existing = connection.execute(
                    "SELECT payload_gzip FROM screening_selection WHERE selection_id=?",
                    (selection_id,),
                ).fetchone()
                if existing is not None:
                    if gzip.decompress(existing[0]) != payload:
                        raise ValueError("selection identity has different content")
                    connection.commit()
                    return False
                if metadata is not None and isinstance(
                    selection.result, (DiscoverySelection, USDiscoverySelection)
                ):
                    # Use the saved plan, not model availability or a new universe.
                    require_discovery_stock_plan(metadata, selection.universe_tickers)
                    if isinstance(selection.result, USDiscoverySelection):
                        measured = {
                            row[0]
                            for row in connection.execute(
                                "SELECT subject FROM generated_model "
                                "WHERE generation_id=? AND model_id='technical_analysis'",
                                (selection.generation_id,),
                            )
                        }
                        if measured != {
                            row.instrument_id
                            for row in selection.result.rows
                            if not row.missing_current
                        }:
                            raise ValueError("US selection differs from saved technical models")
                        if isinstance(selection.result.policy, USMultiPathPolicy):
                            financial_subjects = {
                                r[0]
                                for r in connection.execute(
                                    "SELECT subject FROM generated_model "
                                    "WHERE generation_id=? AND model_id='company_financials'",
                                    (selection.generation_id,),
                                )
                            }
                            if (
                                any(
                                    row.financial
                                    and row.financial.admits_research
                                    and row.instrument_id not in financial_subjects
                                    for row in selection.result.rows
                                )
                                or "financial" not in metadata.inputs
                            ):
                                raise ValueError(
                                    "US financial selection lacks its fixed model evidence"
                                )
                connection.execute(
                    "INSERT INTO screening_selection VALUES (?,?,?,?)",
                    (
                        selection_id,
                        selection.generation_id,
                        datetime.now(UTC).isoformat(timespec="microseconds"),
                        gzip.compress(payload, mtime=0),
                    ),
                )
                connection.commit()
                return True
            except BaseException:
                connection.rollback()
                raise

    def retain_latest_us(
        self, previous: Path, *, unless_newer: tuple[date, datetime] | None = None
    ) -> bool:
        """Carry only the selected prior US bytes and original clock into the new Runs."""
        with closing(connect_read_only(previous)) as source:
            source.execute("BEGIN")
            header = find_publication_header(source, market="US")
            if header is None:
                return False
            selection_id, published, generation_id, session, cutoff = header
            try:
                session_date = date.fromisoformat(session)
                evaluated_at = datetime.fromisoformat(cutoff)
                published_at = datetime.fromisoformat(published)
            except ValueError:
                return False
            if evaluated_at.utcoffset() is None or published_at.utcoffset() is None:
                return False
            if unless_newer is not None and unless_newer > (session_date, evaluated_at):
                return False
            initialize_run_store(self._path)
            with closing(connect_rw(self._path)) as target, target:
                target.execute("BEGIN IMMEDIATE")
                for select, insert, identity in (
                    (
                        "SELECT * FROM model_generation WHERE generation_id=?",
                        "INSERT INTO model_generation VALUES (?,?,?,?)",
                        generation_id,
                    ),
                    (
                        "SELECT * FROM generated_model WHERE generation_id=?",
                        "INSERT INTO generated_model VALUES (?,?,?,?,?)",
                        generation_id,
                    ),
                    (
                        "SELECT * FROM screening_selection WHERE selection_id=?",
                        "INSERT INTO screening_selection VALUES (?,?,?,?)",
                        selection_id,
                    ),
                ):
                    # The selected immutable group belongs to the existing schema on both ends.
                    rows = source.execute(select, (identity,))
                    try:
                        target.executemany(insert, rows)
                    except sqlite3.IntegrityError:
                        # Only the optional group exists in this new owner's file.
                        # Bad constituent rows cannot become, or block, a JP generation.
                        target.rollback()
                        return False
            return True

    def read(
        self, selection_id: str, *, market: GenerationMarket = "JP"
    ) -> ScreeningSelection | None:
        return read_selection(selection_id, path=self._path, market=market)

"""候補政策の保存・読取契約。モデル生成の保存testとは責務を分ける。"""

import gzip
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256

import pytest
from pydantic import TypeAdapter, ValidationError
from tests.helpers.model_generation import empty_selection, generation, publish_generation

from baibai_engine.machine_analysis.screening.contracts import SELECTION_CODECS, ScreeningSelection
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.primitives.json import canonical_json

FIXED_ID = discovery_publication_id("synthetic-generation")


def test_invalid_policy_copy_is_rejected_before_any_store_write(tmp_path):
    uninitialized = tmp_path / "runs"
    valid = empty_selection("synthetic-generation")
    invalid = replace(
        valid,
        result=replace(
            valid.result, policy=valid.result.policy.model_copy(update={"method": "unknown-policy"})
        ),
    )
    with pytest.raises(ValidationError):
        ScreeningSelectionStore(uninitialized).publish(FIXED_ID, invalid)
    assert not uninitialized.exists()


def test_selection_cannot_reference_an_unpublished_generation(tmp_path):
    selected = empty_selection(generation().generation_id)
    path = tmp_path / "runs.sqlite"
    store = ScreeningSelectionStore(path)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        store.publish(FIXED_ID, selected)
    assert read_publication(path=path, selection_id=FIXED_ID, market="JP") is None


def test_publication_order_prefers_asof_then_real_publication_and_preserves_retry(tmp_path):
    path = tmp_path / "runs"
    store = ScreeningSelectionStore(path)
    current = generation()
    older = current.model_copy(update={"generation_id": "older", "as_of": date(2026, 10, 22)})
    first_id, second_id, older_id = (
        discovery_publication_id(name) for name in ("first", "second", "older")
    )
    for source in (
        current.model_copy(update={"generation_id": "first"}),
        current.model_copy(update={"generation_id": "second"}),
        older,
    ):
        publish_generation(source, path=path)
        store.publish(
            discovery_publication_id(source.generation_id), empty_selection(source.generation_id)
        )
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executemany(
            "UPDATE screening_selection SET published_at=? WHERE selection_id=?",
            [
                ("2026-10-25T09:00:00+00:00", first_id),
                ("2026-10-25T18:00:01+09:00", second_id),
                ("2026-10-26T00:00:00+00:00", older_id),
            ],
        )
    latest = read_publication(path=path)
    assert latest.selection_id == second_id
    cutoff = datetime(2026, 10, 25, 9, tzinfo=UTC)
    assert read_publication(path=path, known_at=cutoff).selection_id == first_id
    assert read_publication(path=path, selection_id=second_id, known_at=cutoff) is None
    assert latest.selection.generation_id == "second"
    assert read_publication(path=path, as_of=older.as_of).selection_id == older_id
    first = read_publication(path=path, selection_id=first_id)
    store.publish(first_id, first.selection)
    assert read_publication(path=path, selection_id=first_id).published_at == first.published_at
    assert read_publication(path=path).selection_id == second_id
    assert read_publication(path=path, selection_id="missing") is None


def test_reader_separates_json_decode_from_schema_validation_without_changing_bytes(
    tmp_path, monkeypatch
):
    import baibai_engine.machine_analysis.screening.selection_query as query

    path = tmp_path / "runs"
    source = generation()
    publish_generation(source, path=path)
    selected = replace(
        empty_selection(source.generation_id),
        price_inputs={"flag": True, "integer": 0, "decimal": 0.0, "missing": None, "text": "値"},
    )
    store = ScreeningSelectionStore(path)
    store.publish(FIXED_ID, selected)
    expected = canonical_json(TypeAdapter(ScreeningSelection).dump_python(selected, mode="json"))
    with closing(sqlite3.connect(path)) as connection:
        blob = connection.execute("SELECT payload_gzip FROM screening_selection").fetchone()[0]
    assert gzip.decompress(blob) == expected.encode()
    before = path.read_bytes()

    def forbidden(*_args, **_kwargs):
        pytest.fail("full candidate result must not use the high-peak JSON validation path")

    monkeypatch.setattr(SELECTION_CODECS["JP"], "validate_json", forbidden)
    publication = query.read_publication(path=path, selection_id=FIXED_ID)
    assert publication.selection == selected
    with closing(query.connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        header = query.find_publication_header(
            connection, selection_id=FIXED_ID, known_at=publication.published_at
        )
        assert query.read_case_for_header(connection, header, market="JP") == (
            publication,
            sha256(expected.encode()).hexdigest(),
        )
    assert path.read_bytes() == before


def test_decoded_selection_still_rejects_invalid_policy(tmp_path):
    path = tmp_path / "runs"
    source = generation()
    publish_generation(source, path=path)
    store = ScreeningSelectionStore(path)
    store.publish(FIXED_ID, empty_selection(source.generation_id))
    with closing(sqlite3.connect(path)) as connection, connection:
        blob = connection.execute("SELECT payload_gzip FROM screening_selection").fetchone()[0]
        raw = json.loads(gzip.decompress(blob))
        raw["result"]["policy"]["method"] = "unknown-policy"
        connection.execute(
            "UPDATE screening_selection SET payload_gzip=?",
            (gzip.compress(canonical_json(raw).encode(), mtime=0),),
        )
    with pytest.raises(ValidationError):
        read_publication(path=path, selection_id=FIXED_ID)


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (b"{", json.JSONDecodeError),
        (b"null", ValidationError),
        (b"[]", ValidationError),
        (b'{"generation_id":null}', ValidationError),
        ("utf-16", UnicodeDecodeError),
        ("utf-32", UnicodeDecodeError),
    ],
)
def test_decoded_selection_fails_closed_on_malformed_saved_json(tmp_path, payload, error):
    import baibai_engine.machine_analysis.screening.selection_query as query

    path = tmp_path / "runs"
    source = generation()
    publish_generation(source, path=path)
    store = ScreeningSelectionStore(path)
    store.publish(FIXED_ID, empty_selection(source.generation_id))
    publication_time = read_publication(path=path, selection_id=FIXED_ID).published_at
    with closing(sqlite3.connect(path)) as connection, connection:
        if isinstance(payload, str):
            original = connection.execute(
                "SELECT payload_gzip FROM screening_selection"
            ).fetchone()[0]
            payload = gzip.decompress(original).decode("utf-8").encode(payload)
        connection.execute(
            "UPDATE screening_selection SET payload_gzip=?", (gzip.compress(payload, mtime=0),)
        )
    with pytest.raises(error):
        read_publication(path=path, selection_id=FIXED_ID)
    with closing(query.connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        header = query.find_publication_header(
            connection, selection_id=FIXED_ID, known_at=publication_time
        )
        with pytest.raises(error):
            query.read_case_for_header(connection, header, market="JP")

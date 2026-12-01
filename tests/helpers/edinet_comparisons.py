"""Fixed, offline EDINET comparison inputs without importing test cases."""

import json
import sqlite3
import zipfile
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from io import BytesIO
from pathlib import Path

from baibai_engine.data_collection.providers.edinet.archive_native import (
    FixedEdinetArchives,
    NativeArchive,
)
from baibai_engine.data_collection.providers.edinet.models import EdinetResponse
from baibai_engine.data_collection.providers.edinet.storage_contracts import (
    EDINET_SOURCE_ARCHIVES_DDL,
)
from baibai_engine.primitives.json import canonical_json
from tests.helpers.r2_store import MemoryR2Store

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "edinet" / "comparisons"
ASOF = date(2026, 10, 30)
AT = datetime(2026, 11, 1, tzinfo=UTC)


def archive(doc="S100YRSR", replace=None):
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as bundle:
        for suffix in [".xbrl", "_pre.xml"]:
            content = (FIXTURES / (doc + suffix)).read_bytes()
            for before, after in (replace or {}).items():
                content = content.replace(before, after)
            entry = zipfile.ZipInfo(
                "XBRL/PublicDoc/" + doc + suffix, date_time=(2000, 1, 1, 0, 0, 0)
            )
            bundle.writestr(entry, content)
    return stream.getvalue()


def metadata(doc="S100YRSR"):
    return json.loads((FIXTURES / (doc + ".json")).read_text())


def correction(doc_id="S100FIX", parent="S100YRSR"):
    return {
        **metadata(),
        "docID": doc_id,
        "docTypeCode": "130",
        "parentDocID": parent,
        "submitDateTime": "2026-07-25 15:31",
    }


def fixed_archives(bodies):
    store = MemoryR2Store()
    items = [
        NativeArchive.from_response(doc_id, kind, EdinetResponse(AT, body))
        for (doc_id, kind), body in bodies.items()
    ]
    for item in items:
        store.store_object(
            f"l1/edinet/archives/v1/objects/{item.metadata.sha256}.zip", item.content
        )
    return store, FixedEdinetArchives(
        store,
        {
            "format": "edinet-archive-native-v1",
            "archives": [item.metadata.model_dump(mode="json") for item in items],
            "acquisition_scope": {"since": None, "doc_ids": [], "legacy_origins": []},
        },
    )


def serialized(population):
    return canonical_json(
        {
            ticker: [item.model_dump(mode="json") for item in items]
            for ticker, items in population.items()
        }
    )


class NativeOnlyConnection:
    def execute(self, *_args):
        raise AssertionError("native bytes must not fall back to SQL")


@contextmanager
def archive_connection(bodies, *, native=False):
    """Exercise SQLite's real schema; a native-only call must never query it."""
    if native:
        yield NativeOnlyConnection()
        return
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute(EDINET_SOURCE_ARCHIVES_DDL)
        connection.executemany(
            "INSERT INTO edinet_source_archives "
            "(doc_id, source_type, stored_on, zip_content) VALUES (?, ?, ?, ?)",
            ((doc, kind, ASOF.isoformat(), body) for (doc, kind), body in bodies.items()),
        )
        yield connection

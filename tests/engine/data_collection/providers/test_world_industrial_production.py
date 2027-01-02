"""Official production volume series retain raw levels and one common edition."""

import csv
import io
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256

import pytest

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.providers import world_macro
from baibai_engine.data_collection.providers.world_industrial_production_document import (
    EDITION,
    SOURCE_ID,
    SOURCE_URL,
    document_levels,
    requested_window,
)
from baibai_engine.data_collection.providers.world_macro_document import request_url
from baibai_engine.data_collection.receipts.native_sources.documents import (
    read_documents,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.observations.world_economy.macro import parse_macro_document

AS_OF = date(2027, 1, 2)
RECEIVED = datetime(2027, 1, 2, tzinfo=UTC)
FIXED = {
    "STRUCTURE": "DATAFLOW",
    "STRUCTURE_ID": EDITION,
    "ACTION": "I",
    "FREQ": "M",
    "MEASURE": "PRVM",
    "UNIT_MEASURE": "IX",
    "ADJUSTMENT": "Y",
    "TRANSFORMATION": "_Z",
    "TIME_HORIZ": "_Z",
    "METHODOLOGY": "N",
    "UNIT_MULT": "0",
    "BASE_PER": "2015",
}
REPORTED = [
    ("JPN", "BTE", "2025-10", "100", "A"),
    ("JPN", "BTE", "2026-10", "110", "P"),
    ("JPN", "C", "2025-10", "100", "A"),
    ("JPN", "C", "2026-10", "95", "A"),
    ("EA20", "C", "2025-10", "100", "A"),
    ("EA20", "C", "2026-10", "105", "A"),
    ("IND", "C", "2026-10", "140", "A"),
    ("USA", "BTE", "2025-11", "100", "A"),
    ("USA", "BTE", "2026-11", "", "M"),
]


def _body(*, change=None, duplicate=False, reported=REPORTED):
    rows = [
        FIXED
        | dict(
            zip(
                ("REF_AREA", "ACTIVITY", "TIME_PERIOD", "OBS_VALUE", "OBS_STATUS"), row, strict=True
            )
        )
        for row in reported
    ]
    if change:
        rows[0].update(change)
    if duplicate:
        rows.append(rows[1])
    output = io.StringIO()
    writer = csv.DictWriter(output, list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue().encode()


def _accept(body):
    return world_macro.accepted_document(
        SOURCE_ID,
        body,
        url=request_url(SOURCE_ID, AS_OF),
        received_at=RECEIVED,
        completed_through=AS_OF,
    )


def test_production_native_provider_preserves_levels_and_derives_only_same_month_pair(
    tmp_path, monkeypatch
):
    assert requested_window(AS_OF) == (date(2021, 1, 1), date(2026, 12, 31))
    assert requested_window(date(2027, 2, 1)) == (date(2021, 2, 1), date(2027, 1, 31))
    body = _body(
        reported=[
            ("JPN", "BTE", "2021-01", "80", "A"),
            ("JPN", "BTE", "2022-01", "100", "A"),
            *REPORTED,
        ]
    )
    calls = []

    def fetch(session, url, **kwargs):
        calls.append(url)
        assert kwargs["allow_redirects"] is False
        return body

    monkeypatch.setattr(world_macro, "fetch_bytes", fetch)
    source = SourceDefinition(
        SOURCE_ID, "world_macro", SOURCE_URL, "monthly", acquisition="on_demand"
    )
    doc = world_macro.WorldMacroSource().fetch_document(source, end=AS_OF, session=object())
    assert calls == [request_url(SOURCE_ID, AS_OF)]
    assert doc.payload == body
    with closing(initialize_database(tmp_path / "indicators.sqlite")) as conn, conn:
        assert store_document(conn, doc)
        [held] = list(read_documents(conn, SOURCE_ID))
    start, levels = document_levels(held)
    assert start == date(2021, 1, 1)
    assert len(levels) == 11
    rows = parse_macro_document(held)
    by_key = {(row.area_id, row.metric, row.period_start): row for row in rows}
    assert len(rows) == 10
    assert not any(row.period_start.year == 2021 for row in rows)
    assert by_key[("JP", "industrial_production_yoy", date(2022, 1, 1))].value == 25.0
    jp_total = by_key[("JP", "industrial_production_yoy", date(2026, 10, 1))]
    jp_manufacturing = by_key[("JP", "manufacturing_production_yoy", date(2026, 10, 1))]
    ea = by_key[("EA", "manufacturing_production_yoy", date(2026, 10, 1))]
    assert jp_total.value == 10.0
    assert jp_manufacturing.value == -5.0
    assert ea.value == 5.0
    assert "level 110 (status P)" in jp_total.definition
    assert "prior-year level 100 (status A)" in jp_total.definition
    assert "Euro area (20 countries), EA20" in ea.definition
    ind = by_key[("IN", "manufacturing_production_yoy", date(2026, 10, 1))]
    usa = by_key[("US", "industrial_production_yoy", date(2026, 11, 1))]
    assert ind.value is None
    assert ind.status == "missing"
    assert usa.value is None
    assert usa.status == "missing"
    assert "prior-year month unreturned" in ind.definition
    assert all(row.receipt.body_sha256 == sha256(body).hexdigest() for row in rows)
    assert all(row.receipt.released_at is None for row in rows)
    assert all(row.receipt.received_at == doc.fetched_at for row in rows)
    assert held.metadata["point_in_time_guaranteed"] is False
    with pytest.raises(ValueError, match="fixed source edition"):
        parse_macro_document(replace(held, source_url="https://example.org/not-the-source"))


def test_prior_24_month_receipt_keeps_exact_window_and_url():
    doc = _accept(_body())
    prior = replace(
        doc,
        source_url=doc.source_url.replace("startPeriod=2021-01", "startPeriod=2025-01"),
        metadata={**doc.metadata, "query_start": "2025-01-01"},
    )
    assert document_levels(prior)[0] == date(2025, 1, 1)
    assert len(parse_macro_document(prior)) == 5
    with pytest.raises(ValueError, match="fixed source edition"):
        document_levels(replace(prior, source_url=doc.source_url))
    wrong = replace(
        prior,
        source_url=prior.source_url.replace("startPeriod=2025-01", "startPeriod=2024-01"),
        metadata={**prior.metadata, "query_start": "2024-01-01"},
    )
    with pytest.raises(ValueError, match="fixed source edition"):
        document_levels(wrong)
    with pytest.raises(ValueError, match="bounded request"):
        world_macro.accepted_document(
            SOURCE_ID,
            prior.payload,
            url=prior.source_url,
            received_at=RECEIVED,
            completed_through=AS_OF,
        )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"change": {"ADJUSTMENT": "N"}}, "dimensions"),
        ({"change": {"BASE_PER": "2020"}}, "dimensions"),
        ({"change": {"ACTIVITY": "F"}}, "area or activity"),
        ({"change": {"TIME_PERIOD": "2027-01"}}, "unrequested period"),
        ({"duplicate": True}, "duplicate"),
    ],
)
def test_production_rejects_mixed_coordinates_not_natural_missing(kwargs, message):
    with pytest.raises(ValueError, match=message):
        _accept(_body(**kwargs))

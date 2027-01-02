"""OECD G47 volume preserves receipt, coverage and source estimate distinctions."""

import csv
import io
from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256

import pytest

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.providers import (
    world_industrial_production_document as industrial,
)
from baibai_engine.data_collection.providers import world_macro
from baibai_engine.data_collection.providers import world_retail_volume_document as retail
from baibai_engine.data_collection.providers.world_macro_document import (
    read_macro_rows,
    request_url,
)
from baibai_engine.machine_analysis.observations.world_economy.macro import parse_macro_document
from baibai_engine.machine_analysis.observations.world_economy.retail_volume import (
    parse_retail_volume_document,
)

AS_OF = date(2027, 1, 2)
RECEIVED = datetime(2027, 1, 2, tzinfo=UTC)
FIXED = {
    "STRUCTURE": "DATAFLOW",
    "STRUCTURE_ID": retail.EDITION,
    "ACTION": "I",
    "FREQ": "M",
    "MEASURE": "TOVM",
    "UNIT_MEASURE": "IX",
    "ACTIVITY": "G47",
    "ADJUSTMENT": "Y",
    "TRANSFORMATION": "_Z",
    "TIME_HORIZ": "_Z",
    "METHODOLOGY": "N",
    "UNIT_MULT": "0",
    "BASE_PER": "2015",
}
REPORTED = [
    ("JPN", "2021-01", "80", "A"),
    ("JPN", "2022-01", "100", "P"),
    ("JPN", "2025-10", "100", "A"),
    ("JPN", "2026-10", "103", "P"),
    ("USA", "2026-10", "101", "A"),
    ("FRA", "2025-11", "110", "A"),
    ("FRA", "2026-11", "113", "E"),
    ("GBR", "2025-10", "100", "E"),
    ("GBR", "2026-10", "104", "A"),
]


def _body(*, change=None, duplicate=False):
    rows = [
        FIXED | dict(zip(("REF_AREA", "TIME_PERIOD", "OBS_VALUE", "OBS_STATUS"), row, strict=True))
        for row in REPORTED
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
        retail.SOURCE_ID,
        body,
        url=request_url(retail.SOURCE_ID, AS_OF),
        received_at=RECEIVED,
        completed_through=AS_OF,
    )


def test_same_edition_retail_changes_do_not_fill_an_absent_base_or_adopt_sender_estimate():
    body = _body()
    doc = _accept(body)
    assert doc == retail.accepted_document(
        body, url=retail.request_url(AS_OF), received_at=RECEIVED, as_of=AS_OF
    )
    assert ".M.TOVM.IX.G47.Y._Z._Z.N?" in doc.source_url
    assert "startPeriod=2021-01&endPeriod=2026-12" in doc.source_url
    assert doc.metadata["point_in_time_guaranteed"] is False
    start, raw = retail.document_levels(doc)
    assert start == date(2021, 1, 1)
    assert len(raw) == len(REPORTED)
    assert sum(row.status == "E" and row.level is not None for row in raw) == 2
    projected = parse_macro_document(doc)
    assert projected == parse_retail_volume_document(doc)
    assert not any(row.period_start.year == 2021 for row in projected)
    historical = next(
        row for row in projected if row.area_id == "JP" and row.period_start == date(2022, 1, 1)
    )
    assert historical.value == 25.0
    assert "provisional reported" in historical.definition
    assert all(
        (row.metric, row.frequency, row.unit) == ("retail_trade_volume_yoy", "monthly", "percent")
        for row in projected
    )
    rows = {row.area_id: row for row in projected}
    assert len(rows) == 4
    assert rows["JP"].value == 3
    assert rows["JP"].status == "observed"
    assert "provisional reported" in rows["JP"].definition
    assert rows["US"].value is None
    assert rows["US"].status == "missing"
    assert "prior-year month unreturned" in rows["US"].definition
    for area in ("FR", "GB"):
        assert rows[area].value is None
        assert rows[area].status == "missing"
        assert "sender-estimated level excluded" in rows[area].definition
    assert "current level 113 (status E)" in rows["FR"].definition
    assert "prior-year level 100 (status E)" in rows["GB"].definition
    assert all(
        "except of motor vehicles and motorcycles (G47)" in row.definition for row in rows.values()
    )
    assert all(row.receipt.body_sha256 == sha256(body).hexdigest() for row in rows.values())
    assert all(row.receipt.released_at is None for row in rows.values())
    assert all(row.receipt.received_at == RECEIVED for row in rows.values())
    with pytest.raises(ValueError, match="fixed source edition"):
        parse_retail_volume_document(replace(doc, source_url=industrial.request_url(AS_OF)))
    with pytest.raises(ValueError, match="fixed source edition"):
        industrial.document_levels(doc)
    with pytest.raises(ValueError, match="retail volume levels use their native document reader"):
        read_macro_rows(retail.SOURCE_ID, body, completed_through=AS_OF)


def test_world_macro_provider_uses_the_bounded_retail_request(monkeypatch):
    body = _body()
    calls = []

    def fetch(session, url, **kwargs):
        calls.append(url)
        assert kwargs["allow_redirects"] is False
        return body

    monkeypatch.setattr(world_macro, "fetch_bytes", fetch)
    source = SourceDefinition(
        retail.SOURCE_ID, "world_macro", retail.SOURCE_URL, "monthly", acquisition="on_demand"
    )
    doc = world_macro.WorldMacroSource().fetch_document(source, end=AS_OF, session=object())
    assert calls == [retail.request_url(AS_OF)]
    assert doc.source_id == retail.SOURCE_ID
    assert doc.payload == body
    assert len(parse_macro_document(doc)) == 8


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"change": {"MEASURE": "SL"}}, "dimensions"),
        ({"change": {"ACTIVITY": "BTE"}}, "area or activity"),
        ({"change": {"OBS_STATUS": "F"}}, "unsupported"),
        ({"duplicate": True}, "duplicate"),
    ],
)
def test_retail_does_not_mix_nominal_sales_or_other_activity_or_forecast(kwargs, message):
    with pytest.raises(ValueError, match=message):
        _accept(_body(**kwargs))

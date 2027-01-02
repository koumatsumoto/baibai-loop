"""Native selected property dimensions and China existing-dwelling scope break."""

import csv
import io
import zipfile
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import Mock

import pytest

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.providers import world_bis_cn_property
from baibai_engine.data_collection.providers.world_bis_cn_property import (
    WorldBisCnPropertySource,
    accepted_document,
)
from baibai_engine.data_collection.providers.world_bis_cn_property_document import (
    _FIELDS,
    _MEASURES,
    SERIES_ID,
    SOURCE_ID,
    SOURCE_URL,
    read_price_document,
    read_price_rows,
)
from baibai_engine.data_collection.transport.context import IndicatorsProviderError

_SOURCE = SourceDefinition(
    source_id=SOURCE_ID,
    provider=SOURCE_ID,
    source_url=SOURCE_URL,
    provider_series_id=SERIES_ID,
    frequency="quarterly",
    acquisition="on_demand",
)
_RECEIVED = datetime(2027, 1, 2, tzinfo=UTC)
_END = date(2026, 12, 31)


def _row(
    period: str,
    kind: str,
    unit: str,
    value: str,
    *,
    area: str = "CN: China",
    status: str = "A: Normal value",
) -> list[str]:
    return [
        "dataflow",
        "BIS:WS_SPP(1.0): Selected residential property prices",
        "I",
        "Q: Quarterly",
        area,
        kind,
        unit,
        period,
        value,
        "0: Units",
        "",
        "",
        "",
        status,
        "F: Free",
        "",
    ]


def _records() -> list[list[str]]:
    return [
        _row(period, kind, unit, "100" if unit.startswith("628") else "-5.5")
        for period in ("2015-Q4", "2016-Q1", "2017-Q1", "2026-Q3", "2027-Q1")
        for kind, unit in _MEASURES
    ]


def _body(rows: list[list[str]] | None = None, *, member: str = "WS_SPP_csv_flat.csv") -> bytes:
    text = io.StringIO(newline="")
    writer = csv.writer(text)
    writer.writerow(_FIELDS)
    writer.writerows(_records() if rows is None else rows)
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(member, text.getvalue())
    return payload.getvalue()


def test_native_scope_and_reported_transition_no_recomputed_yoy() -> None:
    rows = read_price_rows(_body(), completed_through=_END)
    assert len(rows) == 12
    assert {row.period_start for row in rows} == {
        date(2016, 1, 1),
        date(2017, 1, 1),
        date(2026, 7, 1),
    }
    assert {row.measure for row in rows if not row.comparison_eligible} == {
        "nominal_yoy",
        "real_yoy",
    }
    assert all(row.period_start.year == 2016 for row in rows if not row.comparison_eligible)
    assert all(row.value == Decimal("-5.5") for row in rows if row.measure.endswith("yoy"))
    assert len(read_price_rows(_body(), completed_through=date(2016, 3, 31))) == 4


def test_scope_unit_status_duplicate_and_unexpected_archive_rejected() -> None:
    with pytest.raises(ValueError, match="unexpected"):
        read_price_rows(_body(member="fake.csv"), completed_through=_END)
    rows = _records()
    with pytest.raises(ValueError, match="duplicate"):
        read_price_rows(_body([*rows, rows[4]]), completed_through=_END)
    bad = [*rows[4]]
    bad[13] = "E: Estimated value"
    with pytest.raises(ValueError, match="status"):
        read_price_rows(_body([*rows[:4], bad, *rows[5:]]), completed_through=_END)
    bad = [*rows[4]]
    bad[10] = "new scope"
    with pytest.raises(ValueError, match="new reported break"):
        read_price_rows(_body([*rows[:4], bad, *rows[5:]]), completed_through=_END)


def test_exact_receipt_current_vintage_and_explicit_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = accepted_document(_body(), received_at=_RECEIVED, completed_through=_END)
    assert doc.metadata["period_start"] == "2016-01-01"
    assert doc.metadata["period_end"] == "2026-09-30"
    assert doc.metadata["point_in_time_guaranteed"] is False
    assert read_price_document(doc) == read_price_rows(_body(), completed_through=_END)
    for bad in (
        replace(doc, source_url=SOURCE_URL + "?other"),
        replace(doc, metadata={**doc.metadata, "coverage": "national"}),
        replace(doc, metadata={**doc.metadata, "period_end": "2017-03-31"}),
    ):
        with pytest.raises(ValueError, match=r"identity|metadata"):
            read_price_document(bad)
    with pytest.raises(ValueError, match="do not truncate"):
        accepted_document(_body(), received_at=_RECEIVED, completed_through=date(2017, 3, 31))
    mock = Mock(return_value=_body())
    monkeypatch.setattr(world_bis_cn_property, "fetch_bytes", mock)
    owner = WorldBisCnPropertySource()
    with pytest.raises(IndicatorsProviderError, match="unknown"):
        owner.fetch_document(replace(_SOURCE, acquisition="daily"), end=_END, session=Mock())
    mock.assert_not_called()
    actual = owner.fetch_document(_SOURCE, end=_END, session=Mock())
    assert actual.source_url == SOURCE_URL
    assert mock.call_count == 1

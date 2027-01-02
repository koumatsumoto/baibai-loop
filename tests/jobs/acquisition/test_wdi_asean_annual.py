"""One bounded WDI document, no provider request in a retained research read."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from unittest.mock import Mock

import pytest

from baibai_engine.data_collection.acquisition.policy import acquisition_groups, selected_sources
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers import world_wdi_asean_annual
from baibai_engine.data_collection.providers.world_wdi_asean_annual import (
    WorldWdiAseanAnnualSource,
    accepted_document,
)
from baibai_engine.data_collection.providers.world_wdi_asean_annual_document import (
    MAX_BYTES,
    SOURCE_ID,
    SOURCE_URL,
    read_annual_document,
    read_annual_edition,
)
from baibai_engine.data_collection.receipts.native_sources.documents import store_document
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_jobs.acquisition import economic_cli
from baibai_jobs.acquisition.economic_cli import main

_RECEIVED = datetime(2027, 1, 2, 14, 44, tzinfo=UTC)


def _fixture():
    # Synthetic source-shaped scope; no reconstruction of an official release.
    records = [
        {
            "country": {"id": code, "value": country_name},
            "countryiso3code": iso3,
            "indicator": {"id": indicator, "value": indicator_name},
            "date": str(year),
            "value": 7.123456789012,
            "unit": "",
            "obs_status": "",
            "decimal": 1,
            "footnote": "",
        }
        for iso3, code, country_name in (
            ("PHL", "PH", "Philippines"),
            ("THA", "TH", "Thailand"),
            ("VNM", "VN", "Viet Nam"),
        )
        for indicator, indicator_name in (
            ("NY.GDP.MKTP.KD.ZG", "GDP growth (annual %)"),
            (
                "NE.CON.PRVT.KD.ZG",
                "Households and NPISHs Final consumption expenditure (annual % growth)",
            ),
        )
        for year in range(2017, 2026)
    ]
    envelope = {
        "page": 1,
        "pages": 1,
        "per_page": 100,
        "total": 54,
        "sourceid": None,
        "lastupdated": "2026-12-16",
    }
    return envelope, records


def _body(envelope=None, rows=None):
    default_envelope, default_rows = _fixture()
    return json.dumps(
        [
            default_envelope if envelope is None else envelope,
            default_rows if rows is None else rows,
        ]
    ).encode()


def test_wdi_native_scope_statuses_and_edition_receipt_binding():
    envelope, rows = _fixture()
    rows[0]["value"] = 0
    rows[1]["value"] = None
    rows[2]["obs_status"] = "F"
    rows[2]["footnote"] = "Synthetic forecast footnote"
    rows[3]["obs_status"] = "unknown"
    body = _body(envelope, rows)
    doc = accepted_document(body, received_at=_RECEIVED)
    edition = read_annual_document(doc)
    assert len(edition.rows) == 54
    assert doc.payload == body
    assert doc.metadata["requested_source_id"] == 2
    assert doc.metadata["native_source_id"] is None
    assert doc.metadata["database_last_updated"] == "2026-12-16"
    assert doc.metadata["license"] == "CC BY-4.0"
    assert doc.metadata["point_in_time_guaranteed"] is False
    assert {row.reporting_year for row in edition.rows} == set(range(2017, 2026))
    selected = {
        row.reporting_year: row
        for row in edition.rows
        if row.countryiso3code == "PHL" and row.indicator_id == "NY.GDP.MKTP.KD.ZG"
    }
    assert selected[2017].usable_value == 0
    assert selected[2017].value_status == "published_historical"
    assert selected[2018].usable_value is None
    assert selected[2018].value_status == "missing"
    assert selected[2019].native_value is not None
    assert selected[2019].usable_value is None
    assert selected[2019].value_status == "forecast"
    assert selected[2019].footnote == "Synthetic forecast footnote"
    assert selected[2020].value_status == "unknown_status"
    assert selected[2020].usable_value is None
    assert selected[2021].native_status == ""
    assert selected[2021].native_unit == ""
    assert selected[2021].native_decimal == 1
    assert str(selected[2021].usable_value) == "7.123456789012"
    with pytest.raises(ValueError, match="request scope"):
        read_annual_edition(body, url=SOURCE_URL.replace("date=2017:2025", "date=2020:2025"))
    with pytest.raises(ValueError, match="metadata differs"):
        read_annual_document(replace(doc, metadata={**doc.metadata, "native_source_id": 2}))
    with pytest.raises(ValueError, match="identity differs"):
        read_annual_document(replace(doc, request_key="2025"))
    with pytest.raises(ValueError, match="later than actual receipt"):
        accepted_document(body, received_at=datetime(2026, 12, 15, tzinfo=UTC))


@pytest.mark.parametrize(
    "case",
    ["pages", "source", "duplicate", "missing", "unexpected", "nonfinite", "duplicate_field"],
)
def test_wdi_rejects_altered_scope_or_incomplete_response(case):
    envelope, rows = _fixture()
    if case == "pages":
        envelope["pages"] = 2
    elif case == "source":
        envelope["sourceid"] = 7
    elif case == "duplicate":
        rows[-1] = rows[0]
    elif case == "missing":
        rows.pop()
    elif case == "unexpected":
        rows[0]["date"] = "2026"
    elif case == "nonfinite":
        rows[0]["value"] = float("nan")
    body = _body(envelope, rows)
    if case == "duplicate_field":
        body = body.replace(b'"page": 1', b'"page": 1, "page": 1', 1)
    with pytest.raises(ValueError, match="WDI"):
        read_annual_edition(body, url=SOURCE_URL)


def test_wdi_named_on_demand_and_retained_latest_revision(tmp_path, monkeypatch, capsys):
    source = require_source(SOURCE_ID)
    assert source.frequency == "annual"
    assert source.acquisition == "on_demand"
    assert SOURCE_ID not in selected_sources("world")
    assert SOURCE_ID not in acquisition_groups()
    with pytest.raises(ValueError, match="selected acquisition group"):
        selected_sources("world", SOURCE_ID)
    session = Mock()
    fetched = Mock(return_value=_body())
    monkeypatch.setattr(world_wdi_asean_annual, "fetch_bytes", fetched)
    provider = WorldWdiAseanAnnualSource()
    with pytest.raises(IndicatorsProviderError, match="later than requested end"):
        provider.fetch_document(source, end=date(2024, 12, 31), session=session)
    fetched.assert_not_called()
    actual = provider.fetch_document(source, end=date(2025, 12, 31), session=session)
    fetched.assert_called_once_with(
        session,
        SOURCE_URL,
        params=None,
        max_bytes=MAX_BYTES,
        context=None,
        allow_redirects=False,
    )
    assert actual.payload == fetched.return_value
    old = accepted_document(actual.payload, received_at=_RECEIVED)
    envelope, rows = _fixture()
    rows[0]["value"] = None
    rows[0]["footnote"] = "Synthetic withdrawal"
    envelope["lastupdated"] = "2027-01-03"
    next_receipt = _RECEIVED + timedelta(days=1)
    newer = accepted_document(_body(envelope, rows), received_at=next_receipt)
    path = tmp_path / "economic.sqlite"
    with closing(initialize_database(path)) as connection, connection:
        assert store_document(connection, old)
        assert store_document(connection, newer)
    before = path.read_bytes()
    args = ["read", SOURCE_ID, "--db", str(path), "--latest-retained", "--cutoff"]

    assert main([*args, (_RECEIVED - timedelta(seconds=1)).isoformat()]) == 1
    assert "no retained WDI annual source receipt" in capsys.readouterr().err

    def read(cutoff):
        assert main([*args, cutoff.isoformat()]) == 0
        result = json.loads(capsys.readouterr().out)
        row = next(
            item
            for item in result["rows"]
            if item["area_id"] == "PH"
            and item["indicator_id"] == "NY.GDP.MKTP.KD.ZG"
            and item["reporting_year"] == 2017
        )
        return result, row

    prior, previous_row = read(_RECEIVED)
    assert prior["scope"] == "retained_native_wdi_annual"
    assert prior["body_sha256"] == sha256(old.payload).hexdigest()
    assert prior["source_url"] == SOURCE_URL
    assert previous_row["value"] == "7.123456789012"
    current, current_row = read(next_receipt)
    assert current["body_sha256"] == sha256(newer.payload).hexdigest()
    assert current_row["value"] is None
    assert current_row["native_value"] is None
    assert current_row["footnote"] == "Synthetic withdrawal"
    assert current_row["value_status"] == "missing"
    assert path.read_bytes() == before
    assert fetched.call_count == 1


def test_offline_wdi_intake_is_exact_source_only_and_exclusive(tmp_path, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        raise AssertionError("offline intake attempted acquisition or environment load")

    monkeypatch.setattr(economic_cli, "load_project_env", unexpected)
    monkeypatch.setattr(world_wdi_asean_annual, "fetch_bytes", unexpected)
    raw = tmp_path / "original.json"
    original = _body()
    raw.write_bytes(original)
    digest = sha256(original).hexdigest()
    clock = "2027-01-02T14:44:00.123456789Z"
    packet = tmp_path / "new-packet"

    def accept(*, sha=digest, url=SOURCE_URL, received=clock, output=packet):
        return main(
            [
                "accept-wdi-annual",
                "--raw",
                str(raw),
                "--raw-sha256",
                sha,
                "--source-url",
                url,
                "--received-at",
                received,
                "--output-dir",
                str(output),
            ]
        )

    for overrides, message in (
        ({"sha": "0" * 64}, "SHA-256"),
        ({"url": SOURCE_URL.replace("2017:2025", "2020:2025")}, "URL differs"),
        ({"received": "2027-01-02T14:44:00"}, "timezone aware"),
        ({"received": "2999-01-01T00:00:00Z"}, "not in the future"),
    ):
        assert accept(**overrides) == 1
        assert message in capsys.readouterr().err
        assert not packet.exists()
    already = tmp_path / "existing"
    already.mkdir()
    sentinel = already / "sentinel"
    sentinel.write_bytes(b"unchanged")
    assert accept(output=already) == 1
    assert sorted(already.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"unchanged"
    capsys.readouterr()

    assert accept() == 0
    result = json.loads(capsys.readouterr().out)
    assert result == json.loads((packet / "result.json").read_text())
    assert result["scope"] == "source_only_wdi_annual_receipt"
    assert result["body_sha256"] == digest
    assert result["original_received_at"] == clock
    assert result["native_fetched_at"] == "2027-01-02T14:44:00.123456+00:00"
    db = packet / "receipts.sqlite"
    previous = db.read_bytes()
    assert result["receipt_db_sha256"] == sha256(previous).hexdigest()
    assert [
        result[name]
        for name in (
            "documents",
            "records",
            "runs",
            "record_confirmations",
            "collection_confirmations",
        )
    ] == [1, 0, 0, 0, 0]
    assert {item.name for item in packet.iterdir()} == {"receipts.sqlite", "result.json"}
    assert raw.read_bytes() == original
    assert accept() == 1
    assert db.read_bytes() == previous
    capsys.readouterr()
    assert main(["read", SOURCE_ID, "--db", str(db), "--latest-retained", "--cutoff", clock]) == 0
    retained = json.loads(capsys.readouterr().out)
    assert retained["body_sha256"] == digest
    assert len(retained["rows"]) == 54
    assert db.read_bytes() == previous

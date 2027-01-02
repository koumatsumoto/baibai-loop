"""Native fixture of the verified OECD BOP CSV dimensions (synthetic amounts)."""

import csv
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from io import StringIO
from urllib.parse import urlencode

import pytest

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.providers import oecd_bop as provider
from baibai_engine.data_collection.providers import oecd_bop_document as native
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    read_documents,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_engine.machine_analysis.observations.world_economy.capital import parse_capital_document

AT = datetime(2027, 1, 2, 6, 55, 52, tzinfo=UTC)


def _row(area="JPN", period="2026-Q2", measure="FA_D_F", entry="N", value="-30", **changes):
    return {
        "STRUCTURE": "DATAFLOW",
        "STRUCTURE_ID": native.FLOW_ID,
        "STRUCTURE_NAME": "Balance of payments",
        "ACTION": "I",
        "REF_AREA": area,
        "COUNTERPART_AREA": "WXD",
        "MEASURE": measure,
        "ACCOUNTING_ENTRY": entry,
        "FS_ENTRY": "T",
        "FREQ": "Q",
        "UNIT_MEASURE": "USD_EXC",
        "ADJUSTMENT": "N",
        "TIME_PERIOD": period,
        "OBS_VALUE": value,
        "OBS_STATUS": "A",
        "UNIT_MULT": "6",
        "CURRENCY": "_Z",
        "DECIMALS": "2",
        **changes,
    }


def _csv(*rows):
    output = StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=list(_row()))
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue().encode()


def _document(body, *, first="2026-Q2", last="2026-Q3", received=AT):
    return SourceDocument(
        source_id=native.SOURCE_ID,
        request_key=native.REQUEST_KEY,
        source_url=native.document_url(first, last),
        content_type=native.CONTENT_TYPE,
        fetched_at=received,
        payload=body,
        metadata={"edition": native.FLOW_ID, "period_start": first, "period_end": last},
    )


def test_orient_transactions_without_inventing_components_or_latest_quarter():
    body = _csv(
        _row(entry="A", value="100.01"),
        _row(entry="L", value="130.01"),
        _row(value="-30.01"),  # Reported net is a separately rounded source figure.
        _row(area="IND", measure="FA_O_F", value="-40.25"),
        _row(area="IDN", period="2026-Q3", measure="FA_P_F", entry="A", value="10"),
        _row(area="IDN", period="2026-Q3", measure="FA_P_F", entry="L", value="5"),
        _row(area="IDN", period="2026-Q3", measure="FA_O_F", entry="N", value="9", OBS_STATUS="F"),
    )
    first = parse_capital_document(_document(body))
    by_area = {item.area_id: item for item in first}
    assert set(by_area) == {"JP", "IN", "ID"}
    assert by_area["JP"].category == "direct"
    assert by_area["JP"].assets == 100_010_000
    assert by_area["JP"].liabilities == 130_010_000
    assert by_area["JP"].net_inflow == 30_000_000
    assert by_area["JP"].reported_net == -30_010_000
    assert by_area["JP"].reported_net_basis == "assets_minus_liabilities"
    assert by_area["JP"].period_end == date(2026, 6, 30)
    assert by_area["IN"].assets is None
    assert by_area["IN"].liabilities is None
    assert by_area["IN"].net_inflow == 40_250_000
    assert by_area["ID"].net_inflow == -5_000_000
    assert by_area["ID"].reported_net is None
    assert by_area["ID"].period_end == date(2026, 9, 30)
    assert all(row.currency == "USD" for row in first)
    assert all(row.receipt.received_at == AT for row in first)
    assert all(row.receipt.released_at is None for row in first)
    assert all(row.receipt.body_sha256 == sha256(body).hexdigest() for row in first)


@pytest.mark.parametrize(
    "wrong",
    [
        {"FS_ENTRY": "LE"},  # IIP stock, not transactions.
        {"FS_ENTRY": "K"},  # Revaluation/other change, not transactions.
        {"ADJUSTMENT": "Y"},
        {"FREQ": "A"},
        {"UNIT_MEASURE": "PT_B1GQ"},
        {"UNIT_MULT": "0"},
        {"COUNTERPART_AREA": "USA"},
        {"TIME_PERIOD": "2026-Q4"},
        {"MEASURE": "FA"},
        {"REF_AREA": "DEU"},
    ],
)
def test_scope_changes_are_not_substituted(wrong):
    with pytest.raises(ValueError, match="transaction scope"):
        parse_capital_document(_document(_csv(_row(**wrong))))


def test_duplicate_and_future_stop_instead_of_reconstructing_observation():
    with pytest.raises(ValueError, match="transaction scope"):
        parse_capital_document(_document(_csv(_row(), _row())))
    with pytest.raises(ValueError, match="completed quarters"):
        parse_capital_document(_document(_csv(_row()), last="2027-Q1"))


def test_inconsistent_net_retains_actual_amounts_but_has_no_comparable_inflow():
    # Actual India 2025-Q2 other-investment mismatch, with a comparison group
    # from the same document. Preserve the original declared rounding allowance.
    body = _csv(
        _row(area="IND", period="2025-Q2", measure="FA_O_F", entry="A", value="26992.57"),
        _row(area="IND", period="2025-Q2", measure="FA_O_F", entry="L", value="34724.72"),
        _row(area="IND", period="2025-Q2", measure="FA_O_F", value="-7879.079"),
        _row(area="CAN", value="-20"),
    )
    by_area = {
        row.area_id: row
        for row in parse_capital_document(_document(body, first="2022-Q1", last="2026-Q3"))
    }
    india, canada = by_area["IN"], by_area["CA"]
    assert india.assets == 26_992_570_000
    assert india.liabilities == 34_724_720_000
    assert india.reported_net == -7_879_079_000
    assert india.reported_net_basis == "assets_minus_liabilities"
    assert india.net_inflow is None
    assert india.net_reconciliation == "inconsistent_reported_net"
    assert "146929000" in india.definition
    assert canada.net_inflow == 20_000_000
    assert "net_reconciliation" not in canada.model_dump(mode="json")
    assert india.receipt == canada.receipt
    with pytest.raises(ValueError, match="net"):
        type(india).model_validate(india.model_dump(mode="json") | {"net_inflow": 1})


def test_prior_receipt_keeps_its_exact_area_and_range_not_an_acquisition_fallback():
    def prior(first, last):
        return native.PRIOR_SOURCE_URL + "?" + urlencode(native.query_params(first, last))

    body = _csv(_row())
    previous = replace(
        _document(body),
        source_url=prior("2026-Q2", "2026-Q3"),
    )
    assert parse_capital_document(previous)[0].net_inflow == 30_000_000
    with pytest.raises(ValueError, match="transaction scope"):
        parse_capital_document(replace(previous, payload=_csv(_row(area="CAN"))))
    with pytest.raises(ValueError, match="document identity"):
        parse_capital_document(
            replace(
                _document(body, first="2022-Q1"),
                source_url=prior("2022-Q1", "2026-Q3"),
            )
        )
    with pytest.raises(ValueError, match="twenty quarters"):
        native.query_params("2021-Q4", "2026-Q4")


def test_provider_single_bulk_receipt_and_native_revision_readback(monkeypatch, tmp_path):
    body = _csv(_row(value="-10"))
    calls = []

    def fetch(session, url, **kwargs):
        calls.append((url, kwargs["params"], kwargs["allow_redirects"]))
        return body

    monkeypatch.setattr(provider, "fetch_bytes", fetch)
    source = SourceDefinition(
        native.SOURCE_ID, "oecd_bop", native.SOURCE_URL, "quarterly", acquisition="on_demand"
    )
    doc = provider.OecdBopSource().fetch_document(source, end=date(2027, 1, 2), session=object())
    assert calls == [(native.SOURCE_URL, native.query_params("2022-Q1", "2026-Q4"), False)]
    assert doc.payload == body
    assert doc.source_url == native.document_url("2022-Q1", "2026-Q4")
    revised_at = doc.fetched_at + timedelta(hours=1)
    revised = replace(doc, payload=_csv(_row(value="-20")), fetched_at=revised_at)
    with closing(initialize_database(tmp_path / "indicators.sqlite")) as db, db:
        assert store_document(db, doc)
        assert not store_document(
            db, replace(doc, fetched_at=doc.fetched_at + timedelta(minutes=1))
        )
        assert store_document(db, revised)
        assert (
            list(
                read_documents(
                    db,
                    native.SOURCE_ID,
                    request_key=native.REQUEST_KEY,
                    cutoff=doc.fetched_at - timedelta(microseconds=1),
                )
            )
            == []
        )
        (old,) = read_documents(
            db, native.SOURCE_ID, request_key=native.REQUEST_KEY, cutoff=doc.fetched_at
        )
        (current,) = read_documents(
            db, native.SOURCE_ID, request_key=native.REQUEST_KEY, cutoff=revised_at
        )
        assert old.payload == body
        assert parse_capital_document(old)[0].net_inflow == 10_000_000
        assert parse_capital_document(current)[0].net_inflow == 20_000_000
    assert len(calls) == 1

    monkeypatch.setattr(provider, "fetch_bytes", lambda *_args, **_kwargs: b"invalid response")
    with pytest.raises(IndicatorsProviderError, match="invalid OECD BOP"):
        provider.OecdBopSource().fetch_document(source, end=date(2027, 1, 2), session=object())

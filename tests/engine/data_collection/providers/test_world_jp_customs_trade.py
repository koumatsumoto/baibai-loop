"""The fixed monthly source coordinates, release identity, and original receipt."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256
from unittest.mock import Mock
from xml.etree.ElementTree import Element, SubElement, tostring

import pytest

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.providers import world_jp_customs_trade
from baibai_engine.data_collection.providers.world_jp_customs_trade import (
    WorldJpCustomsTradeSource,
    accepted_document,
)
from baibai_engine.data_collection.providers.world_jp_customs_trade_document import (
    EXPORT_COMMODITIES,
    IMPORT_COMMODITIES,
    INDEX_URL,
    PARTNERS,
    SERIES_ID,
    SOURCE_ID,
    MonthlyRelease,
    read_trade_rows,
    select_monthly_release,
)
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_engine.machine_analysis.observations.world_economy.trade import parse_trade_document

_RECEIVED = datetime(2026, 12, 25, 3, tzinfo=UTC)
_RELEASE = MonthlyRelease(
    date(2026, 11, 1),
    date(2026, 12, 25),
    "D&P",
    "https://www.customs.go.jp/toukei/shinbun/trade-st_e/2026/2026115e.xml",
)
_SOURCE = SourceDefinition(
    source_id=SOURCE_ID,
    provider=SOURCE_ID,
    source_url=INDEX_URL,
    frequency="monthly",
    provider_series_id=SERIES_ID,
    acquisition="on_demand",
)
_INDEX = b"""<table><caption>&#65297;&#65294;Monthly and Yearly</caption>
<tr><td>Oct.2026</td><td>Dec.25.2026(Detailed)</td><td><a title="2026.10"
 href="./trade-st_e/2026/2026106e.xml">XML</a></td></tr>
<tr><td>Nov.2026</td><td>Dec.25.2026(D&amp;P)</td><td><a title="2026.11"
 href="./trade-st_e/2026/2026115e.xml">XML</a></td></tr>
<tr><td>2026(Fiscal Year(Apr.-Sep.))</td><td>Dec.25.2026(Fixed)</td></tr>
</table><table><caption>First 10 and 20 days Provisional</caption>
<tr><td>Dec.2026</td><td>Dec.25.2026(Prov.)</td></tr></table>"""


def _tag(parent: Element, name: str, value: str) -> None:
    SubElement(parent, name).text = value


def _xml() -> bytes:
    root = Element("hodoxml")
    header = SubElement(root, "sogakutsuki")
    _tag(header, "kohyoymd", "December 25, 2026")
    _tag(header, "taishoymtonen", "November 2026")
    _tag(header, "taishoymzennen", "November 2025")
    _tag(
        header,
        "title",
        "Value of Exports and Imports November 2026 "
        "(Exports:Detailed Data;Imports:Provisional(HS-code Basis))",
    )
    for direction in ("export", "import"):
        summary = SubElement(header, direction)
        _tag(summary, "sogakutonen", "1,234")
        _tag(summary, "nobiritsu", "-2.1")
    for prefix, commodities in (("Exports", EXPORT_COMMODITIES), ("Imports", IMPORT_COMMODITIES)):
        for label in PARTNERS.values():
            section = SubElement(root, "shuyochiikikunihin")
            table = (
                f"{prefix} by Principal Commodity(WORLD)"
                if label == "WORLD"
                else f"{prefix} by Principal Commodity by Area(Country)({label})"
            )
            _tag(section, "title", table)
            _tag(section, "taishokikan", "November 2026")
            for commodity, (_id, unit) in commodities.items():
                item = SubElement(section, "shuyochiikikunihininfo")
                _tag(item, "shuyoshohin", commodity)
                _tag(item, "tani", unit or "")
                _tag(item, "suryo", "0" if unit else "")
                _tag(item, "suryonobiritsu", "ZENZO" if unit else "")
                _tag(item, "kagaku", "1,234")
                _tag(item, "kagakunobiritsu", "-2.1")
    return tostring(root)


def test_latest_complete_month_distinct_from_other_publications() -> None:
    assert select_monthly_release(_INDEX, end=date(2027, 1, 2)) == _RELEASE
    with pytest.raises(ValueError, match="no eligible"):
        select_monthly_release(_INDEX, end=date(2026, 12, 24))


@pytest.mark.parametrize(
    "changed",
    [
        _INDEX.replace(b"2026115e.xml", b"2026125e.xml"),
        _INDEX.replace(b"2026115e.xml", b"2026115e.html"),
        _INDEX.replace(b"D&amp;P", b"Unknown"),
        _INDEX.replace(b"Nov.2026", b"Xyz.2026"),
        _INDEX.replace(b'title="2026.11"', b'title="2026.10"'),
        _INDEX.replace(b">XML</a></td></tr>\n<tr><td>2026", b">HTML</a></td></tr>\n<tr><td>2026"),
    ],
)
def test_latest_release_never_silently_falls_back(changed: bytes) -> None:
    with pytest.raises(ValueError, match="Japan Customs"):
        select_monthly_release(changed, end=date(2027, 1, 2))


def test_exact_monthly_contract_preserves_units_native_yoy_and_edition() -> None:
    body = _xml()
    doc = accepted_document(body, release=_RELEASE, received_at=_RECEIVED)
    assert doc.request_key == "2026-11-30"
    assert doc.payload == body
    rows = parse_trade_document(doc)
    assert len(rows) == 88
    assert len({(r.direction, r.partner_code, r.commodity_id) for r in rows}) == 88
    assert {r.receipt.body_sha256 for r in rows} == {sha256(body).hexdigest()}
    assert {r.receipt.received_at for r in rows} == {_RECEIVED}
    assert all(r.receipt.released_at is None for r in rows)
    assert {r.edition_status for r in rows if r.direction == "export"} == {"detailed"}
    assert {r.edition_status for r in rows if r.direction == "import"} == {"provisional"}
    assert {r.value_basis for r in rows if r.direction == "export"} == {"FOB"}
    assert {r.value_basis for r in rows if r.direction == "import"} == {"CIF"}
    assert all(r.partner_kind == "aggregate" for r in rows if r.partner_code == "EU")
    total = next(r for r in rows if r.commodity_id == "total")
    assert (total.quantity, total.quantity_unit, total.quantity_yoy_percent) == (None, None, None)
    car = next(r for r in rows if r.commodity_id == "passenger_cars")
    assert (car.quantity, car.quantity_unit, car.quantity_yoy_percent) == (0, "NO", None)
    assert (car.value_million_jpy, car.value_yoy_percent) == (1234, -2.1)
    assert "ZENZO" in car.definition
    with pytest.raises(ValueError, match="receipt"):
        parse_trade_document(replace(doc, request_key="2026-10-31"))
    with pytest.raises(ValueError, match="receipt"):
        parse_trade_document(replace(doc, fetched_at=datetime(2026, 12, 24, tzinfo=UTC)))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"December 25, 2026", b"December 26, 2026"),
        (b"November 2025", b"November 2024"),
        (b"(Exports:Detailed Data;Imports:Provisional(HS-code Basis))", b"(Detailed Data)"),
        (b"Exports by Principal Commodity(WORLD)", b"Unknown WORLD"),
        (b"<shuyoshohin>MEDICAL PRODUCTS</shuyoshohin>", b"<shuyoshohin>Other</shuyoshohin>"),
        (b"<tani>NO</tani>", b"<tani>KG</tani>"),
        (b"<kagaku>1,234</kagaku>", b"<kagaku>1,2</kagaku>"),
        (b"<sogakutonen>1,234</sogakutonen>", b"<sogakutonen>-</sogakutonen>"),
        (b"<sogakutonen>1,234</sogakutonen>", b"<sogakutonen>1,235</sogakutonen>"),
        (b"<kagakunobiritsu>-2.1</kagakunobiritsu>", b"<kagakunobiritsu>NaN</kagakunobiritsu>"),
        (b"<suryo>0</suryo>", b"<suryo>-1</suryo>"),
    ],
)
def test_reject_inconsistent_original(old: bytes, new: bytes) -> None:
    body = _xml()
    assert old in body
    with pytest.raises(ValueError, match="Japan Customs"):
        read_trade_rows(body.replace(old, new, 1), release=_RELEASE)


def test_reject_xml_dtd_and_duplicate_selected_rows() -> None:
    body = _xml()
    with pytest.raises(ValueError, match="invalid Japan Customs XML"):
        read_trade_rows(b"<!DOCTYPE hodoxml>" + body, release=_RELEASE)
    row = body[
        body.index(b"<shuyochiikikunihininfo>") : body.index(b"</shuyochiikikunihininfo>")
        + len(b"</shuyochiikikunihininfo>")
    ]
    with pytest.raises(ValueError, match="duplicate Japan Customs selected"):
        read_trade_rows(body.replace(row, row + row, 1), release=_RELEASE)


def test_exact_provider_two_requests_and_strict_source(monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = Mock(side_effect=[_INDEX, _xml()])
    monkeypatch.setattr(world_jp_customs_trade, "fetch_bytes", fetch)
    source = WorldJpCustomsTradeSource()
    session = Mock()
    document = source.fetch_document(_SOURCE, end=date(2027, 1, 2), session=session)
    assert document.request_key == "2026-11-30"
    assert [call.args[1] for call in fetch.call_args_list] == [INDEX_URL, _RELEASE.url]
    assert all(call.kwargs["allow_redirects"] is False for call in fetch.call_args_list)
    with pytest.raises(IndicatorsProviderError, match="unknown or changed"):
        source.fetch_document(
            replace(_SOURCE, acquisition="daily"), end=date(2027, 1, 2), session=session
        )
    assert fetch.call_count == 2

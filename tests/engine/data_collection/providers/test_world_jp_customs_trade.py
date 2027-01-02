"""The fixed monthly source coordinates, release identity, and original receipt."""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock
from xml.etree.ElementTree import Element, SubElement, tostring

import pytest

from baibai_engine.cli.economic_indicators import main as indicators_main
from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.providers import world_jp_customs_trade
from baibai_engine.data_collection.providers.world_jp_customs_index_document import (
    read_trade_index_rows,
)
from baibai_engine.data_collection.providers.world_jp_customs_trade import (
    WorldJpCustomsTradeSource,
    accepted_document,
)
from baibai_engine.data_collection.providers.world_jp_customs_trade_document import (
    COUNTRY_TOTALS,
    EXPORT_COMMODITIES,
    IMPORT_COMMODITIES,
    INDEX_URL,
    PARTNERS,
    SERIES_ID,
    SOURCE_ID,
    MonthlyRelease,
    read_country_trade_rows_from_root,
    read_monthly_release_root,
    read_trade_rows,
    select_monthly_release,
)
from baibai_engine.data_collection.receipts.native_sources.documents import store_document
from baibai_engine.data_collection.receipts.native_sources.store import open_connection
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_engine.machine_analysis.observations.world_economy.trade import (
    parse_trade_document,
    read_country_trade_month,
    read_trade_month,
)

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


def _index_fields(row: Element, *, change: bool, provisional: bool | None) -> None:
    values = (
        ((11.5, -1.3, 13.0), (27.5, 4.2, 22.3))
        if change
        else ((189.9, 102.7, 185.0), (212.5, 102.6, 207.1))
    )
    for direction, triple in zip(("export", "import"), values, strict=True):
        if provisional is not None:
            _tag(row, direction + "p", "(P)" if provisional and direction == "import" else "")
        for suffix, number in zip(("kingaku", "suryo", "kakaku"), triple, strict=True):
            _tag(row, direction + suffix, str(number))


def _add_indexes(root: Element) -> None:
    partners = ("WORLD", "USA", "EU", "ASIA", "CHINA")
    periods = (
        "2025",
        "2025 December",
        "2026 January",
        "2026 February",
        "2026 March",
        "2026 April",
        "2026 May",
        "2026 June",
        "2026 July",
        "2026 August",
        "2026 September",
        "2026 October",
        "2026 November",
    )
    summary = SubElement(root, "shisu")
    _tag(summary, "taishoym", "November 2026")
    for tag in ("genchi", "nobiritsu"):
        group = SubElement(summary, tag)
        for label in partners:
            row = SubElement(group, "shisuinfo")
            _tag(row, "chiiki", label)
            _index_fields(row, change=tag == "nobiritsu", provisional=None)
    _tag(summary, "chushaku", "2020＝100")
    for label in partners:
        table = SubElement(root, "chiikishisu")
        _tag(table, "title", f"({label})")
        for tag in ("genchi", "nobiritsu"):
            group = SubElement(table, tag)
            for period in periods:
                row = SubElement(group, "shisuinfo")
                _tag(row, "taishokikan", period)
                _index_fields(row, change=tag == "nobiritsu", provisional=period == periods[-1])
        _tag(table, "chushaku1", "2020＝100")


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
    _add_indexes(root)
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
    rows, indices = parse_trade_document(doc)
    assert len(rows) == 104
    assert len(indices) == 120
    assert len({(r.direction, r.partner_code, r.commodity_id) for r in rows}) == 104
    steel = [row for row in rows if row.commodity_id == "iron_and_steel_products"]
    assert len(steel) == 16
    assert {(row.direction, row.partner_code, row.quantity_unit) for row in steel} == {
        (direction, partner, unit)
        for direction, unit in (("export", "TMT"), ("import", "MT"))
        for partner in PARTNERS
    }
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
    assert {row.receipt for row in indices} == {row.receipt for row in rows}
    assert {row.published_on for row in indices} == {_RELEASE.published_on}
    assert {row.base_year for row in indices} == {2020}
    assert len({(row.partner_code, row.direction, row.period_start) for row in indices}) == 120
    assert {row.partner_code for row in indices} == {"WORLD", "US", "EU", "ASIA", "CN"}
    assert all(row.partner_kind == "aggregate" for row in indices if row.partner_code == "EU")
    assert {row.period_start for row in indices} == {
        date(2025, 12, 1),
        *(date(2026, month, 1) for month in range(1, 12)),
    }
    world_import = next(
        row
        for row in indices
        if (
            row.partner_code == "WORLD"
            and row.direction == "import"
            and row.period_start == _RELEASE.period_start
        )
    )
    assert world_import.period_end == date(2026, 11, 30)
    assert (world_import.value_index, world_import.quantity_index, world_import.price_index) == (
        212.5,
        102.6,
        207.1,
    )
    assert (
        world_import.value_yoy_percent,
        world_import.quantity_yoy_percent,
        world_import.price_yoy_percent,
    ) == (27.5, 4.2, 22.3)
    assert world_import.observation_status == "provisional"
    assert sum(row.observation_status == "provisional" for row in indices) == 5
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


@pytest.mark.parametrize(
    ("before", "after", "reason"),
    [
        (b"<chushaku>2020", b"<chushaku>2015", "summary month/base"),
        (b"<chushaku1>2020", b"<chushaku1>2015", "history base"),
        (b"<exportkingaku>189.9", b"<exportkingaku>185.9", "summary and history differ"),
        (b"<title>(WORLD)", b"<title>(USA)", "duplicate.*history"),
        (b"<taishokikan>2026 January", b"<taishokikan>2026 February", "duplicate.*month"),
        (b"<importp>(P)</importp>", b"<importp />", "marks differ"),
    ],
)
def test_reject_inconsistent_native_index_coordinates(
    before: bytes, after: bytes, reason: str
) -> None:
    body = _xml()
    assert before in body
    malformed = body.replace(before, after, 1)
    # The existing L1 source acceptance is unchanged; L2 must not publish an invalid index view.
    document = accepted_document(malformed, release=_RELEASE, received_at=_RECEIVED)
    with pytest.raises(ValueError, match=reason):
        parse_trade_document(document)


def test_missing_index_is_not_zero_and_native_non_percent_marker_is_retained() -> None:
    root = read_monthly_release_root(_xml(), release=_RELEASE)
    level = root.findall("chiikishisu")[0].findall("genchi")[0].findall("shisuinfo")[1]
    change = root.findall("chiikishisu")[0].findall("nobiritsu")[0].findall("shisuinfo")[1]
    level.find("exportkingaku").text = "-"
    change.find("exportkingaku").text = "ZENZO"
    row = read_trade_index_rows(root, release=_RELEASE)[0]
    assert row.period_start == date(2025, 12, 1)
    assert row.value_index is None
    assert row.value_yoy_percent is None
    assert "value YoY marker ZENZO" in row.definition
    change.find("exportkingaku").text = "1.0"
    with pytest.raises(ValueError, match="change lacks native level"):
        read_trade_index_rows(root, release=_RELEASE)


_HISTORY_RELEASE = MonthlyRelease(
    date(2023, 12, 1),
    date(2024, 11, 13),
    "Fixed",
    "https://www.customs.go.jp/toukei/shinbun/trade-st_e/2023/202312fe.xml",
)
_HISTORY_INDEX = _INDEX.replace(
    b"<tr><td>Oct.2026",
    b'<tr><td>Dec.2023</td><td>Nov.13.2024(Fixed)</td><td><a title="2023.12" '
    b'href="./trade-st_e/2023/202312fe.xml">XML</a></td></tr><tr><td>Oct.2026',
)


def test_explicit_history_month_keeps_current_edition_and_publication_cutoff() -> None:
    assert select_monthly_release(_HISTORY_INDEX, end=date(2027, 1, 2)) == _RELEASE
    assert (
        select_monthly_release(
            _HISTORY_INDEX, end=date(2027, 1, 2), period_start=_HISTORY_RELEASE.period_start
        )
        == _HISTORY_RELEASE
    )
    with pytest.raises(ValueError, match="no eligible"):
        select_monthly_release(
            _HISTORY_INDEX, end=date(2024, 11, 12), period_start=_HISTORY_RELEASE.period_start
        )
    with pytest.raises(ValueError, match="Japan Customs"):
        select_monthly_release(
            _HISTORY_INDEX.replace(b"Nov.13.2024(Fixed)", b"Nov.13.2024(Detailed)"),
            end=date(2027, 1, 2),
            period_start=_HISTORY_RELEASE.period_start,
        )


def test_explicit_history_month_accepts_only_same_native_title() -> None:
    # The official March 2026 monthly index has the title "2026.3".
    index = _HISTORY_INDEX.replace(
        b"<tr><td>Oct.2026",
        b'<tr><td>Mar.2026</td><td>May.28.2026(Detailed)</td><td><a title="2026.3" '
        b'href="./trade-st_e/2026/2026036e.xml">XML</a></td></tr><tr><td>Oct.2026',
    )
    release = MonthlyRelease(
        date(2026, 3, 1),
        date(2026, 5, 28),
        "Detailed",
        "https://www.customs.go.jp/toukei/shinbun/trade-st_e/2026/2026036e.xml",
    )
    for variant in (index, index.replace(b'title="2026.3"', b'title="2026.03"')):
        assert (
            select_monthly_release(variant, end=date(2027, 1, 2), period_start=release.period_start)
            == release
        )
    with pytest.raises(ValueError, match="no unique XML link"):
        select_monthly_release(
            index.replace(b'title="2026.3"', b'title="2026.4"'),
            end=date(2027, 1, 2),
            period_start=release.period_start,
        )


def test_read_exact_trade_history_without_index_reconstruction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = (
        _xml()
        .replace(b"December 25, 2026", b"November 13, 2024")
        .replace(b"November 2026", b"December 2023")
        .replace(b"November 2025", b"December 2022")
        .replace(b"Exports:Detailed Data;Imports:Provisional(HS-code Basis)", b"Fixed Annual")
        .replace(
            b"<suryo>0</suryo><suryonobiritsu>ZENZO</suryonobiritsu>",
            b"<suryo>-</suryo><suryonobiritsu>ZENGEN</suryonobiritsu>",
            1,
        )
    )
    historical = accepted_document(body, release=_HISTORY_RELEASE, received_at=_RECEIVED)
    # The commodity history does not attempt to reinterpret the unrelated index table.
    with pytest.raises(ValueError, match="Japan Customs"):
        parse_trade_document(historical)
    current = accepted_document(_xml(), release=_RELEASE, received_at=_RECEIVED)
    database = tmp_path / "canonical.sqlite"
    with closing(open_connection(database)) as connection:
        assert store_document(connection, historical)
        assert store_document(connection, current)
        connection.commit()
    original = database.read_bytes()
    rows = read_trade_month(
        database, month=_HISTORY_RELEASE.period_start, edition_code="Fixed", known_at=_RECEIVED
    )
    assert len(rows) == 104
    assert {row.receipt.body_sha256 for row in rows} == {sha256(body).hexdigest()}
    assert {row.receipt.received_at for row in rows} == {_RECEIVED}
    assert {row.edition_status for row in rows} == {"fixed"}
    assert all("10 countries" in row.definition for row in rows if row.partner_code == "ASEAN")
    marker = next(row for row in rows if "quantity YoY marker ZENGEN" in row.definition)
    assert (marker.quantity, marker.quantity_yoy_percent) == (None, None)
    with pytest.raises(ValueError, match="edition differs"):
        read_trade_month(
            database,
            month=_HISTORY_RELEASE.period_start,
            edition_code="Detailed",
            known_at=_RECEIVED,
        )
    with pytest.raises(ValueError, match="no retained original"):
        read_trade_month(
            database,
            month=_HISTORY_RELEASE.period_start,
            edition_code="Fixed",
            known_at=datetime(2026, 12, 24, tzinfo=UTC),
        )
    assert (
        indicators_main(
            [
                "trade-history",
                "--db",
                str(database),
                "--month",
                "2023-12-01",
                "--edition",
                "Fixed",
                "--known-at",
                _RECEIVED.isoformat(),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == [row.model_dump(mode="json") for row in rows]
    assert database.read_bytes() == original


def _country_root() -> Element:
    root = read_monthly_release_root(_xml(), release=_RELEASE)
    table = SubElement(root, "chiikikunisogaku")
    _tag(table, "taishokikan", "November 2026")
    for label in ("Grand Total", *COUNTRY_TOTALS.values()):
        item = SubElement(table, "chiikikunisogakuinfo")
        _tag(item, "chiikikunikbn", "0" if label == "Grand Total" else "2")
        _tag(item, "chiikikuni", label)
        _tag(item, "exportkagakue", "1,234" if label == "Grand Total" else "321")
        _tag(item, "exportnobiritsu", "-2.1" if label == "Grand Total" else "12.5")
        _tag(item, "importkagakue", "1,234" if label == "Grand Total" else "456")
        _tag(item, "importnobiritsu", "-2.1" if label == "Grand Total" else "-3.5")
    return root


def test_country_totals_exact_optional_history(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = tostring(_country_root())
    doc = accepted_document(body, release=_RELEASE, received_at=_RECEIVED)
    database = tmp_path / "canonical.sqlite"
    with closing(open_connection(database)) as connection:
        assert store_document(connection, doc)
        connection.commit()
    original = database.read_bytes()
    params = dict(month=_RELEASE.period_start, edition_code="D&P", known_at=_RECEIVED)
    args = [
        "trade-history",
        "--db",
        str(database),
        "--month",
        "2026-11-01",
        "--edition",
        "D&P",
        "--known-at",
        _RECEIVED.isoformat(),
    ]
    assert indicators_main(args) == 0
    commodity_rows = json.loads(capsys.readouterr().out)
    assert len(commodity_rows) == 104
    assert commodity_rows == [
        row.model_dump(mode="json") for row in read_trade_month(database, **params)
    ]
    rows = read_country_trade_month(database, **params)
    assert len(rows) == 6
    assert {row.partner_code: row.partner_label for row in rows} == COUNTRY_TOTALS
    assert {
        (
            row.export_value_million_jpy,
            row.export_value_yoy_percent,
            row.import_value_million_jpy,
            row.import_value_yoy_percent,
            row.export_value_basis,
            row.import_value_basis,
            row.export_edition_status,
            row.import_edition_status,
        )
        for row in rows
    } == {(321, 12.5, 456, -3.5, "FOB", "CIF", "detailed", "provisional")}
    assert {row.receipt.body_sha256 for row in rows} == {sha256(body).hexdigest()}
    assert {row.receipt.received_at for row in rows} == {_RECEIVED}
    assert indicators_main([*args, "--table", "country-totals"]) == 0
    country_rows = json.loads(capsys.readouterr().out)
    assert country_rows == [row.model_dump(mode="json") for row in rows]
    assert all("quantity" not in key for row in country_rows for key in row)
    assert indicators_main(args) == 0
    assert json.loads(capsys.readouterr().out) == commodity_rows
    assert indicators_main([*args, "--table", "country-totals", "--edition", "Fixed"]) == 1
    assert "edition differs" in capsys.readouterr().err
    assert (
        indicators_main([*args, "--table", "country-totals", "--known-at", "2026-12-24T00:00:00Z"])
        == 1
    )
    assert "no retained original" in capsys.readouterr().err
    assert database.read_bytes() == original


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("missing", "coverage differs"),
        ("duplicate", "duplicate or invalid"),
        ("country-label", "coverage differs"),
        ("aggregate", "duplicate or invalid"),
        ("wrong-month", "month differs"),
        ("world-total", "WORLD total differ"),
    ],
)
def test_country_totals_reject_wrong_scope(mutation: str, reason: str) -> None:
    root = _country_root()
    table = root.findall("chiikikunisogaku")[0]
    item = table.findall("chiikikunisogakuinfo")[-1]
    if mutation == "missing":
        table.remove(item)
    elif mutation == "duplicate":
        table.append(item)
    elif mutation == "country-label":
        item.find("chiikikuni").text = "Viet Nam"
    elif mutation == "aggregate":
        item.find("chiikikunikbn").text = "1"
    elif mutation == "wrong-month":
        table.find("taishokikan").text = "October 2026"
    else:
        table.findall("chiikikunisogakuinfo")[0].find("exportkagakue").text = "100"
    with pytest.raises(ValueError, match=reason):
        read_country_trade_rows_from_root(root, release=_RELEASE)


def test_country_totals_preserve_nonnumeric_comparisons_and_missing_amount() -> None:
    root = _country_root()
    item = root.findall("chiikikunisogaku")[0].findall("chiikikunisogakuinfo")[-1]
    item.find("exportkagakue").text = "0"
    item.find("exportnobiritsu").text = "ZENZO"
    item.find("importkagakue").text = "-"
    item.find("importnobiritsu").text = "ZENGEN"
    row = read_country_trade_rows_from_root(root, release=_RELEASE)[-1]
    assert row.partner_code == "VN"
    assert (row.export_value_million_jpy, row.export_value_yoy_percent) == (0, None)
    assert (row.import_value_million_jpy, row.import_value_yoy_percent) == (None, None)
    assert "export value YoY marker ZENZO" in row.definition
    assert "import value YoY marker ZENGEN" in row.definition
    item.find("importnobiritsu").text = "1.5"
    with pytest.raises(ValueError, match="growth lacks its native amount"):
        read_country_trade_rows_from_root(root, release=_RELEASE)

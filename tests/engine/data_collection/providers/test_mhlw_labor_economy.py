import json
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from io import BytesIO

import pytest
from openpyxl import Workbook

from baibai_engine.data_collection.acquisition.policy import acquisition_groups
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers import mhlw_labor_economy as provider
from baibai_engine.data_collection.receipts.native_sources.documents import store_document
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_jobs.acquisition.economic_cli import main as economic_main

_SOURCE = "mhlw-labor-economy"
_CURRENT = date(2026, 11, 1)
_PREVIOUS = date(2025, 11, 1)


def _article(year, month, publication, infid):
    era = str(year - 2018) + (f"({year})" if year >= 2026 else "")
    return f"""
      <article>
        <li><span>調査年月</span>{year}年{month - 1}～{month + 1}月期</li>
        <li><span>公開（更新）日</span>{publication}</li>
        <a href="/stat-search/file-download?statInfId={infid}&amp;fileKind=2">PDF</a>
        <a data-value="{infid}"><span>令和{era}年{month}月調査</span>
        <span>1</span><span>概況（結果の概要、付属統計表）</span></a>
      </article>
    """


_LISTING = (
    _article(2026, 11, "2026-12-22", "000040549296")
    + _article(2026, 8, "2026-09-29", "000040504443")
    + _article(2025, 11, "2025-12-23", "000040383549")
)


def _workbook(survey, *, bad_period=False, fully_passed=9):
    wb = Workbook()
    labor = wb.active
    labor.title = "表３、表４"
    year = survey.year
    era = str(year - 2018) + (f"({year})" if year >= 2026 else "")
    for offset, table, employment in ((0, 3, "正社員等"), (21, 4, "パートタイム")):
        for column, text in {
            "B": (
                f"表{table}　産業別{employment}労働者過不足状況及び{employment}労働者過不足判断D.I."
            ),
            "L": "（「不足」－「過剰」，単位：％、ポイント）",
        }.items():
            labor[f"{column}{2 + offset if column == 'B' else 3 + offset}"] = text
        labor[f"J{4 + offset}"] = f"令和{era}年{survey.month}月調査 1)"
        for column, label in zip(("J", "K", "L"), ("不足", "過剰", "D.I."), strict=True):
            labor[f"{column}{5 + offset}"] = label
        for index, name in enumerate(provider._INDUSTRIES):
            row = 6 + offset + index
            labor.cell(row, 2 if index == 0 else 3, name)
            amounts = (32, "-", 32) if not offset else (2, 5, -3)
            for column, amount in enumerate(amounts, 10):
                labor.cell(row, column, amount)
    business = wb.create_sheet("付属統計表第１表")
    for address, value in {
        "B3": "第１表　業況の対前期動向要因別事業所割合",
        "Q4": "（単位：％）",
        "F5": "計",
        "G5": "改善",
        "L5": "ほぼ同じ",
        "M5": "悪化",
        "I6": "主に数量（生産量等）の増加・減少による",
        "J6": "主に販売価格の上昇・下落による",
        "K6": "主にコストの上昇・下落による",
        "O6": "主に数量（生産量等）の増加・減少による",
        "P6": "主に販売価格の上昇・下落による",
        "Q6": "主にコストの上昇・下落による",
    }.items():
        business[address] = value
    first, last = provider._actual_quarter(survey)
    actual_era = str(first.year - 2018) + (f"({first.year})" if year >= 2026 else "")
    period = f"令和{actual_era}年{first.month}～{last.month}月期"
    for row, part in enumerate((period, "見込" if bad_period else "実績"), 11):
        business.cell(row, 2, part)
    names = provider._INDUSTRIES
    for row, column, label in [
        (7, 3, names[0]),
        (12, 4, names[1]),
        (13, 4, names[2]),
        (18, 5, "消費関連業種"),
        (19, 5, "素材関連業種"),
        (20, 5, "機械関連業種"),
        (21, 4, names[3]),
        (22, 4, names[4]),
        (23, 4, names[5]),
        (24, 5, "卸売業"),
        (25, 5, "小売業"),
        *[(row, 4, label) for row, label in enumerate(names[6:], 26)],
    ]:
        business.cell(row, column, label)
        for c, value in enumerate((100, 22, 100, 71, 19, 10, 57, 21, 100, 38, 0, 62), 6):
            business.cell(row, c, value)
    business["C33"] = names[0]  # Next block: not another actual observation.
    business["G33"] = 99

    wage = wb.create_sheet("表６")
    if survey.month == 11:
        title_cell = "B" if year == 2025 else "C"
        wage[f"{title_cell}3"] = (
            f"表６　産業、令和{era}年度の人件費総額の増加の有無、"
            "人件費増加分の価格転嫁実現の有無及び価格転嫁割合別事業所割合"
        )
        wage[f"{title_cell}4"] = f"（令和{era}年11月１日現在）"
        for address, label in {
            "P5": "（単位：％）",
            "E7": "人件費総額が増加している（増加する見込み）",
            "O7": "人件費総額が増加していない（増加しない見込み）",
            "G8": "人件費増加分を一部でも価格転嫁した 1)",
            "L8": "０割（価格据え置き）",
            "M8": "価格転嫁の必要がない",
            "N8": "無回答",
            "H10": "10割",
            "I10": "７～９割程度",
            "J10": "４～６割程度",
            "K10": "１～３割程度",
        }.items():
            wage[address] = label
        for index, label in enumerate(names):
            row = 11 + index + (1 if year >= 2026 and index else 0)
            wage.cell(row, 2 if index == 0 else 3, label)
            for column, value in enumerate(
                (100, 73, 100, 48, fully_passed, "-", 11, 28, 31, 20, 1, 26, 1), 4
            ):
                wage.cell(row, column, value)
        if year >= 2026:
            wage["B12"] = "令和７(2025)年11月調査（調査産業計）2)"
            wage["H12"] = 1
    else:
        wage["B3"] = "別の調査期の特別項目"
    out = BytesIO()
    wb.save(out)
    wb.close()
    return out.getvalue()


def test_quarterly_workbook_shapes_and_original_denominators():
    current = provider._read(_workbook(_CURRENT), _CURRENT)
    previous = provider._read(_workbook(_PREVIOUS), _PREVIOUS)
    assert len(current["labor_shortage"]["rows"]) == 13
    assert current["labor_shortage"]["rows"][2]["regular_surplus_pct"] is None
    assert current["labor_shortage"]["rows"][2]["part_time_di_points"] == -3
    assert current["business_conditions_actual"]["period_start"] == "2026-07-01"
    assert current["business_conditions_actual"]["period_end"] == "2026-09-30"
    business = current["business_conditions_actual"]["rows"]
    assert len(business) == 18
    retail = next(row for row in business if row["industry"] == "小売業")
    assert retail["worsened_pct"] == 21
    assert retail["worsened_main_price_pct"] == 0
    assert retail["parent_industry"] == "卸売業，小売業"
    wage = current["labor_cost_pass_through"]["rows"]
    assert len(wage) == 13
    assert wage[1]["sheet_row"] == 13
    assert previous["labor_cost_pass_through"]["rows"][1]["sheet_row"] == 12
    assert wage[1]["cost_increased_pct"] == 73
    assert wage[1]["cost_increased_base_pct"] == 100
    assert wage[1]["fully_passed_pct"] == 9
    assert wage[1]["passed_70_to_90_pct"] is None
    august = date(2026, 8, 1)
    other = provider._read(_workbook(august), august)
    assert other["labor_cost_pass_through"] is None
    assert other["business_conditions_actual"]["period_start"] == "2026-04-01"
    february = date(2027, 2, 1)
    assert (
        provider._read(_workbook(february), february)["business_conditions_actual"]["period_end"]
        == "2026-12-31"
    )


def test_wrong_edition_and_forecast_not_accepted():
    with pytest.raises(IndicatorsProviderError, match="invalid MHLW"):
        provider._read(_workbook(_PREVIOUS), _CURRENT)
    with pytest.raises(IndicatorsProviderError, match="invalid MHLW"):
        provider._read(_workbook(_CURRENT, bad_period=True), _CURRENT)


def test_acquire_two_editions_and_read_only_actual_receipt(tmp_path, monkeypatch, capsys):
    source = require_source(_SOURCE)
    assert source.acquisition == "on_demand"
    assert source.provider not in acquisition_groups()
    previous = _workbook(_PREVIOUS)
    current = _workbook(_CURRENT)
    payloads = {
        provider.LANDING: _LISTING.encode(),
        provider._workbook_url(_PREVIOUS): previous,
        provider._workbook_url(_CURRENT): current,
    }
    calls = []

    def fake_fetch(session, url, **kwargs):
        calls.append(url)
        return payloads[url]

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    owner = provider.MhlwLaborEconomySource()
    docs = list(owner.fetch_documents(source, end=date(2026, 12, 30), session=object()))
    assert calls == list(payloads)
    assert [doc.request_key for doc in docs] == ["2025-12-23", "2026-12-22"]
    assert [doc.payload for doc in docs] == [previous, current]
    db = tmp_path / "labor.sqlite"
    with closing(initialize_database(db)) as con, con:
        for doc in docs:
            store_document(con, doc)
        receipt = docs[-1].fetched_at
        revised = receipt + timedelta(hours=1)
        store_document(
            con, replace(docs[-1], fetched_at=revised, payload=_workbook(_CURRENT, fully_passed=10))
        )
        with pytest.raises(ValueError, match="no retained"):
            provider.read_saved_labor_economy(
                con,
                source_id=_SOURCE,
                published_on=date(2026, 12, 22),
                cutoff=receipt - timedelta(microseconds=1),
            )
        result = provider.read_saved_labor_economy(
            con, source_id=_SOURCE, published_on=date(2026, 12, 22), cutoff=receipt
        )
        assert result["received_at"] == receipt.isoformat()
        assert result["labor_cost_pass_through"]["rows"][0]["fully_passed_pct"] == 9
        correction = provider.read_saved_labor_economy(
            con, source_id=_SOURCE, published_on=date(2026, 12, 22), cutoff=revised
        )
        assert correction["labor_cost_pass_through"]["rows"][0]["fully_passed_pct"] == 10
    before = db.read_bytes()
    common = ["--db", str(db), "--cutoff", receipt.isoformat()]
    assert economic_main(["read", _SOURCE, "--latest-retained", *common]) == 0
    latest = json.loads(capsys.readouterr().out)
    assert economic_main(["read", _SOURCE, "--published-on", "2026-12-22", *common]) == 0
    assert json.loads(capsys.readouterr().out) == latest
    assert latest["survey_date"] == _CURRENT.isoformat()
    assert db.read_bytes() == before
    assert calls == list(payloads)


def test_requested_past_date_does_not_refetch_current_as_old(monkeypatch):
    calls = []

    def fake_fetch(session, url, **kwargs):
        calls.append(url)
        return _LISTING.encode()

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    with pytest.raises(IndicatorsProviderError, match="outside requested publication"):
        list(
            provider.MhlwLaborEconomySource().fetch_documents(
                require_source(_SOURCE), end=date(2026, 12, 21), session=object()
            )
        )
    assert calls == [provider.LANDING]


def test_selected_editions_cannot_alias_the_same_publication_key(monkeypatch):
    listing = _LISTING.replace("2025-12-23", "2026-12-22")
    calls = []

    def fake_fetch(session, url, **kwargs):
        calls.append(url)
        return listing.encode()

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    with pytest.raises(IndicatorsProviderError, match="ambiguous publication"):
        list(
            provider.MhlwLaborEconomySource().fetch_documents(
                require_source(_SOURCE), end=date(2026, 12, 30), session=object()
            )
        )
    assert calls == [provider.LANDING]

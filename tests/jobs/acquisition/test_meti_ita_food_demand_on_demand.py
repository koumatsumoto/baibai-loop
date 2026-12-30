import json
from contextlib import closing
from datetime import UTC, date, datetime
from hashlib import sha256
from io import BytesIO

import openpyxl
import pytest

from baibai_engine.data_collection.acquisition import policy
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers import meti_ita_food_demand as provider
from baibai_engine.data_collection.receipts.native_sources import store
from baibai_engine.data_collection.receipts.native_sources.documents import read_documents
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_jobs.acquisition import economic_cli
from baibai_jobs.integration import economic_handoff
from baibai_jobs.integration.native_source_merge import reconcile_stores, verify_stores

SID = "meti-ita-food-demand"
LATEST = date(2018, 2, 1)
PUBLISHED = datetime(2018, 4, 16, 13, 30, tzinfo=provider.JST)
LISTING = (
    '<a class="stat-download_icon_top" href="/stat-search/file-download?statInfId=000040272407&amp;fileKind=0">EXCEL</a>'
    '<table class="stat-resource_sheet">'
    "<tr><th>政府統計コード</th><td>00550360</td></tr>"
    "<tr><th>提供分類2</th><td>令和２年（2020年）基準</td></tr>"
    "<tr><th>表番号</th><td>1</td></tr>"
    "<tr><th>表名区分1</th><td>原指数</td></tr>"
    "<tr><th>表名区分2</th><td>月次</td></tr>"
    "<tr><th>担当機関</th><td>経済産業省</td></tr>"
    "<tr><th>調査年月</th><td>2018年 2月</td></tr>"
    "<tr><th>公開年月日時分</th><td>2018-04-16 13:30</td></tr></table>"
).encode()


def workbook_bytes(alteration: str = "") -> bytes:
    workbook = openpyxl.Workbook()
    workbook.active.title = "利用上の注意"
    sheet = workbook.create_sheet("ITA")
    sheet.append([provider.HEADER])
    sheet.append([None, None, "時系列コード", 2018000101, 2018000202])
    sheet.append(["品目番号", "品目名称", "ウエイト", 201801, 201802])
    # Look up by source code and exact label, not production row numbers.
    sheet.append(["DDC0000I", "飲食料品卸売業", 171.3, 999, 999])
    sheet.append(["DJB0000I", "飲食店、飲食サービス業", 280.3, 100.2, 99.0])
    sheet.append(["DDCA200I", "食料・飲料卸売業", 90.2, None, 0])
    sheet.append(["DBCA000I", "ソフトウェア業", 73.2, 117.7, 125.7])
    sheet.append(["DBCB000I", "情報処理・提供サービス業", 53.1, None, 108.7])
    if alteration == "basis":
        sheet["A1"] = provider.HEADER.replace("2019-2020", "2010")
    elif alteration == "seasonal":
        sheet["A1"] = provider.HEADER.replace("原指数", "季調済指数")
    elif alteration == "duplicate":
        sheet.append(["DDCA200I", "食料・飲料卸売業", 90.2, 1, 2])
    elif alteration == "missing":
        sheet.delete_rows(6)
    elif alteration == "label":
        sheet["B6"] = "飲食料品卸売業"
    elif alteration == "month":
        sheet["E2"] = 2018000303
    elif alteration == "formula":
        sheet["E6"] = "=1+2"
    elif alteration == "outside_month":
        sheet["F6"] = 7
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def test_exact_source_metadata_and_publisher_clock():
    assert provider.parse_latest_release(LISTING) == provider.Release(
        provider.DOWNLOAD, PUBLISHED, LATEST
    )
    for altered in (
        LISTING.replace(b"000040272407", b"000040272409"),
        LISTING.replace("原指数".encode(), "季節調整済指数".encode()),
        LISTING.replace(b"2018-04-16 13:30", b"2018-04-16"),
        LISTING.replace("2018年 2月".encode(), "2018年 4月".encode()),
    ):
        with pytest.raises(IndicatorsProviderError):
            provider.parse_latest_release(altered)


def test_two_series_only_zero_missing_and_source_coordinates():
    points = provider.read_activity_series(workbook_bytes(), latest_month=LATEST)
    assert [(p.series_id, p.observed_month, p.index, p.index_cell) for p in points] == [
        ("DDCA200I", date(2018, 1, 1), None, "D6"),
        ("DDCA200I", LATEST, 0, "E6"),
        ("DJB0000I", date(2018, 1, 1), 100.2, "D5"),
        ("DJB0000I", LATEST, 99, "E5"),
    ]
    assert all(p.sheet == "ITA" for p in points)


def test_selected_service_series_use_exact_labels_and_same_month_axis():
    series = (
        ("DBCB000I", "情報処理・提供サービス業"),
        ("DBCA000I", "ソフトウェア業"),
    )
    points = provider.read_activity_series(workbook_bytes(), latest_month=LATEST, series=series)
    assert [(p.series_id, p.observed_month, p.index, p.index_cell) for p in points] == [
        ("DBCB000I", date(2018, 1, 1), None, "D8"),
        ("DBCB000I", LATEST, 108.7, "E8"),
        ("DBCA000I", date(2018, 1, 1), 117.7, "D7"),
        ("DBCA000I", LATEST, 125.7, "E7"),
    ]
    with pytest.raises(IndicatorsProviderError):
        provider.read_activity_series(
            workbook_bytes(), latest_month=LATEST, series=(("DBCA000I", "情報サービス業"),)
        )


@pytest.mark.parametrize(
    "alteration",
    ["basis", "seasonal", "duplicate", "missing", "label", "month", "formula", "outside_month"],
)
def test_workbook_wrong_series_axis_or_basis_is_not_admitted(alteration):
    with pytest.raises(IndicatorsProviderError):
        provider.read_activity_series(workbook_bytes(alteration), latest_month=LATEST)


@pytest.mark.parametrize(
    ("limit", "reason"),
    [
        ("MAX_WORKBOOK_XML_BYTES", "expanded METI ITA workbook"),
        ("MAX_WORKBOOK_CELLS", "existing cell limit"),
    ],
)
def test_workbook_shared_limits_remain_enforced(monkeypatch, limit, reason):
    monkeypatch.setattr(provider, limit, 1)
    with pytest.raises(IndicatorsProviderError) as error:
        provider.read_activity_series(workbook_bytes(), latest_month=LATEST)
    assert reason in str(error.value.__cause__)


def test_named_native_owner_and_read_no_daily_group_or_source_mutation(
    tmp_path, monkeypatch, capsys
):
    source = require_source(SID)
    assert source.acquisition == "on_demand"
    assert policy.retains_all_returned_periods(source)
    assert SID not in [
        s for g in policy.acquisition_groups() for s in economic_handoff.selected_sources(g)
    ]
    assert source.provider not in policy.acquisition_groups()
    body = workbook_bytes()
    calls = []
    received = datetime(2018, 4, 20, 1, 2, 3, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return received.astimezone(tz or UTC)

    def fake_fetch(_session, url, **kwargs):
        assert kwargs["allow_redirects"] is False
        calls.append(url)
        return {provider.LANDING: LISTING, provider.DOWNLOAD: body}[url]

    monkeypatch.setattr(provider, "datetime", Clock)
    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    path = tmp_path / "source.sqlite"
    args = ["refresh", SID, "--all-history", "--db", str(path)]
    assert economic_cli.main([*args, "--end", "2018-04-16"]) == 0
    assert calls == [provider.LANDING, provider.DOWNLOAD]
    capsys.readouterr()
    with closing(store.open_read_only_connection(path)) as con:
        (d,) = tuple(read_documents(con, SID))
        assert (d.request_key, d.source_url, d.payload, d.fetched_at) == (
            "2018-04-16",
            provider.DOWNLOAD,
            body,
            received,
        )
        assert d.metadata["published_at"] == PUBLISHED.isoformat()
        assert d.metadata["landing_sha256"] == sha256(LISTING).hexdigest()
        assert con.execute("SELECT COUNT(*) FROM economic_source_records").fetchone()[0] == 0
        assert con.execute("SELECT status,record_count FROM economic_source_runs").fetchone()[
            :
        ] == ("ok", 1)
    canonical = tmp_path / "canonical.sqlite"
    with closing(store.initialize_database(canonical)):
        pass
    reconcile_stores(canonical, path)
    verify_stores(canonical, path)
    before = sha256(path.read_bytes()).hexdigest()
    read_args = ["read", SID, "--published-on", "2018-04-16", "--db", str(path), "--cutoff"]
    assert economic_cli.main([*read_args, received.isoformat()]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["published_at"] == PUBLISHED.isoformat()
    assert output["received_at"] == received.isoformat()
    assert output["unit"] == provider.UNIT
    assert output["body_sha256"] == sha256(body).hexdigest()
    assert len(output["points"]) == 4
    service_args = [
        *read_args,
        received.isoformat(),
        "--series-code",
        "DBCA000I",
        "--series-code",
        "DBCB000I",
    ]
    assert economic_cli.main(service_args) == 0
    selected = json.loads(capsys.readouterr().out)
    assert selected["received_at"] == output["received_at"]
    assert selected["body_sha256"] == output["body_sha256"]
    assert [(p["series_id"], p["index"]) for p in selected["points"]] == [
        ("DBCA000I", 117.7),
        ("DBCA000I", 125.7),
        ("DBCB000I", None),
        ("DBCB000I", 108.7),
    ]
    latest_service_args = ["read", SID, "--latest-retained", *service_args[4:]]
    assert economic_cli.main(latest_service_args) == 0
    assert json.loads(capsys.readouterr().out) == selected
    assert economic_cli.main([*read_args, received.isoformat(), "--series-code", "unknown"]) == 1
    assert economic_cli.main([*service_args, "--series-code", "DBCA000I"]) == 1
    assert economic_cli.main([*read_args, "2018-04-19T00:00:00Z", "--series-code", "DBCA000I"]) == 1
    assert economic_cli.main([*read_args, "2018-04-19T00:00:00Z"]) == 1
    assert sha256(path.read_bytes()).hexdigest() == before
    assert calls == [provider.LANDING, provider.DOWNLOAD]


def test_future_edition_stops_before_workbook(tmp_path, monkeypatch):
    calls = []

    def fake_fetch(_session, url, **_kwargs):
        calls.append(url)
        assert url == provider.LANDING
        return LISTING

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    path = tmp_path / "source.sqlite"
    assert (
        economic_cli.main(
            ["refresh", SID, "--all-history", "--end", "2018-04-15", "--db", str(path)]
        )
        == 1
    )
    assert calls == [provider.LANDING]
    with closing(store.open_read_only_connection(path)) as con:
        assert not tuple(read_documents(con, SID))

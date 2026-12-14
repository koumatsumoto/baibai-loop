"""Native source records survive arithmetic failures and replace outputs atomically."""

import io
import json
import sqlite3
import zipfile
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.provider_fixtures import _FakeResponse, _StaticSession, h15_zip

import baibai_engine.data_collection.acquisition.refresh as acquisition
import baibai_engine.machine_analysis.observations.economic_indicators.service as indicator_service
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers.cftc import CftcSource
from baibai_engine.data_collection.providers.ecb.fx import EcbFxSource, parse_ecb_reference_csv
from baibai_engine.data_collection.providers.estat.dashboard import EStatDashboardSource
from baibai_engine.data_collection.providers.federal_reserve.h15 import parse_h15_package
from baibai_engine.data_collection.providers.multpl import parse_multpl_table
from baibai_engine.data_collection.receipts.native_sources.records import (
    read_snapshots,
    store_snapshot,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.transport.context import FetchContext
from baibai_engine.machine_analysis.generation.runners.market_reading import (
    READING_RULES_PATH,
    read_store_snapshot,
)
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_engine.machine_analysis.observations.economic_indicators.reader import (
    build_store_observation_reader,
)
from baibai_engine.machine_analysis.observations.economic_indicators.service import (
    IndicatorsService,
)

DAY = date(2026, 10, 13)


def test_cftc_keeps_paired_native_values_and_empty_correction_hides_prior_reading(
    tmp_path, monkeypatch
):
    database = tmp_path / "indicators.sqlite"
    series_id = "positioning.jpy_noncomm_net"
    row = {"noncomm_positions_long_all": "3", "noncomm_positions_short_all": "5", "unused": None}
    replies = [{DAY: [row]}, {}]
    monkeypatch.setattr(acquisition, "fetch_native_records", lambda *a, **k: replies.pop(0))
    definition = load_definitions().by_id()[series_id]
    service = IndicatorsService(database)
    outcome = acquisition.refresh_sources(
        [definition.source_id], db_path=database, start=DAY, end=DAY
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    result = service.get_range(series_id, start=DAY, end=DAY)
    assert result.observations[0].value == -2.0
    with closing(sqlite3.connect(database)) as conn:
        assert next(read_snapshots(conn, DAY, DAY, source_id="cftc-cot-jpy")).records == (row,)
    assert service.get_range(series_id, start=DAY, end=DAY).observations == result.observations
    assert len(replies) == 1

    outcome = acquisition.refresh_sources(
        [definition.source_id], db_path=database, start=DAY, end=DAY
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    assert service.get_range(series_id, start=DAY, end=DAY).observations == ()
    with closing(sqlite3.connect(database)) as conn:
        read = build_store_observation_reader(conn, series=load_definitions().series)
        assert read(series_id, DAY, date(2026, 10, 14)) == ()


def test_ecb_crosses_use_one_native_row_and_missing_leg_never_uses_old_output(tmp_path):
    database = tmp_path / "indicators.sqlite"
    definitions = load_definitions().by_id()
    assert {definitions[key].source_id for key in ("usd_jpy", "eur_jpy", "aud_jpy")} == {"ecb-fx"}
    assert len({definitions[key].reading_key for key in ("usd_jpy", "eur_jpy", "aud_jpy")}) == 3
    with closing(initialize_database(database)) as conn, conn:
        store_snapshot(
            conn,
            source_id="ecb-fx",
            observed_at=DAY,
            fetched_at=datetime(2026, 10, 14, tzinfo=UTC),
            records=[{"Date": DAY.isoformat(), "JPY": "180", "USD": "1.2", "AUD": "N/A"}],
        )
    with closing(sqlite3.connect(database)) as conn:
        read = build_store_observation_reader(conn, series=load_definitions().series)
        usd = read("usd_jpy", DAY, DAY)[0]
        eur = read("eur_jpy", DAY, DAY)[0]
        assert usd.value == 150.0
        assert eur.value == 180.0
        assert usd.source_url == eur.source_url == require_source("ecb-fx").source_url
        assert usd.vintage_at == eur.vintage_at == datetime(2026, 10, 14, tzinfo=UTC)
        assert read("aud_jpy", DAY, DAY) == ()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("cells", "expected"),
    [(("1.2", "1.25"), None), (("1.2", "1.25", "N/A"), None), (("1.2", "N/A"), 147.5)],
    ids=("conflict", "conflict-with-missing", "missing-without-conflict"),
)
def test_ecb_conflicting_cross_does_not_hide_independent_readings(
    tmp_path, cells, expected, reverse
):
    prior_day = DAY - timedelta(days=1)
    current_rows = "".join(
        f"{DAY},180,{cell},1.5\n" for cell in (cells[::-1] if reverse else cells)
    )
    rows = parse_ecb_reference_csv(
        f"Date,JPY,USD,AUD\n{prior_day},177,1.2,1.5\n{current_rows}",
        start=prior_day,
        end=DAY,
    )
    received = datetime(2026, 10, 14, tzinfo=UTC)
    with closing(initialize_database(tmp_path / "indicators.sqlite")) as connection, connection:
        for observed_at, records in rows.items():
            store_snapshot(
                connection,
                source_id="ecb-fx",
                observed_at=observed_at,
                fetched_at=received,
                records=records,
            )
        snapshot = read_store_snapshot(connection, asof=DAY, rules_path=READING_RULES_PATH)

    readings = {row.series_id: row for row in snapshot.series}
    usd = readings["usd_jpy"]
    assert usd.latest_value == expected
    if expected is None:
        # A conflicting response must not turn into dated carry just because it also has N/A.
        assert usd.observed_at is None
        assert usd.flags == ("source_unreadable",)
    else:
        assert usd.observed_at == prior_day
        assert usd.flags == ()
    assert readings["eur_jpy"].latest_value == 180.0
    assert readings["aud_jpy"].latest_value == 120.0
    assert readings["eur_jpy"].observed_at == readings["aud_jpy"].observed_at == DAY


def test_unusable_calculation_does_not_roll_back_native_bulk_records(tmp_path, monkeypatch):
    database = tmp_path / "indicators.sqlite"
    first = date(2000, 1, 1)
    row = {"noncomm_positions_long_all": "3", "noncomm_positions_short_all": None}
    monkeypatch.setattr(acquisition, "fetch_native_records", lambda *a, **k: {first: [row]})
    outcome = acquisition.refresh_sources(
        ["cftc-cot-jpy"], db_path=database, start=None, end=first
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    assert (
        IndicatorsService(database)
        .get_range("positioning.jpy_noncomm_net", start=first, end=first)
        .observations
        == ()
    )
    with closing(sqlite3.connect(database)) as conn:
        assert next(read_snapshots(conn, first, first, source_id="cftc-cot-jpy")).records == (row,)
        assert conn.execute("SELECT status, record_count FROM economic_source_runs").fetchall() == [
            ("ok", 1)
        ]


def test_bulk_sources_share_response_bytes_and_do_not_project_away_native_fields():
    definitions = load_definitions().by_id()
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("eurofxref-hist.csv", "Date,JPY,USD,AUD,CHF\n2026-10-13,180,1.2,1.5,N/A\n")
    response = _FakeResponse(content.getvalue())
    session = _StaticSession(response)
    with FetchContext() as context:
        for series_id in ("usd_jpy", "eur_jpy", "aud_jpy"):
            rows = EcbFxSource().fetch_records(
                require_source(definitions[series_id].source_id),
                start=DAY,
                end=DAY,
                session=session,
                context=context,
            )
            assert rows[DAY][0]["CHF"] == "N/A"
        assert len(context.bytes_cache) == 1
    cftc = [
        {
            "report_date_as_yyyy_mm_dd": DAY.isoformat(),
            "cftc_contract_market_code": "097741",
            "noncomm_positions_long_all": "0",
            "noncomm_positions_short_all": "5",
            "extra": "kept",
        }
    ]
    params_seen = []

    class Session(_StaticSession):
        def get(self, url, **kwargs):
            params_seen.append(kwargs["params"])
            return super().get(url, **kwargs)

    rows = CftcSource().fetch_records(
        require_source(definitions["positioning.jpy_noncomm_net"].source_id),
        start=DAY,
        end=DAY,
        session=Session(_FakeResponse(json.dumps(cftc).encode())),
    )
    assert rows[DAY][0] == cftc[0]
    assert "$select" not in params_seen[0]


@pytest.mark.parametrize(
    ("long", "short", "expected"), [("0", "0", 0.0), ("0", "5", -5.0), ("5", None, None)]
)
def test_native_positioning_preserves_zero_and_missingness(tmp_path, long, short, expected):
    database = tmp_path / "indicators.sqlite"
    with closing(initialize_database(database)) as conn, conn:
        store_snapshot(
            conn,
            source_id="cftc-cot-jpy",
            observed_at=DAY,
            fetched_at=datetime(2026, 10, 14, tzinfo=UTC),
            records=[{"noncomm_positions_long_all": long, "noncomm_positions_short_all": short}],
        )
        read = build_store_observation_reader(conn, series=load_definitions().series)
        result = read("positioning.jpy_noncomm_net", DAY, DAY)
        assert (result[0].value if result else None) == expected


def test_latest_reads_empty_native_window_after_explicit_acquisition(tmp_path, monkeypatch):
    monkeypatch.setattr(indicator_service, "_today_jst", lambda: DAY)
    row = {"noncomm_positions_long_all": "7", "noncomm_positions_short_all": "2"}
    replies = [{}, {DAY: [row]}]
    monkeypatch.setattr(acquisition, "fetch_native_records", lambda *a, **k: replies.pop(0))
    database = tmp_path / "indicators.sqlite"
    service = IndicatorsService(database)
    series_id = "positioning.jpy_noncomm_net"
    source_id = load_definitions().by_id()[series_id].source_id
    outcome = acquisition.refresh_sources(
        [source_id], db_path=database, start=DAY - timedelta(days=60), end=DAY
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    assert service.get_range(series_id, start=DAY - timedelta(days=60), end=DAY).observations == ()
    assert service.get_latest(series_id).observations == ()
    assert len(replies) == 1
    outcome = acquisition.refresh_sources(
        [source_id], db_path=database, start=DAY - timedelta(days=60), end=DAY
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    latest = service.get_latest(series_id)
    assert latest.observations[0].value == 5.0
    assert replies == []


def test_conflicting_native_values_remain_stored_when_reading_refuses_them(tmp_path, monkeypatch):
    database = tmp_path / "indicators.sqlite"
    rows = [
        {"noncomm_positions_long_all": "7", "noncomm_positions_short_all": "2"},
        {"noncomm_positions_long_all": "7", "noncomm_positions_short_all": "3"},
    ]
    monkeypatch.setattr(acquisition, "fetch_native_records", lambda *a, **k: {DAY: rows})
    outcome = acquisition.refresh_sources(["cftc-cot-jpy"], db_path=database, start=DAY, end=DAY)[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    with pytest.raises(ValueError, match="conflicting native inputs"):
        IndicatorsService(database).get_range("positioning.jpy_noncomm_net", start=DAY, end=DAY)
    with closing(sqlite3.connect(database)) as conn:
        assert next(read_snapshots(conn, DAY, DAY, source_id="cftc-cot-jpy")).records == tuple(rows)


def test_dashboard_retains_publication_states_and_null_correction(tmp_path, monkeypatch):
    database = tmp_path / "indicators.sqlite"
    series_id = "jp.unemployment"
    series = load_definitions().by_id()[series_id]
    may, june = date(2026, 5, 1), date(2026, 6, 1)
    final = {"@time": "20260500", "@isProvisional": "0", "@unit": "001", "$": "2.4", "extra": None}
    provisional = {"@time": "20260600", "@isProvisional": "1", "@unit": "001", "$": "2.9"}
    correction = {**final, "$": "-"}
    june_final = {**provisional, "@isProvisional": "0", "$": "2.6"}
    replies = [
        {may: [final], june: [provisional]},
        {may: [correction], june: [provisional, june_final]},
    ]
    monkeypatch.setattr(acquisition, "fetch_native_records", lambda *a, **k: replies.pop(0))
    service = IndicatorsService(database)
    outcome = acquisition.refresh_sources(
        [series.source_id], db_path=database, start=may, end=june
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    result = service.get_range(series_id, start=may, end=june)
    assert [(item.observed_at, item.value) for item in result.observations] == [(may, 2.4)]
    with closing(sqlite3.connect(database)) as conn:
        snapshots = {
            item.observed_at: item.records
            for item in read_snapshots(conn, may, june, source_id=series.source_id)
        }
        assert snapshots[may] == (final,)
        assert snapshots[june] == (provisional,)
    assert service.get_range(series_id, start=may, end=june).observations == result.observations
    assert len(replies) == 1
    outcome = acquisition.refresh_sources(
        [series.source_id], db_path=database, start=may, end=june
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    result = service.get_range(series_id, start=may, end=june)
    assert [(item.observed_at, item.value) for item in result.observations] == [(june, 2.6)]
    with closing(sqlite3.connect(database)) as conn:
        read = build_store_observation_reader(conn, series=load_definitions().series)
        assert [(item.observed_at, item.value) for item in read(series_id, may, june)] == [
            (june, 2.6)
        ]
        assert next(read_snapshots(conn, may, may, source_id=series.source_id)).records == (
            correction,
        )


def test_dashboard_keeps_native_input_when_numeric_reading_fails(tmp_path, monkeypatch):
    database = tmp_path / "indicators.sqlite"
    series = load_definitions().by_id()["jp.unemployment"]
    row = {"@isProvisional": "0", "@unit": "001", "$": 2.4}
    monkeypatch.setattr(acquisition, "fetch_native_records", lambda *a, **k: {DAY: [row]})
    outcome = acquisition.refresh_sources([series.source_id], db_path=database, start=DAY, end=DAY)[
        0
    ]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    with pytest.raises(ValueError, match="value is not a string"):
        IndicatorsService(database).get_range(series.series_id, start=DAY, end=DAY)
    with closing(sqlite3.connect(database)) as conn:
        assert next(read_snapshots(conn, DAY, DAY, source_id=series.source_id)).records == (row,)


def test_dashboard_live_response_shape_keeps_preliminary_wage_print(tmp_path, monkeypatch):
    # Public nominal-wage VALUE examples observed 2026-10-16 from the registered
    # getData endpoint. Only the response envelope is a reduced test fixture.
    series = load_definitions().by_id()["jp.nominal_wage_index"]
    july, august = date(2026, 7, 1), date(2026, 8, 1)
    final = {
        "@indicator": "0302030202010090010",
        "@unit": "000",
        "@stat": "00450071",
        "@regionCode": "00000",
        "@time": "20260700",
        "@cycle": "1",
        "@regionRank": "2",
        "@isSeasonal": "2",
        "@isProvisional": "0",
        "$": "114.7",
    }
    provisional = {**final, "@time": "20260800", "@isProvisional": "1", "$": "112.4"}
    payload = {
        "GET_STATS": {
            "RESULT": {"status": "0"},
            "STATISTICAL_DATA": {
                "RESULT_INF": {"TOTAL_NUMBER": "2"},
                "DATA_INF": {"DATA_OBJ": [{"VALUE": final}, {"VALUE": provisional}]},
            },
        }
    }
    session = _StaticSession(_FakeResponse(json.dumps(payload).encode()))
    native = EStatDashboardSource().fetch_records(
        require_source(series.source_id), start=july, end=august, session=session
    )
    assert native == {july: [final], august: [provisional]}
    monkeypatch.setattr(acquisition, "fetch_native_records", lambda *a, **k: native)
    database = tmp_path / "indicators.sqlite"
    outcome = acquisition.refresh_sources(
        [series.source_id], db_path=database, start=july, end=august
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    result = IndicatorsService(database).get_range(series.series_id, start=july, end=august)
    assert [(item.observed_at, item.value, item.unit) for item in result.observations] == [
        (july, 114.7, "index")
    ]
    with closing(sqlite3.connect(database)) as conn:
        stored = {
            item.observed_at: item.records
            for item in read_snapshots(conn, july, august, source_id=series.source_id)
        }
        assert stored[july] == (final,)
        assert stored[august] == (provisional,)


def test_estat_missing_cell_replaces_prior_numeric_reading_without_erasing_native_fields(
    tmp_path, monkeypatch
):
    database = tmp_path / "indicators.sqlite"
    series = load_definitions().by_id()["jp.cpi.services"]
    day = date(2026, 5, 1)
    original = {"@time": "2026000505", "@unit": "指数", "$": "100.8", "@note": "published"}
    missing = {**original, "$": "***", "@note": "withdrawn value"}
    replies = [{day: [original]}, {day: [missing]}]
    monkeypatch.setattr(acquisition, "fetch_native_records", lambda *a, **k: replies.pop(0))
    service = IndicatorsService(database)
    outcome = acquisition.refresh_sources([series.source_id], db_path=database, start=day, end=day)[
        0
    ]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    assert service.get_range(series.series_id, start=day, end=day).observations[0].value == 100.8
    outcome = acquisition.refresh_sources([series.source_id], db_path=database, start=day, end=day)[
        0
    ]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    assert service.get_range(series.series_id, start=day, end=day).observations == ()
    with closing(sqlite3.connect(database)) as conn:
        assert next(read_snapshots(conn, day, day, source_id=series.source_id)).records == (
            missing,
        )
        read = build_store_observation_reader(conn, series=load_definitions().series)
        assert read(series.series_id, day, day) == ()


def test_h15_retained_csv_and_xml_keep_their_own_source(tmp_path):
    start, end = date(2026, 12, 9), date(2026, 12, 10)
    series = load_definitions().by_id()["us.10y"]
    old = {
        "row": {"Time Period": str(start), "RIFLGFCY10_N.B": "4.90", "RIFLGFCY02_N.B": "4.71"},
        "preamble": ["old"],
    }
    new = parse_h15_package(
        h15_zip({"RIFLGFCY10_N.B": {end: "4.93"}, "RIFLGFCY02_N.B": {end: "4.78"}}),
        start=start,
        end=end,
    )
    old_url = "https://www.federalreserve.gov/datadownload/Output.aspx"
    new_url = "https://www.federalreserve.gov/releases/h15/data/FRB_h15_xml.zip"
    when = datetime(2026, 12, 12, 0, 51, tzinfo=UTC)
    db = tmp_path / "market.sqlite"
    with closing(initialize_database(db)) as conn:
        read = build_store_observation_reader(conn, series=load_definitions().series)
        store_snapshot(
            conn,
            source_id=series.source_id,
            observed_at=start,
            fetched_at=when - timedelta(days=1),
            records=[old],
        )
        csv_only = read(series.series_id, start, start)
        assert csv_only[0].source_url == old_url
        store_snapshot(
            conn, source_id=series.source_id, observed_at=end, fetched_at=when, records=new[end]
        )
        xml_only = read(series.series_id, end, end)
        assert xml_only[0].source_url == new_url
        mixed = read(series.series_id, start, end)
        assert mixed == (*csv_only, *xml_only)
        assert [(r.observed_at, r.value, r.vintage_at) for r in mixed] == [
            (start, 4.90, when - timedelta(days=1)),
            (end, 4.93, when),
        ]
        spreads = read("us.10y_2y_spread", start, end)
        assert [r.value for r in spreads] == pytest.approx([19, 15])
        for spread, url in zip(spreads, (old_url, new_url), strict=True):
            assert sum(note.endswith(f"source_url={url}") for note in spread.notes) == 2
        assert next(read_snapshots(conn, start, start, source_id=series.source_id)).records == (
            old,
        )


def test_h15_one_native_package_drives_all_maturities_and_spread(tmp_path, monkeypatch):
    database = tmp_path / "indicators.sqlite"
    definitions = load_definitions().by_id()
    maturities = ("us.10y", "us.2y", "us.30y")
    assert len({definitions[item].source_id for item in maturities}) == 1
    source_id = definitions["us.10y"].source_id
    raw = {
        "Time Period": DAY.isoformat(),
        "RIFLGFCY10_N.B": "4.39",
        "RIFLGFCY02_N.B": "3.88",
        "RIFLGFCY30_N.B": "4.80",
        "UNUSED_NATIVE_COLUMN": "ND",
    }
    original = {"row": raw, "preamble": ["Synthetic H.15 package metadata"]}
    correction = {"row": {**raw, "RIFLGFCY10_N.B": "ND"}, "preamble": original["preamble"]}
    replies = [{DAY: [original]}, {DAY: [correction]}]
    monkeypatch.setattr(acquisition, "fetch_native_records", lambda *a, **k: replies.pop(0))
    service = IndicatorsService(database)
    outcome = acquisition.refresh_sources([source_id], db_path=database, start=DAY, end=DAY)[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    first = service.get_range("us.10y", start=DAY, end=DAY)
    assert first.observations[0].value == 4.39
    for series_id, expected in (("us.2y", 3.88), ("us.30y", 4.8)):
        reading = service.get_range(series_id, start=DAY, end=DAY)
        assert reading.observations[0].value == expected
    spread = service.get_range("us.10y_2y_spread", start=DAY, end=DAY)
    assert spread.observations[0].value == pytest.approx(51.0)
    assert len(replies) == 1
    outcome = acquisition.refresh_sources([source_id], db_path=database, start=DAY, end=DAY)[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    assert service.get_range("us.10y", start=DAY, end=DAY).observations == ()
    assert service.get_range("us.2y", start=DAY, end=DAY).observations[0].value == 3.88
    assert service.get_range("us.10y_2y_spread", start=DAY, end=DAY).observations == ()
    with closing(sqlite3.connect(database)) as connection:
        snapshot = next(read_snapshots(connection, DAY, DAY, source_id=source_id))
        assert snapshot.records == (correction,)
        read = build_store_observation_reader(connection, series=load_definitions().series)
        assert read("us.10y", DAY, DAY) == ()


def test_h15_missing_requested_column_fails_only_after_native_rows_are_saved(tmp_path, monkeypatch):
    database = tmp_path / "indicators.sqlite"
    series = load_definitions().by_id()["us.10y"]
    envelope = {"row": {"Time Period": DAY.isoformat(), "OTHER": "4.39"}, "preamble": []}
    monkeypatch.setattr(acquisition, "fetch_native_records", lambda *a, **k: {DAY: [envelope]})
    outcome = acquisition.refresh_sources([series.source_id], db_path=database, start=DAY, end=DAY)[
        0
    ]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    with pytest.raises(ValueError, match=r"FRB H\.15 missing column RIFLGFCY10_N\.B"):
        IndicatorsService(database).get_range("us.10y", start=DAY, end=DAY)
    with closing(sqlite3.connect(database)) as connection:
        assert next(read_snapshots(connection, DAY, DAY, source_id=series.source_id)).records == (
            envelope,
        )


def test_latest_explicit_refresh_repairs_malformed_native_source_without_hiding_read_errors(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(indicator_service, "_today_jst", lambda: DAY)
    database = tmp_path / "indicators.sqlite"
    series = load_definitions().by_id()["jp.unemployment"]
    month = DAY.replace(day=1)
    malformed = {"@time": "20261000", "@isProvisional": "0", "@unit": "001", "$": 2.4}
    corrected = {**malformed, "$": "2.4"}
    replies = [{month: [malformed]}, {month: [corrected]}]
    monkeypatch.setattr(acquisition, "fetch_native_records", lambda *a, **k: replies.pop(0))
    service = IndicatorsService(database)

    outcome = acquisition.refresh_sources(
        [series.source_id], db_path=database, start=month, end=month
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    with pytest.raises(ValueError, match="value is not a string"):
        service.get_range(series.series_id, start=month, end=month)
    with pytest.raises(ValueError, match="value is not a string"):
        service.get_latest(series.series_id)
    assert len(replies) == 1

    outcome = acquisition.refresh_sources(
        [series.source_id], db_path=database, start=month, end=DAY
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    result = service.get_latest(series.series_id)
    assert [(item.observed_at, item.value) for item in result.observations] == [(month, 2.4)]
    assert replies == []
    with closing(sqlite3.connect(database)) as conn:
        assert next(read_snapshots(conn, month, month, source_id=series.source_id)).records == (
            corrected,
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM economic_source_records WHERE source_id = ? AND observed_at = ?",
                (series.source_id, month.isoformat()),
            ).fetchone()[0]
            == 2
        )


def test_multpl_native_correction_hides_prior_reading(tmp_path, monkeypatch):
    database = tmp_path / "indicators.sqlite"
    series_id = "us.sp500_cape"
    definition = load_definitions().by_id()[series_id]
    day = date(2026, 10, 15)
    source_id = definition.source_id
    assert source_id == "multpl-shiller-pe"
    first = {day: [{"date_text": "Oct 15, 2026", "value_text": "41.01", "table_row": 0}]}
    corrected = {day: [{"date_text": "Oct 15, 2026", "value_text": "null", "table_row": 0}]}
    replies = [first, corrected]
    monkeypatch.setattr(acquisition, "fetch_native_records", lambda *a, **k: replies.pop(0))
    service = IndicatorsService(database)
    outcome = acquisition.refresh_sources([source_id], db_path=database, start=day, end=day)[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    assert service.get_range(series_id, start=day, end=day).observations[0].value == 41.01
    outcome = acquisition.refresh_sources([source_id], db_path=database, start=day, end=day)[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    assert service.get_range(series_id, start=day, end=day).observations == ()
    with closing(sqlite3.connect(database)) as conn:
        assert next(read_snapshots(conn, day, day, source_id=source_id)).records == tuple(
            corrected[day]
        )
        reader = build_store_observation_reader(conn, series=load_definitions().series)
        assert reader(series_id, day, day) == ()


def test_multpl_same_date_conflict_retains_both_cells_and_fails_l2(tmp_path):
    database = tmp_path / "indicators.sqlite"
    series = load_definitions().by_id()["us.sp500_cape"]
    day = date(2026, 10, 1)
    records = [
        {"date_text": "Oct 1, 2026", "value_text": "41.01", "table_row": 0},
        {"date_text": "Oct 1, 2026", "value_text": "40.81", "table_row": 1},
    ]
    with closing(initialize_database(database)) as conn, conn:
        store_snapshot(
            conn,
            source_id=series.source_id,
            observed_at=day,
            fetched_at=datetime.now(UTC),
            records=records,
        )
    with closing(sqlite3.connect(database)) as conn:
        assert next(read_snapshots(conn, day, day, source_id=series.source_id)).records == tuple(
            records
        )
        reader = build_store_observation_reader(conn, series=load_definitions().series)
        with pytest.raises(ValueError, match="conflicting native inputs"):
            reader(series.series_id, day, day)


def test_multpl_missing_duplicate_does_not_hide_missingness(tmp_path):
    database = tmp_path / "indicators.sqlite"
    series = load_definitions().by_id()["us.sp500_cape"]
    day = date(2026, 10, 1)
    with closing(initialize_database(database)) as conn, conn:
        store_snapshot(
            conn,
            source_id=series.source_id,
            observed_at=day,
            fetched_at=datetime.now(UTC),
            records=[
                {"date_text": "Oct 1, 2026", "value_text": "null", "table_row": 0},
                {"date_text": "Oct 1, 2026", "value_text": "40.81", "table_row": 1},
            ],
        )
    with closing(sqlite3.connect(database)) as conn:
        reader = build_store_observation_reader(conn, series=load_definitions().series)
        assert reader(series.series_id, day, day) == ()


def test_multpl_ratio_rejects_percent_cell_after_persistence(tmp_path):
    database = tmp_path / "indicators.sqlite"
    series = load_definitions().by_id()["us.sp500_cape"]
    day = date(2026, 10, 1)
    with closing(initialize_database(database)) as conn, conn:
        store_snapshot(
            conn,
            source_id=series.source_id,
            observed_at=day,
            fetched_at=datetime.now(UTC),
            records=[
                {"date_text": "Oct 1, 2026", "value_text": "40.81%", "table_row": 0},
            ],
        )
    with closing(sqlite3.connect(database)) as conn:
        reader = build_store_observation_reader(conn, series=load_definitions().series)
        with pytest.raises(ValueError, match="invalid multpl cell"):
            reader(series.series_id, day, day)


@pytest.mark.parametrize(
    ("cell", "estimated"),
    [('<abbr title="Estimate">†</abbr> 3.18%', True), ("† 3.18%", False), ("3.18%", False)],
)
def test_multpl_estimate_uses_a_cell_annotation(tmp_path, cell, estimated):
    database = tmp_path / "indicators.sqlite"
    series = load_definitions().by_id()["us.sp500_earnings_yield"]
    day = date(2026, 10, 1)
    table = f"""<table id="datatable"><caption>Market history</caption>
        <tr><td>Oct 1, 2026</td><td>{cell}</td></tr>
        <tr><td>Oct 1, 2026</td><td>3.18%</td></tr></table>"""
    rows = parse_multpl_table(require_source(series.source_id), table, start=day, end=day)[day]
    with closing(initialize_database(database)) as conn, conn:
        store_snapshot(
            conn,
            source_id=series.source_id,
            observed_at=day,
            fetched_at=datetime.now(UTC),
            records=rows,
        )
    with closing(sqlite3.connect(database)) as conn:
        retained = next(read_snapshots(conn, day, day, source_id=series.source_id))
        assert retained.records == tuple(rows)
        snapshot = read_store_snapshot(conn, asof=day, rules_path=READING_RULES_PATH)
    reading = next(item for item in snapshot.series if item.series_id == series.series_id)
    assert reading.latest_value == 3.18
    assert ("Multplの原表に推定値の注記があります。" in reading.notes) is estimated


@pytest.mark.parametrize("cell", ["not-a-number", "1,,2"])
def test_multpl_malformed_cell_fails_only_at_reading_boundary(tmp_path, cell):
    database = tmp_path / "indicators.sqlite"
    series = load_definitions().by_id()["us.sp500_cape"]
    day = date(2026, 10, 1)
    row = {"date_text": "Oct 1, 2026", "value_text": cell, "table_row": 1}
    with closing(initialize_database(database)) as conn, conn:
        store_snapshot(
            conn,
            source_id=series.source_id,
            observed_at=day,
            fetched_at=datetime.now(UTC),
            records=[row],
        )
    with closing(sqlite3.connect(database)) as conn:
        assert next(read_snapshots(conn, day, day, source_id=series.source_id)).records == (row,)
        reader = build_store_observation_reader(conn, series=load_definitions().series)
        with pytest.raises(ValueError, match="invalid multpl cell"):
            reader(series.series_id, day, day)


def test_multpl_range_check_remains_at_shared_reading_boundary(tmp_path):
    database = tmp_path / "indicators.sqlite"
    series = load_definitions().by_id()["us.sp500_cape"]
    day = date(2026, 10, 1)
    with closing(initialize_database(database)) as conn, conn:
        store_snapshot(
            conn,
            source_id=series.source_id,
            observed_at=day,
            fetched_at=datetime.now(UTC),
            records=[
                {"date_text": "Oct 1, 2026", "value_text": "999", "table_row": 1},
            ],
        )
    with closing(sqlite3.connect(database)) as conn:
        reader = build_store_observation_reader(conn, series=load_definitions().series)
        with pytest.raises(ValueError, match="outside plausible range"):
            reader(series.series_id, day, day)

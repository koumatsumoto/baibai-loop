"""L2 reads current selected inputs without persisting derived values."""

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from urllib.parse import urljoin

import pytest
from tests.helpers.indicator_store import (
    observation,
    store_h15_observations,
    store_mof_observations,
)

from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot
from baibai_engine.data_collection.receipts.native_sources.store import (
    SCHEMA_PATH,
    initialize_database,
)
from baibai_engine.machine_analysis.generation.runners.market_reading import (
    READING_RULES_PATH,
    read_store_snapshot,
    store_snapshot_payload,
)
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_engine.machine_analysis.observations.economic_indicators.reader import (
    build_store_observation_reader,
)


def test_read_only_derived_values_follow_source_corrections(tmp_path):
    path = tmp_path / "indicators.sqlite"
    definitions = load_definitions()
    registry = definitions.by_id()
    day = date(2026, 1, 30)
    vintage = datetime(2026, 2, 1, tzinfo=UTC)
    with closing(initialize_database(path)) as writer:
        store_mof_observations(writer, [observation(registry["jp.10y"], day, 1.0, vintage)])
        store_h15_observations(writer, [observation(registry["us.10y"], day, 4.0, vintage)])
        writer.commit()
    before = path.read_bytes()
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as reader:
        reader.row_factory = sqlite3.Row
        reader.execute("PRAGMA query_only=ON")
        read = build_store_observation_reader(reader, series=definitions.series)
        first = read("rate_diff.us_jp_10y", date(2026, 1, 1), date(2026, 2, 28))
        assert [(row.observed_at, row.value) for row in first] == [(day, 3.0)]
        assert first[0].vintage_at == vintage
    assert path.read_bytes() == before
    corrected_at = datetime(2026, 2, 2, tzinfo=UTC)
    with closing(sqlite3.connect(path)) as writer:
        writer.row_factory = sqlite3.Row
        store_h15_observations(writer, [observation(registry["us.10y"], day, 3.5, corrected_at)])
        writer.commit()
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as reader:
        reader.row_factory = sqlite3.Row
        read = build_store_observation_reader(reader, series=definitions.series)
        corrected = read("rate_diff.us_jp_10y", day, day)
        assert corrected[0].value == 2.5
        assert corrected[0].vintage_at == corrected_at


def test_option_reader_reuses_day_calculation_and_replaces_changed_native_vintage(
    tmp_path, monkeypatch
):
    from tests.helpers.option_chain import ASOF, _chain_records

    import baibai_engine.machine_analysis.observations.economic_indicators.options as options

    path = tmp_path / "indicators.sqlite"
    definitions = load_definitions()
    first = datetime(2026, 7, 30, tzinfo=UTC)
    corrected = datetime(2026, 7, 31, tzinfo=UTC)
    records = _chain_records()
    records.append({**records[0], "IV": 10**309})
    with closing(initialize_database(path)) as writer, writer:
        store_snapshot(
            writer,
            source_id="jquants-options-n225",
            observed_at=ASOF,
            fetched_at=first,
            records=records,
        )
    before = path.read_bytes()
    calculate = options.option_iv_readings
    calls = []

    def counted(quotes, day):
        calls.append(day)
        return calculate(quotes, day)

    monkeypatch.setattr(options, "option_iv_readings", counted)
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        read = build_store_observation_reader(connection, series=definitions.series)
        for series_id in ("jp.n225_iv_30d", "jp.n225_iv_skew", "jp.n225_iv_term"):
            assert read(series_id, ASOF, ASOF)
        assert calls == [ASOF]
        assert path.read_bytes() == before
        with closing(sqlite3.connect(path)) as writer, writer:
            store_snapshot(
                writer,
                source_id="jquants-options-n225",
                observed_at=ASOF,
                fetched_at=corrected,
                records=[],
            )
        assert read("jp.n225_iv_30d", ASOF, ASOF) == ()
        assert calls == [ASOF, ASOF]


@pytest.mark.parametrize(
    ("previous", "terminal", "cpi", "direct_value", "direct_day", "proxy_value", "proxy_day"),
    [
        ("0.5", "-", "0.5", 0.5, "2026-05-28", 1.0, "2026-04-01"),
        ("0.5", "0", "0", 0.0, "2026-05-29", 0.0, "2026-05-01"),
        ("0.5", "0.5", "0.5", 0.5, "2026-05-29", 0.0, "2026-05-01"),
        ("-", "1.25", "0.5", 1.25, "2026-05-29", 0.75, "2026-05-01"),
        ("0.5", None, None, 0.5, "2026-05-28", 1.0, "2026-04-01"),
        ("0.5", "0.5", "-", 0.5, "2026-05-29", 1.0, "2026-04-01"),
    ],
    ids=[
        "present terminal row suppresses former numeric history",
        "observed zero is not missing",
        "equal genuine readings give zero despite weekend",
        "earlier missing does not suppress valid terminal row",
        "no final row and CPI not yet received",
        "observed CPI null does not compute a proxy",
    ],
)
def test_jp_real_yield_does_not_replace_unavailable_month_end_with_earlier_rate(
    previous, terminal, cpi, direct_value, direct_day, proxy_value, proxy_day
):
    definitions = load_definitions().by_id()
    mof = definitions["jp.10y"]
    current_url = urljoin(mof.source_url, "../jgbcm.csv")
    cpi_series = definitions["jp.cpi.core_yoy"]
    revision = datetime(2026, 6, 2, 1, tzinfo=UTC)
    end = date(2026, 5, 29)
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        earlier = date(2026, 5, 28)
        history = [observation(mof, date(2026, 4, 30), 1.4)]
        if terminal is not None:
            history.append(observation(mof, end, 1.25))
        store_mof_observations(connection, history)
        for day, value in ((earlier, previous), (end, terminal), (date(2026, 5, 31), None)):
            month_record = {
                "row": {
                    key: value if key == "10年" else ""
                    for key in ("2年", "5年", "10年", "20年", "30年")
                },
                "source_url": current_url,
            }
            historical_same_day = [
                {"row": {**month_record["row"], "10年": "1.25"}, "source_url": mof.source_url}
            ]
            store_snapshot(
                connection,
                source_id=mof.source_id,
                observed_at=day,
                fetched_at=revision,
                records=[]
                if value is None
                else [*(historical_same_day if day == end else []), month_record],
            )
        for month, value in ((4, "0.4"), (5, cpi)):
            if value is not None:
                store_snapshot(
                    connection,
                    source_id=cpi_series.source_id,
                    observed_at=date(2026, month, 1),
                    fetched_at=revision,
                    records=[{"$": value, "@unit": "%"}],
                )
        connection.execute("PRAGMA query_only=ON")
        payload = store_snapshot_payload(
            read_store_snapshot(connection, asof=date(2026, 7, 17), rules_path=READING_RULES_PATH)
        )
    readings = {row["series_id"]: row for row in payload["series"]}
    jgb = readings["jp.10y"]
    assert (jgb["observed_at"], jgb["latest_value"], jgb["stale"]) == (
        direct_day,
        direct_value,
        True,
    )
    proxy = readings["jp.real_10y_proxy"]
    assert proxy["observed_at"] == proxy_day
    assert proxy["latest_value"] == pytest.approx(proxy_value)
    source = current_url if proxy_day == "2026-05-01" else mof.source_url
    assert any(
        note.startswith("input[jp.10y]:") and note.endswith(f"source_url={source}")
        for note in proxy["notes"]
    )


@pytest.mark.parametrize("day", [date(2026, 7, 1), date(2026, 7, 17)])
def test_fixed_reading_reuses_only_the_same_native_window(tmp_path, mocker, day):
    from baibai_engine.machine_analysis.observations.economic_indicators import reader

    native = mocker.spy(reader, "read_native_series")

    def windows(series_id):
        return [
            (call.kwargs["start"], call.kwargs["end"], call.kwargs.get("mof_month_end", False))
            for call in native.call_args_list
            if call.args[1].series_id == series_id
        ]

    with closing(initialize_database(tmp_path / "indicators.sqlite")) as connection:
        store_h15_observations(
            connection, [observation("us.10y", day, 4), observation("us.2y", day, 3)]
        )
        store_mof_observations(connection, [observation("jp.10y", day, 1)])
        connection.commit()
        independent = read_store_snapshot(connection, asof=day, rules_path=READING_RULES_PATH)
        assert not connection.in_transaction
        separate_reads = native.call_count
        native.reset_mock()
        connection.execute("BEGIN")
        fixed = read_store_snapshot(connection, asof=day, rules_path=READING_RULES_PATH)
        assert fixed == independent
        values = {row.series_id: row.latest_value for row in fixed.series}
        assert values["us.10y_2y_spread"] == 100
        assert values["rate_diff.us_jp_10y"] == 3
        daily = (day.replace(year=2016), day, False)
        monthly = (date(2016, 7, 1), day, False)
        assert sorted(windows("us.10y")) == sorted({monthly, daily})
        assert windows("us.2y") == [daily]
        assert sorted(windows("jp.10y")) == sorted([(monthly[0], day, True), daily])
        assert {start for start, _, _ in windows("us.fed_assets")} == {
            date(2015, 6, day.day),
            daily[0],
        }
        assert native.call_count < separate_reads
        connection.rollback()
        store_h15_observations(
            connection, [observation("us.10y", day, 3.5, datetime(2026, 7, 18, tzinfo=UTC))]
        )
        connection.commit()
        connection.execute("BEGIN")
        revised = read_store_snapshot(connection, asof=day, rules_path=READING_RULES_PATH)
        assert (
            next(r.latest_value for r in revised.series if r.series_id == "rate_diff.us_jp_10y")
            == 2.5
        )

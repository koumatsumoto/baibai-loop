import json
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from tests.helpers.r2_store import MemoryR2Store, VerifiedMemoryR2Store
from tests.helpers.workflow_schedule import declared_schedule

import baibai_engine.data_collection.acquisition.refresh as acquisition
from baibai_engine.data_collection.receipts.native_sources.handoff import export_receipts
from baibai_engine.data_collection.receipts.native_sources.records import (
    read_snapshots,
    store_snapshot,
)
from baibai_engine.data_collection.receipts.native_sources.store import (
    initialize_database,
    open_read_only_connection,
)
from baibai_engine.storage.objects.r2 import (
    LakePublishError,
)
from baibai_jobs.acquisition.economic_staging import (
    FRED_HANDOFF_NAMESPACE,
    load_handoff,
    save_fred_handoff,
    save_handoff,
)
from baibai_jobs.integration.economic_handoff import acquire, selected_sources

DAY = date(2026, 10, 20)
WHEN = datetime(2026, 10, 20, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[3]


def snapshot(path, source, value, when=WHEN):
    with closing(initialize_database(path)) as conn, conn:
        store_snapshot(
            conn, source_id=source, observed_at=DAY, fetched_at=when, records=[{"value": value}]
        )


def handoff(tmp_path, group, source, value):
    database = tmp_path / f"{group}.sqlite"
    snapshot(database, source, value)
    directory = tmp_path / group
    directory.mkdir()
    export_receipts(database, directory / "receipts.sqlite", source_ids=[source], since=WHEN)
    (directory / "result.json").write_text(
        json.dumps({"group": group, "sources": [{"source_id": source, "status": "ok"}]})
    )
    return directory


def test_h8_nonbank_lending_is_native_research_source_not_market_indicator(tmp_path, monkeypatch):
    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers import fred
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )

    source_id = "fred-lnfacbw027sbog"
    source = require_source(source_id)
    assert source.frequency == "weekly"
    assert source.provider == "fred_csv"
    assert source.provider_series_id == "LNFACBW027SBOG"
    assert source.source_url == "https://fred.stlouisfed.org/graph/fredgraph.csv?id=LNFACBW027SBOG"
    assert source_id in selected_sources("fred_csv")
    assert all(series.source_id != source_id for series in load_definitions().series)
    first, second = date(2026, 12, 2), date(2026, 12, 9)
    database = tmp_path / "economic.sqlite"
    with closing(initialize_database(database)):
        pass
    # A synthetic withdrawal must retain the earlier native receipt.
    responses = iter(
        [
            b"observation_date,LNFACBW027SBOG\n2026-12-02,2144.7967\n2026-12-09,2150.8460\n",
            b"observation_date,LNFACBW027SBOG\n2026-12-02,.\n2026-12-09,2150.8460\n",
        ]
    )
    urls = []

    def fetch(_session, url, **kwargs):
        urls.append(url)
        return next(responses)

    monkeypatch.setattr(fred, "fetch_bytes", fetch)
    for index in range(2):
        directory = tmp_path / f"stage-{index}"
        assert acquire("fred_csv", source_id, date(2026, 12, 18), directory, database) == 0
    assert urls == [source.source_url, source.source_url]
    with closing(open_read_only_connection(database)) as conn:
        snapshots = tuple(read_snapshots(conn, first, second, source_id=source_id))
        assert [snapshot.records[0]["LNFACBW027SBOG"] for snapshot in snapshots] == [
            ".",
            "2150.8460",
        ]
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM economic_source_records WHERE source_id=? AND observed_at=?",
                (source_id, first.isoformat()),
            ).fetchone()[0]
            == 2
        )


def test_real_consumption_uses_existing_fred_group_and_preserves_receipts(tmp_path, monkeypatch):
    from baibai_engine.data_collection.acquisition.policy import retains_all_returned_periods
    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers import fred
    from baibai_engine.data_collection.receipts.native_sources.confirmations import (
        collection_digest,
    )
    from baibai_engine.data_collection.receipts.native_sources.planning_inputs import has_day_input
    from baibai_engine.data_collection.receipts.native_sources.records import (
        read_receipt_snapshots,
        read_snapshot_rows,
    )
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )

    source_id = "fred-pcec96"
    source = require_source(source_id)
    assert (source.provider, source.provider_series_id, source.frequency, source.acquisition) == (
        "fred_csv",
        "PCEC96",
        "monthly",
        "daily",
    )
    assert source_id in selected_sources("fred_csv")
    assert selected_sources("fred_csv", source_id) == [source_id]
    assert retains_all_returned_periods(source)
    assert not has_day_input("economic-fred_csv")
    assert all(series.source_id != source_id for series in load_definitions().series)

    # Selected original receipt anchors, followed by a synthetic correction and omission.
    # No acquisition window can silently drop the earlier returned observations.
    body = (
        "observation_date,PCEC96\n"
        "2007-01-01,11181.0\n2008-10-01,11192.5\n2020-04-01,11798.6\n"
        "2025-11-01,16615.4\n2026-10-01,16980.1\n2026-11-01,17037.7\n"
    )
    responses = iter(
        [body.encode(), body.replace("16980.1", ".").replace("17037.7", "17040.0").encode()]
    )
    calls = []

    def fetch(_session, url, **kwargs):
        calls.append((url, kwargs["params"]))
        return next(responses)

    monkeypatch.setattr(fred, "fetch_bytes", fetch)
    database = tmp_path / "economic.sqlite"
    with closing(initialize_database(database)):
        pass
    first, latest = date(2007, 1, 1), date(2026, 11, 1)
    assert acquire("fred_csv", source_id, date(2026, 12, 31), tmp_path / "first", database) == 0
    with closing(open_read_only_connection(database)) as conn:
        snapshots = tuple(read_snapshots(conn, first, latest, source_id=source_id))
        receipt = snapshots[-1].fetched_at
        assert len(snapshots) == 6
        assert snapshots[-1].records[0]["PCEC96"] == "17037.7"
    assert acquire("fred_csv", source_id, date(2026, 12, 31), tmp_path / "next", database) == 0
    assert calls == [(source.source_url, None)] * 2
    with closing(open_read_only_connection(database)) as conn:
        snapshots = tuple(read_snapshots(conn, first, latest, source_id=source_id))
        assert [item.records[0]["PCEC96"] for item in snapshots[-2:]] == [".", "17040.0"]
        original = tuple(
            read_receipt_snapshots(conn, first, latest, source_id=source_id, fetched_at=receipt)
        )
        assert [item.records[0]["PCEC96"] for item in original][-3:] == [
            "16615.4",
            "16980.1",
            "17037.7",
        ]
        # The current edition can use unchanged older anchors; the common
        # confirmation clock proves that edition, not the per-day change clock.
        checked_at, digest = conn.execute(
            "SELECT checked_at, content_sha256 FROM economic_source_collection_confirmations "
            "WHERE source_id=?",
            (source_id,),
        ).fetchone()
        rows = tuple(read_snapshot_rows(conn, first, latest, source_id=source_id))
        assert {row[-1] for row in rows} == {checked_at}
        assert rows[0][2] != rows[-1][2]
        assert collection_digest(conn, source_id, checked_at) == digest


@pytest.mark.parametrize(
    ("source_id", "series_id", "frequency", "cells"),
    [
        (
            "fred-rsbmgesd",
            "RSBMGESD",
            "monthly",
            [
                ("1992-01-01", "10698"),
                ("2025-11-01", "42362"),
                ("2026-10-01", "44399"),
                ("2026-11-01", "44345"),
            ],
        ),
        (
            "fred-rshpcs",
            "RSHPCS",
            "monthly",
            [
                ("1992-01-01", "7313"),
                ("2025-11-01", "39796"),
                ("2026-10-01", "40399"),
                ("2026-11-01", "40807"),
            ],
        ),
        (
            "fred-temphelps",
            "TEMPHELPS",
            "monthly",
            [
                ("1990-01-01", "1160.2"),
                ("2022-03-01", "3161.4"),
                ("2025-11-01", "2465.5"),
                ("2026-10-01", "2498.8"),
                ("2026-11-01", "2510.1"),
            ],
        ),
        (
            "fred-hnfsepussa",
            "HNFSEPUSSA",
            "monthly",
            [
                ("1963-01-01", "235"),
                ("2006-07-01", "572"),
                ("2009-01-01", "341"),
                ("2025-11-01", "486"),
                ("2026-10-01", "470"),
                ("2026-11-01", "471"),
            ],
        ),
        (
            "fred-hsn1f",
            "HSN1F",
            "monthly",
            [
                ("1963-01-01", "591"),
                ("2006-07-01", "965"),
                ("2009-01-01", "336"),
                ("2025-11-01", "757"),
                ("2026-10-01", "632"),
                ("2026-11-01", "562"),
            ],
        ),
        (
            "fred-shtnsaus",
            "SHTNSAUS",
            "monthly",
            [
                ("1959-01-01", "7.0"),
                ("2025-10-01", "9.3"),
                ("2026-07-01", "8.5"),
                ("2026-08-01", "8.9"),
                ("2026-09-01", "9.1"),
                ("2026-10-01", "9.6"),
            ],
        ),
        (
            "fred-mrtsir4423xuss",
            "MRTSIR4423XUSS",
            "monthly",
            [
                ("1992-01-01", "1.92"),
                ("2021-04-01", "1.30"),
                ("2022-12-01", "1.87"),
                ("2025-10-01", "1.79"),
                ("2026-09-01", "1.76"),
                ("2026-10-01", "1.82"),
            ],
        ),
        (
            "fred-rseas",
            "RSEAS",
            "monthly",
            [
                ("1992-01-01", "3743"),
                ("2025-11-01", "7266"),
                ("2026-09-01", "7817"),
                ("2026-10-01", "7820"),
                ("2026-11-01", "7906"),
            ],
        ),
        (
            "fred-pcu4244004244001",
            "PCU4244004244001",
            "monthly",
            [
                ("2009-02-01", "100.000"),
                ("2020-04-01", "103.700"),
                ("2025-07-01", "169.546"),
                ("2025-08-01", "165.780"),
                ("2025-09-01", "174.023"),
                ("2025-11-01", "170.934"),
                ("2026-07-01", "168.491"),
                ("2026-08-01", "170.033"),
                ("2026-09-01", "185.223"),
                ("2026-11-01", "181.767"),
            ],
        ),
        (
            "fred-cdsp",
            "CDSP",
            "quarterly",
            [
                ("2005-01-01", "7.303833"),
                ("2019-10-01", "5.809377"),
                ("2025-07-01", "5.328281"),
                ("2026-04-01", "5.215161"),
                ("2026-07-01", "5.246534"),
            ],
        ),
        (
            "fred-mdsp",
            "MDSP",
            "quarterly",
            [
                ("2005-01-01", "7.495970"),
                ("2019-07-01", "5.897151"),
                ("2022-07-01", "5.579237"),
                ("2024-07-01", "5.708840"),
                ("2026-07-01", "5.821136"),
            ],
        ),
        (
            "fred-dtctlvenanm",
            "DTCTLVENANM",
            "monthly",
            [
                ("2008-03-01", "25041.08"),
                ("2021-09-01", "35283.89"),
                ("2025-09-01", "40802.54"),
                ("2026-03-01", "41726.54"),
                ("2026-06-01", "41814.40"),
                ("2026-07-01", ""),
                ("2026-08-01", ""),
                ("2026-09-01", "42734.14"),
            ],
        ),
        (
            "fred-rielpcfannm",
            "RIELPCFANNM",
            "monthly",
            [
                ("2008-03-01", "6.64"),
                ("2021-09-01", "4.54"),
                ("2025-09-01", "6.27"),
                ("2026-03-01", "6.16"),
                ("2026-06-01", "6.23"),
                ("2026-07-01", ""),
                ("2026-08-01", ""),
                ("2026-09-01", "6.35"),
            ],
        ),
        (
            "fred-drblacbs",
            "DRBLACBS",
            "quarterly",
            [("1987-01-01", "6.75"), ("2026-04-01", "."), ("2026-07-01", "1.27")],
        ),
        (
            "fred-drcclacbs",
            "DRCCLACBS",
            "quarterly",
            [("1991-01-01", "5.26"), ("2026-04-01", "."), ("2026-07-01", "2.83")],
        ),
        (
            "fred-sublpdrcsn",
            "SUBLPDRCSN",
            "quarterly",
            [
                ("2013-10-01", "-6.8"),
                ("2020-07-01", "77.5"),
                ("2021-04-01", "0.0"),
                ("2023-07-01", "68.3"),
                ("2026-07-01", "-11.3"),
                ("2026-10-01", "8.8"),
            ],
        ),
        (
            "fred-drcrelexfacbs",
            "DRCRELEXFACBS",
            "quarterly",
            [("1991-01-01", "11.99"), ("2026-04-01", "."), ("2026-07-01", "1.48")],
        ),
        (
            "fred-nonfin2140a2p2amt",
            "NONFIN2140A2P2AMT",
            "daily",
            [
                ("2001-01-02", "468"),
                ("2008-10-15", "193"),
                ("2026-12-24", "164"),
                ("2026-12-25", ""),
                ("2026-12-28", "844"),
            ],
        ),
        (
            "fred-nonfin2140aaamt",
            "NONFIN2140AAAMT",
            "daily",
            [
                ("2001-01-02", "316"),
                ("2008-10-15", "922"),
                ("2026-12-24", "0"),
                ("2026-12-25", ""),
                ("2026-12-28", "190"),
            ],
        ),
        (
            "fred-rifsppna2p2d30nb",
            "RIFSPPNA2P2D30NB",
            "daily",
            [
                ("1997-01-02", "5.47"),
                ("2008-10-15", "6.05"),
                ("2026-12-24", "4.68"),
                ("2026-12-25", ""),
                ("2026-12-28", "4.69"),
            ],
        ),
        (
            "fred-rifsppnaad30nb",
            "RIFSPPNAAD30NB",
            "daily",
            [
                ("1997-01-02", "5.35"),
                ("2008-10-15", "1.65"),
                ("2026-12-24", ""),
                ("2026-12-25", ""),
                ("2026-12-28", "4.29"),
            ],
        ),
        (
            "fred-sofr",
            "SOFR",
            "daily",
            [
                ("2018-04-03", "1.83"),
                ("2026-12-09", "3.91"),
                ("2026-12-25", ""),
                ("2026-12-28", "4.22"),
            ],
        ),
        (
            "fred-hpiponm226s",
            "HPIPONM226S",
            "monthly",
            [("1991-01-01", "100"), ("2026-08-01", "."), ("2026-09-01", "444.44")],
        ),
    ],
)
def test_fred_named_research_sources_retain_all_periods(
    tmp_path, monkeypatch, source_id, series_id, frequency, cells
):
    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers import fred
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )
    from baibai_jobs.acquisition import economic_cli

    source = require_source(source_id)
    assert (source.provider, source.frequency, source.acquisition) == (
        "fred_csv",
        frequency,
        "on_demand",
    )
    assert source.provider_series_id == series_id
    assert source.source_url == f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    assert source_id not in selected_sources("fred_csv")
    with pytest.raises(ValueError, match="selected acquisition group"):
        selected_sources("fred_csv", source_id)
    assert all(series.source_id != source_id for series in load_definitions().series)

    # Public FRED table anchors and first/latest values from observed editions,
    # with a synthetic missing marker. The HPI fixture uses the November FRED
    # edition, not the separately released December FHFA revision.
    calls = []

    def fetch(_session, url, **kwargs):
        calls.append((url, kwargs["params"]))
        return (
            f"observation_date,{series_id}\n"
            + "".join(f"{day},{amount}\n" for day, amount in cells)
        ).encode()

    monkeypatch.setattr(fred, "fetch_bytes", fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    database = tmp_path / "economic.sqlite"
    received_since = datetime.now(UTC)
    assert (
        economic_cli.main(
            [
                "refresh",
                source_id,
                "--start",
                "2026-01-01",
                "--end",
                "2026-12-29",
                "--db",
                str(database),
            ]
        )
        == 0
    )
    assert calls == [(source.source_url, None)]
    with closing(open_read_only_connection(database)) as conn:
        snapshots = tuple(read_snapshots(conn, date.min, date(2026, 12, 29), source_id=source_id))
        assert [snapshot.observed_at.isoformat() for snapshot in snapshots] == [
            day for day, _ in cells
        ]
        assert [snapshot.records[0][series_id] for snapshot in snapshots] == [
            amount for _, amount in cells
        ]
        assert all(
            received_since <= snapshot.fetched_at <= datetime.now(UTC) for snapshot in snapshots
        )


def test_jp_new_long_loan_rate_retains_explicit_history_as_research(tmp_path, monkeypatch):
    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers.boj import timeseries
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )
    from baibai_jobs.acquisition import economic_cli

    source_id = "boj-new-long-loan-rate"
    source = require_source(source_id)
    assert source.frequency == "monthly"
    assert source.provider == "boj_timeseries"
    assert source.provider_series_id == "IR04:DLLR2CIDBNL3"
    assert source.source_url == "https://www.stat-search.boj.or.jp/api/v1/getDataCode"
    assert selected_sources("boj", source_id) == [source_id]
    assert all(series.source_id != source_id for series in load_definitions().series)

    # Selected published BOJ table values (December 3, 2026 update);
    # the API response metadata and receipt clocks here are synthetic.
    periods = [199310, 202510, 202609, 202610]
    values = [4.39, 1.554, 2.228, 2.209]
    series_metadata = {
        "SERIES_CODE": "DLLR2CIDBNL3",
        "FREQUENCY": "MONTHLY",
        "UNIT": "Percent",
    }
    body = json.dumps(
        {
            "STATUS": 200,
            "RESULTSET": [
                {**series_metadata, "VALUES": {"SURVEY_DATES": periods, "VALUES": values}}
            ],
        }
    )
    calls = []

    def fetch(_session, url, **kwargs):
        calls.append((url, kwargs["params"]))
        return body

    monkeypatch.setattr(timeseries, "fetch_text", fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    database = tmp_path / "economic.sqlite"
    with closing(initialize_database(database)):
        pass
    received_since = datetime.now(UTC)
    assert (
        economic_cli.main(
            [
                "refresh",
                source_id,
                "--start",
                "1993-10-01",
                "--end",
                "2026-12-28",
                "--db",
                str(database),
            ]
        )
        == 0
    )
    assert calls == [
        (
            source.source_url,
            {
                "format": "json",
                "lang": "en",
                "db": "IR04",
                "code": "DLLR2CIDBNL3",
                "startDate": "199310",
                "endDate": "202612",
            },
        )
    ]
    with closing(open_read_only_connection(database)) as conn:
        snapshots = tuple(
            snapshot
            for snapshot in read_snapshots(
                conn, date(1993, 10, 1), date(2026, 12, 28), source_id=source_id
            )
            if snapshot.records
        )
        assert [snapshot.observed_at for snapshot in snapshots] == [
            date(period // 100, period % 100, 1) for period in periods
        ]
        for snapshot, period, value in zip(snapshots, periods, values, strict=True):
            assert snapshot.records == (
                {
                    "response_metadata": {"STATUS": 200},
                    "series_metadata": series_metadata,
                    "values_metadata": {},
                    "survey_date": period,
                    "value": value,
                },
            )
            assert received_since <= snapshot.fetched_at <= datetime.now(UTC)


@pytest.mark.parametrize(
    ("database_code", "frequency", "start", "periods", "unit", "last_update", "sources"),
    [
        pytest.param(
            "IR04",
            "monthly",
            date(1993, 10, 1),
            [199310, 202510, 202609, 202610, 202611, 202612],
            "Percent per annum",
            20261203,
            {
                "boj-stock-short-loan-rate": (
                    "DLLR2CIDBST2",
                    [4.175, 0.941, 1.622, 1.666, None, None],
                ),
                "boj-stock-long-loan-rate": (
                    "DLLR2CIDBST3",
                    [5.091, 1.100, 1.482, 1.512, None, None],
                ),
            },
            id="outstanding-loan-rates",
        ),
        pytest.param(
            "PR01",
            "monthly",
            date(2025, 11, 1),
            [202511, 202601, 202610, 202611, 202612],
            "CY2020 average=100",
            20261210,
            {
                "boj-business-electricity-price": (
                    "PRCG20_2202250001",
                    [130.9, 129.9, 147.4, 159.0, None],
                ),
            },
            id="business-electricity-price",
        ),
        pytest.param(
            "PR01",
            "monthly",
            date(2025, 11, 1),
            [202511, 202606, 202609, 202610, 202611, 202612],
            "CY2020 average=100",
            20261210,
            {
                "boj-lpg-domestic-producer-price": (
                    "PRCG20_2200650010",
                    [159.8, 266.0, 225.1, 237.7, 261.2, None],
                ),
                "boj-lpg-import-yen-price": (
                    "PRCG20_2600550006",
                    [175.6, 289.2, 230.7, 245.2, 265.5, None],
                ),
            },
            id="lpg-producer-import-yen-prices",
        ),
        pytest.param(
            "PR01",
            "monthly",
            date(2025, 9, 1),
            [202509, 202511, 202604, 202609, 202611, 202612],
            "CY2020 average=100",
            20261210,
            {
                "boj-vegetable-oils-fats-price": (
                    "PRCG20_2200150040",
                    [150.7, 155.1, 156.7, 164.3, 170.2, None],
                ),
                "boj-chicken-eggs-price": (
                    "PRCG20_2202050006",
                    [189.9, 198.8, 180.7, 176.8, 187.9, None],
                ),
            },
            id="vegetable-oils-chicken-eggs-prices",
        ),
        pytest.param(
            "PR02",
            "monthly",
            date(2020, 1, 1),
            [202511, 202603, 202604, 202611, 202612],
            "2020=100",
            20261224,
            {
                "boj-building-service-private-price": (
                    "PRCS20_52S2550001",
                    [108.1, 108.6, 109.1, 109.3, None],
                ),
                "boj-building-service-public-price": (
                    "PRCS20_52S2550002",
                    [134.2, 134.2, 145.4, 146.4, None],
                ),
            },
            id="building-service-prices",
        ),
        pytest.param(
            "PR02",
            "monthly",
            date(2025, 11, 1),
            [202511, 202603, 202604, 202609, 202611, 202612],
            "CY2020 average=100",
            20261224,
            {
                "boj-system-management-operation-price": (
                    "PRCS20_5201450007",
                    [105.1, 105.1, 107.3, 107.3, 108.5, None],
                ),
                "boj-employment-service-price": (
                    "PRCS20_5202450001",
                    [115.8, 117.4, 117.9, 118.0, 120.9, None],
                ),
            },
            id="system-management-employment-service-prices",
        ),
        pytest.param(
            "PR02",
            "monthly",
            date(2026, 9, 1),
            [202609, 202610, 202611, 202612],
            "CY2020 average=100",
            20261224,
            {
                "boj-television-time-advertising-price": (
                    "PRCS20_5201950001",
                    [105.6, 103.9, 107.1, None],
                ),
                "boj-television-spot-advertising-price": (
                    "PRCS20_5201950002",
                    [115.5, 147.3, 142.6, None],
                ),
            },
            id="television-time-spot-advertising-prices",
        ),
        pytest.param(
            "LA01",
            "quarterly",
            date(2026, 1, 1),
            [200804, 202503, 202601, 202603, 202604],
            "100 million yen",
            20261117,
            {
                "boj-real-estate-loan-balance": (
                    "DLLILKG50_DLLI5DS2TFX",
                    [592197, 1161245, 1211316, 1250316, None],
                ),
                "boj-real-estate-equipment-loan-balance": (
                    "DLLILKG50_DLLI5DS3TFX",
                    [351535, 761859, 793005, 812337, None],
                ),
            },
            id="real-estate-loan-balances",
        ),
        pytest.param(
            "CO",
            "quarterly",
            date(2026, 1, 1),
            [202504, 202601, 202602, 202603, 202604],
            "Percentageof each answer to total",
            20261215,
            {
                "boj-tankan-sme-wholesale-output-price-up-share": (
                    "TK99F2021614FCQ03010",
                    [36, 40, 54, 51, 52],
                ),
                "boj-tankan-sme-wholesale-input-price-up-share": (
                    "TK99F2021615FCQ03010",
                    [52, 58, 72, 67, 67],
                ),
                "boj-tankan-sme-retail-output-price-up-share": (
                    "TK99F2024614FCQ03010",
                    [40, 51, 53, 52, 54],
                ),
                "boj-tankan-sme-retail-input-price-up-share": (
                    "TK99F2024615FCQ03010",
                    [47, 57, 60, 58, 62],
                ),
            },
            id="wholesale-retail-price-rise-shares",
        ),
        pytest.param(
            "PR02",
            "monthly",
            date(2024, 1, 1),
            [202401, 202504, 202509, 202511, 202604, 202609, 202611, 202612],
            "CY2020 average=100",
            20261224,
            {
                "boj-office-space-rental-tokyo-price": (
                    "PRCS20_5200450001",
                    [101.5, 104.4, 105.3, 105.3, 107.2, 108.5, 109.2, None],
                ),
            },
            id="tokyo-office-space-rental-price",
        ),
        pytest.param(
            "PR02",
            "quarterly",
            date(2026, 1, 1),
            [201501, 202002, 202502, 202503, 202602, 202603],
            "CY2020 average=100",
            20261125,
            {
                "boj-food-beverage-wholesale-margin-price": (
                    "PRCS20_52S2730002_CQ",
                    [99.4, 99.3, 143.2, 141.7, 145, 148],
                ),
            },
            id="food-beverage-wholesale-unit-margin",
        ),
        pytest.param(
            "CO",
            "quarterly",
            date(2026, 1, 1),
            [200401, 202504, 202601, 202602, 202603, 202604],
            "% points",
            20261215,
            {
                "boj-tankan-sme-food-manufacturing-funding-position": (
                    "TK99F1010609GCQ03000",
                    [-13, -9, -8, -13, -10, -12],
                ),
                "boj-tankan-sme-accommodation-food-services-funding-position": (
                    "TK99F2100609GCQ03000",
                    [-42, -16, -17, -20, -19, -11],
                ),
            },
            id="food-accommodation-funding-position",
        ),
    ],
)
def test_jp_boj_research_series_are_named_on_demand_sources(
    tmp_path,
    monkeypatch,
    capsys,
    database_code,
    frequency,
    start,
    periods,
    unit,
    last_update,
    sources,
):
    from tests.helpers.native_handoff import accept_and_merge, receipt_state

    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers.boj import timeseries
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )
    from baibai_jobs.acquisition import economic_cli

    # Selected published values; metadata and response envelopes are synthetic,
    # not a reconstructed full official history; the LA01 Q4 null is synthetic.
    definitions = load_definitions().series
    metadata = {}
    response_by_code = {}
    for source_id, (code, values) in sources.items():
        source = require_source(source_id)
        assert (source.provider, source.frequency, source.provider_series_id) == (
            "boj_timeseries",
            frequency,
            f"{database_code}:{code}",
        )
        assert source.source_url == "https://www.stat-search.boj.or.jp/api/v1/getDataCode"
        assert source.acquisition == "on_demand"
        assert source_id not in selected_sources("boj")
        with pytest.raises(ValueError, match="selected acquisition group"):
            selected_sources("boj", source_id)
        assert all(series.source_id != source_id for series in definitions)
        metadata[code] = {
            "SERIES_CODE": code,
            "FREQUENCY": frequency.upper(),
            "UNIT": unit,
            "LAST_UPDATE": last_update,
        }
        response_by_code[code] = json.dumps(
            {
                "STATUS": 200,
                "RESULTSET": [
                    {**metadata[code], "VALUES": {"SURVEY_DATES": periods, "VALUES": values}}
                ],
            }
        )

    calls = []

    def fetch(_session, url, **kwargs):
        calls.append((url, kwargs["params"]))
        return response_by_code[kwargs["params"]["code"]]

    monkeypatch.setattr(timeseries, "fetch_text", fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    database = tmp_path / "economic.sqlite"
    received_since = datetime.now(UTC)
    assert (
        economic_cli.main(
            [
                "refresh",
                *sources,
                "--start",
                start.isoformat(),
                "--end",
                "2026-12-29",
                "--db",
                str(database),
            ]
        )
        == 0
    )
    assert calls == [
        (
            require_source(source_id).source_url,
            {
                "format": "json",
                "lang": "en",
                "db": database_code,
                "code": code,
                **(
                    {"startDate": start.strftime("%Y%m"), "endDate": "202612"}
                    if frequency == "monthly"
                    else {}
                ),
            },
        )
        for source_id, (code, _) in sources.items()
    ]
    with closing(open_read_only_connection(database)) as conn:
        for source_id, (code, values) in sources.items():
            snapshots = tuple(
                snapshot
                for snapshot in read_snapshots(
                    conn, date.min, date(2026, 12, 29), source_id=source_id
                )
                if snapshot.records
            )
            assert [snapshot.observed_at for snapshot in snapshots] == [
                date(period // 100, (period % 100) * (3 if frequency == "quarterly" else 1), 1)
                for period in periods
            ]
            for snapshot, period, value in zip(snapshots, periods, values, strict=True):
                assert snapshot.records == (
                    {
                        "response_metadata": {"STATUS": 200},
                        "series_metadata": metadata[code],
                        "values_metadata": {},
                        "survey_date": period,
                        "value": value,
                    },
                )
                assert received_since <= snapshot.fetched_at <= datetime.now(UTC)

    canonical = tmp_path / "canonical.sqlite"
    snapshot_old = "boj-cgpi"
    # Seed a different existing BOJ source; its receipt must survive the merge.
    with closing(initialize_database(canonical)) as conn, conn:
        store_snapshot(
            conn, source_id=snapshot_old, observed_at=DAY, fetched_at=WHEN, records=[{"value": 1}]
        )
    original = receipt_state(canonical)
    accept_and_merge(database, canonical, tmp_path / "accepted.sqlite")
    merged = receipt_state(canonical)
    for table, rows in original.items():
        source_index = 1 if table == "economic_source_runs" else 0
        assert [row for row in merged[table] if row[source_index] == snapshot_old] == rows
        assert {row[source_index] for row in merged[table]} <= set(sources) | {snapshot_old}
    accept_and_merge(database, canonical, tmp_path / "replayed.sqlite")
    assert receipt_state(canonical) == merged
    before = canonical.read_bytes()
    capsys.readouterr()
    last_period = periods[-1]
    observed = date(
        last_period // 100, (last_period % 100) * (3 if frequency == "quarterly" else 1), 1
    )
    following_day = observed + timedelta(days=1)
    for source_id in sources:
        assert (
            economic_cli.main(
                [
                    "read",
                    source_id,
                    "--start",
                    observed.isoformat(),
                    "--end",
                    following_day.isoformat(),
                    "--db",
                    str(canonical),
                ]
            )
            == 0
        )
        readback = json.loads(capsys.readouterr().out)
        assert readback["scope"] == "current_retained_native_records"
        assert readback["source_id"] == source_id
        first, *rest = readback["days"]
        assert first["observed_at"] == observed.isoformat()
        assert first["records"][0]["value"] == sources[source_id][1][-1]
        assert first["records"][0]["series_metadata"]["UNIT"] == unit
        if frequency == "quarterly":
            assert not rest
        else:
            (second,) = rest
            assert second["observed_at"] == following_day.isoformat()
            assert second["records"] == []
        assert received_since <= datetime.fromisoformat(first["fetched_at"]) <= datetime.now(UTC)
        assert first["checked_at"] == first["fetched_at"]
    assert canonical.read_bytes() == before
    assert len(calls) == len(sources)


def test_jp_construction_deflator_selects_monthly_original_total_and_fixed_base():
    from tests.helpers.provider_fixtures import _estat_payload

    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers.estat.api import parse_estat_json

    source_id = "estat-construction-cost-deflator-2020"
    source = require_source(source_id)
    assert source.acquisition == "on_demand"
    assert source.frequency == "monthly"
    assert source_id not in selected_sources("estat", None)
    assert source.provider_series_id == "0004055083?cdTab=100&cdCat01=100&cdCat02=2020"
    # Oct 2026 official monthly workbook, 建設総合 C125/C137. The API envelope
    # is synthetic: two comparable cells, not a reconstruction of vintages.
    dimensions = {"@tab": "100", "@cat01": "100", "@cat02": "2020"}
    cells = [
        {**dimensions, "@time": "2025001010", "$": "121.0"},
        {**dimensions, "@time": "2026001010", "$": "129.1"},
    ]
    assert parse_estat_json(
        source, _estat_payload(cells), start=date(2025, 10, 1), end=date(2026, 10, 31)
    ) == {date(2025, 10, 1): [cells[0]], date(2026, 10, 1): [cells[1]]}


def test_jp_renovation_orders_are_named_quarterly_research_sources(tmp_path, monkeypatch, capsys):
    from tests.helpers.native_handoff import accept_and_merge, receipt_state
    from tests.helpers.provider_fixtures import _estat_payload

    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers.estat import api
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )
    from baibai_jobs.acquisition import economic_cli

    # Exact e-Stat Table 2-2 metadata. The latest cells are public rounded
    # amounts; envelopes and an earlier missing marker are synthetic, not a
    # reconstruction of the API's full quarterly history.
    sources = {
        "estat-renovation-orders-housing-association-remodeling": ("160", "160", "1253"),
        "estat-renovation-orders-housing-association-repair": ("170", "160", "183"),
        "estat-renovation-orders-nonhousing-private-remodeling": ("160", "230", "20872"),
        "estat-renovation-orders-nonhousing-private-repair": ("170", "230", "8062"),
    }
    source_url = "https://api.e-stat.go.jp/rest/3.0/app/json/getStatsData"
    definitions = load_definitions().series
    daily = selected_sources("estat")
    rows_by_dimensions = {}
    for source_id, (work, owner, amount) in sources.items():
        source = require_source(source_id)
        assert (source.provider, source.frequency, source.acquisition) == (
            "estat",
            "quarterly",
            "on_demand",
        )
        assert source.source_url == source_url
        assert source.provider_series_id == f"0003360930?cdCat01={work}&cdCat02={owner}&cdTab=150"
        assert source_id not in daily
        with pytest.raises(ValueError, match="selected acquisition group"):
            selected_sources("estat", source_id)
        assert all(series.source_id != source_id for series in definitions)
        cell = {
            "@tab": "150",
            "@cat01": work,
            "@cat02": owner,
            "@unit": "億円",
        }
        rows_by_dimensions[(work, owner)] = [
            {**cell, "@time": "2026000406", "$": "***"},
            {**cell, "@time": "2026000709", "$": amount},
        ]

    calls = []

    def fetch(_session, url, **kwargs):
        params = kwargs["params"]
        calls.append((url, params))
        return _estat_payload(rows_by_dimensions[(params["cdCat01"], params["cdCat02"])])

    monkeypatch.setenv("ESTAT_APP_ID", "fixture-only")
    monkeypatch.setattr(api, "fetch_text", fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    database = tmp_path / "economic.sqlite"
    start, end = date(2026, 4, 1), date(2026, 7, 2)
    window = ["--start", start.isoformat(), "--end", end.isoformat()]
    received_since = datetime.now(UTC)
    assert economic_cli.main(["refresh", *sources, *window, "--db", str(database)]) == 0
    assert calls == [
        (
            source_url,
            {
                "appId": "fixture-only",
                "statsDataId": "0003360930",
                "metaGetFlg": "N",
                "cntGetFlg": "N",
                "cdTab": "150",
                "cdCat01": work,
                "cdCat02": owner,
            },
        )
        for work, owner, _ in sources.values()
    ]

    canonical = tmp_path / "canonical.sqlite"
    snapshot_old = "estat-cpi"
    snapshot(canonical, snapshot_old, 1)
    original = receipt_state(canonical)
    accept_and_merge(database, canonical, tmp_path / "accepted.sqlite")
    merged = receipt_state(canonical)
    for table, rows in original.items():
        source_index = 1 if table == "economic_source_runs" else 0
        assert [row for row in merged[table] if row[source_index] == snapshot_old] == rows
        assert {row[source_index] for row in merged[table]} <= set(sources) | {snapshot_old}
    accept_and_merge(database, canonical, tmp_path / "replayed.sqlite")
    assert receipt_state(canonical) == merged

    before = canonical.read_bytes()
    capsys.readouterr()
    for source_id, (work, owner, _) in sources.items():
        assert economic_cli.main(["read", source_id, *window, "--db", str(canonical)]) == 0
        readback = json.loads(capsys.readouterr().out)
        assert readback["scope"] == "current_retained_native_records"
        assert readback["source_id"] == source_id
        days = readback["days"]
        assert len(days) == (end - start).days + 1
        nonempty = [day for day in days if day["records"]]
        assert [day["observed_at"] for day in nonempty] == ["2026-04-01", "2026-07-01"]
        assert [day["records"] for day in nonempty] == [
            [row] for row in rows_by_dimensions[(work, owner)]
        ]
        for day in nonempty:
            assert received_since <= datetime.fromisoformat(day["fetched_at"]) <= datetime.now(UTC)
            assert day["checked_at"] == day["fetched_at"]
        assert days[-1]["records"] == []
    assert canonical.read_bytes() == before
    assert len(calls) == len(sources)


@pytest.mark.parametrize(
    ("source_id", "item", "amount"),
    [
        ("estat-mortgage-household-debt-payments", "210", "10"),
        ("estat-mortgage-household-disposable-income", "233", "20"),
    ],
)
def test_jp_mortgage_household_amounts_are_named_monthly_research_sources(
    tmp_path, monkeypatch, source_id, item, amount
):
    from tests.helpers.provider_fixtures import _estat_payload

    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers.estat import api
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )
    from baibai_jobs.acquisition import economic_cli

    source = require_source(source_id)
    assert (source.provider, source.frequency, source.acquisition) == (
        "estat",
        "monthly",
        "on_demand",
    )
    source_url = "https://api.e-stat.go.jp/rest/3.0/app/json/getStatsData"
    assert source.source_url == source_url
    assert source.provider_series_id == (
        f"0002070016?cdCat01={item}&cdCat02=04&cdCat03=02&cdArea=00000&cdTab=01"
    )
    assert source_id not in selected_sources("estat")
    with pytest.raises(ValueError, match="selected acquisition group"):
        selected_sources("estat", source_id)
    assert all(series.source_id != source_id for series in load_definitions().series)

    # Table 009 dimensions are verified metadata. All amounts and missingness
    # here are synthetic, not recovered historical household-survey observations.
    cell = {
        "@tab": "01",
        "@cat01": item,
        "@cat02": "04",
        "@cat03": "02",
        "@area": "00000",
        "@unit": "円",
    }
    rows = [
        {**cell, "@time": "2018001212", "$": "1"},
        {**cell, "@time": "2019000101", "$": amount},
        {**cell, "@time": "2019000202", "$": "***"},
    ]
    calls = []

    def fetch(_session, url, **kwargs):
        calls.append((url, kwargs["params"]))
        return _estat_payload(rows)

    monkeypatch.setenv("ESTAT_APP_ID", "fixture-only")
    monkeypatch.setattr(api, "fetch_text", fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    database = tmp_path / "economic.sqlite"
    start, end = date(2019, 1, 1), date(2019, 2, 2)
    window = ["--start", start.isoformat(), "--end", end.isoformat()]
    received_since = datetime.now(UTC)
    assert economic_cli.main(["refresh", source_id, *window, "--db", str(database)]) == 0
    assert calls == [
        (
            source_url,
            {
                "appId": "fixture-only",
                "statsDataId": "0002070016",
                "metaGetFlg": "N",
                "cntGetFlg": "N",
                "cdCat01": item,
                "cdCat02": "04",
                "cdCat03": "02",
                "cdArea": "00000",
                "cdTab": "01",
            },
        )
    ]
    with closing(open_read_only_connection(database)) as conn:
        snapshots = tuple(read_snapshots(conn, start, end, source_id=source_id))
        nonempty = [snapshot for snapshot in snapshots if snapshot.records]
        assert [snapshot.observed_at for snapshot in nonempty] == [start, date(2019, 2, 1)]
        assert [snapshot.records for snapshot in nonempty] == [(rows[1],), (rows[2],)]
        assert len(snapshots) == (end - start).days + 1
        assert snapshots[-1].records == ()
        assert all(
            received_since <= snapshot.fetched_at <= datetime.now(UTC) for snapshot in nonempty
        )
        assert not tuple(
            read_snapshots(conn, date(2018, 12, 1), date(2018, 12, 31), source_id=source_id)
        )


@pytest.mark.parametrize(
    ("source_id", "code", "values"),
    [
        ("boj-tankan-sme-funding-position", "TK99F0000609GCQ03000", [-14, -23, 11, -1, 8, 8]),
        ("boj-tankan-sme-lending-attitude", "TK99F0000612GCQ03000", [20, -14, 19, 19, 12, 12]),
    ],
)
def test_sme_credit_judgments_retain_quarterly_originals_as_research(
    tmp_path, monkeypatch, source_id, code, values
):
    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers.boj import timeseries
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )
    from baibai_jobs.acquisition import economic_cli

    source = require_source(source_id)
    assert (source.provider, source.frequency, source.provider_series_id) == (
        "boj_timeseries",
        "quarterly",
        f"CO:{code}",
    )
    assert source.source_url == "https://www.stat-search.boj.or.jp/api/v1/getDataCode"
    assert selected_sources("boj", source_id) == [source_id]
    assert source_id in selected_sources("boj")
    assert all(series.source_id != source_id for series in load_definitions().series)

    # Selected published BOJ main table values, last data update 2026-12-15.
    # API response metadata, receive clocks and second changed/omitted values are synthetic.
    periods = [198302, 200901, 201904, 202002, 202603, 202604]
    metadata = {"SERIES_CODE": code, "FREQUENCY": "QUARTERLY", "UNIT": "% points"}

    def response(labels, data):
        return json.dumps(
            {
                "STATUS": 200,
                "RESULTSET": [{**metadata, "VALUES": {"SURVEY_DATES": labels, "VALUES": data}}],
            }
        )

    bodies = iter(
        [
            response(periods, values),
            response([periods[0], periods[-2], periods[-1]], [values[0] + 1, None, values[-1]]),
        ]
    )
    calls = []

    def fetch(_session, url, **kwargs):
        calls.append((url, kwargs["params"]))
        return next(bodies)

    first = datetime(2026, 12, 28, 1, tzinfo=UTC)
    second = first + timedelta(hours=1)
    clock = first

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz or UTC)

    monkeypatch.setattr(timeseries, "fetch_text", fetch)
    monkeypatch.setattr(acquisition, "datetime", Clock)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    database = tmp_path / "economic.sqlite"
    args = ["refresh", source_id, "--end", "2026-12-28", "--db", str(database)]
    assert economic_cli.main([*args, "--start", "1983-06-01"]) == 0

    days = [date(period // 100, (period % 100) * 3, 1) for period in periods]
    with closing(open_read_only_connection(database)) as conn:
        snapshots = tuple(read_snapshots(conn, days[0], days[-1], source_id=source_id))
        assert [s.observed_at for s in snapshots] == days
        for snapshot, period, value in zip(snapshots, periods, values, strict=True):
            assert snapshot.records == (
                {
                    "response_metadata": {"STATUS": 200},
                    "series_metadata": metadata,
                    "values_metadata": {},
                    "survey_date": period,
                    "value": value,
                },
            )
            assert snapshot.fetched_at == first

    clock = second
    assert economic_cli.main([*args, "--recent"]) == 0
    assert (
        calls
        == [(source.source_url, {"format": "json", "lang": "en", "db": "CO", "code": code})] * 2
    )
    with closing(open_read_only_connection(database)) as conn:
        snapshots = tuple(read_snapshots(conn, days[0], days[-1], source_id=source_id))
        # An old returned period can be revised outside the recent request window;
        # omitted periods are not empty receipts, explicit null is distinct from zero.
        assert [s.observed_at for s in snapshots] == days
        assert [s.records[0]["value"] for s in snapshots] == [
            values[0] + 1,
            *values[1:-2],
            None,
            values[-1],
        ]
        assert (
            snapshots[0].fetched_at
            == snapshots[-2].fetched_at
            == snapshots[-1].fetched_at
            == second
        )
        assert all(s.fetched_at == first for s in snapshots[1:-2])
        for day, count in ((days[0], 2), (days[1], 1), (days[-1], 2)):
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM economic_source_records WHERE source_id=? AND observed_at=?",
                    (source_id, day.isoformat()),
                ).fetchone()[0]
                == count
            )


@pytest.mark.parametrize(
    ("source_id", "code", "values"),
    [
        ("boj-tankan-sme-information-services-demand", "TK99F2051602GCQ03000", [5, 11]),
        ("boj-tankan-sme-personal-services-demand", "TK99F2082602GCQ03000", [-13, -16]),
    ],
)
def test_sme_service_demand_is_a_named_quarterly_research_source(source_id, code, values):
    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers.boj.timeseries import parse_boj_timeseries_json
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )

    source = require_source(source_id)
    assert (source.provider, source.frequency, source.provider_series_id) == (
        "boj_timeseries",
        "quarterly",
        f"CO:{code}",
    )
    assert source.acquisition == "on_demand"
    assert source_id not in selected_sources("boj")
    with pytest.raises(ValueError, match="selected acquisition group"):
        selected_sources("boj", source_id)
    assert all(series.source_id != source_id for series in load_definitions().series)

    # Dec 2025 and Dec 2026 observed native cells; the partial test envelope is synthetic.
    metadata = {"SERIES_CODE": code, "FREQUENCY": "QUARTERLY", "UNIT": "% points"}
    response = json.dumps(
        {
            "STATUS": 200,
            "RESULTSET": [
                {**metadata, "VALUES": {"SURVEY_DATES": [202504, 202604], "VALUES": values}}
            ],
        }
    )
    result = parse_boj_timeseries_json(source, response, start=date(2026, 1, 1), end=DAY)
    assert list(result) == [date(2025, 12, 1), date(2026, 12, 1)]
    assert [rows[0]["value"] for rows in result.values()] == values
    assert all(rows[0]["series_metadata"] == metadata for rows in result.values())


def test_bis_jp_property_price_keeps_full_history_and_revisions_as_research(tmp_path, monkeypatch):
    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers import fred
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )

    source_id = "fred-qjpn628bis"
    source = require_source(source_id)
    assert source.frequency == "quarterly"
    assert source.provider == "fred_csv"
    assert source.provider_series_id == "QJPN628BIS"
    assert source.source_url == "https://fred.stlouisfed.org/graph/fredgraph.csv?id=QJPN628BIS"
    assert selected_sources("fred_csv", source_id) == [source_id]
    assert all(series.source_id != source_id for series in load_definitions().series)

    oldest, revised, latest = date(1955, 1, 1), date(2025, 10, 1), date(2026, 4, 1)
    # Public FRED table values (April 30 and December 23, 2026); these short
    # CSV responses and the test receipt clocks are fixtures, not actual downloads.
    responses = iter(
        [
            b"observation_date,QJPN628BIS\n1955-01-01,2.2115\n2025-10-01,144.6454\n",
            b"observation_date,QJPN628BIS\n1955-01-01,2.2115\n2025-10-01,144.2120\n2026-04-01,149.9458\n",
        ]
    )
    calls = []

    def fetch(_session, url, **kwargs):
        calls.append((url, kwargs["params"]))
        return next(responses)

    monkeypatch.setattr(fred, "fetch_bytes", fetch)
    database = tmp_path / "economic.sqlite"
    with closing(initialize_database(database)):
        pass
    received_since = datetime.now(UTC)
    for index in range(2):
        assert (
            acquire(
                "fred_csv", source_id, date(2026, 12, 28), tmp_path / f"stage-{index}", database
            )
            == 0
        )
    assert calls == [(source.source_url, None)] * 2
    with closing(open_read_only_connection(database)) as conn:
        snapshots = tuple(read_snapshots(conn, oldest, latest, source_id=source_id))
        assert [snapshot.observed_at for snapshot in snapshots] == [oldest, revised, latest]
        assert [snapshot.records[0]["QJPN628BIS"] for snapshot in snapshots] == [
            "2.2115",
            "144.2120",
            "149.9458",
        ]
        assert all(
            received_since <= snapshot.fetched_at <= datetime.now(UTC) for snapshot in snapshots
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM economic_source_records WHERE source_id=? AND observed_at=?",
                (source_id, revised.isoformat()),
            ).fetchone()[0]
            == 2
        )


def test_jp_housing_starts_retains_national_counts_as_research_source(tmp_path, monkeypatch):
    from tests.helpers.provider_fixtures import _dashboard_payload

    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers.estat import dashboard
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )
    from baibai_jobs.acquisition import economic_cli

    source_id = "estat-dashboard-housing-starts"
    source = require_source(source_id)
    assert source.frequency == "monthly"
    assert source.provider == "estat_dashboard"
    assert source.provider_series_id == "0802010103000010000"
    assert dashboard.source_url_selectors(source) == {
        "Lang": "JP",
        "IndicatorCode": "0802010103000010000",
        "Cycle": "1",
        "IsSeasonalAdjustment": "1",
        "RegionCode": "00000",
    }
    assert source_id in selected_sources("estat")
    assert all(series.source_id != source_id for series in load_definitions().series)

    # Actual shape/values from the Dec 28 2026 public Dashboard response.
    # Nov 62,434 is independently stated in MLIT's Dec 25 release.
    def row(period, value, provisional="0"):
        return {
            "VALUE": {
                "@indicator": source.provider_series_id,
                "@unit": "066",
                "@stat": "00600120",
                "@regionCode": "00000",
                "@time": period,
                "@cycle": "1",
                "@regionRank": "2",
                "@isSeasonal": "1",
                "@isProvisional": provisional,
                "$": value,
            }
        }

    first_historical = row("19830100", "79896")
    year_ago = row("20251100", "59524")
    october = row("20261000", "64695")
    november = row("20261100", "62434")
    # Synthetic later revision retains its own source receipt and flag;
    # never backdate current response bytes to the observation month.
    revision = row("20261100", "62435", provisional="1")
    responses = iter(
        [
            _dashboard_payload([first_historical, year_ago, october, november]),
            _dashboard_payload([first_historical, year_ago, october, revision]),
        ]
    )
    calls = []

    def fetch(_session, url, **kwargs):
        calls.append((url, kwargs["params"]))
        return next(responses)

    monkeypatch.setattr(dashboard, "fetch_text", fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    database = tmp_path / "economic.sqlite"
    with closing(initialize_database(database)):
        pass
    first, second = date(2026, 10, 1), date(2026, 11, 1)
    cutoff = date(2026, 12, 28)
    received_since = datetime.now(UTC)
    assert (
        economic_cli.main(
            [
                "refresh",
                source_id,
                "--all-history",
                "--end",
                cutoff.isoformat(),
                "--db",
                str(database),
            ]
        )
        == 0
    )
    assert len(calls) == 1
    with closing(open_read_only_connection(database)) as conn:
        for day, expected in (
            (date(1983, 1, 1), first_historical),
            (date(2025, 11, 1), year_ago),
            (second, november),
        ):
            observed = next(read_snapshots(conn, day, day, source_id=source_id))
            assert observed.records == (expected["VALUE"],)
            assert received_since <= observed.fetched_at <= datetime.now(UTC)
    assert acquire("estat", source_id, cutoff, tmp_path / "housing-revision", database) == 0
    assert calls == [(source.source_url, {"TimeFrom": "19480100", "TimeTo": "20261200"})] * 2
    with closing(open_read_only_connection(database)) as conn:
        snapshots = tuple(
            snapshot
            for snapshot in read_snapshots(conn, first, second, source_id=source_id)
            if snapshot.records
        )
        assert [snapshot.observed_at for snapshot in snapshots] == [first, second]
        assert [snapshot.records[0] for snapshot in snapshots] == [
            october["VALUE"],
            revision["VALUE"],
        ]
        assert received_since <= snapshots[-1].fetched_at <= datetime.now(UTC)
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM economic_source_records WHERE source_id=? AND observed_at=?",
                (source_id, second.isoformat()),
            ).fetchone()[0]
            == 2
        )


def test_housing_use_categories_acquire_only_named_national_counts(tmp_path, monkeypatch):
    from tests.helpers.provider_fixtures import _dashboard_payload

    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers.estat import dashboard
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )
    from baibai_jobs.acquisition import economic_cli

    # Exact indicator IDs, original/monthly/national and first month are
    # verified in the Dashboard getIndicatorInfo survey metadata (00600120).
    # Observation values and receive/provisional clocks below are synthetic.
    categories = {
        "estat-dashboard-housing-starts-owner-occupied": "0802010103010010010",
        "estat-dashboard-housing-starts-rental": "0802010103010010020",
        "estat-dashboard-housing-starts-for-sale": "0802010103010010030",
    }
    replies = {}
    expected = {}
    first, last = date(1983, 1, 1), date(2026, 11, 1)
    for index, (source_id, code) in enumerate(categories.items()):
        source = require_source(source_id)
        assert source.frequency == "monthly"
        assert source.provider == "estat_dashboard"
        assert source.provider_series_id == code
        assert dashboard.source_url_selectors(source) == {
            "Lang": "JP",
            "IndicatorCode": code,
            "Cycle": "1",
            "IsSeasonalAdjustment": "1",
            "RegionCode": "00000",
        }
        assert selected_sources("estat", source_id) == [source_id]
        assert all(series.source_id != source_id for series in load_definitions().series)
        rows = [
            {
                "@indicator": code,
                "@unit": "066",
                "@stat": "00600120",
                "@regionCode": "00000",
                "@time": period,
                "@cycle": "1",
                "@regionRank": "2",
                "@isSeasonal": "1",
                "@isProvisional": provisional,
                "$": str(1000 * index + count),
            }
            for period, count, provisional in (("19830100", 125, "0"), ("20261100", 180, "1"))
        ]
        expected[source_id] = rows
        replies[source.source_url] = _dashboard_payload([{"VALUE": row} for row in rows])

    calls = []

    def fetch(_session, url, **kwargs):
        calls.append((url, kwargs["params"]))
        return replies[url]

    monkeypatch.setattr(dashboard, "fetch_text", fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    database = tmp_path / "economic.sqlite"
    total = "estat-dashboard-housing-starts"
    with closing(initialize_database(database)) as conn, conn:
        store_snapshot(
            conn, source_id=total, observed_at=last, fetched_at=WHEN, records=[{"value": "62434"}]
        )
    before = datetime.now(UTC)
    assert (
        economic_cli.main(
            ["refresh", *categories, "--all-history", "--end", "2026-12-28", "--db", str(database)]
        )
        == 0
    )
    assert calls == [(url, {"TimeFrom": "19480100", "TimeTo": "20261200"}) for url in replies]
    with closing(open_read_only_connection(database)) as conn:
        for source_id, rows in expected.items():
            for day, row in zip((first, last), rows, strict=True):
                received = next(read_snapshots(conn, day, day, source_id=source_id))
                assert received.records == (row,)
                assert before <= received.fetched_at <= datetime.now(UTC)
        previous = next(read_snapshots(conn, last, last, source_id=total))
        assert previous.records == ({"value": "62434"},)
        assert previous.fetched_at == WHEN
        assert {
            row[0] for row in conn.execute("SELECT DISTINCT source_id FROM economic_source_records")
        } == {total, *categories}


def test_household_cti_acquires_only_current_base_adjusted_native_series(tmp_path, monkeypatch):
    from tests.helpers.provider_fixtures import _dashboard_payload

    from baibai_engine.data_collection.catalog import require_source
    from baibai_engine.data_collection.providers.estat import dashboard
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )
    from baibai_jobs.acquisition import economic_cli

    # Selected ID, monthly national adjusted series and 2017 start are from
    # getIndicatorInfo (survey 00200567, received 2026-12-28). The Sept/Oct
    # values are from the 12/8 official release; native rows/flags and revision
    # below are synthetic, not a claim that getData was acquired.
    source_id = "estat-dashboard-cti-household-real-2025"
    source = require_source(source_id)
    assert source.frequency == "monthly"
    assert source.provider == "estat_dashboard"
    assert source.provider_series_id == "0704040300000290000"
    assert dashboard.source_url_selectors(source) == {
        "Lang": "JP",
        "IndicatorCode": "0704040300000290000",
        "Cycle": "1",
        "IsSeasonalAdjustment": "2",
        "RegionCode": "00000",
    }
    assert selected_sources("estat", source_id) == [source_id]
    assert all(series.source_id != source_id for series in load_definitions().series)

    def row(period, value, provisional="0"):
        return {
            "@indicator": source.provider_series_id,
            "@unit": "000",
            "@stat": "00200567",
            "@regionCode": "00000",
            "@time": period,
            "@cycle": "1",
            "@regionRank": "2",
            "@isSeasonal": "2",
            "@isProvisional": provisional,
            "$": value,
        }

    historical = row("20170100", "98.0")
    september = row("20260900", "95.7")
    october = row("20261000", "96.3")
    revision = row("20261000", "-", provisional="1")
    responses = iter(
        _dashboard_payload([{"VALUE": cell} for cell in cells])
        for cells in ((historical, september, october), (historical, september, revision))
    )
    calls = []

    def fetch(_session, url, **kwargs):
        calls.append((url, kwargs["params"]))
        return next(responses)

    monkeypatch.setattr(dashboard, "fetch_text", fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    database = tmp_path / "economic.sqlite"
    with closing(initialize_database(database)):
        pass
    first, last = date(2017, 1, 1), date(2026, 10, 1)
    cutoff = date(2026, 12, 28)
    received_since = datetime.now(UTC)
    assert (
        economic_cli.main(
            [
                "refresh",
                source_id,
                "--start",
                first.isoformat(),
                "--end",
                cutoff.isoformat(),
                "--db",
                str(database),
            ]
        )
        == 0
    )
    with closing(open_read_only_connection(database)) as conn:
        old = next(read_snapshots(conn, first, first, source_id=source_id))
        recent = next(read_snapshots(conn, last, last, source_id=source_id))
        assert old.records == (historical,)
        assert recent.records == (october,)
        assert received_since <= recent.fetched_at <= datetime.now(UTC)
    assert acquire("estat", source_id, cutoff, tmp_path / "cti-recheck", database) == 0
    assert calls == [(source.source_url, {"TimeFrom": "19480100", "TimeTo": "20261200"})] * 2
    with closing(open_read_only_connection(database)) as conn:
        prior = next(read_snapshots(conn, first, first, source_id=source_id))
        latest = next(read_snapshots(conn, last, last, source_id=source_id))
        assert prior == old
        assert latest.records == (revision,)
        assert recent.fetched_at < latest.fetched_at <= datetime.now(UTC)
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM economic_source_records WHERE source_id=? AND observed_at=?",
                (source_id, last.isoformat()),
            ).fetchone()[0]
            == 2
        )


def test_handoff_contains_only_new_selected_receipts_and_preserves_a_b_a(tmp_path):
    source = tmp_path / "source.sqlite"
    snapshot(source, "fed-h15", "A")
    snapshot(source, "fed-h15", "A", WHEN + timedelta(hours=1))
    snapshot(source, "fed-h15", "B", WHEN + timedelta(hours=2))
    snapshot(source, "fed-h15", "A", WHEN + timedelta(hours=3))
    snapshot(source, "fred-payems", "unrelated source")
    artifact = tmp_path / "received.sqlite"
    export_receipts(source, artifact, source_ids=["fed-h15"], since=WHEN + timedelta(hours=1))
    with closing(initialize_database(artifact)) as conn:
        rows = tuple(read_snapshots(conn, DAY, DAY, source_id="fed-h15"))
        # read_snapshots selects the latest; the receipt history still holds B then A.
        assert rows[0].records == ({"value": "A"},)
        assert conn.execute("SELECT COUNT(*) FROM economic_source_records").fetchone()[0] == 2
        assert {
            r[0] for r in conn.execute("SELECT DISTINCT source_id FROM economic_source_records")
        } == {"fed-h15"}


def test_failed_source_keeps_prior_data_and_does_not_hide_sibling_success(tmp_path, monkeypatch):
    database = tmp_path / "source.sqlite"
    snapshot(database, "boj-cai", "retained original")

    def fetch(source, **kwargs):
        if source.source_id == "boj-cai":
            raise RuntimeError("incomplete provider response")
        return {DAY: [{"value": "new"}]}

    monkeypatch.setattr(acquisition, "fetch_native_records", fetch)
    directory = tmp_path / "stage"
    assert acquire("boj", "", DAY, directory, database) == 1
    report = json.loads((directory / "result.json").read_text())
    assert {row["status"] for row in report["sources"]} == {"ok", "failed"}
    with closing(initialize_database(database)) as conn:
        assert (
            next(read_snapshots(conn, DAY, DAY, source_id="boj-cai")).records[0]["value"]
            == "retained original"
        )
    with closing(initialize_database(directory / "receipts.sqlite")) as conn:
        counts = conn.execute(
            "SELECT source_id, SUM(record_count) FROM economic_source_records GROUP BY source_id"
        )
        assert dict(counts) == {
            row["source_id"]: 1 for row in report["sources"] if row["status"] == "ok"
        }
        assert (
            conn.execute(
                "SELECT status FROM economic_source_runs WHERE source_id='boj-cai'"
            ).fetchone()[0]
            == "failed"
        )


def workflow(name):
    return yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)


def test_each_provider_saves_receipts_without_full_db_or_integration_wait():
    parent = workflow("cloud-economic-sources-current.yml")
    assert parent["jobs"]["source"]["strategy"]["fail-fast"] == "false"
    source = workflow("cloud-economic-source-current.yml")
    assert source["concurrency"]["group"] == "economic-source-${{ inputs.group }}"
    assert "publish" not in source["jobs"]
    text = str(source)
    for forbidden in (
        "cloud-publish",
        "pull-indicators",
        "hydrate-market",
        "pull-app",
        "push-machine",
        "publication_lease",
    ):
        assert forbidden not in text
    assert "integration.economic_handoff input --group" in text
    assert "baibai-jobs model-integration" in str(workflow("cloud-daily-batch-current.yml"))
    assert parent["jobs"]["source"]["with"]["current_only_now"] == (
        "${{ github.event_name == 'schedule' || inputs.asof == '' }}"
    )
    assert source["on"]["workflow_call"]["inputs"]["current_only_now"]["default"] == "false"
    acquire_step = next(
        step for step in source["jobs"]["acquire"]["steps"] if step.get("id") == "acquire"
    )
    assert acquire_step["env"]["CURRENT_ONLY_NOW"] == "${{ inputs.current_only_now }}"
    assert "--current-only-now" in acquire_step["run"]


@pytest.mark.parametrize("failure", [403, 429, 500, "empty", "parse", "message_only"])
def test_pmi_notice_retains_failure_and_only_identifies_actual_http_403(
    tmp_path, monkeypatch, failure
):
    import requests

    import baibai_engine.data_collection.providers.spglobal.pmi as pmi
    from baibai_engine.data_collection.transport.context import (
        SourceWithheldError,
        _raise_for_response,
    )

    database = tmp_path / "source.sqlite"
    with closing(initialize_database(database)):
        pass
    sources = [s for s in acquisition.load_sources().values() if s.provider == "spglobal_pmi"]
    release = pmi.Release(date(2026, 9, 1), date(2026, 9, 1), "https://example.com/pmi.pdf")
    monkeypatch.setattr(
        pmi, "load_manifest", lambda _: {s.provider_series_id: (release,) for s in sources}
    )
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        if failure in {"empty", "message_only"}:
            raise SourceWithheldError("HTTP 403" if failure == "message_only" else "empty response")
        if failure == "parse":
            raise ValueError("bad PDF")
        response = requests.Response()
        response.status_code = failure
        response.url = url
        _raise_for_response(response, url)

    monkeypatch.setattr(pmi, "fetch_pdf_bytes", fetch)
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    directory = tmp_path / "stage"
    assert acquire("spglobal_pmi", "", DAY, directory, database) == 1
    report = json.loads((directory / "result.json").read_text())
    assert {row["source_id"] for row in report["sources"]} == {s.source_id for s in sources}
    assert all(row["status"] == "failed" for row in report["sources"])
    assert f"expected_unavailable={'true' if failure == 403 else 'false'}" in output.read_text()
    if failure in {403, 429, "empty", "message_only"}:
        assert len(calls) == 1
        first, *blocked = report["sources"]
        assert "blocked_by_source_id" not in first
        assert first["error_types"]
        assert all(row["blocked_by_source_id"] == first["source_id"] for row in blocked)
        assert all("http_status" not in row and "error_types" not in row for row in blocked)
        if failure in {403, 429}:
            assert first["http_status"] == failure
        else:
            assert "http_status" not in first
    with closing(initialize_database(directory / "receipts.sqlite")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM economic_source_documents").fetchone()[0] == 0
        assert (
            conn.execute("SELECT status FROM economic_source_runs LIMIT 1").fetchone()[0]
            == "failed"
        )
        if len(calls) == 1:
            assert conn.execute("SELECT COUNT(*) FROM economic_source_runs").fetchone()[0] == 1


def test_economic_workflow_passes_notice_classification_without_hiding_job_failure():
    source = workflow("cloud-economic-source-current.yml")
    assert (
        source["jobs"]["acquire"]["outputs"]["expected_unavailable"]
        == "${{ steps.acquire.outputs.expected_unavailable }}"
    )
    steps = source["jobs"]["acquire"]["steps"]
    assert "continue-on-error" not in next(step for step in steps if step.get("id") == "acquire")
    notify = source["jobs"]["notify"]
    assert " ".join(notify["if"].split()) == (
        "${{ always() && github.workflow_ref == "
        "'koumatsumoto/baibai-loop/.github/workflows/cloud-economic-sources-current.yml@refs/heads/main' "
        "&& needs.acquire.result != 'skipped' "
        "&& (github.event_name != 'schedule' || needs.acquire.outputs.handoff == '' "
        "|| (needs.acquire.result != 'success' && "
        "!(needs.acquire.result == 'failure' && needs.acquire.outputs.expected_unavailable == 'true'))) }}"
    )
    notice = notify["steps"][-1]
    assert (
        notice["env"]["EXPECTED_UNAVAILABLE"] == "${{ needs.acquire.outputs.expected_unavailable }}"
    )


def test_receipts_cross_only_private_r2_with_content_verification(tmp_path):
    directory = handoff(tmp_path, "fred_csv", "fred-payems", "A")
    store = VerifiedMemoryR2Store()
    stage = "fred_csv-2026-10-24-42-1"
    commit = save_fred_handoff(store, stage, directory, validate_packet=lambda _: None)
    downloaded = tmp_path / "downloaded"
    load_handoff(
        store,
        stage,
        downloaded,
        namespace=FRED_HANDOFF_NAMESPACE,
        expected_manifest_sha256=commit["manifest_sha256"],
    )
    assert (downloaded / "receipts.sqlite").read_bytes() == (
        directory / "receipts.sqlite"
    ).read_bytes()
    assert all(key.startswith("coordination/economic-fred-sources/") for key in store.put_keys)
    assert not any(
        "artifact" in str(workflow(name))
        for name in ("cloud-economic-source-current.yml", "cloud-economic-sources-current.yml")
    )
    assert save_fred_handoff(store, stage, directory, validate_packet=lambda _: None) == commit
    key = next(key for key in store.values if key.endswith(".sqlite.zst"))
    store.values[key].body = b"tampered"
    with pytest.raises(LakePublishError, match="receipt"):
        load_handoff(store, stage, tmp_path / "corrupt", namespace=FRED_HANDOFF_NAMESPACE)


def test_common_integration_is_independently_scheduled_and_includes_weekends():
    parent = workflow("cloud-economic-sources-current.yml")
    assert "materialize" not in parent["jobs"]
    common = workflow("cloud-daily-batch-current.yml")
    raw = (ROOT / ".github/workflows/cloud-daily-batch-current.yml").read_text()
    assert declared_schedule(raw) == [{"cron": "43 13 * * *"}]
    assert "needs" not in common["jobs"]["daily"]
    runs = [str(step.get("run", "")) for step in common["jobs"]["daily"]["steps"]]
    assert sum("r2_transfer.sh hydrate-market" in run for run in runs) == 1
    assert sum("baibai-jobs model-integration" in run for run in runs) == 1
    assert not any("r2_transfer.sh publish-lake" in run for run in runs)
    assert any("integration.sources plan" in run for run in runs)


def test_acquisition_deadline_leaves_time_to_stage_confirmed_sibling_receipts(
    tmp_path, monkeypatch
):
    import baibai_engine.data_collection.transport.context as base
    from baibai_engine.data_collection.transport.http import AcquisitionDeadlineExceeded

    expired = False
    requested = []

    def check(waiting=0):
        if expired:
            raise AcquisitionDeadlineExceeded("acquisition job deadline exhausted")

    def fetch(source, **kwargs):
        nonlocal expired
        requested.append(source.source_id)
        expired = True
        return {DAY: [{"value": "confirmed before cutoff"}]}

    monkeypatch.setattr(base, "check_acquisition_deadline", check)
    monkeypatch.setattr(acquisition, "fetch_native_records", fetch)
    database = tmp_path / "source.sqlite"
    with closing(initialize_database(database)):
        pass
    directory = tmp_path / "stage"
    assert acquire("boj", "", DAY, directory, database) == 1
    report = json.loads((directory / "result.json").read_text())
    (confirmed,) = [row for row in report["sources"] if row["status"] == "ok"]
    assert confirmed["record_count"] == 1
    assert requested == [confirmed["source_id"]]
    assert any(row["status"] == "failed" for row in report["sources"])

    store = MemoryR2Store()
    stage = save_handoff(store, "deadline-boj", directory)
    readback = tmp_path / "readback"
    load_handoff(store, stage, readback)
    assert json.loads((readback / "result.json").read_text()) == report
    assert (readback / "receipts.sqlite").read_bytes() == (
        directory / "receipts.sqlite"
    ).read_bytes()
    with closing(open_read_only_connection(readback / "receipts.sqlite")) as conn:
        receipts = tuple(read_snapshots(conn, DAY, DAY, source_id=confirmed["source_id"]))
        assert len(receipts) == 1
        assert receipts[0].records == ({"value": "confirmed before cutoff"},)
        # A bounded source can also have valid empty dates. No failed sibling can have a
        # purported observation, and only the single received record belongs to the success.
        counts = conn.execute(
            "SELECT source_id, SUM(record_count) FROM economic_source_records GROUP BY source_id"
        )
        assert [tuple(row) for row in counts] == [(confirmed["source_id"], 1)]

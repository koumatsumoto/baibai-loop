"""Synthetic retained native sources exercise the real read-only owner."""

from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import pytest

from baibai_engine.data_collection.receipts.native_sources.confirmations import (
    confirm_source_response,
)
from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.strategy_lab.artifact import (
    artifact_bytes,
    build_strategy_artifact,
    decode_artifact,
    publish_strategy_view,
)
from baibai_engine.strategy_lab.definition import current_strategy_map
from baibai_engine.strategy_lab.market_observation import (
    MarketObservation,
    read_market_observation,
)

RECEIVED = datetime(2026, 12, 28, tzinfo=UTC)
AS_OF = date(2026, 12, 28)


@pytest.fixture
def economic_copy(tmp_path):
    path = tmp_path / "economic.sqlite"
    with closing(initialize_database(path)) as conn:

        def put(source, day, row, *, fetched_at=RECEIVED):
            store_snapshot(
                conn, source_id=source, observed_at=day, fetched_at=fetched_at, records=[row]
            )

        preamble = [
            [None] * 4 + ["Real Consumption Activity Index (travel balance adjusted)"],
            [None] * 4 + ["s.a., CY 2020=100"],
        ]
        for day, value in [
            (date(2025, 10, 1), 100),
            (date(2025, 11, 1), 105),
            (date(2026, 1, 1), 106),
            (date(2026, 10, 1), 107),
        ]:
            put("boj-cai", day, {"preamble": preamble, "row": [None] * 4 + [value]})
        for day, value in [
            (date(2026, 1, 30), 0.727),
            (date(2026, 12, 1), 1.227),
            (date(2026, 12, 23), 1.477),
        ]:
            put(
                "boj-timeseries-strdclucon",
                day,
                {"series_metadata": {"SERIES_CODE": "STRDCLUCON"}, "value": value},
            )
        for day, value in [(date(2026, 1, 30), "2.247"), (date(2026, 12, 24), "2.774")]:
            put("mof-jgbcm-all", day, {"row": {"10年": value}})
        # Real same-period national counts, with synthetic distinct receipt clocks.
        for i, (day, value, provisional) in enumerate(
            [
                (date(2025, 9, 1), "63570", "0"),
                (date(2025, 10, 1), "71871", "0"),
                (date(2025, 11, 1), "59524", "0"),
                (date(2026, 9, 1), "61826", "0"),
                (date(2026, 10, 1), "64695", "0"),
                (date(2026, 11, 1), "62434", "0"),
                (date(2026, 12, 1), "99999", "1"),
            ]
        ):
            put(
                "estat-dashboard-housing-starts",
                day,
                {"@isProvisional": provisional, "@unit": "066", "$": value},
                fetched_at=RECEIVED - timedelta(days=6 - i),
            )
        # A later complete FRED response withdraws the newer quarter; do not
        # recover a numeric value from that previous receipt.
        confirm_source_response(
            conn,
            source_id="fred-qjpn628bis",
            fetched_at=RECEIVED - timedelta(days=1),
            records_by_day={date(2026, 7, 1): [{"QJPN628BIS": "155.0"}]},
        )
        confirm_source_response(
            conn,
            source_id="fred-qjpn628bis",
            fetched_at=RECEIVED,
            records_by_day={
                date(2025, 4, 1): [{"QJPN628BIS": "143.6120"}],
                date(2026, 4, 1): [{"QJPN628BIS": "149.9458"}],
            },
        )
        for day, value in [
            (date(2025, 10, 1), 1.554),
            (date(2026, 10, 1), 2.209),
            (date(2026, 11, 1), None),
            (date(2026, 12, 1), None),
        ]:
            put(
                "boj-new-long-loan-rate",
                day,
                {
                    "series_metadata": {"SERIES_CODE": "DLLR2CIDBNL3", "UNIT": "Percent per annum"},
                    "value": value,
                },
            )
        conn.commit()
    return path


def test_reduce_actual_periods_and_reuse_native_sources_without_writing(economic_copy):
    before = economic_copy.read_bytes()
    snapshot = read_market_observation(economic_copy, as_of=AS_OF)
    assert economic_copy.read_bytes() == before
    consumption, call, jgb = snapshot.series
    assert [point.observed_at for point in consumption.points] == [
        date(2025, 11, 1),
        date(2026, 1, 1),
        date(2026, 10, 1),
    ]
    assert [point.value for point in consumption.points] == [105, 106, 107]
    assert [(point.observed_at, point.value) for point in call.points] == [
        (date(2026, 1, 30), 0.727),
        (date(2026, 12, 23), 1.477),
    ]
    assert jgb.points[-1].observed_at == date(2026, 12, 24)
    assert jgb.points[-1].value == 2.774
    housing = snapshot.housing_starts
    assert housing is not None
    assert housing.previous_year is not None
    assert [(point.observed_at, point.value) for point in housing.latest.months] == [
        (date(2026, 9, 1), 61826),
        (date(2026, 10, 1), 64695),
        (date(2026, 11, 1), 62434),
    ]
    assert [(point.observed_at, point.value) for point in housing.previous_year.months] == [
        (date(2025, 9, 1), 63570),
        (date(2025, 10, 1), 71871),
        (date(2025, 11, 1), 59524),
    ]
    assert housing.latest.total_dwellings == 188955
    assert housing.previous_year.total_dwellings == 194965
    assert housing.year_on_year_pct == pytest.approx(-3.0826045700510396)
    assert housing.latest.months[-1].value > housing.previous_year.months[-1].value
    assert [
        point.received_at for point in (*housing.previous_year.months, *housing.latest.months)
    ] == [RECEIVED - timedelta(days=i) for i in range(6, 0, -1)]
    assert all(
        point in snapshot.all_points()
        for point in (*housing.latest.months, *housing.previous_year.months)
    )
    property_price = snapshot.residential_price
    assert property_price is not None
    assert property_price.previous_year is not None
    assert property_price.latest.observed_at == date(2026, 4, 1)
    assert property_price.latest.value == 149.9458
    assert property_price.previous_year.value == 143.6120
    assert property_price.year_on_year_pct == pytest.approx(4.4103556805837885)
    loans = snapshot.new_long_term_loan_rate
    assert loans is not None
    assert loans.previous_year is not None
    assert loans.latest.observed_at == date(2026, 10, 1)
    assert loans.latest.value == 2.209
    assert loans.previous_year.value == 1.554
    assert loans.year_on_year_pp == pytest.approx(0.655)
    assert property_price.latest in snapshot.all_points()
    assert property_price.previous_year in snapshot.all_points()
    assert loans.latest in snapshot.all_points()
    assert loans.previous_year in snapshot.all_points()
    assert all(point.received_at <= RECEIVED for point in snapshot.all_points())
    assert snapshot == read_market_observation(economic_copy, as_of=AS_OF)

    # An observed point changes the artifact identity, never the fixed strategy results.
    before_artifact = build_strategy_artifact(current_strategy_map(), None, None)
    artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=snapshot
    )
    assert artifact.generation != before_artifact.generation
    assert artifact.map == before_artifact.map
    assert artifact.reviews == before_artifact.reviews
    assert decode_artifact(artifact_bytes(artifact)) == artifact
    assert publish_strategy_view(artifact, now=RECEIVED).market_observation == snapshot
    with pytest.raises(ValueError, match="precedes"):
        publish_strategy_view(artifact, now=RECEIVED - timedelta(seconds=1))


def test_snapshot_rejects_mislabeled_basis_and_wrong_housing_month(economic_copy):
    snapshot = read_market_observation(economic_copy, as_of=AS_OF)
    raw = snapshot.model_dump(mode="python")
    raw["series"][0]["unit"] = "percent"
    with pytest.raises(ValueError, match="defined series and units"):
        MarketObservation.model_validate(raw)
    raw = snapshot.model_dump(mode="python")
    for month, point in zip(
        (8, 9, 10), raw["housing_starts"]["previous_year"]["months"], strict=True
    ):
        point["observed_at"] = date(2025, month, 1)
    with pytest.raises(ValueError, match="same period"):
        MarketObservation.model_validate(raw)
    raw = snapshot.model_dump(mode="python")
    raw["housing_starts"]["latest"]["months"][1]["observed_at"] = date(2026, 8, 1)
    with pytest.raises(ValueError, match="three consecutive months"):
        MarketObservation.model_validate(raw)
    raw = snapshot.model_dump(mode="python")
    raw["housing_starts"]["latest"]["total_dwellings"] = 62434
    with pytest.raises(ValueError, match="sum the retained monthly counts"):
        MarketObservation.model_validate(raw)
    raw = snapshot.model_dump(mode="python")
    raw["housing_starts"]["year_on_year_pct"] = 4.888784355890063
    with pytest.raises(ValueError, match="same-period totals"):
        MarketObservation.model_validate(raw)
    for wrong in (date(2026, 5, 1), date(2008, 1, 1)):
        raw = snapshot.model_dump(mode="python")
        raw["residential_price"]["latest"]["observed_at"] = wrong
        with pytest.raises(ValueError, match="modern quarterly index"):
            MarketObservation.model_validate(raw)
    raw = snapshot.model_dump(mode="python")
    raw["residential_price"]["previous_year"]["observed_at"] = date(2025, 7, 1)
    with pytest.raises(ValueError, match="same period"):
        MarketObservation.model_validate(raw)
    raw = snapshot.model_dump(mode="python")
    raw["new_long_term_loan_rate"]["year_on_year_pp"] = 42.0
    with pytest.raises(ValueError, match="percentage-point"):
        MarketObservation.model_validate(raw)
    raw = snapshot.model_dump(mode="python")
    raw["new_long_term_loan_rate"]["latest"]["observed_at"] = date(2026, 10, 2)
    with pytest.raises(ValueError, match="monthly observations"):
        MarketObservation.model_validate(raw)
    raw = snapshot.model_dump(mode="python")
    raw.pop("new_long_term_loan_rate")
    with pytest.raises(ValueError, match="Field required"):
        MarketObservation.model_validate(raw)


def test_new_observation_receipt_is_checked_at_publication(economic_copy):
    snapshot = read_market_observation(economic_copy, as_of=AS_OF)
    raw = snapshot.model_dump(mode="python")
    raw["new_long_term_loan_rate"]["previous_year"]["received_at"] = RECEIVED + timedelta(seconds=1)
    changed = MarketObservation.model_validate(raw)
    artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=changed
    )
    with pytest.raises(ValueError, match="precedes"):
        publish_strategy_view(artifact, now=RECEIVED)

    # A non-endpoint receipt must also constrain the display's publication time.
    raw = snapshot.model_dump(mode="python")
    raw["housing_starts"]["previous_year"]["months"][0]["received_at"] = RECEIVED + timedelta(
        seconds=1
    )
    changed = MarketObservation.model_validate(raw)
    artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=changed
    )
    with pytest.raises(ValueError, match="precedes"):
        publish_strategy_view(artifact, now=RECEIVED)


@pytest.mark.parametrize(("year", "has_latest"), [(2025, True), (2026, False)])
@pytest.mark.parametrize(("flag", "value"), [("1", "99999"), ("0", "...")])
def test_missing_or_provisional_interior_month_is_not_filled(
    economic_copy, year, has_latest, flag, value
):
    from baibai_engine.data_collection.receipts.native_sources.store import open_connection

    with closing(open_connection(economic_copy)) as conn, conn:
        # An older complete July-September window must not displace the latest one.
        for month in (7, 8):
            store_snapshot(
                conn,
                source_id="estat-dashboard-housing-starts",
                observed_at=date(2026, month, 1),
                fetched_at=RECEIVED,
                records=[{"@isProvisional": "0", "@unit": "066", "$": "60000"}],
            )
        # An older numeric receipt survives in storage, but is no longer the selected final print.
        store_snapshot(
            conn,
            source_id="estat-dashboard-housing-starts",
            observed_at=date(year, 10, 1),
            fetched_at=RECEIVED + timedelta(seconds=1),
            records=[{"@isProvisional": flag, "@unit": "066", "$": value}],
        )
    housing = read_market_observation(economic_copy, as_of=AS_OF).housing_starts
    if has_latest:
        assert housing is not None
        assert housing.latest.total_dwellings == 188955
        assert housing.previous_year is None
        assert housing.year_on_year_pct is None
    else:
        assert housing is None


@pytest.mark.parametrize(
    ("unit", "value", "error"),
    [("099", "61826", "unit changed"), ("066", "61826.5", "monthly dwelling counts")],
)
def test_housing_count_cannot_be_substituted_by_another_unit_or_fraction(
    economic_copy, unit, value, error
):
    from baibai_engine.data_collection.receipts.native_sources.store import open_connection

    with closing(open_connection(economic_copy)) as conn, conn:
        store_snapshot(
            conn,
            source_id="estat-dashboard-housing-starts",
            observed_at=date(2026, 9, 1),
            fetched_at=RECEIVED,
            records=[{"@isProvisional": "0", "@unit": unit, "$": value}],
        )
    with pytest.raises(ValueError, match=error):
        read_market_observation(economic_copy, as_of=AS_OF)


def test_window_crosses_year_boundary_and_excludes_current_calendar_month(tmp_path):
    path = tmp_path / "housing.sqlite"
    with closing(initialize_database(path)) as conn, conn:
        for year in (2024, 2025):
            for day, value in [
                (date(year, 12, 1), 3),
                (date(year + 1, 1, 1), 4),
                (date(year + 1, 2, 1), 5),
            ]:
                store_snapshot(
                    conn,
                    source_id="estat-dashboard-housing-starts",
                    observed_at=day,
                    fetched_at=RECEIVED,
                    records=[{"@isProvisional": "0", "@unit": "066", "$": str(value)}],
                )
        store_snapshot(
            conn,
            source_id="estat-dashboard-housing-starts",
            observed_at=date(2026, 3, 1),
            fetched_at=RECEIVED,
            records=[{"@isProvisional": "0", "@unit": "066", "$": "99999"}],
        )
    housing = read_market_observation(path, as_of=date(2026, 3, 15)).housing_starts
    assert housing is not None
    assert housing.previous_year is not None
    assert [p.observed_at for p in housing.latest.months] == [
        date(2025, 12, 1),
        date(2026, 1, 1),
        date(2026, 2, 1),
    ]
    assert [p.observed_at for p in housing.previous_year.months] == [
        date(2024, 12, 1),
        date(2025, 1, 1),
        date(2025, 2, 1),
    ]
    assert housing.latest.total_dwellings == housing.previous_year.total_dwellings == 12
    assert housing.year_on_year_pct == 0


def test_does_not_compare_pre_modern_property_or_adjacent_month(tmp_path):
    path = tmp_path / "historical.sqlite"
    with closing(initialize_database(path)) as conn, conn:
        for day, value in [(date(2007, 4, 1), "100"), (date(2008, 4, 1), "101")]:
            store_snapshot(
                conn,
                source_id="fred-qjpn628bis",
                observed_at=day,
                fetched_at=RECEIVED,
                records=[{"QJPN628BIS": value}],
            )
        for day, value in [(date(2007, 5, 1), 1), (date(2008, 4, 1), 2)]:
            store_snapshot(
                conn,
                source_id="boj-new-long-loan-rate",
                observed_at=day,
                fetched_at=RECEIVED,
                records=[
                    {
                        "series_metadata": {
                            "SERIES_CODE": "DLLR2CIDBNL3",
                            "UNIT": "Percent per annum",
                        },
                        "value": value,
                    }
                ],
            )
    snapshot = read_market_observation(path, as_of=date(2008, 12, 31))
    property_price = snapshot.residential_price
    loans = snapshot.new_long_term_loan_rate
    assert property_price is not None
    assert property_price.previous_year is None
    assert property_price.year_on_year_pct is None
    assert loans is not None
    assert loans.previous_year is None
    assert loans.year_on_year_pp is None


@pytest.mark.parametrize(
    ("metadata", "error"),
    [
        ({"SERIES_CODE": "DLLR2CIDBNL3", "UNIT": "Percent per month"}, "native unit differs"),
        ({"SERIES_CODE": "other", "UNIT": "Percent per annum"}, "source series does not match"),
    ],
)
def test_invalid_loan_source_does_not_make_rate(tmp_path, metadata, error):
    path = tmp_path / "invalid.sqlite"
    with closing(initialize_database(path)) as conn, conn:
        store_snapshot(
            conn,
            source_id="boj-new-long-loan-rate",
            observed_at=date(2026, 10, 1),
            fetched_at=RECEIVED,
            records=[{"series_metadata": metadata, "value": 2.209}],
        )
    before = path.read_bytes()
    with pytest.raises(ValueError, match=error):
        read_market_observation(path, as_of=AS_OF)
    assert path.read_bytes() == before


def test_empty_observation_does_not_invent_values(tmp_path):
    path = tmp_path / "empty.sqlite"
    with closing(initialize_database(path)):
        pass
    observation = read_market_observation(path, as_of=AS_OF)
    assert not observation.all_points()
    assert observation.housing_starts is None
    assert observation.residential_price is None
    assert observation.new_long_term_loan_rate is None


def test_cli_prepares_private_fixed_snapshot_without_provider_access(economic_copy, monkeypatch):
    import socket
    import stat

    from baibai_engine.cli.strategy import main
    from baibai_engine.strategy_lab.market_observation import read_market_observation_input

    def forbidden(*_args, **_kwargs):
        raise AssertionError("offline market observation accessed the network")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    output = economic_copy.with_name("observation.json")
    args = [
        "observe-market",
        "--db",
        str(economic_copy),
        "--asof",
        AS_OF.isoformat(),
        "--out",
        str(output),
    ]
    assert main(args) == 0
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert read_market_observation_input(output) == read_market_observation(
        economic_copy, as_of=AS_OF
    )
    before = output.read_bytes()
    assert main(args) == 2
    assert output.read_bytes() == before

"""Synthetic retained native sources exercise the real read-only owner."""

from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import pytest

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

        def put(source, day, row):
            store_snapshot(
                conn, source_id=source, observed_at=day, fetched_at=RECEIVED, records=[row]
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
        for day, value, provisional in [
            (date(2025, 11, 1), "59524", "0"),
            (date(2026, 11, 1), "62434", "0"),
            (date(2026, 12, 1), "99999", "1"),
        ]:
            put(
                "estat-dashboard-housing-starts",
                day,
                {"@isProvisional": provisional, "@unit": "066", "$": value},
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
    assert housing.latest.observed_at == date(2026, 11, 1)
    assert housing.latest.value == 62434
    assert housing.previous_year.value == 59524
    assert housing.year_on_year_pct == pytest.approx(4.888784355890063)
    assert all(point.received_at == RECEIVED for point in snapshot.all_points())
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
    raw["housing_starts"]["previous_year"]["observed_at"] = date(2025, 10, 1)
    with pytest.raises(ValueError, match="same month"):
        MarketObservation.model_validate(raw)


def test_empty_observation_does_not_invent_values(tmp_path):
    path = tmp_path / "empty.sqlite"
    with closing(initialize_database(path)):
        pass
    observation = read_market_observation(path, as_of=AS_OF)
    assert not observation.all_points()
    assert observation.housing_starts is None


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

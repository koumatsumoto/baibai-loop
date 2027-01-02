"""Synthetic retained native sources exercise the real read-only owner."""

from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from io import BytesIO

import openpyxl
import pytest
from tests.engine.data_collection.providers.test_cao_consumer_confidence import (
    INFID,
    MONTH,
    PUBLICATION,
    RECEIPT,
    SOURCE,
    workbook,
)
from tests.engine.data_collection.providers.test_mlit_existing_housing import workbook_bytes

from baibai_engine.data_collection.providers import (
    cao_consumer_confidence_document as confidence_document,
)
from baibai_engine.data_collection.providers import mlit_existing_housing as mlit
from baibai_engine.data_collection.receipts.native_sources.confirmations import (
    confirm_source_response,
)
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    store_document,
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
    select_market_observation,
)

RECEIVED = datetime(2026, 12, 28, tzinfo=UTC)
AS_OF = date(2026, 12, 28)
CTI_NATIVE = {
    "@indicator": "0704040300000290000",
    "@cycle": "1",
    "@isSeasonal": "2",
    "@regionCode": "00000",
    "@unit": "000",
    "@isProvisional": "0",
}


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
    assert snapshot.existing_housing_volume is None
    assert snapshot.renovation_orders is None
    assert snapshot.us_bank_delinquency is None
    assert "renovation_orders" not in snapshot.model_dump(mode="json")
    assert "us_bank_delinquency" not in snapshot.model_dump(mode="json")
    consumption, call, jgb = snapshot.series[:3]
    assert all(not item.points for item in snapshot.series[3:])
    assert snapshot.us_real_consumption is None
    assert snapshot.household_consumption is None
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
    selected, sources = select_market_observation(
        snapshot, "jp.real_consumption", date(2026, 10, 1)
    )
    assert sources == ("jp.real_consumption",)
    assert selected["point"] == consumption.points[-1].model_dump(mode="json")
    for key, day, value, source in (
        ("housing_starts", date(2026, 11, 1), housing, "estat-dashboard-housing-starts"),
        ("residential_price", date(2026, 4, 1), property_price, "fred-qjpn628bis"),
        ("new_long_term_loan_rate", date(2026, 10, 1), loans, "boj-new-long-loan-rate"),
    ):
        assert select_market_observation(snapshot, key, day) == (
            value.model_dump(mode="json"),
            (source,),
        )
        with pytest.raises(ValueError, match="unavailable"):
            select_market_observation(snapshot, key, date(2026, 12, 1))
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


def _mlit_workbook(*, missing=False, second_edition=False):
    latest = date(2026, 9, 1)
    workbook = openpyxl.load_workbook(BytesIO(workbook_bytes(latest)))
    try:
        for sheet, column, prior, current in (
            ("全国", "B", (100, 90, 110), (102, 92, 106) if second_edition else (99, 89, 109)),
            ("全国", "N", (100, 100, 100), (96, None if missing else 97, 98)),
            ("南関東圏", "N", (0, 0, 0), (0, 90, 100)),
        ):
            for year, values in ((2025, prior), (2026, current)):
                for month, value in zip((7, 8, 9), values, strict=True):
                    row = (year - 2008) * 12 + month + 8
                    cell = workbook[sheet][f"{column}{row}"]
                    # Assignment rather than passing None to Worksheet.cell (which keeps its value).
                    cell.value = value
        output = BytesIO()
        workbook.save(output)
        return output.getvalue()
    finally:
        workbook.close()


def _save_mlit(path, body, *, received, publication=date(2026, 12, 25), latest=date(2026, 9, 1)):
    with closing(initialize_database(path)) as connection, connection:
        store_document(
            connection,
            SourceDocument(
                source_id="mlit-existing-housing-volume",
                request_key=publication.isoformat(),
                source_url="https://www.mlit.go.jp/totikensangyo/content/002048197.xlsx",
                content_type=mlit.XLSX_TYPE,
                fetched_at=received,
                payload=body,
                metadata={
                    "representation": mlit.REPRESENTATION,
                    "published_on": publication.isoformat(),
                    "latest_month": latest.isoformat(),
                    "first_month": mlit.FIRST_MONTH.isoformat(),
                    "landing_url": mlit.LANDING,
                    "landing_sha256": "a" * 64,
                },
            ),
        )


def test_existing_housing_uses_one_native_edition_at_jst_cutoff(economic_copy, monkeypatch):
    original = _mlit_workbook()
    revised = _mlit_workbook(missing=True, second_edition=True)
    # Same publication, real revisions on either side of the as-of date;
    # a previous edition must not supply missing months for the selected edition.
    _save_mlit(
        economic_copy,
        revised,
        received=RECEIVED - timedelta(days=2),
        publication=date(2026, 12, 24),
    )
    _save_mlit(economic_copy, original, received=RECEIVED + timedelta(hours=14, minutes=59))
    _save_mlit(economic_copy, revised, received=RECEIVED + timedelta(hours=15))
    monkeypatch.setattr(mlit, "fetch_bytes", lambda *_a, **_k: pytest.fail("retained reads only"))
    before = sha256(economic_copy.read_bytes()).hexdigest()
    snapshot = read_market_observation(economic_copy, as_of=AS_OF)
    volume = snapshot.existing_housing_volume
    assert volume is not None
    assert volume.latest_month == date(2026, 9, 1)
    assert volume.published_on == date(2026, 12, 25)
    assert volume.received_at == RECEIVED + timedelta(hours=14, minutes=59)
    assert volume.body_sha256 == sha256(original).hexdigest()
    assert snapshot.economic_sha256 == before == sha256(economic_copy.read_bytes()).hexdigest()
    national, condo, south = volume.series
    assert national.latest is not None
    assert national.previous_year is not None
    assert [point.value for point in national.latest] == [99, 89, 109]
    assert [point.observed_at for point in national.latest] == [date(2026, m, 1) for m in (7, 8, 9)]
    assert [point.value for point in national.previous_year] == [100, 90, 110]
    assert national.year_on_year_pct == pytest.approx(100 * (297 / 300 - 1))
    assert condo.year_on_year_pct == pytest.approx(100 * (291 / 300 - 1))
    assert south.previous_year is not None
    assert south.latest is not None
    assert [point.value for point in south.previous_year] == [0, 0, 0]
    assert south.year_on_year_pct is None
    selected, sources = select_market_observation(
        snapshot, "existing_housing_volume:national_total", volume.latest_month
    )
    assert sources == (volume.source_id,)
    assert selected == volume.model_dump(mode="json", exclude={"series"}) | {
        "series": national.model_dump(mode="json")
    }
    with pytest.raises(ValueError, match="unavailable"):
        select_market_observation(
            snapshot, "existing_housing_volume:south_kanto_condominium_ge30", volume.latest_month
        )
    assert all(
        point in snapshot.all_points() and point.received_at == volume.received_at
        for point in volume.all_points()
    )

    next_day = read_market_observation(
        economic_copy, as_of=AS_OF + timedelta(days=1)
    ).existing_housing_volume
    assert next_day is not None
    assert next_day.body_sha256 == sha256(revised).hexdigest()
    assert next_day.series[0].year_on_year_pct == 0
    assert next_day.series[1].latest is None
    assert next_day.series[1].year_on_year_pct is None
    assert next_day.series[1].previous_year is not None
    assert sha256(economic_copy.read_bytes()).hexdigest() == before

    for field, replacement, reason in (
        ("year_on_year_pct", -99, "same-period index means"),
        ("series_id", "national_condominium_ge30", "one dated edition and three series"),
    ):
        altered = snapshot.model_dump(mode="json")
        altered["existing_housing_volume"]["series"][0][field] = replacement
        with pytest.raises(ValueError, match=reason):
            MarketObservation.model_validate(altered)
    altered = snapshot.model_dump(mode="json")
    altered["existing_housing_volume"]["series"][0]["latest"][0]["received_at"] = (
        RECEIVED.isoformat()
    )
    with pytest.raises(ValueError, match="months differ from their edition"):
        MarketObservation.model_validate(altered)


def test_existing_housing_later_only_or_invalid_latest_never_substitutes_another_edition(
    economic_copy,
):
    body = _mlit_workbook()
    _save_mlit(economic_copy, body, received=RECEIVED + timedelta(days=1))
    assert read_market_observation(economic_copy, as_of=AS_OF).existing_housing_volume is None
    _save_mlit(
        economic_copy,
        b"broken newer edition",
        received=RECEIVED + timedelta(days=2),
        publication=date(2026, 12, 30),
    )
    with pytest.raises(mlit.IndicatorsProviderError, match="MLIT workbook"):
        read_market_observation(economic_copy, as_of=date(2026, 12, 30))


def test_existing_housing_without_complete_windows_still_binds_receipt_clock(tmp_path):
    path = tmp_path / "source.sqlite"
    latest = date(2008, 2, 1)
    _save_mlit(path, workbook_bytes(latest), received=RECEIVED, latest=latest)
    snapshot = read_market_observation(path, as_of=AS_OF)
    assert snapshot.existing_housing_volume is not None
    assert not snapshot.all_points()
    artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=snapshot
    )
    with pytest.raises(ValueError, match="precedes"):
        publish_strategy_view(artifact, now=RECEIVED - timedelta(seconds=1))
    assert publish_strategy_view(artifact, now=RECEIVED).market_observation == snapshot


@pytest.fixture
def consumer_copy(tmp_path):
    path = tmp_path / "consumer.sqlite"
    preamble = [
        [None] * 4 + ["Real Consumption Activity Index (travel balance adjusted)"],
        [None] * 4 + ["s.a., CY 2020=100"],
    ]
    # Same actual April-October source observations, with fixture receipt clocks.
    activity = [
        106.58133967231916,
        107.64375092781124,
        106.53053034521231,
        106.87426616717642,
        106.28745559551874,
        106.21622065715188,
        106.52613194219015,
    ]
    household = [100.0, 100.2, 97.5, 98.0, 97.6, 95.7, 96.3]
    with closing(initialize_database(path)) as conn, conn:
        for month, value in enumerate(activity, start=4):
            store_snapshot(
                conn,
                source_id="boj-cai",
                observed_at=date(2026, month, 1),
                fetched_at=RECEIVED - timedelta(days=2),
                records=[{"preamble": preamble, "row": [None] * 4 + [value]}],
            )
        for month, value in enumerate(household, start=4):
            store_snapshot(
                conn,
                source_id="estat-dashboard-cti-household-real-2025",
                observed_at=date(2026, month, 1),
                fetched_at=RECEIVED - timedelta(days=1),
                records=[{**CTI_NATIVE, "$": str(value)}],
            )
        # A CAI-only earlier month and household-only later month cannot be the shared origin/period.
        store_snapshot(
            conn,
            source_id="boj-cai",
            observed_at=date(2026, 3, 1),
            fetched_at=RECEIVED - timedelta(days=2),
            records=[{"preamble": preamble, "row": [None] * 4 + [105.3542]}],
        )
        store_snapshot(
            conn,
            source_id="estat-dashboard-cti-household-real-2025",
            observed_at=date(2026, 11, 1),
            fetched_at=RECEIVED,
            records=[{**CTI_NATIVE, "$": "97.0"}],
        )
    return path


def test_consumer_comparison_keeps_raw_bases_and_same_complete_windows(consumer_copy):
    before = consumer_copy.read_bytes()
    snapshot = read_market_observation(consumer_copy, as_of=AS_OF)
    comparison = snapshot.household_consumption
    assert comparison is not None
    assert comparison.common_base_month == date(2026, 4, 1)
    assert comparison.household.series_id == "estat-dashboard-cti-household-real-2025"
    assert snapshot.series[0].points[0].observed_at == date(2026, 3, 1)
    assert comparison.household.points[0].value == 100.0
    assert comparison.household.points[-1].value == 96.3
    assert comparison.household.points[-1].observed_at == date(2026, 10, 1)
    assert all(
        point.received_at == RECEIVED - timedelta(days=1) for point in comparison.household.points
    )
    assert all(point in snapshot.all_points() for point in comparison.household.points)
    change = comparison.recent_change
    assert change is not None
    assert (change.period_start, change.period_end) == (date(2026, 8, 1), date(2026, 10, 1))
    assert change.household_pct == pytest.approx(-2.0629015894487512)
    assert change.activity_pct == pytest.approx(-0.6287956327586941)
    selected, sources = select_market_observation(
        snapshot, "household_consumption", change.period_end
    )
    assert sources == ("jp.real_consumption", "estat-dashboard-cti-household-real-2025")
    assert selected["recent_change"] == change.model_dump(mode="json")
    assert selected["series"] == [
        item.model_dump(mode="json", exclude={"points"})
        | {
            "points": [
                point.model_dump(mode="json")
                for point in item.points
                if date(2026, 5, 1) <= point.observed_at <= date(2026, 10, 1)
            ]
        }
        for item in (snapshot.series[0], comparison.household)
    ]
    with pytest.raises(ValueError, match="unavailable"):
        select_market_observation(snapshot, "household_consumption", date(2026, 9, 1))
    assert consumer_copy.read_bytes() == before
    for field, value in [("common_base_month", date(2026, 5, 1)), ("recent_change", None)]:
        raw = snapshot.model_dump(mode="python")
        raw["household_consumption"][field] = value
        with pytest.raises(ValueError, match="shared actual months"):
            MarketObservation.model_validate(raw)
    raw = snapshot.model_dump(mode="python")
    raw["household_consumption"]["recent_change"]["household_pct"] = change.activity_pct
    with pytest.raises(ValueError, match="shared actual months"):
        MarketObservation.model_validate(raw)
    raw = snapshot.model_dump(mode="python")
    raw["household_consumption"]["household"]["points"][1]["received_at"] = RECEIVED + timedelta(
        seconds=1
    )
    changed = MarketObservation.model_validate(raw)
    artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=changed
    )
    with pytest.raises(ValueError, match="precedes"):
        publish_strategy_view(artifact, now=RECEIVED)


@pytest.mark.parametrize(("flag", "value"), [("1", "99"), ("0", "-")])
def test_consumer_comparison_does_not_fill_missing_same_month(consumer_copy, flag, value):
    from baibai_engine.data_collection.receipts.native_sources.store import open_connection

    with closing(open_connection(consumer_copy)) as conn, conn:
        store_snapshot(
            conn,
            source_id="estat-dashboard-cti-household-real-2025",
            observed_at=date(2026, 8, 1),
            fetched_at=RECEIVED,
            records=[{**CTI_NATIVE, "@isProvisional": flag, "$": value}],
        )
    comparison = read_market_observation(consumer_copy, as_of=AS_OF).household_consumption
    assert comparison is not None
    assert comparison.recent_change is None
    assert date(2026, 8, 1) not in [point.observed_at for point in comparison.household.points]


def test_consumer_comparison_disallows_mixed_native_units(consumer_copy):
    from baibai_engine.data_collection.receipts.native_sources.store import open_connection

    with closing(open_connection(consumer_copy)) as conn, conn:
        store_snapshot(
            conn,
            source_id="estat-dashboard-cti-household-real-2025",
            observed_at=date(2026, 8, 1),
            fetched_at=RECEIVED,
            records=[{**CTI_NATIVE, "@unit": "066", "$": "97.6"}],
        )
    with pytest.raises(ValueError, match="household consumption unit changed"):
        read_market_observation(consumer_copy, as_of=AS_OF)


@pytest.mark.parametrize(
    ("attribute", "marker"), [("@isSeasonal", "1"), ("@indicator", "0704040200000290000")]
)
def test_consumer_comparison_cannot_mix_raw_or_other_base_rows(
    consumer_copy, monkeypatch, attribute, marker
):
    from dataclasses import replace

    from baibai_engine.data_collection.receipts.native_sources.store import open_connection
    from baibai_engine.strategy_lab import market_observation

    # The raw October index, 96.1, shares the seasonal index's indicator code and unit.
    with closing(open_connection(consumer_copy)) as conn, conn:
        store_snapshot(
            conn,
            source_id="estat-dashboard-cti-household-real-2025",
            observed_at=date(2026, 10, 1),
            fetched_at=RECEIVED,
            records=[{**CTI_NATIVE, attribute: marker, "$": "96.1"}],
        )
    with pytest.raises(ValueError, match="household consumption native series identity differs"):
        read_market_observation(consumer_copy, as_of=AS_OF)

    sources = market_observation.load_sources()
    key = "estat-dashboard-cti-household-real-2025"
    source = sources[key]
    sources[key] = replace(
        source,
        source_url=source.source_url.replace("IsSeasonalAdjustment=2", "IsSeasonalAdjustment=1"),
    )
    monkeypatch.setattr(market_observation, "load_sources", lambda: sources)
    with pytest.raises(ValueError, match="household consumption source definition differs"):
        read_market_observation(consumer_copy, as_of=AS_OF)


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


# Actual rounded nominal amounts, with synthetic receipt clocks. The four
# work/client identities are separate; housing and nonhousing are not totals.
_RR = (
    ("housing-association-remodeling", "160", "160", 2373, 1253),
    ("housing-association-repair", "170", "160", 253, 183),
    ("nonhousing-private-remodeling", "160", "230", 19608, 20872),
    ("nonhousing-private-repair", "170", "230", 3686, 8062),
)


def _put_renovation(connection, series, work, client, day, amount, *, attributes=None):
    row = {
        "@tab": "150",
        "@cat01": work,
        "@cat02": client,
        "@unit": "億円",
        "@time": f"{day.year}00{day.month:02d}{day.month + 2:02d}",
        "$": str(amount),
        **(attributes or {}),
    }
    store_snapshot(
        connection,
        source_id=f"estat-renovation-orders-{series}",
        observed_at=day,
        fetched_at=RECEIVED + timedelta(seconds=1),
        records=[row],
    )


def test_renovation_orders_are_same_quarter_nominal_amounts_and_bound_receipts(
    economic_copy,
):
    from baibai_engine.data_collection.receipts.native_sources.store import (
        open_connection,
    )

    previous = read_market_observation(economic_copy, as_of=AS_OF)
    assert "renovation_orders" not in previous.model_dump(mode="json")
    old_artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=previous
    )
    assert artifact_bytes(decode_artifact(artifact_bytes(old_artifact))) == artifact_bytes(
        old_artifact
    )
    assert (
        "renovation_orders"
        not in MarketObservation.model_json_schema(mode="serialization")["required"]
    )
    with closing(open_connection(economic_copy)) as conn, conn:
        for series, work, client, prior, current in _RR:
            for day, amount in (
                (date(2025, 7, 1), prior),
                (date(2026, 7, 1), current),
                (date(2026, 10, 1), 999999),
            ):
                _put_renovation(conn, series, work, client, day, amount)
            # Actual scoped e-Stat receipts also retain calendar filler days.
            for day in (date(2026, 1, 1), date(2026, 6, 30)):
                store_snapshot(
                    conn,
                    source_id=f"estat-renovation-orders-{series}",
                    observed_at=day,
                    fetched_at=RECEIVED + timedelta(seconds=1),
                    records=[],
                )
    before = economic_copy.read_bytes()
    snapshot = read_market_observation(economic_copy, as_of=AS_OF)
    assert economic_copy.read_bytes() == before
    comparison = snapshot.renovation_orders
    assert comparison is not None
    assert comparison.latest_quarter == date(2026, 7, 1)
    assert comparison.unit == "nominal_oku_yen"
    for item, (_, _, _, prior, current) in zip(comparison.series, _RR, strict=True):
        assert item.latest.value == current
        assert item.previous_year.value == prior
        assert item.year_on_year_pct == pytest.approx(100 * (current / prior - 1))
        assert item.latest in snapshot.all_points()
        assert item.previous_year in snapshot.all_points()
        assert select_market_observation(snapshot, item.series_id, comparison.latest_quarter) == (
            item.model_dump(mode="json") | {"unit": comparison.unit},
            (item.series_id,),
        )
        with pytest.raises(ValueError, match="unavailable"):
            select_market_observation(snapshot, item.series_id, date(2026, 4, 1))
    assert comparison.series[1].year_on_year_pct == pytest.approx(-27.66798418972332)
    artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=snapshot
    )
    assert artifact.generation != old_artifact.generation
    assert artifact.map == old_artifact.map
    assert artifact.reviews == old_artifact.reviews
    assert decode_artifact(artifact_bytes(artifact)) == artifact
    with pytest.raises(ValueError, match="precedes"):
        publish_strategy_view(artifact, now=RECEIVED)
    assert (
        publish_strategy_view(artifact, now=RECEIVED + timedelta(seconds=1)).market_observation
        == snapshot
    )


@pytest.mark.parametrize("all_missing", [False, True])
def test_renovation_orders_preserve_missing_latest_and_zero_prior(economic_copy, all_missing):
    from baibai_engine.data_collection.receipts.native_sources.store import (
        open_connection,
    )

    with closing(open_connection(economic_copy)) as conn, conn:
        for i, (series, work, client, prior, current) in enumerate(_RR):
            _put_renovation(conn, series, work, client, date(2026, 4, 1), 9999)
            _put_renovation(conn, series, work, client, date(2025, 7, 1), 0 if i == 1 else prior)
            _put_renovation(
                conn,
                series,
                work,
                client,
                date(2026, 7, 1),
                "***" if i == 0 or all_missing else current,
            )
    comparison = read_market_observation(economic_copy, as_of=AS_OF).renovation_orders
    if all_missing:
        assert comparison is None
        return
    assert comparison is not None
    assert comparison.latest_quarter == date(2026, 7, 1)
    assert comparison.series[0].latest is None
    assert comparison.series[0].year_on_year_pct is None
    assert comparison.series[1].latest.value == 183
    assert comparison.series[1].previous_year.value == 0
    assert comparison.series[1].year_on_year_pct is None
    assert comparison.series[3].latest.value == 8062


@pytest.mark.parametrize(
    "attributes", [{"@unit": "百万円"}, {"@cat02": "230"}, {"@time": "2026000406"}]
)
def test_renovation_orders_cannot_use_a_different_unit_or_category(economic_copy, attributes):
    from baibai_engine.data_collection.receipts.native_sources.store import (
        open_connection,
    )

    series, work, client, _, current = _RR[0]
    with closing(open_connection(economic_copy)) as conn, conn:
        _put_renovation(
            conn, series, work, client, date(2026, 7, 1), current, attributes=attributes
        )
    with pytest.raises(ValueError, match="renovation orders native series identity differs"):
        read_market_observation(economic_copy, as_of=AS_OF)


# Current official quarterly rows, with the two actual source receipt clocks.
_DELINQUENCY_ROWS = (
    (
        "fred-drblacbs",
        "DRBLACBS",
        datetime(2026, 12, 30, 3, 4, 48, 737544, tzinfo=UTC),
        ("1.27", "1.29", "1.29", "1.33", "1.34", "1.33", "1.28", "1.27"),
        -0.06,
    ),
    (
        "fred-drcclacbs",
        "DRCCLACBS",
        datetime(2026, 12, 30, 3, 12, 29, 51093, tzinfo=UTC),
        ("3.08", "3.05", "3.04", "2.98", "2.94", "2.91", "2.85", "2.83"),
        -0.15,
    ),
)
_CREDIT_AS_OF = date(2026, 12, 30)


def _put_credit(connection, source_id, code, day, value, *, receipt):
    store_snapshot(
        connection,
        source_id=source_id,
        observed_at=day,
        fetched_at=receipt,
        records=[{"observation_date": day.isoformat(), code: value}],
    )


def test_us_bank_delinquency_fixed_quarters_receipts_and_old_artifact(economic_copy):
    from baibai_engine.data_collection.receipts.native_sources.store import open_connection
    from baibai_engine.primitives.dates import add_months_clamped

    previous = read_market_observation(economic_copy, as_of=_CREDIT_AS_OF)
    assert previous.us_bank_delinquency is None
    assert (
        "us_bank_delinquency"
        not in MarketObservation.model_json_schema(mode="serialization")["required"]
    )
    old_artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=previous
    )
    old_bytes = artifact_bytes(old_artifact)
    assert b'"us_bank_delinquency"' not in old_bytes
    assert artifact_bytes(decode_artifact(old_bytes)) == old_bytes
    first = date(2024, 10, 1)
    with closing(open_connection(economic_copy)) as connection, connection:
        for source_id, code, receipt, values, _ in _DELINQUENCY_ROWS:
            for i, value in enumerate(values):
                _put_credit(
                    connection,
                    source_id,
                    code,
                    add_months_clamped(first, 3 * i),
                    value,
                    receipt=receipt,
                )
            # Older than the actual eight-quarter window and an incomplete current quarter.
            _put_credit(connection, source_id, code, date(2024, 7, 1), "99", receipt=receipt)
            _put_credit(connection, source_id, code, date(2026, 10, 1), "99", receipt=receipt)
    before = economic_copy.read_bytes()
    snapshot = read_market_observation(economic_copy, as_of=_CREDIT_AS_OF)
    assert economic_copy.read_bytes() == before
    assert snapshot.us_bank_delinquency is not None
    assert snapshot.us_bank_delinquency.unit == "percent"
    for item, (source_id, _, receipt, values, change) in zip(
        snapshot.us_bank_delinquency.series, _DELINQUENCY_ROWS, strict=True
    ):
        assert item.series_id == source_id
        assert item.year_on_year_pp == change
        assert [point.value for point in item.points] == list(map(float, values))
        assert [point.observed_at for point in item.points] == [
            add_months_clamped(first, 3 * i) for i in range(8)
        ]
        assert [point.received_at for point in item.points] == [receipt] * 8
        assert all(point in snapshot.all_points() for point in item.points)
        selected, sources = select_market_observation(
            snapshot, item.series_id, item.points[-1].observed_at
        )
        assert sources == (source_id,)
        assert selected["point"] == item.points[-1].model_dump(mode="json")
        assert selected["previous_year"] == item.points[3].model_dump(mode="json")
        assert selected["year_on_year_pp"] == change
        prior_only, _ = select_market_observation(
            snapshot, item.series_id, item.points[3].observed_at
        )
        assert "year_on_year_pp" not in prior_only
        assert "previous_year" not in prior_only
    assert snapshot.series == previous.series
    assert snapshot.housing_starts == previous.housing_starts
    artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=snapshot
    )
    assert artifact.generation != old_artifact.generation
    assert artifact.map == old_artifact.map
    assert artifact.reviews == old_artifact.reviews
    assert decode_artifact(artifact_bytes(artifact)) == artifact
    latest_receipt = _DELINQUENCY_ROWS[1][2]
    with pytest.raises(ValueError, match="precedes"):
        publish_strategy_view(artifact, now=latest_receipt - timedelta(microseconds=1))
    assert publish_strategy_view(artifact, now=latest_receipt).market_observation == snapshot


def test_us_bank_delinquency_keeps_mixed_receipts_nulls_and_explicit_zero(tmp_path):
    path = tmp_path / "credit.sqlite"
    source, code, receipt, _, _ = _DELINQUENCY_ROWS[0]
    second_source, second_code, second_receipt, _, _ = _DELINQUENCY_ROWS[1]
    with closing(initialize_database(path)) as connection, connection:
        _put_credit(
            connection,
            source,
            code,
            date(2025, 7, 1),
            "1.33",
            receipt=receipt - timedelta(days=1),
        )
        _put_credit(connection, source, code, date(2026, 1, 1), ".", receipt=receipt)
        _put_credit(connection, source, code, date(2026, 4, 1), "", receipt=receipt)
        _put_credit(connection, source, code, date(2026, 7, 1), "0", receipt=receipt)
        # A future-received current version must not silently fall back to the earlier receipt.
        _put_credit(
            connection,
            second_source,
            second_code,
            date(2026, 7, 1),
            "2.83",
            receipt=second_receipt,
        )
        _put_credit(
            connection,
            second_source,
            second_code,
            date(2026, 7, 1),
            "2.9",
            receipt=second_receipt + timedelta(days=1),
        )
    comparison = read_market_observation(path, as_of=_CREDIT_AS_OF).us_bank_delinquency
    assert comparison is not None
    first, second = comparison.series
    assert [(p.observed_at, p.value) for p in first.points] == [
        (date(2025, 7, 1), 1.33),
        (date(2026, 7, 1), 0),
    ]
    assert first.year_on_year_pp is None
    assert not second.points
    assert second.year_on_year_pp is None
    assert read_market_observation(path, as_of=date(2026, 12, 28)).us_bank_delinquency is None


def test_us_bank_delinquency_complete_recheck_preserves_unchanged_receipts(tmp_path):
    path = tmp_path / "credit.sqlite"
    source, code, receipt, _, _ = _DELINQUENCY_ROWS[0]
    previous, latest = date(2025, 7, 1), date(2026, 7, 1)
    old_receipt = receipt - timedelta(days=1)
    records = {
        previous: [{"observation_date": previous.isoformat(), code: "1.33"}],
        latest: [{"observation_date": latest.isoformat(), code: "1.28"}],
    }
    collection = receipt + timedelta(hours=1)
    with closing(initialize_database(path)) as connection, connection:
        confirm_source_response(
            connection, source_id=source, fetched_at=old_receipt, records_by_day=records
        )
        records[latest] = [{"observation_date": latest.isoformat(), code: "1.27"}]
        confirm_source_response(
            connection, source_id=source, fetched_at=receipt, records_by_day=records
        )
        # Reconfirm both without creating another physical payload receipt.
        confirm_source_response(
            connection, source_id=source, fetched_at=collection, records_by_day=records
        )
        digest = connection.execute(
            "SELECT content_sha256 FROM economic_source_collection_confirmations WHERE source_id=?",
            (source,),
        ).fetchone()[0]
    before = path.read_bytes()
    snapshot = read_market_observation(path, as_of=_CREDIT_AS_OF)
    assert path.read_bytes() == before
    assert snapshot.us_bank_delinquency is not None
    first, second = snapshot.us_bank_delinquency.series
    assert [(point.observed_at, point.value, point.received_at) for point in first.points] == [
        (previous, 1.33, old_receipt),
        (latest, 1.27, receipt),
    ]
    assert first.year_on_year_pp == -0.06
    assert first.collection_checked_at == collection
    assert first.collection_sha256 == digest
    assert not second.points
    assert second.collection_checked_at is None
    artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=snapshot
    )
    assert decode_artifact(artifact_bytes(artifact)) == artifact
    with pytest.raises(ValueError, match="precedes"):
        publish_strategy_view(artifact, now=collection - timedelta(microseconds=1))
    assert publish_strategy_view(artifact, now=collection).market_observation == snapshot

    # A later complete confirmation cannot supply evidence before its actual day.
    with closing(initialize_database(path)) as connection, connection:
        confirm_source_response(
            connection,
            source_id=source,
            fetched_at=collection + timedelta(days=1),
            records_by_day=records,
        )
    comparison = read_market_observation(path, as_of=_CREDIT_AS_OF).us_bank_delinquency
    assert comparison is not None
    assert comparison.series[0].points == first.points
    assert comparison.series[0].collection_checked_at is None
    assert comparison.series[0].year_on_year_pp is None
    with closing(initialize_database(path)) as connection, connection:
        connection.execute(
            "UPDATE economic_source_collection_confirmations SET content_sha256=? WHERE source_id=?",
            ("0" * 64, source),
        )
    with pytest.raises(ValueError, match="differs from its period set"):
        read_market_observation(path, as_of=_CREDIT_AS_OF)


@pytest.mark.parametrize(
    ("day", "amount"),
    [(date(2026, 6, 1), "1"), (date(2026, 7, 1), "-1"), (date(2026, 7, 1), "101")],
)
def test_us_bank_delinquency_rejects_nonquarter_or_invalid_rate(tmp_path, day, amount):
    path = tmp_path / "credit.sqlite"
    source, code, receipt, _, _ = _DELINQUENCY_ROWS[0]
    with closing(initialize_database(path)) as connection, connection:
        _put_credit(connection, source, code, day, amount, receipt=receipt)
    with pytest.raises(ValueError, match="quarterly percentages"):
        read_market_observation(path, as_of=_CREDIT_AS_OF)


def test_strategy_reads_direct_confidence_and_retained_us_demand_rates_fx(economic_copy):
    day = date(2026, 12, 28)
    current_receipt = datetime(2026, 12, 30, 9, 54, tzinfo=UTC)
    with closing(initialize_database(economic_copy)) as conn, conn:
        store_document(
            conn,
            SourceDocument(
                source_id=SOURCE,
                request_key=confidence_document.REQUEST_KEY,
                source_url=confidence_document.download_url(INFID),
                content_type=confidence_document.CONTENT_TYPE,
                fetched_at=RECEIPT,
                payload=workbook(MONTH),
                metadata={
                    "published_on": PUBLICATION.isoformat(),
                    "latest_observed_month": MONTH.isoformat(),
                    "stat_infid": INFID,
                    "listing_url": confidence_document.LANDING,
                    "estat_metadata_url": confidence_document.metadata_url(INFID),
                },
            ),
        )
        for source, key, value in (
            ("fred-dfedtaru", "DFEDTARU", "4.25"),
            ("fred-dfedtarl", "DFEDTARL", "4.00"),
            ("fred-bamlh0a0hym2", "BAMLH0A0HYM2", "3.51"),
            ("fred-bamlh0a3hyc", "BAMLH0A3HYC", "13.35"),
        ):
            confirm_source_response(
                conn,
                source_id=source,
                fetched_at=current_receipt,
                records_by_day={day: [{key: value}]},
            )
        confirm_source_response(
            conn,
            source_id="fred-pcec96",
            fetched_at=current_receipt,
            records_by_day={
                date(2025, 11, 1): [{"PCEC96": "16615.4"}],
                date(2026, 11, 1): [{"PCEC96": "17037.7"}],
            },
        )
        store_snapshot(
            conn,
            source_id="fed-h15",
            fetched_at=current_receipt,
            observed_at=day,
            records=[
                {"row": {"Time Period": day.isoformat(), "RIFLGFCY10_N.B": "5.04"}, "preamble": []}
            ],
        )
        store_snapshot(
            conn,
            source_id="ecb-fx",
            fetched_at=current_receipt,
            observed_at=day,
            records=[{"Date": day.isoformat(), "JPY": "180", "USD": "1.2"}],
        )
    before = economic_copy.read_bytes()
    observation = read_market_observation(economic_copy, as_of=date(2026, 12, 31))
    series = {item.series_id: item for item in observation.series}
    for key, value, unit in (
        ("jp.consumer_confidence", 34.5, "pt"),
        ("us.fed_funds.lower", 4, "percent"),
        ("us.fed_funds.upper", 4.25, "percent"),
        ("us.10y", 5.04, "percent"),
        ("credit.us_hy_oas", 3.51, "percent"),
        ("credit.us_ccc_oas", 13.35, "percent"),
        ("usd_jpy", 150, "jpy-per-usd"),
    ):
        assert series[key].unit == unit
        assert series[key].points[-1].value == value
    assert series["jp.consumer_confidence"].points[-1].observed_at == MONTH
    assert series["jp.consumer_confidence"].points[-1].received_at == RECEIPT
    assert observation.us_real_consumption.latest.value == 17037.7
    assert observation.us_real_consumption.previous_year.value == 16615.4
    assert observation.us_real_consumption.year_on_year_pct == pytest.approx(2.5416180170)
    assert economic_copy.read_bytes() == before
    # Neither the fixed experiment nor valuation logic is altered by this projection.
    artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=observation
    )
    assert decode_artifact(artifact_bytes(artifact)).market_observation == observation
    assert observation.us_real_consumption.collection_checked_at == current_receipt
    assert len(observation.us_real_consumption.collection_sha256) == 64
    wrong = observation.model_dump(mode="python")
    wrong["us_real_consumption"]["previous_year"]["received_at"] = current_receipt + timedelta(
        days=1
    )
    with pytest.raises(ValueError, match="after its complete confirmation"):
        MarketObservation.model_validate(wrong)
    # Complete reconfirmation keeps the physical anchor of unchanged data.
    next_receipt = current_receipt + timedelta(hours=1)
    with closing(initialize_database(economic_copy)) as conn, conn:
        confirm_source_response(
            conn,
            source_id="fred-pcec96",
            fetched_at=next_receipt,
            records_by_day={
                date(2025, 11, 1): [{"PCEC96": "16615.4"}],
                date(2026, 11, 1): [{"PCEC96": "17038"}],
            },
        )
    updated = read_market_observation(economic_copy, as_of=date(2026, 12, 31))
    assert updated.us_real_consumption.latest.received_at == next_receipt
    assert updated.us_real_consumption.previous_year.received_at == current_receipt
    assert updated.us_real_consumption.collection_checked_at == next_receipt
    assert (
        updated.us_real_consumption.collection_sha256
        != observation.us_real_consumption.collection_sha256
    )
    assert updated.us_real_consumption.year_on_year_pct == pytest.approx(
        (17038 / 16615.4 - 1) * 100
    )
    # The complete proof can be later than all unchanged physical receipt anchors.
    all_receipts = max(point.received_at for point in updated.all_points())
    recheck = all_receipts + timedelta(minutes=30)
    with closing(initialize_database(economic_copy)) as conn, conn:
        confirm_source_response(
            conn,
            source_id="fred-pcec96",
            fetched_at=recheck,
            records_by_day={
                date(2025, 11, 1): [{"PCEC96": "16615.4"}],
                date(2026, 11, 1): [{"PCEC96": "17038"}],
            },
        )
    unchanged = read_market_observation(economic_copy, as_of=date(2026, 12, 31))
    assert unchanged.us_real_consumption.collection_checked_at == recheck
    assert max(point.received_at for point in unchanged.all_points()) == all_receipts
    artifact = build_strategy_artifact(
        current_strategy_map(), None, None, market_observation=unchanged
    )
    with pytest.raises(ValueError, match="precedes its economic observation receipts"):
        publish_strategy_view(artifact, now=all_receipts)
    assert publish_strategy_view(artifact, now=recheck).market_observation == unchanged
    # A later complete response omitting the comparison period must not mix editions.
    with closing(initialize_database(economic_copy)) as conn, conn:
        confirm_source_response(
            conn,
            source_id="fred-pcec96",
            fetched_at=recheck + timedelta(hours=1),
            records_by_day={date(2026, 11, 1): [{"PCEC96": "17039"}]},
        )
    incomplete = read_market_observation(economic_copy, as_of=date(2026, 12, 31))
    assert incomplete.us_real_consumption.latest.value == 17039
    assert incomplete.us_real_consumption.previous_year is None
    assert incomplete.us_real_consumption.year_on_year_pct is None
    with closing(initialize_database(economic_copy)) as conn, conn:
        conn.execute(
            "UPDATE economic_source_collection_confirmations SET content_sha256 = ? WHERE source_id = ?",
            ("0" * 64, "fred-pcec96"),
        )
    with pytest.raises(ValueError, match=r"(?i)confirmation"):
        read_market_observation(economic_copy, as_of=date(2026, 12, 31))


def test_us_real_consumption_requires_complete_collection_confirmation(tmp_path):
    path = tmp_path / "unconfirmed.sqlite"
    receipt = datetime(2026, 12, 30, 9, 54, tzinfo=UTC)
    with closing(initialize_database(path)) as conn, conn:
        for day, value in ((date(2025, 11, 1), "16615.4"), (date(2026, 11, 1), "17037.7")):
            store_snapshot(
                conn,
                source_id="fred-pcec96",
                fetched_at=receipt,
                observed_at=day,
                records=[{"PCEC96": value}],
            )
    assert read_market_observation(path, as_of=date(2026, 12, 31)).us_real_consumption is None


def test_real_disposable_income_uses_its_own_complete_source_and_cutoff(tmp_path):
    path = tmp_path / "personal-income.sqlite"
    as_of = date(2027, 1, 2)
    receipt = datetime(2027, 1, 2, 11, 14, 12, 294554, tzinfo=UTC)
    prior, latest = date(2025, 11, 1), date(2026, 11, 1)
    records = {prior: [{"DSPIC96": "18201.5"}], latest: [{"DSPIC96": "18509.0"}]}
    with closing(initialize_database(path)) as conn, conn:
        for day, rows in records.items():
            store_snapshot(
                conn, source_id="fred-dspic96", observed_at=day, fetched_at=receipt, records=rows
            )
    unconfirmed = read_market_observation(path, as_of=as_of)
    assert "us_real_disposable_income" not in unconfirmed.model_dump(mode="json")
    with closing(initialize_database(path)) as conn, conn:
        confirm_source_response(
            conn, source_id="fred-dspic96", fetched_at=receipt, records_by_day=records
        )
    view = read_market_observation(path, as_of=as_of)
    income = view.us_real_disposable_income
    assert income is not None
    assert income.latest.observed_at == latest
    assert income.previous_year is not None
    assert income.previous_year.observed_at == prior
    assert income.year_on_year_pct == pytest.approx(1.6894212015493126)
    assert income.collection_checked_at == receipt
    assert income.collection_checked_at in view.confirmation_clocks()
    assert income.latest in view.all_points()
    assert income.previous_year in view.all_points()
    assert view.us_real_consumption is None
    artifact = build_strategy_artifact(current_strategy_map(), None, None, market_observation=view)
    with pytest.raises(ValueError, match="precedes its economic observation receipts"):
        publish_strategy_view(artifact, now=receipt - timedelta(microseconds=1))
    assert decode_artifact(artifact_bytes(artifact)).market_observation == view
    with pytest.raises(ValueError, match="received completed month"):
        read_market_observation(path, as_of=date(2027, 1, 1))
    # Complete newer edition lacks its prior year; never use the withdrawn old print.
    with closing(initialize_database(path)) as conn, conn:
        confirm_source_response(
            conn,
            source_id="fred-dspic96",
            fetched_at=receipt + timedelta(minutes=1),
            records_by_day={latest: [{"DSPIC96": "18509.0"}]},
        )
    incomplete = read_market_observation(path, as_of=as_of).us_real_disposable_income
    assert incomplete is not None
    assert incomplete.previous_year is None
    assert incomplete.year_on_year_pct is None


@pytest.mark.parametrize("missing_month", [False, True])
def test_capital_goods_orders_actual_periods_and_receipt_basis(tmp_path, missing_month):
    from baibai_engine.primitives.dates import add_months_clamped

    path = tmp_path / "capital-goods-orders.sqlite"
    as_of = date(2027, 1, 2)
    latest_checked = datetime(2027, 1, 1, 16, 6, tzinfo=UTC)
    jp_received = datetime(2026, 12, 16, 3, 14, tzinfo=UTC)
    us_received = datetime(2026, 12, 23, 15, 15, tzinfo=UTC)
    jp_source = "estat-machinery-orders-core"
    us_source = "fred-neworder"
    with closing(initialize_database(path)) as connection, connection:
        # Native real reported values, deliberately synthetic confirmation clocks.
        jp_values = {
            date(2025, 10, 1): "985965.92879",
            date(2026, 8, 1): "1069778.74994",
            date(2026, 10, 1): "1071737.06476",
        }
        if not missing_month:
            jp_values[date(2026, 9, 1)] = "1066156.81217"
        jp_records = {
            day: [
                {
                    "@cat01": "160",
                    "@cat02": "100",
                    "@tab": "100",
                    "@unit": "100万円",
                    "@time": f"{day.year}00{day.month:02d}{day.month:02d}",
                    "$": value,
                }
            ]
            for day, value in jp_values.items()
        }
        us_records = {
            day: [{"NEWORDER": value, "observation_date": day.isoformat()}]
            for day, value in {
                date(2025, 11, 1): "78621",
                date(2026, 10, 1): "89396",
                date(2026, 11, 1): "88016",
            }.items()
        }
        for source_id, received, records in (
            (jp_source, jp_received, jp_records),
            (us_source, us_received, us_records),
        ):
            for checked in (received, latest_checked):
                confirm_source_response(
                    connection, source_id=source_id, fetched_at=checked, records_by_day=records
                )
        stored = {
            (source, date.fromisoformat(day)): sha256(payload).hexdigest()
            for source, day, payload in connection.execute(
                "SELECT source_id,observed_at,payload FROM economic_source_records "
                "WHERE record_count>0 AND source_id IN (?,?)",
                (jp_source, us_source),
            )
        }
    before = sha256(path.read_bytes()).hexdigest()
    view = read_market_observation(path, as_of=as_of)
    assert sha256(path.read_bytes()).hexdigest() == before
    jp, us = view.capital_goods_orders
    assert (jp.series_id, jp.unit, jp.source_id) == (
        "jp.machinery_orders",
        "jpy-million",
        jp_source,
    )
    assert (us.series_id, us.unit, us.source_id) == (
        "us.core_capex_orders",
        "usd-million",
        us_source,
    )
    assert jp.latest.value == 1071737.06476
    assert jp.latest.observed_at == date(2026, 10, 1)
    assert jp.latest.received_at == jp_received
    assert jp.year_on_year_pct == pytest.approx(8.699198772)
    assert us.latest.value == 88016
    assert us.latest.observed_at == date(2026, 11, 1)
    assert us.latest.received_at == us_received
    assert us.month_on_month_pct == pytest.approx(-1.543693230)
    assert us.year_on_year_pct == pytest.approx(11.949733532)
    if missing_month:
        assert jp.previous_month is None
        assert jp.month_on_month_pct is None  # Never substitute August for September.
    else:
        assert jp.month_on_month_pct == pytest.approx(0.523398859)
    for row in (jp, us):
        for point in row.all_points():
            assert point.adopted_payload_sha256 == stored[(row.source_id, point.observed_at)]
            assert point.checked_at == latest_checked
            assert point in view.all_points()
        assert row.previous_year.observed_at == add_months_clamped(row.latest.observed_at, -12)
    assert latest_checked in view.confirmation_clocks()
    artifact = build_strategy_artifact(current_strategy_map(), None, None, market_observation=view)
    assert decode_artifact(artifact_bytes(artifact)) == artifact
    with pytest.raises(ValueError, match="precedes"):
        publish_strategy_view(artifact, now=latest_checked - timedelta(microseconds=1))
    assert publish_strategy_view(artifact, now=latest_checked).market_observation == view
    # A current adopted confirmation after an older as-of is not a historical vintage.
    # Do not claim the checked source is available then.
    earlier = read_market_observation(path, as_of=date(2026, 12, 30))
    assert earlier.capital_goods_orders == ()
    assert "capital_goods_orders" not in earlier.model_dump(mode="json")


@pytest.mark.parametrize("missing", [False, True])
def test_wage_purchasing_power_uses_common_final_month_and_exact_comparisons(tmp_path, missing):
    path = tmp_path / "wage.sqlite"
    as_of = date(2027, 1, 2)
    # Actual retained public index values; synthetic storage envelopes.
    nominal = {
        date(2025, 10, 1): "109.1",
        date(2026, 10, 1): "112.8",
    }
    real = {
        date(2025, 10, 1): "95.0",
        date(2026, 5, 1): "96.4",
        date(2026, 6, 1): "99.1",
        date(2026, 7, 1): "98.3",
        date(2026, 8, 1): "96.3",
        date(2026, 9, 1): "97.3",
        date(2026, 10, 1): "95.6",
    }
    if missing:
        del nominal[date(2025, 10, 1)]
        del real[date(2026, 8, 1)]
    with closing(initialize_database(path)) as conn, conn:
        for source, code, values in (
            ("estat-dashboard-nominal-wage-index", "0302030202010090010", nominal),
            ("estat-dashboard-real-wage-index", "0302030201010090010", real),
        ):
            # November provisional must not substitute for the last common final print.
            for day, value in values.items() | {(date(2026, 11, 1), "999")}:
                row = {
                    "@indicator": code,
                    "@unit": "000",
                    "@cycle": "1",
                    "@isSeasonal": "2",
                    "@regionCode": "00000",
                    "@isProvisional": "1" if day.month == 11 else "0",
                    "@time": f"{day.year}{day.month:02d}00",
                    "$": value,
                }
                store_snapshot(
                    conn, source_id=source, observed_at=day, fetched_at=RECEIVED, records=[row]
                )
    before = sha256(path.read_bytes()).hexdigest()
    view = read_market_observation(path, as_of=as_of)
    assert sha256(path.read_bytes()).hexdigest() == before
    wage = view.wage_purchasing_power
    assert wage is not None
    assert wage.period_month == date(2026, 10, 1)
    assert wage.nominal_latest.value == 112.8
    assert wage.real_latest.value == 95.6
    assert wage.real_yoy_pct == pytest.approx(0.631578947)
    assert wage.real_previous_year.observed_at == date(2025, 10, 1)
    assert all(point.received_at == RECEIVED for point in wage.all_points())
    assert all(point in view.all_points() for point in wage.all_points())
    if missing:
        assert wage.nominal_previous_year is None
        assert wage.nominal_yoy_pct is None
        assert wage.recent_real_change is None
    else:
        assert wage.nominal_yoy_pct == pytest.approx(3.391384051)
        assert wage.recent_real_change.period_start == date(2026, 8, 1)
        assert wage.recent_real_change.period_end == date(2026, 10, 1)
        assert wage.recent_real_change.change_pct == pytest.approx(-1.565690946)
    assert MarketObservation.model_validate(view.model_dump()) == view


def test_exact_common_loan_market_selection_keeps_optional_stock_source(economic_copy):
    from baibai_engine.data_collection.receipts.native_sources.store import open_connection

    day = date(2026, 10, 1)
    with closing(open_connection(economic_copy)) as connection, connection:
        store_snapshot(
            connection,
            source_id="boj-stock-long-loan-rate",
            observed_at=day,
            fetched_at=RECEIVED,
            records=[
                {
                    "series_metadata": {"SERIES_CODE": "DLLR2CIDBST3", "UNIT": "Percent per annum"},
                    "value": 1.512,
                }
            ],
        )
    snapshot = read_market_observation(economic_copy, as_of=AS_OF)
    assert snapshot.credit_conditions is not None
    common = snapshot.credit_conditions.common_loan_rates
    assert common is not None
    assert common.stock_short_term is None
    assert select_market_observation(snapshot, "common_loan_rates", day) == (
        common.model_dump(mode="json"),
        ("boj-new-long-loan-rate", "boj-stock-long-loan-rate"),
    )
    with pytest.raises(ValueError, match="unavailable"):
        select_market_observation(snapshot, "common_loan_rates", date(2026, 11, 1))

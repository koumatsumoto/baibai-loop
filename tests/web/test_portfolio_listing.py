"""Only the portfolio view uses the supplied current listing for its display name."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.outcome_publication import _publication
from tests.helpers.proposal import backend_case
from tests.helpers.proposal_records import records_case as records_case
from tests.helpers.screening_sqlite import seed_daily_bars

from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    JapanListingAttributes,
    ListingMasterRow,
    ListingSlice,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
    encode_current_listing_master,
)
from baibai_engine.portfolio.performance.store import PortfolioOutcomeStore
from baibai_engine.primitives.time import JST
from baibai_engine.storage.paths import APPLICATION_DB_PATH, MARKET_DB_PATH
from baibai_web import materialize
from baibai_web.materialize import export_read_models
from baibai_web.readmodel.builders import dashboard
from baibai_web.sources import db_sources


@pytest.mark.parametrize(
    "state",
    [
        "current",
        "closed_jst",
        "unprovided",
        "absent",
        "corrupt",
        "corrupt_session",
        "stale",
        "future",
        "late",
        "late_stale",
        "unverified",
        "wrong_class",
        "invalid",
    ],
)
def test_pinned_current_jp_master_changes_only_the_held_listing_display_name(
    tmp_path, mocker, caplog, state
):
    case = backend_case(tmp_path, holding=True)
    PortfolioOutcomeStore(case.app).publish(_publication())
    if state == "closed_jst":
        # 00:30 Saturday in Tokyo, yet still Friday in UTC.
        now = datetime(2026, 10, 16, 15, 30, tzinfo=UTC)
        session = date(2026, 10, 16)
        seed_daily_bars(
            case.market,
            [("1234", day, 1100.0, 1.0) for day in ("2026-10-15", "2026-10-16")],
        )
    else:
        now = datetime.fromisoformat("2026-10-14T20:20:00+09:00")
        session = now.astimezone(JST).date()
    mocker.patch.object(dashboard, "datetime").now.return_value = now
    app, market = tmp_path / APPLICATION_DB_PATH, tmp_path / MARKET_DB_PATH
    for source, target in ((case.app, app), (case.market, market)):
        target.parent.mkdir(parents=True)
        source.rename(target)

    # The fixture includes a valued holding and an old SQLite company name.
    # Default export deliberately uses neither that name nor any unpinned current file.
    baseline = {
        path.name: path.read_bytes()
        for path in export_read_models(tmp_path, tmp_path / "unprovided")
    }
    expected = json.loads(baseline["portfolio-dashboard.json"])
    assert expected["holdings"][0]["company_name"] is None
    assert expected["holdings"][0]["quantity"] == 100
    assert expected["holdings"][0]["market_value_yen"] == 110_000
    untouched = app.read_bytes(), market.read_bytes()
    current_reader = mocker.spy(db_sources, "read_current_jp_master")
    row = ListingMasterRow(
        ("XTKS", "12340"),
        "固定一覧の表示名",
        "domestic_share",
        "listed",
        japan=JapanListingAttributes("011", "プライム", "卸売業"),
    )
    by_state = {
        "unverified": replace(row, listing_state="unverified"),
        "wrong_class": replace(row, key=("XTKS", "12345")),
        "invalid": replace(row, security_name=""),
    }
    listing_session = session + timedelta(
        days=-1 if state in {"stale", "late_stale"} else int(state == "future")
    )
    received_at = (
        now + timedelta(seconds=1)
        if state in {"late", "late_stale"}
        else now - timedelta(days=int(state in {"stale", "closed_jst"}), minutes=15)
    )
    section = CurrentListingMarket(
        ListingSlice("JP", listing_session, (by_state.get(state, row),)),
        source="jquants-jpx",
        received_at=received_at,
        received_count=1,
    )
    path = tmp_path / "SYNTHETIC_PRIVATE_MASTER.json"
    if state == "corrupt":
        path.write_text("{SYNTHETIC_PRIVATE_BODY")
    elif state != "absent":
        encoded = encode_current_listing_master({"JP": section})
        if state == "corrupt_session":
            body = json.loads(encoded)
            body["JP"]["slice"]["session"] = "2026-10-0x/SYNTHETIC_PRIVATE_DAY"
            encoded = json.dumps(body).encode()
        path.write_bytes(encoded)
    (tmp_path / "pyproject.toml").touch()
    (tmp_path / "engine/src/baibai_engine").mkdir(parents=True)
    output = tmp_path / "current"
    read_file = mocker.spy(materialize, "read_local_listing_market")
    argv = ["--root", str(tmp_path), "--output-dir", str(output)]
    if state != "unprovided":
        argv.extend(("--current-listing-master", str(path)))
    assert materialize.main(argv) == 0
    if state == "unprovided":
        read_file.assert_not_called()
    else:
        read_file.assert_called_once_with(path, "JP")
    current = {view.name: view.read_bytes() for view in (output / "views").glob("*.json")}
    assert "SYNTHETIC_PRIVATE" not in caplog.text
    assert ("older JP listing master used" in caplog.text) == (state in {"stale", "closed_jst"})

    current_dashboard = json.loads(current.pop("portfolio-dashboard.json"))
    expected["holdings"][0]["company_name"] = (
        row.security_name if state in {"current", "closed_jst", "stale"} else None
    )
    assert current_dashboard == expected
    del baseline["portfolio-dashboard.json"]
    assert current == baseline  # The independent outcomes view is unchanged.
    assert (app.read_bytes(), market.read_bytes()) == untouched
    if state in {"unprovided", "absent", "corrupt", "corrupt_session"}:
        current_reader.assert_not_called()
    else:
        current_reader.assert_called_once()
        assert current_reader.call_args.kwargs["evaluation_time"] == now
        assert current_reader.call_args.kwargs["tickers"] == ("1234",)

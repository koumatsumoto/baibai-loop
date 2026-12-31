"""Current complete JPX listing observations, independent of event outcome."""

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime

from tests.helpers.lake_release import market_store

from baibai_engine.machine_analysis.generation.listing_events import (
    read_listing_exit_designations,
    read_nonpublic_events,
    read_special_caution_designations,
)

_FLAG = "監理銘柄（確認中）"


def mark(connection, day, *, source=_FLAG, received=None):
    connection.execute(
        "INSERT INTO jpx_regulation_sources VALUES (?,?,?)",
        (day, source, received or f"{day}T08:00:00+00:00"),
    )


def record(
    connection,
    day,
    ticker,
    *,
    kind="nonpublic_related",
    flag=_FLAG,
    received=None,
    reason_bundle="reason-bundle",
    designated="2026-11-30",
):
    connection.execute(
        "INSERT INTO jpx_regulation_flags(asof_date,source_name,ticker,flag,fetched_at_utc,"
        "designated_on,reason_kind,list_bundle_id,list_resource_name,reason_bundle_id,"
        "reason_resource_name) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            day,
            "整理銘柄",
            ticker,
            flag,
            received or f"{day}T08:00:00+00:00",
            designated,
            kind,
            "list-bundle",
            "整理銘柄",
            reason_bundle,
            "reason:7630",
        ),
    )


def test_complete_list_clock_and_independent_positive_reason(tmp_path):
    path = market_store(tmp_path / "market.sqlite")
    with closing(sqlite3.connect(path)) as connection, connection:
        mark(connection, "2026-12-23")
        record(connection, "2026-12-23", "7630")
        record(connection, "2026-12-23", "7133")
        # A legacy screenshot/old projection does not establish a complete supervisory list.
        mark(connection, "2026-12-24", source="整理銘柄")
        assert set(
            read_nonpublic_events(
                connection, as_of=date(2026, 12, 24), cutoff=datetime(2026, 12, 24, 12, tzinfo=UTC)
            )
        ) == {"7630", "7133"}
        mark(connection, "2026-12-25", received="2026-12-25T08:00:00+00:00")
        record(connection, "2026-12-25", "7630", received="2026-12-25T08:30:00+00:00")
        record(connection, "2026-12-25", "1813", received="2026-12-25T10:00:00+00:00")
        record(connection, "2026-12-25", "7034", kind="other")
        record(connection, "2026-12-25", "5380", kind="unknown")
        record(connection, "2026-12-25", "7886", flag="監理銘柄（審査中）")
        record(connection, "2026-12-25", "2673", reason_bundle=None)
        record(connection, "2026-12-25", "9999", designated="2026-12-26")
        # The later list and reasons may only affect a model after their actual capture.
        older = read_nonpublic_events(
            connection, as_of=date(2026, 12, 25), cutoff=datetime(2026, 12, 25, 7, tzinfo=UTC)
        )
        assert set(older) == {"7630", "7133"}
        assert older["7630"]["observed_on"] == "2026-12-23"
        unresolved = read_nonpublic_events(
            connection, as_of=date(2026, 12, 25), cutoff=datetime(2026, 12, 25, 8, tzinfo=UTC)
        )
        assert not unresolved
        current = read_nonpublic_events(
            connection, as_of=date(2026, 12, 25), cutoff=datetime(2026, 12, 25, 9, tzinfo=UTC)
        )
        assert current == {
            "7630": {
                "flag": _FLAG,
                "reason_kind": "nonpublic_related",
                "observed_on": "2026-12-25",
                "observed_at": "2026-12-25T08:30:00+00:00",
                "designated_on": "2026-11-30",
                "list_bundle_id": "list-bundle",
                "list_resource_name": "整理銘柄",
                "reason_bundle_id": "reason-bundle",
                "reason_resource_name": "reason:7630",
            }
        }
        later = read_nonpublic_events(
            connection, as_of=date(2026, 12, 25), cutoff=datetime(2026, 12, 25, 12, tzinfo=UTC)
        )
        assert set(later) == {"7630", "1813"}
        # A fresh complete empty snapshot clears prior designations (not proof of settlement).
        mark(connection, "2026-12-26")
        assert (
            read_nonpublic_events(
                connection, as_of=date(2026, 12, 26), cutoff=datetime(2026, 12, 26, 12, tzinfo=UTC)
            )
            == {}
        )


def store_listing_exit(path, day, *, tickers, received=None):
    from baibai_engine.machine_analysis.observations.disclosures.jpx_rebuild import (
        store_jpx_regulations,
    )

    store_jpx_regulations(
        path,
        date.fromisoformat(day),
        flags_by_ticker=dict.fromkeys(tickers, ("整理銘柄",)),
        source_names=("整理銘柄",),
        fetched_at_utc=received or f"{day}T08:00:00+00:00",
        supervision_observed=True,
    )


def test_listing_exit_designation_from_official_current_section(tmp_path):
    from baibai_engine.machine_analysis.observations.disclosures.jpx_decode import (
        build_regulation_snapshot,
        parse_regulation_rows,
    )
    from baibai_engine.machine_analysis.observations.disclosures.jpx_rebuild import (
        store_jpx_regulations,
    )

    # Minimal source-derived fixture: 2026-12-15 JPX decision for CE HD
    # https://www.jpx.co.jp/news/1023/20261215-11.html
    # and the public 2026-12-29 current supervision list, not a historical receipt.
    # Only the current "整理銘柄" section, not the distinct flag or history, is read.
    url = "https://www.jpx.co.jp/listing/market-alerts/supervision/"
    header = "<tr><th>指定年月日</th><th>銘柄名</th><th>コード</th></tr>"
    current = "<tr><td>2026/12/15</td><td>ＣＥホールディングス</td><td>4320</td></tr>"
    former = "<tr><td>2026/08/05</td><td>ＣＥホールディングス</td><td>4320</td></tr>"
    other = "<tr><td>2026/12/25</td><td>不動テトラ</td><td>1813</td></tr>"
    html = (
        "<h2>現在の指定状況</h2>"
        f"<h3>監理銘柄（確認中）</h3><table class='fixedhead'>{header}{other}</table>"
        f"<h3>整理銘柄</h3><table class='fixedhead'>{header}{current}</table>"
        f"<h2>過去の指定履歴</h2><h3>監理銘柄（確認中）</h3>"
        f"<table class='fixedhead'>{header}{former}</table>"
    )
    parsed = parse_regulation_rows("整理銘柄", html.encode(), url)
    assert parsed == ["4320"]
    snapshot = build_regulation_snapshot({"整理銘柄": parsed})
    path = market_store(tmp_path / "market.sqlite")
    day = date(2026, 12, 29)
    cutoff = datetime(2026, 12, 29, 2, tzinfo=UTC)
    receipt = "2026-12-29T01:22:36+00:00"
    store_jpx_regulations(
        path,
        day,
        flags_by_ticker=snapshot.flags_by_ticker,
        source_names=snapshot.source_names,
        fetched_at_utc=receipt,
    )
    before = path.read_bytes()
    with closing(sqlite3.connect(path)) as connection:
        assert read_nonpublic_events(connection, as_of=day, cutoff=cutoff) == {}
        assert read_listing_exit_designations(connection, as_of=day, cutoff=cutoff) == {
            "4320": {
                "flag": "整理銘柄",
                "observed_on": day.isoformat(),
                "observed_at": receipt,
            }
        }
    assert path.read_bytes() == before


def test_listing_exit_uses_latest_known_complete_list_not_prior_or_warning(tmp_path):
    path = market_store(tmp_path / "market.sqlite")
    with closing(sqlite3.connect(path)) as connection, connection:
        mark(connection, "2026-12-22")
        record(connection, "2026-12-22", "4320")
        assert set(
            read_nonpublic_events(
                connection, as_of=date(2026, 12, 22), cutoff=datetime(2026, 12, 22, 12, tzinfo=UTC)
            )
        ) == {"4320"}
        assert (
            read_listing_exit_designations(
                connection, as_of=date(2026, 12, 22), cutoff=datetime(2026, 12, 22, 12, tzinfo=UTC)
            )
            == {}
        )
    store_listing_exit(path, "2026-12-23", tickers=("4320", "1382"))
    with closing(sqlite3.connect(path)) as connection:
        assert not read_nonpublic_events(
            connection, as_of=date(2026, 12, 23), cutoff=datetime(2026, 12, 23, 12, tzinfo=UTC)
        )
    # The old source is still the only known complete list before cutoff.
    with closing(sqlite3.connect(path)) as connection, connection:
        mark(connection, "2026-12-24", source="上場廃止警告")
        record(connection, "2026-12-24", "5029", flag="整理銘柄")
        # A plain flag without a known complete list, or a delisting proxy, is not this event.
        connection.execute(
            "INSERT INTO jpx_delistings VALUES (?,?,?,?,?)",
            ("2027-01-13", "5029", "会社", "スタンダード", "予定"),
        )

    def read(day, hour):
        with closing(sqlite3.connect(path)) as connection:
            return read_listing_exit_designations(
                connection,
                as_of=date.fromisoformat(day),
                cutoff=datetime.fromisoformat(f"{day}T{hour:02}:00:00+00:00"),
            )

    assert set(read("2026-12-24", 12)) == {"4320", "1382"}
    assert read("2026-12-24", 12)["4320"]["observed_on"] == "2026-12-23"
    store_listing_exit(path, "2026-12-25", tickers=("4320",))
    assert set(read("2026-12-25", 7)) == {"4320", "1382"}
    assert set(read("2026-12-25", 8)) == {"4320"}
    store_listing_exit(path, "2026-12-26", tickers=())
    assert read("2026-12-26", 12) == {}
    # Re-designation is a fresh observation, not proof of prior cancellation or settlement.
    store_listing_exit(path, "2026-12-28", tickers=("4320", "5029"))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE jpx_regulation_flags SET fetched_at_utc=? WHERE asof_date=? AND ticker=?",
            ("2026-12-28T09:00:00+00:00", "2026-12-28", "5029"),
        )
    assert read("2026-12-28", 12) == {
        "4320": {
            "flag": "整理銘柄",
            "observed_on": "2026-12-28",
            "observed_at": "2026-12-28T08:00:00+00:00",
        }
    }


def test_sealed_model_generation_projects_only_positive_event(tmp_path, mocker):
    from tests.helpers.financial_native import fixed_empty_financial_input
    from tests.helpers.master_calendar_native import pinned_jp_listing, seed_listing_session
    from tests.helpers.model_generation import materialize_generation

    from baibai_engine.machine_analysis.generation import inputs
    from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
        DEFAULT_TTM_RULES,
    )
    from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
    from baibai_engine.machine_analysis.screening.policies.discovery import project_discovery_row
    from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot

    day = date(2026, 1, 5)
    tickers = ("4320", "7034", "7630")
    path = market_store(
        tmp_path / "market.sqlite", daily_bars=tuple((t, str(day), 1240.0, 1.0) for t in tickers)
    )
    seed_listing_session(path, day)
    with closing(sqlite3.connect(path)) as connection, connection:
        mark(connection, str(day))
        mark(connection, str(day), source="整理銘柄")
        record(connection, str(day), "4320", flag="整理銘柄")
        record(connection, str(day), "7630", designated="2025-12-30")
        record(connection, str(day), "7034", kind="other", designated="2025-12-30")
        mark(connection, str(day), source="特別注意銘柄")
        connection.execute(
            "INSERT INTO jpx_regulation_flags(asof_date,source_name,ticker,flag,fetched_at_utc) "
            "VALUES (?,?,?,?,?)",
            (str(day), "特別注意銘柄", "7034", "特別注意銘柄", f"{day}T08:00:00+00:00"),
        )
    from tests.engine.machine_analysis.generation.test_filing_deadline_extensions import (
        deadline_body,
        save_extension,
    )

    stamp = datetime(2026, 1, 5, 8, tzinfo=UTC)
    with closing(sqlite3.connect(path)) as connection:
        save_extension(
            connection,
            stamp,
            deadline_body(
                "7034",
                report="2026年3月期 半期報告書",
                original="2025/11/16",
                extended="2026/2/12",
                approval="2025/11/16",
            ),
        )
    before = path.read_bytes()
    reader = mocker.spy(inputs, "read_nonpublic_events")
    exits_reader = mocker.spy(inputs, "read_listing_exit_designations")
    caution_reader = mocker.spy(inputs, "read_special_caution_designations")
    deadline_reader = mocker.spy(inputs, "read_filing_deadline_extensions")
    with sealed_sqlite_snapshot(sqlite_path=path, mirror_root=tmp_path / "lake") as snapshot:
        complete = materialize_generation(
            inputs.read_and_generate_models(
                generation_id="event-test",
                current_master=pinned_jp_listing(as_of=day, tickers=tickers),
                financial_input=fixed_empty_financial_input(tmp_path / "financial", day),
                market_snapshot=snapshot,
                market_release=InputRelease(release_id="fixed", manifest_sha256="a" * 64),
                economic_input=None,
                as_of=day,
                evaluation_time=datetime(2026, 1, 6, tzinfo=UTC),
                ttm_rules=DEFAULT_TTM_RULES,
                tickers=tickers,
            )
        )
    assert (
        reader.call_count
        == exits_reader.call_count
        == caution_reader.call_count
        == deadline_reader.call_count
        == 1
    )
    assert complete.subject_plan["7630"] == complete.subject_plan["7034"]
    assert (
        complete.result("market_context", "7630").payload["nonpublic_event"]["reason_kind"]
        == "nonpublic_related"
    )
    assert "nonpublic_event" not in complete.result("market_context", "7034").payload
    assert "nonpublic_event" not in complete.result("market_context", "4320").payload
    assert complete.result("market_context", "4320").payload["listing_exit_designation"] == {
        "flag": "整理銘柄",
        "observed_on": str(day),
        "observed_at": f"{day}T08:00:00+00:00",
    }
    assert "listing_exit_designation" not in complete.result("market_context", "7630").payload
    assert complete.result("market_context", "7034").payload["special_caution_designation"] == {
        "flag": "特別注意銘柄",
        "observed_on": str(day),
        "observed_at": f"{day}T08:00:00+00:00",
    }
    assert "special_caution_designation" not in complete.result("market_context", "4320").payload
    assert (
        complete.result("market_context", "7034").payload["filing_deadline_extensions"][0][
            "extended_deadline"
        ]
        == "2026-02-12"
    )
    assert "filing_deadline_extensions" not in complete.result("market_context", "4320").payload
    for ticker in tickers:
        records = tuple(model for model in complete.models if model.subject == ticker)
        row = project_discovery_row(ticker, models=records, metadata=complete)
        stripped = tuple(
            model.model_copy(
                update={
                    "payload": {
                        k: v for k, v in model.payload.items() if k != "filing_deadline_extensions"
                    }
                }
            )
            for model in records
        )
        assert row == project_discovery_row(ticker, models=stripped, metadata=complete)
        assert (row["screening_lane"] == "conditional_event_research") == (
            ticker in {"4320", "7630"}
        )
        assert all(
            "nonpublic_event" not in model.payload
            and "listing_exit_designation" not in model.payload
            and "special_caution_designation" not in model.payload
            and "filing_deadline_extensions" not in model.payload
            for model in records
            if model.model_id != "market_context"
        )
    assert path.read_bytes() == before


def test_special_caution_reads_only_the_known_complete_list(tmp_path):
    from baibai_engine.machine_analysis.observations.disclosures.jpx_rebuild import (
        store_jpx_regulations,
    )

    # Codes and cutoff from the previous retained morning canonical receipt:
    # bundle e0baf196b5174f259146a335de41584a, file SHA256
    # d9dcbbb4dfb4e985f7d2bd8d47b22391224af4524d0af2be605caacc06bf8b42.
    # The paired current-state section at https://www.jpx.co.jp/listing/measures/alert/index.html
    # was decoded to all ten stored codes. This SQLite fixture is reconstructed;
    # it does not assert membership in a later release.
    active = ("2901", "4088", "4813", "6548", "6594", "7831", "8746", "8798", "8894", "9444")
    source = "特別注意銘柄"
    receipt = "2026-12-28T18:10:34.895947+00:00"
    path = market_store(tmp_path / "market.sqlite")

    def write(day, tickers, clock):
        store_jpx_regulations(
            path,
            date.fromisoformat(day),
            flags_by_ticker={ticker: [source] for ticker in tickers},
            source_names=(source,),
            fetched_at_utc=clock,
        )

    def read(day, at):
        with closing(sqlite3.connect(path)) as connection:
            return read_special_caution_designations(
                connection, as_of=date.fromisoformat(day), cutoff=datetime.fromisoformat(at)
            )

    # Earlier and later clocks are synthetic controls, not historical claims.
    write("2026-12-27", ("9999",), "2026-12-27T08:00:00+00:00")
    write("2026-12-28", active, receipt)
    assert set(read("2026-12-28", "2026-12-28T18:10:34+00:00")) == {"9999"}
    before = path.read_bytes()
    assert read("2026-12-28", receipt) == {
        ticker: {"flag": source, "observed_on": "2026-12-28", "observed_at": receipt}
        for ticker in active
    }
    assert path.read_bytes() == before

    # A later unrelated complete list or an unmatched row clock is not a
    # release/renewal of this list; absence of the next acquisition is not empty.
    with closing(sqlite3.connect(path)) as connection, connection:
        mark(connection, "2026-12-29", source="整理銘柄")
        connection.execute(
            "INSERT INTO jpx_regulation_flags(asof_date,source_name,ticker,flag,fetched_at_utc) "
            "VALUES (?,?,?,?,?)",
            ("2026-12-28", source, "9998", source, "2026-12-28T19:00:00+00:00"),
        )
    assert set(read("2026-12-29", "2026-12-29T12:00:00+00:00")) == set(active)
    write("2026-12-29", (), "2026-12-29T08:00:00+00:00")
    assert read("2026-12-29", "2026-12-29T12:00:00+00:00") == {}

"""Quarantined Multpl sources remain readable and explicitly acquirable by ID."""

from contextlib import closing
from datetime import date

import pytest

from baibai_engine.data_collection.acquisition import policy
from baibai_engine.data_collection.catalog import load_sources
from baibai_engine.data_collection.providers import multpl
from baibai_engine.data_collection.receipts.native_sources import store
from baibai_engine.data_collection.receipts.native_sources.records import read_snapshots
from baibai_jobs.acquisition import economic_cli
from baibai_jobs.acquisition.source_inputs import input_key


def test_multpl_is_not_scheduled_and_explicit_receipts_survive_failed_recheck(
    tmp_path, monkeypatch
):
    sources = {
        source.source_id: source
        for source in load_sources().values()
        if source.provider == "multpl"
    }
    assert set(sources) == {"multpl-shiller-pe", "multpl-sp500-ey", "multpl-sp500-pe"}
    assert all(source.acquisition == "on_demand" for source in sources.values())
    assert "multpl" not in policy.acquisition_groups()
    with pytest.raises(ValueError, match="source must belong"):
        policy.selected_sources("multpl")
    with pytest.raises(ValueError, match="unsupported source input group"):
        input_key("economic-multpl")

    source_id = "multpl-shiller-pe"
    day = date(2026, 11, 6)
    db = tmp_path / "economic.sqlite"
    calls = []
    responses = iter(
        (
            '<table id="datatable"><tr><td>Nov 6, 2026</td><td>21.0</td></tr></table>',
            "<html>synthetic failed response with no table</html>",
        )
    )

    def fetch(session, url, **kwargs):
        calls.append(url)
        return next(responses)

    monkeypatch.setattr(multpl, "fetch_text", fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    args = [
        "refresh",
        source_id,
        "--start",
        day.isoformat(),
        "--end",
        day.isoformat(),
        "--db",
        str(db),
    ]
    assert economic_cli.main(args) == 0
    with closing(store.open_read_only_connection(db)) as connection:
        [original] = read_snapshots(connection, day, day, source_id=source_id)
    assert original.records[0]["value_text"] == "21.0"

    assert economic_cli.main(args) == 1
    with closing(store.open_read_only_connection(db)) as connection:
        [retained] = read_snapshots(connection, day, day, source_id=source_id)
        statuses = connection.execute(
            "SELECT status FROM economic_source_runs WHERE source_id=? ORDER BY started_at",
            (source_id,),
        ).fetchall()
    assert retained == original
    assert [row[0] for row in statuses] == ["ok", "failed"]
    assert calls == [sources[source_id].source_url] * 2

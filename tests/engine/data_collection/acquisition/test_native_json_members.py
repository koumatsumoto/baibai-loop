"""Native structured intake must not turn ambiguous replies into revisions."""

import json
from contextlib import closing
from datetime import UTC, date, datetime

import pytest

from baibai_engine.data_collection.acquisition.refresh import (
    SourceRefreshFailure,
    SourceRefreshSuccess,
    refresh_sources,
)
from baibai_engine.data_collection.providers import cftc, yahoo
from baibai_engine.data_collection.providers.boj import timeseries
from baibai_engine.data_collection.providers.estat import api, dashboard
from baibai_engine.data_collection.providers.tsr import bankruptcies
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_engine.machine_analysis.observations.economic_indicators.service import (
    IndicatorsService,
)

_DAY = date(2026, 7, 1)
_CELL = "__native_cell__"
_STAMP = int(datetime(2026, 7, 1, 13, 30, tzinfo=UTC).timestamp())


@pytest.mark.parametrize(
    ("module", "source_id", "payload", "member", "cells", "values"),
    [
        pytest.param(
            yahoo,
            "yahoo-gc-f",
            {
                "chart": {
                    "error": None,
                    "result": [
                        {
                            "meta": {"symbol": "GC=F"},
                            "timestamp": [_STAMP],
                            "indicators": {"quote": [{"close": _CELL}]},
                        }
                    ],
                }
            },
            "close",
            ([4000], [None]),
            ([4000], []),
            id="yahoo-close",
        ),
        pytest.param(
            timeseries,
            "boj-timeseries-strdclucon",
            {
                "STATUS": 200,
                "RESULTSET": [
                    {
                        "SERIES_CODE": "STRDCLUCON",
                        "FREQUENCY": "DAILY",
                        "VALUES": {"SURVEY_DATES": [20260701], "VALUES": _CELL},
                    }
                ],
            },
            "VALUES",
            ([0.5], [None]),
            ([0.5], []),
            id="boj-value",
        ),
        pytest.param(
            api,
            "estat-cpi",
            {
                "GET_STATS_DATA": {
                    "RESULT": {"STATUS": 0},
                    "STATISTICAL_DATA": {
                        "DATA_INF": {
                            "VALUE": [
                                {
                                    "@time": "2026000707",
                                    "@unit": "指数",
                                    "@cat01": "0001",
                                    "@area": "00000",
                                    "@tab": "1",
                                    "$": _CELL,
                                }
                            ]
                        }
                    },
                }
            },
            "$",
            ("115.5", "117.5"),
            ([115.5], [117.5]),
            id="estat-cpi",
        ),
        pytest.param(
            dashboard,
            "estat-dashboard-unemployment-sa",
            {
                "GET_STATS": {
                    "RESULT": {"status": "0"},
                    "STATISTICAL_DATA": {
                        "RESULT_INF": {"TOTAL_NUMBER": "1"},
                        "DATA_INF": {
                            "DATA_OBJ": [
                                {
                                    "VALUE": {
                                        "@time": "20260700",
                                        "@indicator": "0301010000020020010",
                                        "@cycle": "1",
                                        "@isSeasonal": "2",
                                        "@regionCode": "00000",
                                        "@isProvisional": "0",
                                        "@unit": "%",
                                        "$": _CELL,
                                    }
                                }
                            ]
                        },
                    },
                }
            },
            "$",
            ("2.6", "3.6"),
            ([2.6], [3.6]),
            id="estat-dashboard",
        ),
        pytest.param(
            cftc,
            "cftc-cot-jpy",
            [
                {
                    "report_date_as_yyyy_mm_dd": "2026-07-01T00:00:00.000",
                    "cftc_contract_market_code": "097741",
                    "noncomm_positions_long_all": _CELL,
                    "noncomm_positions_short_all": "60",
                }
            ],
            "noncomm_positions_long_all",
            ("20", "200"),
            ([-40], [140]),
            id="cftc-position",
        ),
        pytest.param(
            bankruptcies,
            "tsr-bankruptcies",
            [{"period_division": "月次", "title": _CELL}],
            "title",
            ("2026年7月 全国企業倒産状況 700件", "2026年7月 全国企業倒産状況 770件"),
            ([700], [770]),
            id="tsr-title",
        ),
    ],
)
def test_ambiguous_native_json_does_not_replace_a_confirmed_observation(
    tmp_path, monkeypatch, module, source_id, payload, member, cells, values
):
    body = json.dumps(payload, ensure_ascii=False)
    name = json.dumps(member)
    placeholder = f"{name}: {json.dumps(_CELL)}"
    assert body.count(placeholder) == 1
    original, corrected = (f"{name}: {json.dumps(cell, ensure_ascii=False)}" for cell in cells)
    replies = (
        body.replace(placeholder, original),
        body.replace(placeholder, f"{original}, {corrected}"),
        body.replace(placeholder, corrected),
    )
    if module is bankruptcies:
        documents = iter(reply.encode() for reply in replies)
        monkeypatch.setattr(module, "fetch_bytes", lambda *_, **__: next(documents))
    else:
        records = iter(replies)
        monkeypatch.setattr(module, "fetch_text", lambda *_, **__: next(records))
    if module is api:
        monkeypatch.setenv("ESTAT_APP_ID", "synthetic")

    path = tmp_path / "source.sqlite"
    reading = next(item for item in load_definitions().series if item.source_id == source_id)
    service = IndicatorsService(path)

    def refresh():
        (result,) = refresh_sources([source_id], db_path=path, start=_DAY, end=_DAY)
        return result

    def observed():
        result = service.get_range(reading.series_id, start=_DAY, end=_DAY)
        return [item.value for item in result.observations]

    assert isinstance(refresh(), SourceRefreshSuccess)
    assert observed() == values[0]
    result = refresh()
    assert isinstance(result, SourceRefreshFailure)
    assert "ValueError" in result.error_types
    assert observed() == values[0]
    assert isinstance(refresh(), SourceRefreshSuccess)
    assert observed() == values[1]


def test_ambiguous_retained_tsr_document_cannot_provide_a_value(tmp_path):
    reading = next(
        item for item in load_definitions().series if item.source_id == "tsr-bankruptcies"
    )
    path = tmp_path / "source.sqlite"
    body = (
        '[{"period_division": "月次", "title": "2026年7月 全国企業倒産状況 700件",'
        ' "title": "2026年7月 全国企業倒産状況 770件"}]'
    ).encode()
    with closing(initialize_database(path)) as connection, connection:
        store_document(
            connection,
            SourceDocument(
                source_id=reading.source_id,
                request_key="history",
                source_url=reading.source_url,
                content_type="application/json",
                fetched_at=datetime(2026, 7, 8, 1, tzinfo=UTC),
                payload=body,
                metadata={},
            ),
        )
    with pytest.raises(ValueError, match="tsr_bankruptcies: invalid JSON"):
        IndicatorsService(path).get_range(reading.series_id, start=_DAY, end=_DAY)

"""JPの五つの日次観測と、別途調べた産業・社会の根拠を一株評価に接続する。

銘柄・原本・リサーチの結論は合成データ。日次の産業/社会モデルや実査読を装わない。
"""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.external_assessment_html import monex_eps_section, monex_html
from tests.helpers.external_assessment_responses import response
from tests.helpers.financial_native import fixed_empty_financial_input, seed_financial
from tests.helpers.master_calendar_native import pinned_jp_listing
from tests.helpers.native_receipt_fixture import seed_native_receipts
from tests.helpers.r2_store import CheckedMemoryR2Store, MemoryR2Store
from tests.helpers.screening_sqlite import seed_daily_bars

from baibai_engine.cli.opportunity import main
from baibai_engine.data_collection.receipts.native_sources.confirmations import (
    confirm_source_response,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.receipts.public_pages.receipt_set import (
    open_fixed_receipt_reader,
)
from baibai_engine.machine_analysis.generation.economic_inputs import (
    EconomicInputSession,
    rebuild_economic_input,
)
from baibai_engine.machine_analysis.generation.inputs import read_and_generate_models
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.models.external_assessment.models import (
    MONEX_DAY_PAIR_METHOD_VERSION,
    ExternalAssessment,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization import monex
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)
from baibai_engine.machine_analysis.observations.external_assessments.store import save_observations
from baibai_engine.opportunities.collections import read_serving_collection
from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only
from baibai_jobs.integration.financial_native import model_input as financial_model_input
from baibai_jobs.publication.opportunities import publish_staged, stage_reviewed

START = datetime.fromisoformat("2026-10-14T15:45:00+09:00")


def _evidence(capsys, runs, generation_id, *extra):
    assert (
        main(
            [
                "evidence",
                "--runs-path",
                str(runs),
                "--generation-id",
                generation_id,
                "--market",
                "JP",
                "--subject",
                "1234",
                *extra,
            ]
        )
        == 0
    )
    return json.loads(capsys.readouterr().out)


def _daily_observations(tmp_path, capsys):
    market = tmp_path / "market.sqlite"
    runs = tmp_path / "runs.sqlite"
    # Quote is separately documented as an unadjusted close in this 1:1 fixture;
    # neither the adjusted technical series nor a consensus target is a tradable price.
    seed_daily_bars(
        market,
        [
            (
                "1234",
                (START.date() - timedelta(days=59 - i)).isoformat(),
                1200.0 if i < 59 else 1100.0,
                1.0,
            )
            for i in range(60)
        ],
    )
    with closing(sqlite3.connect(market)) as conn, conn:
        conn.execute(
            "INSERT INTO jquants_market_calendar(day,holiday_division) VALUES (?,?)",
            (START.date().isoformat(), 1),
        )
        receipt = response(
            "monex",
            "1234",
            (monex_html("1234") + monex_eps_section()).encode(),
            url=monex.public_url("1234"),
            received_at_utc=(START - timedelta(minutes=1)).astimezone(UTC),
        )
        # Read the source close independently of the adjusted L2 calculation.
        quote_date, quote = conn.execute(
            "SELECT traded_at, close FROM jquants_daily_bars WHERE ticker=? AND traded_at=?",
            ("1234", START.date().isoformat()),
        ).fetchone()
    save_observations(
        market, [decode_attempt((receipt,), expected_parser_version="monex-theory-4")]
    )
    mirror, fixed = seed_native_receipts(market, [receipt], created_at=START.astimezone(UTC))
    financial_store = MemoryR2Store()
    financial_owner = seed_financial(
        financial_store,
        tmp_path / "financial-native",
        by_day={
            date(year, 8, 14): [
                {
                    "Code": "12340",
                    "DiscDate": f"{year}-08-14",
                    "DiscTime": "15:00:00",
                    "DiscNo": f"synthetic-growth-{year}-1",
                    "DocType": "FinancialStatements_Consolidated_JP",
                    "CurPerType": "1Q",
                    "CurPerSt": f"{year}-04-01",
                    "CurPerEn": f"{year}-06-30",
                    "CurFYEn": f"{year + 1}-03-31",
                    "Sales": sales,
                    "OP": operating_profit,
                    "NP": operating_profit / 2,
                }
            ]
            for year, sales, operating_profit in ((2025, 100, 20), (2026, 120, 18))
        },
        received_at=START,
    )
    financial = financial_model_input(
        financial_store, financial_owner.fixed(), as_of=START.date(), evaluated_at=START
    )

    source = tmp_path / "economic.sqlite"
    with closing(initialize_database(source)) as conn, conn:
        confirm_source_response(
            conn,
            source_id="fred-payems",
            fetched_at=START - timedelta(minutes=5),
            records_by_day={
                date(2026, 9, 1): [{"PAYEMS": "99000"}],
                date(2026, 10, 1): [{"PAYEMS": "100000"}],
            },
        )
    econ_store = MemoryR2Store()
    economic = EconomicInputSession(econ_store).retain(
        source, as_of=START.date(), evaluation_time=START
    )
    generation_id = "synthetic-jp-daily"
    with (
        sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "sealed") as snapshot,
        closing(connect_read_only(snapshot.path)) as connection,
    ):
        connection.execute("BEGIN")
        with open_fixed_receipt_reader(connection, mirror=mirror, bucket=None) as reader:
            assert reader is not None
            generated = read_and_generate_models(
                generation_id=generation_id,
                current_master=pinned_jp_listing(
                    as_of=START.date(), tickers=("1234",), received_at=START - timedelta(hours=1)
                ),
                financial_input=financial,
                market_snapshot=snapshot,
                market_release=InputRelease(
                    release_id=fixed.release_id, manifest_sha256=fixed.manifest_sha256
                ),
                economic_input=rebuild_economic_input(econ_store, source, economic),
                as_of=START.date(),
                evaluation_time=START,
                ttm_rules=DEFAULT_TTM_RULES,
                tickers=("1234",),
                selected_receipts=reader,
            )
            assert ModelGenerationStore(runs).publish_stream(generated).created
    return _evidence(capsys, runs, generation_id), quote_date, quote


def test_daily_observations_and_separately_sourced_gi_reach_reviewed_per_share_value(
    tmp_path, capsys
):
    packet, quote_date, quote = _daily_observations(tmp_path, capsys)
    models = {(r["subject"], r["model_id"]): r["payload"] for r in packet["models"]}
    assert set(models) == {
        ("1234", m)
        for m in (
            "company_financials",
            "company_growth",
            "technical_analysis",
            "external_assessment",
            "market_context",
        )
    } | {("market", "market_context")}
    financial = models["1234", "company_financials"]
    assert financial["earnings_price"]["price_yen"] == quote
    growth = models["1234", "company_growth"]
    assert growth["status"] == "available"
    assert growth["input_release"]["collection_boundary"] == "fixed_source_head"
    changes = {
        r["metric"]: r
        for r in growth["changes"]
        if r["measurement"] == "reported" and r["to_end"] == "2026-06-30"
    }
    assert changes["sales"]["rate"] == pytest.approx(0.2)
    assert changes["operating_profit"]["rate"] == pytest.approx(-0.1)
    assert changes["operating_margin"]["margin_points"] == pytest.approx(-5)
    tech = models["1234", "technical_analysis"]
    assert tech["rsi_14bar"]["value"] == 0
    assert tech["bollinger_20bar"]["position"] == "below_lower"
    assert tech["moving_averages"]["sma_200bar"]["status"] == "insufficient_history"
    external = models["1234", "external_assessment"]
    reference = external["model_valuations"][0]["inputs"]["latest"]
    assert (reference["consensus_target"], reference["consensus_target_origin"]) == (1234, "IFIS")
    series = models["market", "market_context"]["reading"]["series"]
    payroll = next(r for r in series if r["series_id"] == "us.nonfarm_payrolls")
    assert payroll["latest_value"] == 100000

    # L3 owns the economic judgment and two additional research sources. Neither an
    # external price target nor a favourable industry observation automatically sets fair value.
    case = {
        "market": packet["market"],
        "ticker": packet["subject"],
        "as_of": packet["as_of"],
        "quote_price": str(quote),
        "quote_date": quote_date,
        "currency": "JPY",
        "share_class": "common",
        "author": "synthetic-analyst",
        "horizon_end": "2027-10-14",
        "report_context": {
            "company_overview": "小売業者へ製品を卸し、販売数量で稼ぐ。",
            "finance_and_growth": "売上は伸びたが、原価上昇で利益率は低下した。",
        },
        "current_value_per_share": "1000",
        "conclusion": "not_supported",
        "rationale": (
            f"増収でも報告営業利益率は{changes['operating_margin']['margin_points']:.0f}ポイント。"
            "観測とは別の合成仮定：翌年から更新投資控除後の一株現金80円が続く。"
            "成長率0%、要求収益率8%、追加純資本0円と置く現在価値は1,000円。"
            "外部目標のまま終価を置かない。"
        ),
        "countercase": "利益率の回復時は上値余地がある。",
        "revisit_when": "次回の四半期決算",
        "gi_effect": "地域雇用と産業の需要増を観測したが、個社粗利への転嫁はまだ確認できない。",
        "evidence": [
            {
                "label": f"合成L2 {packet['generation_id']}：四半期売上・利益率、終値、外部目標、雇用"
            },
            {"label": "合成産業調査：卸売需要増の報告"},
            {"label": "合成社会調査：人手不足による原価圧力"},
            {"label": "合成評価仮定：翌年から年80円、成長なし、要求収益率8%、追加純資本なし"},
        ],
        "scenarios": [
            {"label": "回復", "terminal_value": "1200", "distributions": "10"},
            {"label": "停滞", "terminal_value": "900", "distributions": "0"},
        ],
    }
    assessment, review, db = (
        tmp_path / n for n in ("assessment.json", "review.json", "opportunities.sqlite")
    )
    assessment.write_text(json.dumps(case), encoding="utf-8")
    assert main(["draft", "--assessment", str(assessment)]) == 0
    draft = json.loads(capsys.readouterr().out)
    assert draft["gi_effect"] == case["gi_effect"]
    assert main(["digest", "--assessment", str(assessment)]) == 0
    digest = capsys.readouterr().out.strip()
    review.write_text(
        json.dumps(
            {
                "assessment_sha256": digest,
                "reviewer": "independent-fixture-reader",
                "reviewed_at": START.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    save = ["save", "--assessment", str(assessment), "--review", str(review), "--db", str(db)]
    assert main(save) == 0
    assert capsys.readouterr().out.strip() == digest
    # The same review cannot approve a different degree of issuer exposure to the sector.
    assessment.write_text(
        json.dumps(case | {"gi_effect": "産業の需要はすべてこの企業の増益になる。"}),
        encoding="utf-8",
    )
    assert main(save) == 1
    assert "review does not match" in capsys.readouterr().err
    assert main(["list", "--db", str(db), "--market", "JP"]) == 0
    [saved] = json.loads(capsys.readouterr().out)
    assert saved["assessment_id"] == digest
    assert saved["gi_effect"] == case["gi_effect"]
    assert [row["label"] for row in saved["evidence"]] == [row["label"] for row in case["evidence"]]
    assert [row["profit_per_share"] for row in saved["scenarios"]] == ["110", "-200"]
    assert saved["expected_return"] is saved["probability_of_gain"] is None
    assert saved["current_value_per_share"] == "1000"
    assert (
        saved["comparison_quote_price"] is saved["value_discount"] is saved["value_upside"] is None
    )

    # The very same reviewed assessment must cross the Jobs boundary, not merely
    # remain a saved work item. In-memory stores exercise the real checked readback.
    private, serving = CheckedMemoryR2Store(), CheckedMemoryR2Store()
    source_digest = stage_reviewed(db, "JP", private=private, now=START)
    generation = publish_staged("JP", source_digest, private=private, serving=serving, now=START)
    view = read_serving_collection(serving.values["opportunities/jp.json"].body, "JP")
    assert view.status == "ready"
    assert view.generation == generation
    [published] = view.items
    assert published.model_dump(mode="json") == saved


@pytest.mark.parametrize(
    ("case", "latest", "prior"),
    [("overnight", 1, 0), ("next_day", 3, 2), ("seal_first", 2, 1), ("eval_first", 2, 1)],
)
def test_monex_fixed_research_uses_the_same_eligible_price_pair_and_eps_original(
    tmp_path, mocker, capsys, case, latest, prior
):
    market, runs = tmp_path / "market.sqlite", tmp_path / "runs.sqlite"
    a = datetime.fromisoformat("2026-05-07T23:40:00+09:00")
    b = a + timedelta(hours=1)
    stamps = [a - timedelta(days=1), a, b, b + timedelta(microseconds=1)]
    upper = b + timedelta(hours=2)
    evaluation = b if case == "eval_first" else upper
    seal_clock = b if case == "seal_first" else upper
    as_of = a.date() if case == "overnight" else b.date()
    seed_daily_bars(market, [("1234", t.date().isoformat(), 100.0, 1.0) for t in (a, b)])
    receipts = []
    with closing(sqlite3.connect(market)) as conn, conn:
        conn.executemany(
            "INSERT INTO jquants_market_calendar(day,holiday_division) VALUES (?,?)",
            [(t.date().isoformat(), 1) for t in (a, b)],
        )
        for i, at in enumerate(stamps):
            html = monex_html("1234", value=f"{100 + i}円") + monex_eps_section().replace(
                "-3.5円", f"{10 + i}円"
            )
            r = response(
                "monex",
                "1234",
                html.encode(),
                url=monex.public_url("1234"),
                received_at_utc=at.astimezone(UTC),
            )
            receipts.append(r)
    save_observations(market, [decode_attempt((receipt,)) for receipt in receipts])
    mirror, fixed = seed_native_receipts(market, receipts, created_at=upper.astimezone(UTC))
    financial = fixed_empty_financial_input(tmp_path / "financial-native", as_of)
    with (
        sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "lake") as snapshot,
        closing(connect_read_only(snapshot.path)) as connection,
    ):
        connection.execute("BEGIN")
        with open_fixed_receipt_reader(connection, mirror=mirror, bucket=None) as reader:
            assert reader is not None
            reads = mocker.spy(reader, "iter_read")

            def build():
                return read_and_generate_models(
                    generation_id="fixed-overnight",
                    current_master=pinned_jp_listing(
                        as_of=as_of, tickers=("1234",), received_at=a - timedelta(hours=1)
                    ),
                    financial_input=financial,
                    market_snapshot=replace(snapshot, sealed_at=seal_clock),
                    market_release=InputRelease(
                        release_id=fixed.release_id, manifest_sha256=fixed.manifest_sha256
                    ),
                    economic_input=None,
                    as_of=as_of,
                    evaluation_time=evaluation,
                    ttm_rules=DEFAULT_TTM_RULES,
                    tickers=("1234",),
                    selected_receipts=reader,
                )

            store = ModelGenerationStore(runs)
            assert store.publish_stream(build()).created
            assert not store.publish_stream(
                build()
            ).created  # same frozen input and clock, exact replay
    assert [call.args[0] for call in reads.call_args_list] == [(receipts[latest].receipt_id,)] * 2
    market.rename(
        tmp_path / "unused.sqlite"
    )  # normal Research consumes runs, never the live source
    observation = _evidence(capsys, runs, "fixed-overnight", "--model", "external_assessment")[
        "observation"
    ]
    model = ExternalAssessment.model_validate(observation["payload"])
    assert (
        observation["calculation_revision"] == model.method_version == MONEX_DAY_PAIR_METHOD_VERSION
    )
    assert model.cutoff == model.evaluated_at == evaluation
    pair = model.model_valuations[0].inputs
    assert (pair.latest.fetched_at_utc, pair.previous.fetched_at_utc) == (
        stamps[latest],
        stamps[prior],
    )
    assert (pair.latest.consensus_target, pair.previous.consensus_target) == (
        100 + latest,
        100 + prior,
    )
    assert {r.fetched_at_utc for group in model.origin_groups for r in group.references} == {
        stamps[latest]
    }
    assert model.monex_fiscal_eps.receipt_id == receipts[latest].receipt_id
    assert model.monex_fiscal_eps.received_at_utc == stamps[latest]
    assert model.monex_fiscal_eps.reference_eps.current_fy.eps_jpy_per_share == 10 + latest

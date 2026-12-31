"""6877 selected Source Type5 completion, not a current treasury balance."""

import json
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from tests.helpers.edinet_csv_zip import csv_archive
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.edinet.archive_native import (
    ArchiveMetadata,
    FixedEdinetArchives,
)
from baibai_engine.machine_analysis.generation.edinet_inputs import (
    bind_completed_edinet_capital_action,
)
from baibai_engine.machine_analysis.models.company_financials.earnings import earnings_price
from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
    build_financial_snapshot,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    EdinetCompletedTreasuryDisposalAction,
    combine_completed_capital_witnesses,
)
from baibai_engine.machine_analysis.observations.financials.edinet_decode import (
    decode_ordinary_share_basis,
    encode_ordinary_share_basis,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
    read_csv_zip_rows,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    EDINET_METRIC_REVISION,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
    _metric_record_payload,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.share_basis import (
    completed_post_period_treasury_disposal_basis,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    read_edinet_metric_baseline,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.write import (
    store_edinet_metrics,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EDINET_CB_DISPOSAL_ELEMENT,
    EdinetCompletedPostPeriodTreasuryDisposal,
)
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    normalize_financial_summary,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar

FIXTURES = Path(__file__).parents[4] / "fixtures" / "edinet"
SOURCE = FIXTURES / "S100ZOUH.tsv"
RECEIVED = datetime.fromisoformat("2026-12-21T18:16:16.402311Z")
START = date(2025, 10, 1)
END = date(2026, 9, 30)
AS_OF = date(2026, 12, 31)
SUBMITTED = "2026-12-21 09:00"
TICKER, DOC = "6877", "S100ZOUH"


def content(text=None):
    # Exact retained source excerpts, rewrapped for tests with their own digest.
    return csv_archive(SOURCE.read_text() if text is None else text, encoding="utf-16-le")


def parse(text=None, **overrides):
    args = dict(
        ticker=TICKER,
        doc_id=DOC,
        doc_type_code="120",
        content=content(text),
        period_start=START,
        period_end=END,
        submit_datetime=SUBMITTED,
        archive_received_at_utc=RECEIVED,
    )
    return parse_csv_zip_metric_record(**(args | overrides))


def extract(rows, **overrides):
    args = dict(
        ticker=TICKER,
        content=b"source-derived-subset-fixture",
        doc_type="120",
        period_start=START,
        period_end=END,
        submit_datetime=SUBMITTED,
        archive_received_at_utc=RECEIVED,
    )
    return completed_post_period_treasury_disposal_basis(rows, **(args | overrides))


def archives(witness, **overrides):
    metadata = dict(
        doc_id=DOC,
        source_type=5,
        stored_on=RECEIVED.date(),
        received_at_utc=RECEIVED,
        sha256=witness.archive_sha256,
        size=100,
    )
    return FixedEdinetArchives(
        MemoryR2Store(),
        {
            "format": "edinet-archive-native-v1",
            "archives": [ArchiveMetadata(**(metadata | overrides)).model_dump(mode="json")],
            "acquisition_scope": {"since": None, "doc_ids": [], "legacy_origins": []},
        },
    )


def test_native_disposal_evidence_binds_its_containing_source_and_storage(tmp_path):
    body = content()
    record = parse(content=body)
    witness = record.reported_ordinary_share_basis
    assert isinstance(witness, EdinetCompletedPostPeriodTreasuryDisposal)
    assert (witness.period_end, witness.delivered_on, witness.filed_on) == (
        END,
        date(2026, 12, 9),
        date(2026, 12, 21),
    )
    assert (witness.period_end_ordinary_shares, witness.filing_date_ordinary_shares) == (
        20_869_380,
        20_869_380,
    )
    assert (
        witness.period_end_treasury_shares,
        witness.reported_subsequent_treasury_shares,
        witness.ordinary_shares_delivered,
        witness.cash_consideration_yen,
        witness.reported_disposal_amount_yen,
        witness.treasury_acquisitions_excluded_from,
    ) == (6_455_393, 5_594_245, 861_148, 7_500_000_000, 3_395_000_000, date(2026, 12, 1))
    assert (witness.archive_sha256, witness.archive_received_at_utc) == (
        sha256(body).hexdigest(),
        RECEIVED,
    )
    assert decode_ordinary_share_basis(encode_ordinary_share_basis(witness)) == witness
    path = tmp_path / "market.sqlite"
    payload = _metric_record_payload(
        record, extractor_revision=EDINET_METRIC_REVISION, source_document_revision="a" * 64
    )
    store_edinet_metrics(path, AS_OF, [payload])
    saved = read_edinet_metric_baseline(path, AS_OF).rows[TICKER].record
    assert saved == record
    source = archives(witness)
    assert (
        bind_completed_edinet_capital_action(saved, source, RECEIVED - timedelta(microseconds=1))
        is None
    )
    action = bind_completed_edinet_capital_action(saved, source, RECEIVED)
    assert isinstance(action, EdinetCompletedTreasuryDisposalAction)
    assert action.disposal == witness
    assert action.effective_date == witness.delivered_on
    assert combine_completed_capital_witnesses((), action) == (action,)
    assert bind_completed_edinet_capital_action(saved, None, RECEIVED) is None
    with pytest.raises(ValueError, match="differs from its fixed type=5 source"):
        bind_completed_edinet_capital_action(saved, archives(witness, sha256="c" * 64), RECEIVED)
    with pytest.raises(ValueError, match="outside the selected statement"):
        store_edinet_metrics(path, AS_OF, [{**payload, "source_period_end": "2026-09-29"}])
    assert read_edinet_metric_baseline(path, AS_OF).rows[TICKER].record == saved


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("同日付で消却した", "同日付で消却する予定"),
        ("自己株式を充当）を交付した", "新たに発行）を交付した"),
        ("普通株式861,148株", "普通株式861,149株"),
        ("金銭7,500百万円", "金銭0百万円"),
        ("対価の一部として自己株式を交付した", "対価の一部として自己株式を交付する予定"),
        (
            "12月１日から有価証券報告書提出日までに取得した株式数は含めておりません",
            "取得した株式数を含みます",
        ),
        ("5,594,245", "5,594,246"),
        ("普通株式20,869,38020,869,380", "普通株式20,869,38020,869,381"),
        ("本新株予約権付社債の残高はない", "本新株予約権付社債の残高がある"),
    ],
)
def test_plan_other_legal_action_or_inconsistent_report_is_not_disposal(old, new):
    text = SOURCE.read_text()
    assert old in text
    assert parse(text.replace(old, new)).reported_ordinary_share_basis is None


def test_wrong_identity_or_receipt_and_conflicting_exact_rows_remain_unresolved():
    rows = read_csv_zip_rows(content())
    assert extract(rows) is not None
    assert extract(rows, ticker="6878") is None
    assert extract(rows, doc_type="160") is None
    assert extract(rows, archive_received_at_utc=None) is None
    assert extract(rows, archive_received_at_utc=RECEIVED - timedelta(days=1)) is None
    row = next(row for row in rows if row["要素ID"] == EDINET_CB_DISPOSAL_ELEMENT)
    assert extract([*rows, {**row, "値": row["値"].replace("7,500", "7,501")}]) is None


def test_treasury_disposal_unknown_denominator_preserves_dated_financials_and_later_pair():
    record = parse()
    action = bind_completed_edinet_capital_action(
        record, archives(record.reported_ordinary_share_basis), RECEIVED
    )
    assert action is not None
    old_row = normalize_financial_summary(json.loads((FIXTURES / "S100ZOUH-jq.json").read_text()))
    assert old_row is not None
    price = PriceBar(date(2026, 12, 30), 6440, None)

    def calculated(rows, actions=(), as_of=AS_OF):
        e = earnings_price(
            rows,
            adjusted_price=price,
            adjustment_events=(),
            as_of=as_of,
            ttm_rules=DEFAULT_TTM_RULES,
            capital_actions=actions,
            edinet=record,
        )
        f = build_financial_snapshot(
            6440,
            rows,
            record,
            DEFAULT_TTM_RULES,
            adjustment_events=(),
            asof_date=as_of,
            capital_actions=actions,
        )
        return e, f

    old, before = calculated([old_row])
    new, after = calculated([old_row], (action,))
    assert old.shares_ex_treasury == before.shares_ex_treasury == 14_413_987
    assert old.market_cap_yen == before.market_cap == 92_826_076_280
    assert (
        new.shares_ex_treasury
        is new.market_cap_yen
        is after.shares_ex_treasury
        is after.pbr
        is None
    )
    assert (
        new.unavailable_reason
        == after.capital_basis_failure_reason
        == "indeterminate_treasury_after_capital_action"
    )
    assert new.price_yen == old.price_yen == 6440
    assert new.profit_ttm_yen == old.profit_ttm_yen == 8_806_000_000
    assert after.book_equity == before.book_equity
    assert after.forecast_profit_yen == before.forecast_profit_yen
    assert after.dps_forecast_annual == before.dps_forecast_annual
    assert after.earnings_forecast_source["reported_eps_yen"] == "655.61"
    assert (
        after.earnings_forecast_source["eps_price_basis"]
        == "post_treasury_disposal_basis_unconfirmed"
    )
    # A synthetic, later fully observed capital pair is sufficient to restore
    # today's denominator; the prior actual source did not supply this pair.
    later = JQuantsFinancialSummary(
        ticker=TICKER,
        disclosed_at=date(2027, 2, 10),
        disclosed_time="15:30:00",
        disclosure_number="20270210500001",
        document_type="1QFinancialStatements_Consolidated_JP",
        fiscal_period="1Q",
        fiscal_year_end=date(2027, 9, 30),
        period_start=date(2026, 10, 1),
        period_end=date(2026, 12, 31),
        shares_outstanding=20_869_380,
        treasury_shares=5_595_000,
    )
    e, f = calculated([old_row, later], (action,), date(2027, 2, 11))
    assert e.shares_ex_treasury == f.shares_ex_treasury == 20_869_380 - 5_595_000
    assert f.market_cap == 6440 * (20_869_380 - 5_595_000)

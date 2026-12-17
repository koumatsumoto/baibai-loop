"""Synthetic US research, independent review and actual file round-trip."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from tests.helpers.us_research_admission import (
    run_with_synthetic_current as main,
)
from tools.experiments.us_research_report import build_parser

from baibai_engine.investment_judgment.us_research import (
    ReportDraft,
    ReportReview,
    ReviewedReport,
    draft_digest,
    render,
)


def _draft(*, ticker="GOOGL"):
    draft = {
        "kind": "us_stock_analytical_report",
        "report_id": "us-report-synthetic-01",
        "author_identity": "synthetic author",
        "venue": "XNAS",
        "ticker": ticker,
        "cik": "0001652044",
        "share_class": "Class A common",
        "currency": "USD",
        "cutoff_at": "2026-11-28T14:00:00Z",
        "prepared_at": "2026-11-28T15:00:00Z",
        "expected_session_et": "2026-11-27",
        "session_close_at": "2026-11-27T13:00:00-05:00",
        "calendar_source_url": "https://www.nasdaq.com/synthetic-calendar",
        "iex_band": {
            "feed": "alpaca_iex",
            "basis": "split_adjusted_closes",
            "manifest_sha256": "1" * 64,
            "received_at": "2026-11-28T06:00:00Z",
            "first_session_et": "2026-11-01",
            "last_session_et": "2026-11-27",
            "observations": 20,
            "low_usd": "110",
            "high_usd": "124",
            "last_usd": "119",
        },
        "official_close": {
            "basis": "regular_session_unadjusted",
            "session_et": "2026-11-27",
            "price_usd": "120",
            "source_url": "https://www.nasdaq.com/synthetic-close",
            "observed_at": "2026-11-27T18:05:00Z",
        },
        "financial_evidence": [
            {
                "source_url": "https://www.sec.gov/synthetic-filing",
                "period_end": "2026-09-30",
                "observed_at": "2026-11-26T14:00:00Z",
                "fact_and_scope": "合成の四半期財務。営業利益率の定義を固定。",
            }
        ],
        "thesis": "合成の収益継続仮説。",
        "strongest_countercase": "合成のコスト増で利益と評価倍率が低下する場合。",
        "comparison": {
            "horizon_et": "2027-11-27",
            "cash_basis": "same_usd_no_interest_tax_or_fees",
            "base": {
                "terminal_value_usd_per_share": "136",
                "eligible_distributions_usd_per_share": "1",
                "assumptions": ["合成の正常利益と倍率。権利取得後の分配だけ。"],
            },
            "downside": {
                "terminal_value_usd_per_share": "90",
                "eligible_distributions_usd_per_share": "1",
                "assumptions": ["合成のマージン低下と倍率縮小。"],
            },
        },
        "unresolved": [],
    }
    if ticker == "AAPL":
        draft.update(cik="0000320193", share_class="common")
    elif ticker == "GOOG":
        draft["share_class"] = "Class C common"
    elif ticker == "BRK.B":
        draft.update(
            venue="XNYS",
            cik="0001067983",
            share_class="Class B common",
            calendar_source_url="https://www.nyse.com/synthetic-calendar",
        )
        draft["official_close"]["source_url"] = "https://www.nyse.com/synthetic-close"
    return draft


def _write(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _prepare(tmp_path, capsys, payload, *, proof=()):
    draft = _write(tmp_path / "draft.json", payload)
    assert main(["draft-digest", draft, *proof]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    binding = json.loads(output.out)
    review = {
        **binding,
        "reviewer_identity": "synthetic-reviewer",
        "reviewed_at": "2026-11-28T16:00:00Z",
        "conclusion": "pass",
        "notes": "価格・不確実性・現金の各算術を別に確認。",
    }
    return draft, review


@pytest.mark.parametrize("has_close", [True, False])
@pytest.mark.parametrize("ticker", ["AAPL", "GOOG", "GOOGL", "BRK.B", "AB12.CD3"])
def test_reviewed_report_round_trips_without_substitution_or_overwrite(
    tmp_path, capsys, has_close, ticker
):
    payload = _draft(ticker=ticker)
    if not has_close:
        payload.update(official_close=None, comparison=None, unresolved=["取引所終値未確認。"])
    draft, review = _prepare(tmp_path, capsys, payload)
    review_path = _write(tmp_path / "review.json", review)
    saved = tmp_path / "reviewed.json"
    assert main(["save", draft, review_path, "--output", str(saved)]) == 0
    before = saved.read_bytes()
    assert main(["render", str(saved)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    shown = captured.out
    assert review["report_id"] in shown
    assert review["draft_sha256"] in shown
    assert shown.startswith(f"# {ticker} ")
    assert json.loads(before)["draft"]["ticker"] == ticker
    assert json.loads(before)["draft"]["comparison"] == payload["comparison"]
    assert "正式提案未発行" in shown
    assert "USD 110 ～ 124 / 株、末尾 USD 119 / 株" in shown
    assert "2026-11-27T13:00:00-05:00" in shown
    if has_close:
        assert "上場取引所の無調整終値: USD 120" in shown
        assert "現金との差 USD +17" in shown
        assert "現金との差 USD -29" in shown
    else:
        assert "IEXで代用していません" in shown
        assert "判断保留" in shown
        assert "現金との差 USD" not in shown
    rendered = tmp_path / "report.md"
    rendered.write_bytes(shown.encode())
    assert json.loads(before)["rendered_sha256"] == sha256(rendered.read_bytes()).hexdigest()
    assert main(["check-render", str(saved), str(rendered)]) == 0
    assert capsys.readouterr().out == "PASS exact private analytical report render\n"
    assert main(["save", draft, review_path, "--output", str(saved)]) == 2
    assert saved.read_bytes() == before
    rendered.write_bytes(rendered.read_bytes() + b"\nDifferent prose, same header\n")
    assert main(["check-render", str(saved), str(rendered)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.endswith("FAIL rendered file\n")
    assert saved.read_bytes() == before


@pytest.mark.parametrize("priced_downside", [False, True])
def test_upside_uses_total_proceeds_without_forcing_downside(tmp_path, capsys, priced_downside):
    payload = _draft()
    disclosure = "合成の売却計画。成立すれば普通株一株に4ドルを特別分配する予定。"
    payload["financial_evidence"].append(
        {
            **payload["financial_evidence"][0],
            "source_url": "https://www.sec.gov/synthetic-disposal",
            "fact_and_scope": disclosure,
        }
    )
    cases = payload["comparison"]
    cases["base"]["terminal_value_usd_per_share"] = "118"
    premise = "売却成立で終価から持分1ドルを除き、期内に特別分配を受け取る。"
    cases["upside"] = {
        "terminal_value_usd_per_share": "117",
        "eligible_distributions_usd_per_share": "5",
        "assumptions": [premise],
    }
    if not priced_downside:
        del cases["downside"]
        payload["unresolved"] = ["コスト増の規模は次の決算で確認する。"]
    draft, review = _prepare(tmp_path, capsys, payload)
    saved = tmp_path / "reviewed.json"
    review_path = _write(tmp_path / "review.json", review)
    assert main(["save", draft, review_path, "--output", str(saved)]) == 0
    assert main(["render", str(saved)]) == 0
    shown = capsys.readouterr().out
    assert disclosure in shown
    assert premise in shown
    assert payload["strongest_countercase"] in shown
    assert "現金との差 USD -1" in shown
    assert "上振れ: 終価 USD 117、取得権のある分配 USD 5、現金との差 USD +2" in shown
    assert ("下振れ:" in shown) is priced_downside

    cases["upside"]["eligible_distributions_usd_per_share"] = "1"
    with pytest.raises(ValidationError, match="coherent scenarios"):
        ReportDraft.model_validate(payload)


@pytest.mark.parametrize("command", ["draft-digest", "save"])
def test_peer_comparison_guidance_is_reachable_from_us_author_and_review_entry_points(
    command, capsys
):
    with pytest.raises(SystemExit) as done:
        build_parser().parse_args([command, "--help"])
    assert done.value.code == 0
    ref = "docs/reference/stock-assessment.md"
    help_text = capsys.readouterr().out
    assert f"{ref}#peer-valuation" in help_text
    assert "--daily-close-proof BATCH_CAPTURE_JSON" in help_text
    assert "batch-*/capture.json" in help_text
    assert "result.json" in help_text
    assert "calendar.json" in help_text
    assert '<a id="peer-valuation"></a>' in Path(ref).read_text(encoding="utf-8")


def test_review_binds_peer_rank_reversal_without_replacing_usd_cash_comparison(tmp_path, capsys):
    payload = _draft()
    # Synthetic 120 / 10 = 12x for the subject. Peer at 84 can rank on either side.
    payload["financial_evidence"][0]["fact_and_scope"] = (
        "合成の当社Q3資料。FY2026普通株の希薄化後EPS予想10ドル、売却益はゼロ。"
    )
    payload["financial_evidence"].extend(
        [
            {
                "source_url": "https://www.sec.gov/synthetic-peer-q3",
                "period_end": "2026-09-30",
                "observed_at": "2026-11-26T14:00:00Z",
                "fact_and_scope": "合成の比較先Q3資料。FY2026普通株の希薄化後EPS予想12ドル、うち税引後売却益6ドル。",
            },
            {
                "source_url": "https://www.nasdaq.com/synthetic-peer-close",
                "period_end": payload["expected_session_et"],
                "observed_at": "2026-11-27T18:05:00Z",
                "fact_and_scope": "合成の比較先も同じ立会日。無調整終値84ドル。",
            },
        ]
    )
    payload["thesis"] = "会社予想で当社12倍、比較先7倍。売却益を除くと比較先14倍で順位が逆転。"
    payload["strongest_countercase"] = "比較先の継続EPSが7ドルを超えれば当社より低倍率になる。"
    draft, review = _prepare(tmp_path, capsys, payload)
    review_path = _write(tmp_path / "review.json", review)
    saved = tmp_path / "reviewed.json"
    assert main(["save", draft, review_path, "--output", str(saved)]) == 0
    assert main(["render", str(saved)]) == 0
    shown = capsys.readouterr().out
    assert payload["financial_evidence"][1]["source_url"] in shown
    assert payload["thesis"] in shown
    assert payload["strongest_countercase"] in shown
    assert "現金との差 USD +17" in shown

    payload["financial_evidence"][1]["fact_and_scope"] += " 売却益は訂正された。"
    changed = _write(tmp_path / "changed.json", payload)
    replacement = tmp_path / "unreviewed.json"
    assert main(["save", changed, review_path, "--output", str(replacement)]) == 2
    assert not replacement.exists()


@pytest.mark.parametrize(
    ("ticker", "path", "admitted"),
    [
        ("GOOGL", "/market-activity/stocks/GOOGL/historical-nocp", True),
        ("GOOG", "/market-activity/stocks/goog/historical-nocp", True),
        (
            "GOOGL",
            "/%6darket-activity/stocks/GOO%47L/historical-%6eocp/?from=2026-11-27#quote",
            True,
        ),
        ("GOOGL", "/market-activity/stocks/goog/historical-nocp?symbol=GOOGL", False),
        ("GOOG", "/market-activity/stocks/googl/historical-nocp", False),
        ("GOOGL", "/market-activity/stocks/g%6F%6fg/historical-nocp", False),
        ("GOOGL", "/market-activity/stocks/goo%2Fgl/historical-nocp", False),
        ("GOOGL", "/market-activity/stocks/goog/historical", False),
        ("GOOGL", "/market-activity/stocks/goo%2Fgl/historical", False),
        ("GOOGL", "/market-activity/stocks/goog", False),
        ("GOOG", "/market-activity/stocks/googl/historical?symbol=GOOG", False),
        ("NVDA", "/market-activity/stocks/aapl/", False),
        ("AAPL", "/market-activity/stocks/Nv%44a/historical", False),
        # No contradicted ticker is not proof of an official price.
        ("GOOGL", "/market-activity/stocks/googl/historical", True),
        ("GOOGL", "/market-activity/stocks/googl", True),
        ("GOOGL", "/market-activity/stocks/screener", True),
        ("GOOGL", "/market-activity/quotes/historical-nocp", True),
        ("GOOGL", "/market-activity/stocks/goog/dividend-history", True),
    ],
)
def test_known_direct_nasdaq_stock_link_must_not_contradict_the_report_symbol(
    tmp_path, capsys, ticker, path, admitted
):
    payload = _draft(ticker=ticker)
    payload["official_close"]["source_url"] = f"https://www.nasdaq.com{path}"
    code = main(["draft-digest", _write(tmp_path / "draft.json", payload)])
    captured = capsys.readouterr()
    if admitted:
        assert code == 0
        assert captured.err == ""
        assert json.loads(captured.out)["report_id"] == payload["report_id"]
    else:
        assert code == 2
        assert (captured.out, captured.err) == ("", "FAIL draft\n")


@pytest.mark.parametrize("suffix", ["/historical-nocp", "/historical", ""])
def test_direct_nasdaq_symbol_check_leaves_an_existing_saved_report_readable(
    tmp_path, capsys, suffix
):
    payload = _draft(ticker="GOOGL")
    payload["official_close"]["source_url"] = (
        f"https://www.nasdaq.com/market-activity/stocks/goog{suffix}"
    )
    draft = ReportDraft.model_validate(payload)
    review = ReportReview.model_validate(
        {
            "report_id": draft.report_id,
            "draft_sha256": draft_digest(draft),
            "reviewer_identity": "synthetic reviewer",
            "reviewed_at": "2026-11-28T16:00:00Z",
            "conclusion": "pass",
            "notes": "synthetic prior save",
        }
    )
    rendered = render(draft, review)
    saved = ReviewedReport(draft=draft, review=review, rendered_sha256=sha256(rendered).hexdigest())
    saved_path = _write(tmp_path / "saved.json", saved.model_dump(mode="json"))
    rendered_path = tmp_path / "rendered.md"
    rendered_path.write_bytes(rendered)
    assert main(["check-render", saved_path, str(rendered_path)]) == 0
    assert capsys.readouterr().out == "PASS exact private analytical report render\n"

    new_path = tmp_path / "new.json"
    draft_path = _write(tmp_path / "draft.json", payload)
    review_path = _write(tmp_path / "review.json", review.model_dump(mode="json"))
    assert main(["save", draft_path, review_path, "--output", str(new_path)]) == 2
    assert capsys.readouterr().err == "FAIL review/save\n"
    assert not new_path.exists()


@pytest.mark.parametrize(
    "ticker",
    ["A.", "A..B", "A.B.C", ".ABC", "BRK-B", "BRK/B", "BRK.B ", "brk.b", "ＡAPL", "ABC12.CD3"],
)
def test_invalid_ticker_is_rejected_by_owner_and_cli(tmp_path, capsys, ticker):
    payload = _draft(ticker=ticker)
    with pytest.raises(ValidationError) as caught:
        ReportDraft.model_validate(payload)
    assert [error["loc"] for error in caught.value.errors()] == [("ticker",)]

    assert main(["draft-digest", _write(tmp_path / "invalid.json", payload)]) == 2
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "FAIL draft\n")


@pytest.mark.parametrize(
    ("fields", "value"),
    [
        (("currency",), "JPY"),
        (("cik",), "0000000000"),
        (("cik",), "1652044"),
        (("cik",), "00000000001"),
        (("cik",), "000000０００１"),
        (("buy_quantity",), 100),
        (("official_close", "basis"), "split_adjusted_closes"),
        (("official_close", "price_usd"), 0),
        (("official_close", "source_url"), "https://nasdaq.com.example/private-token"),
        (("official_close", "source_url"), "https://www.nasdaq.com@example.test/nocp"),
        (("official_close", "source_url"), "https://viewer@www.nasdaq.com/synthetic-close"),
        (
            ("official_close", "source_url"),
            "https://example.test/nocp?source=https://www.nasdaq.com/synthetic-close",
        ),
        (("official_close", "source_url"), "https://data.alpaca.markets/private-token"),
        (("official_close", "observed_at"), "2026-11-27T17:59:59Z"),
        (("official_close", "session_et"), "2026-11-26"),
        (("official_close",), None),
        (("iex_band", "received_at"), "2026-11-27T23:50:00Z"),
        (("iex_band", "last_session_et"), "2026-11-25"),
        (("iex_band", "last_usd"), "125"),
        (("session_close_at",), "2026-11-28T16:00:00-05:00"),
        (("calendar_source_url",), "https://data.alpaca.markets/private-token"),
        (("calendar_source_url",), "https://paper-api.alpaca.markets/v2/assets"),
        (("calendar_source_url",), "https://paper-api.alpaca.markets/v2/calendar?date=2026-11-27"),
        (("calendar_source_url",), "http://paper-api.alpaca.markets/v2/calendar"),
        (("prepared_at",), "2026-11-28T13:59:59Z"),
        (("comparison", "horizon_et"), "2026-11-28"),
        (("comparison", "downside", "terminal_value_usd_per_share"), "150"),
        (("comparison", "base", "assumptions"), []),
        (("comparison",), None),
    ],
)
def test_invalid_draft_never_produces_a_review_binding(tmp_path, capsys, fields, value):
    draft = _draft()
    owner = draft
    for key in fields[:-1]:
        owner = owner[key]
    owner[fields[-1]] = value
    assert main(["draft-digest", _write(tmp_path / "invalid.json", draft)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "FAIL draft\n"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("report_id", "us-report-another-issuer"),
        ("draft_sha256", "0" * 64),
        ("reviewer_identity", "  SYNTHETIC AUTHOR  "),
        ("reviewer_identity", "  SYNTHETIC\t  AUTHOR  "),
        ("reviewed_at", "2026-11-28T14:59:59Z"),
        ("conclusion", "changes_requested"),
    ],
)
def test_unbound_or_nonindependent_review_cannot_be_saved(tmp_path, capsys, field, value):
    draft, review = _prepare(tmp_path, capsys, _draft())
    review[field] = value
    out = tmp_path / "not-created.json"
    assert (
        main(["save", draft, _write(tmp_path / "review.json", review), "--output", str(out)]) == 2
    )
    assert not out.exists()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "FAIL review/save\n"


def test_changed_saved_draft_with_same_id_and_a_duplicate_json_key_are_rejected(tmp_path, capsys):
    draft, review = _prepare(tmp_path, capsys, _draft())
    saved = tmp_path / "reviewed.json"
    assert (
        main(["save", draft, _write(tmp_path / "review.json", review), "--output", str(saved)]) == 0
    )
    altered = json.loads(saved.read_bytes())
    altered["draft"]["thesis"] = "This is not the reviewed draft."
    a = _write(tmp_path / "tampered.json", altered)
    assert main(["render", a]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "FAIL saved report\n"

    raw = Path(draft).read_text(encoding="utf-8")
    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text('{"currency": "JPY", ' + raw[1:], encoding="utf-8")
    assert main(["draft-digest", str(duplicate)]) == 2
    captured = capsys.readouterr()
    assert captured.err == "FAIL draft\n"
    assert captured.out == ""


@pytest.mark.parametrize(
    ("precision", "principal", "distribution", "downside", "expected_downside"),
    [
        (5, "120.50", "0.0001", "120.49", "-0.0099"),
        (28, "9999999999999999", "1E-16", "9999999999999998", "-0.9999999999999999"),
    ],
)
def test_cash_comparison_keeps_exact_admitted_usd_delta_and_rejects_reversed_cases(
    tmp_path, capsys, precision, principal, distribution, downside, expected_downside
):
    raw = _draft()
    raw["official_close"]["price_usd"] = principal
    comparison = raw["comparison"]
    comparison["base"].update(
        terminal_value_usd_per_share=principal,
        eligible_distributions_usd_per_share=distribution,
    )
    comparison["downside"].update(
        terminal_value_usd_per_share=downside,
        eligible_distributions_usd_per_share=distribution,
    )
    with localcontext(prec=precision):
        draft_path, report_review = _prepare(tmp_path, capsys, raw)
        report_review_path = _write(tmp_path / "report-review.json", report_review)
        saved = tmp_path / "reviewed.json"
        assert main(["save", draft_path, report_review_path, "--output", str(saved)]) == 0
        assert main(["render", str(saved)]) == 0
        shown = capsys.readouterr().out
        assert f"現金との差 USD {Decimal(distribution):+f}" in shown
        assert f"現金との差 USD {Decimal(expected_downside):+f}" in shown

        # A genuinely higher downside must not become equal after a rounded addition.
        comparison["base"]["eligible_distributions_usd_per_share"] = "0"
        comparison["downside"]["terminal_value_usd_per_share"] = principal
        with pytest.raises(ValidationError, match="coherent scenarios"):
            ReportDraft.model_validate(raw)


@pytest.mark.parametrize(
    ("precision", "value", "admitted"),
    [
        (2, "9999999999999999.0000", True),
        (5, "0.0000000000000001000", True),
        (28, "999999999999999.1234", False),
        (2, "999999999999999.1234", False),
        (28, "0.10000000000000000000000000000000000000001", False),
        (2, "0.001234567890123456789012345", False),
        (28, "1E-17", False),
        (28, "1E+16", False),
    ],
)
def test_cash_comparison_digit_bound_is_exact_and_preserves_valid_input(precision, value, admitted):
    raw = _draft()
    raw["comparison"]["base"]["eligible_distributions_usd_per_share"] = value
    with localcontext(prec=precision):
        if admitted:
            report = ReportDraft.model_validate(raw).model_dump(mode="json")
            assert report["comparison"]["base"]["eligible_distributions_usd_per_share"] == str(
                Decimal(value)
            )
        else:
            with pytest.raises(ValidationError, match="16 digits"):
                ReportDraft.model_validate(raw)


@pytest.mark.parametrize(
    ("owner", "clock"),
    [
        ("iex_band", "received_at"),
        ("official_close", "observed_at"),
        ("financial_evidence", "observed_at"),
    ],
)
def test_report_evidence_does_not_round_receipts_into_cutoff(tmp_path, capsys, owner, clock):
    payload = _draft()
    source = payload[owner][0] if owner == "financial_evidence" else payload[owner]
    path = tmp_path / "draft.json"

    # The ordinary CLI receives the original text, before Pydantic can truncate it.
    source[clock] = "2026-11-28T09:00:00.000000001-05:00"
    assert main(["draft-digest", _write(path, payload)]) == 2
    assert capsys.readouterr().out == ""
    source[clock] = "2026-11-28T09:00:00.000000000-05:00"
    assert main(["draft-digest", _write(path, payload)]) == 0
    assert json.loads(capsys.readouterr().out)["report_id"] == payload["report_id"]


def test_report_uses_instants_across_both_occurrences_of_a_new_york_hour():
    payload = _draft()
    ny = ZoneInfo("America/New_York")
    cutoff = datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=0)
    payload.update(
        cutoff_at=cutoff,
        expected_session_et="2026-10-30",
        session_close_at="2026-10-30T16:00:00-04:00",
        iex_band=None,
        official_close=None,
        comparison=None,
        unresolved=["合成。価格・比較は未確認。"],
    )
    fact = payload["financial_evidence"][0]
    # 01:29 EST is 59 minutes *after* 01:30 EDT.
    fact["observed_at"] = cutoff.replace(minute=29, fold=1)
    with pytest.raises(ValidationError, match="financial evidence is unavailable at cutoff"):
        ReportDraft.model_validate(payload)
    fact["observed_at"] = cutoff
    draft = ReportDraft.model_validate(payload)
    assert draft.model_dump(mode="json")["cutoff_at"] == "2026-11-01T01:30:00-04:00"
    assert ReportDraft.model_validate_json(draft.model_dump_json()) == draft


def test_financial_evidence_accepts_the_first_representable_exchange_local_instant():
    payload = _draft()
    first_et = datetime.min.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
    fact = payload["financial_evidence"][0]
    fact.update(period_end="0001-01-01", observed_at=first_et.isoformat())
    assert ReportDraft.model_validate(payload).financial_evidence[0].observed_at == first_et
    fact["observed_at"] = (first_et - timedelta(microseconds=1)).isoformat()
    with pytest.raises(ValidationError, match="representable New York date"):
        ReportDraft.model_validate(payload)

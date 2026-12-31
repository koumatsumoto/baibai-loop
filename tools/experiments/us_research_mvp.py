"""固定した米国株の一次資料を照合し、調査候補と不足した根拠を示す。"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from datetime import date, datetime
from math import isfinite
from pathlib import Path
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from httpx2 import ByteStream, MockTransport, Request, Response

from baibai_engine.data_collection.providers.alpaca import DailyBarsQuery
from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
    SecReportedTicker,
    capture_sec_edgar,
    observe_reported_ticker,
)
from baibai_engine.data_collection.receipts.fixed_us import (
    FixedBodyLoader,
    FixedReceiptRecord,
    adjacent_body_loader,
    complete_single_hop,
    fixed_content_headers,
    read_fixed_alpaca_capture,
    read_fixed_iso_day,
    read_fixed_receipt_clock,
    read_fixed_response,
)
from baibai_engine.machine_analysis.models.company_financials.reported_comparisons import (
    sec_reported_change,
)
from baibai_engine.machine_analysis.models.technical_analysis.calculations import (
    simple_moving_average,
)
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SEC_RAW_ONLY_CASH_METRICS,
    SecCompanyFactsCapture,
    SecFilingWitness,
    SecIssuerUsdObservation,
    SecPublicFilingObservation,
    SecReportedDuration,
    SecRevenueAmbiguity,
    observe_sec_revenue,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    observe_sec_issuer_financials,
)
from baibai_engine.machine_analysis.observations.financials.sec_periodic_input import (
    SecComparisonPeriods,
    SecFilingIndexCapture,
    pin_sec_fiscal_input,
    read_sec_public_filing_index,
)
from baibai_engine.machine_analysis.observations.prices.alpaca_normalization import (
    AlpacaBarSource,
    AlpacaDailyObservation,
    normalize_alpaca_daily_bars,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.primitives.json import unique_json_object

_SCHEMA = "us-research-receipts-v1"
_NY = ZoneInfo("America/New_York")


def _recorded_sec(
    query: SecEdgarQuery, record: FixedReceiptRecord, load: FixedBodyLoader
) -> SecEdgarReceipt | Literal["transport_error"]:
    attempt_id = record["attempt_id"]
    if not isinstance(attempt_id, str):
        raise ValueError("a fixed SEC attempt ID must be a UUID string")
    body, status, received = read_fixed_response(record, load)
    headers = fixed_content_headers(record)

    def recorded_response(request: Request) -> Response:
        return Response(status, stream=ByteStream(body), headers=headers, request=request)

    return capture_sec_edgar(
        query,
        transport=MockTransport(recorded_response),
        contact_email="offline-replay@example.invalid",
        attempt_id=UUID(attempt_id),
        clock=lambda: received,
    )


def _ticker_identity(
    subject: FixedReceiptRecord, symbol: str, cik: str, load: FixedBodyLoader, cutoff: datetime
) -> SecReportedTicker | str:
    record = subject.get("submissions")
    if record is None:
        return "sec_identity:submissions_receipt_missing"
    try:
        if read_fixed_receipt_clock(record["received_at"]) > cutoff:
            return "sec_identity:not_yet_received"
        query = SecEdgarQuery("submissions", cik)
        if not complete_single_hop(record, query.url):
            return "sec_identity:submissions_response_scope_unverified"
        receipt = _recorded_sec(query, record, load)
        if isinstance(receipt, str):
            return f"sec_identity:{receipt}"
        observed = observe_reported_ticker(receipt, symbol=symbol, expected_cik=cik, cutoff=cutoff)
        return f"sec_identity:{observed}" if isinstance(observed, str) else observed
    except (KeyError, TypeError, ValueError, OSError, ArithmeticError):
        return "sec_identity:invalid_fixed_submissions"


def _alpaca(
    spec: FixedReceiptRecord, symbols: tuple[str, ...], load: FixedBodyLoader, cutoff: datetime
) -> tuple[tuple[AlpacaDailyObservation, ...], str | None]:
    capture = read_fixed_alpaca_capture(spec, symbols, load, cutoff)
    if isinstance(capture, str):
        return (), capture
    try:
        return normalize_alpaca_daily_bars(capture), None
    except (ValueError, ArithmeticError):
        return (), "alpaca_invalid_fixed_receipt"


def _filing(record: FixedReceiptRecord) -> SecFilingWitness:
    form = record["form"]
    if form not in ("10-Q", "10-Q/A", "10-K"):
        raise ValueError("requires an independently pinned supported periodic filing")
    published = record["published_at"]
    return SecFilingWitness(
        issuer_cik=record["issuer_cik"],
        accession=record["accession"],
        form=form,
        receipt_id=record["receipt_id"],
        accepted_at=read_fixed_receipt_clock(record["accepted_at"]),
        received_at=read_fixed_receipt_clock(record["received_at"]),
        published_at=None if published is None else read_fixed_receipt_clock(published),
        publication_ref=record["publication_ref"],
    )


def _public_index(
    record: FixedReceiptRecord | None,
    load: FixedBodyLoader,
    filing: SecFilingWitness,
    cutoff: datetime,
) -> SecPublicFilingObservation | None:
    if record is None or (observed_at := read_fixed_receipt_clock(record["received_at"])) > cutoff:
        return None
    return read_sec_public_filing_index(
        SecFilingIndexCapture(
            request_url=record["request_url"],
            response_url=record["response_url"],
            received_at=observed_at,
            status=record["status"],
            complete=record["complete"],
            redirected=record["redirected"],
            body_sha256=record["sha256"],
            body=load(record["file"]),
            headers=tuple(fixed_content_headers(record).multi_items()),
        ),
        filing=filing,
        cutoff=cutoff,
    )


def _sec_proof(
    filing: SecFilingWitness,
    observed: SecPublicFilingObservation | None,
    *,
    show_period_index: bool = False,
) -> str:
    proof = []
    if filing.publication_ref is not None:
        proof.append(f"独立公表証拠 `{_label(filing.publication_ref)}`")
    if observed is not None and (not proof or show_period_index):
        period = f"当期末照合: {observed.report_end}; " if show_period_index else ""
        proof.append(
            f"{period}SEC提出索引の公開確認: {observed.observed_at.isoformat()}"
            "（初回公表の証明ではない）; "
            f"`{observed.receipt_id}`; {observed.index_url}"
        )
    if not proof:
        raise ValueError("SEC observation has no publication evidence")
    return "; ".join(proof)


def _sec(
    subject: FixedReceiptRecord,
    load: FixedBodyLoader,
    cutoff: datetime,
    *,
    compare: SecComparisonPeriods | None = None,
) -> tuple[list[str], str | None]:
    source = subject.get("companyfacts")
    if source is None:
        return [], "sec_companyfacts_receipt_missing"
    evidence: list[str] = []
    try:
        if read_fixed_receipt_clock(source["received_at"]) > cutoff:
            return [], "sec_companyfacts_not_yet_received"
        query = SecEdgarQuery("companyfacts", subject["cik"])
        if not complete_single_hop(source, query.url):
            return [], "sec_companyfacts_response_scope_unverified"
        wire = _recorded_sec(query, source, load)
        if isinstance(wire, str):
            return [], "sec_transport_error"
        evidence.append(
            f"SEC CompanyFacts: {wire.state}; {wire.received_at.isoformat()}; "
            f"SHA `{wire.body_sha256}`"
        )
        if wire.state != "received":
            return evidence, f"sec_companyfacts:{wire.state}"

        filing_record = subject.get("filing")
        if filing_record is None:
            return evidence, "sec_filing_witness_missing"
        if read_fixed_receipt_clock(filing_record["received_at"]) > cutoff:
            return evidence, "sec_filing_not_yet_received"
        public_index = filing_record.get("public_index")
        if filing_record["published_at"] is None:
            evidence.append("独立した初回公表時刻は未確認。")
        form = filing_record["form"]
        if form == "10-K/A" or (
            compare is not None and (form == "10-K") != isinstance(compare, SecReportedDuration)
        ):
            return evidence, "sec_filing_form_not_covered"
        filing = _filing(filing_record)
        period = SecReportedDuration(
            read_fixed_iso_day(subject["period_start"]), read_fixed_iso_day(subject["period_end"])
        )
        is_annual = filing.form == "10-K"
        if is_annual and not period.fits_regular_fiscal_year:
            return evidence, "sec_period_outside_supported_fiscal_year"
        if not is_annual and not period.fits_regular_quarter:
            return evidence, "sec_period_outside_supported_quarter"
        capture = SecCompanyFactsCapture(
            wire.receipt_id, wire.received_at, wire.body_sha256, wire.body
        )
        observed = _public_index(public_index, load, filing, cutoff)
        if compare is not None:
            selected = pin_sec_fiscal_input(
                capture, filing, current=period, comparison=compare, public_index=observed
            )
            period_label = (
                "指定会計年度 FY（報告額。日数差は調整しない）"
                if isinstance(compare, SecReportedDuration)
                else f"指定会計四半期 `{compare[0]}`"
            )
            (observation,) = observe_sec_issuer_financials((), {query.cik: selected}, cutoff=cutoff)
            comparison = observation.periodic
            if comparison == "invalid_periodic_evidence":
                return evidence, "sec_invalid_fixed_evidence"
            if isinstance(comparison, str):
                return evidence, f"sec_{comparison}"
            proof = _sec_proof(filing, observed, show_period_index=is_annual)
            evidence.append(
                f"CIK `{query.cik}`; 提出 `{filing.accession}` ({filing.form}); "
                f"{period_label}; {proof}"
            )
            for row in comparison:
                for column, period, fact in (
                    ("current", row.current_period, row.current),
                    ("prior", row.prior_period, row.prior),
                ):
                    if isinstance(fact, SecIssuerUsdObservation):
                        value = (
                            f"USD {fact.amount:,}; `{fact.concept}`; `{', '.join(fact.fact_paths)}`"
                        )
                    else:
                        reason = fact.reason if isinstance(fact, SecRevenueAmbiguity) else fact
                        value = f"未採用: `{reason}`"
                    evidence.append(
                        f"- {row.metric} ({row.basis}, {column}) "
                        f"{period.start}〜{period.end}: {value}"
                    )
            evidence.extend(("", "### 前年同期差（同一提出・報告ベース）", ""))
            for row in comparison:
                if row.metric in SEC_RAW_ONLY_CASH_METRICS:
                    continue  # 設備等の取得・財務支払・非現金報酬は原値のみ。成長やFCFではない。
                difference, rate, reasons = sec_reported_change(row)
                values = [] if difference is None else [f"差額 USD {difference:+,}"]
                if rate is not None:
                    values.append(f"前年比 {rate:+.2%}")
                if reasons:
                    label = "未算出" if difference is None else "前年比未算出"
                    values.append(f"{label}: {', '.join(f'`{reason}`' for reason in reasons)}")
                evidence.append(f"- {row.metric} ({row.basis}): {'; '.join(values)}")
            return evidence, None
        result = observe_sec_revenue(
            capture,
            filing,
            expected_cik=subject["cik"],
            period_start=period.start,
            period_end=period.end,
            cutoff=cutoff,
            publicly_observed_by=observed,
        )
        if isinstance(result, str):
            return evidence, f"sec_{result}"
        if isinstance(result, SecRevenueAmbiguity):
            for candidate in result.candidates:
                evidence.append(
                    f"未採用のSECネイティブ概念 `{candidate.concept}`; "
                    f"原本位置 `{', '.join(candidate.fact_paths)}`"
                )
            return evidence, f"sec_revenue_concepts_unresolved:{result.reason}"
        proof = _sec_proof(result.filing, result.publicly_observed_by)
        if is_annual:
            evidence.append("通期は指定した期間。より新しい提出の有無は確認していない。")
        revenue_label = "SEC通期実績売上" if is_annual else "SEC実績売上"
        evidence += [
            (
                f"{revenue_label}: USD {result.amount:,} "
                f"({result.period_start}〜{result.period_end}, `{result.concept}`)"
            ),
            (
                f"提出 `{result.filing.accession}` ({result.filing.form}); "
                f"{proof}; 原本位置 `{', '.join(result.fact_paths)}`"
            ),
        ]
        return evidence, None
    except (KeyError, TypeError, ValueError, OSError, ArithmeticError):
        return evidence, "sec_invalid_fixed_evidence"


def _observed_prices(
    symbol: str,
    observations: tuple[AlpacaDailyObservation, ...],
) -> tuple[list[tuple[AlpacaDailyObservation, AlpacaBarSource]], list[date]]:
    rows = sorted(
        (bar for bar in observations if bar.requested_symbol == symbol),
        key=lambda bar: bar.trade_date,
    )
    eligible = []
    provisional = []
    for row in rows:
        later = next(
            (
                source
                for source in row.sources
                if source.received_at.astimezone(_NY).date() > row.trade_date
            ),
            None,
        )
        if later is None:
            provisional.append(row.trade_date)
        else:
            eligible.append((row, later))
    return eligible, provisional


def _price(
    symbol: str,
    observations: tuple[AlpacaDailyObservation, ...],
    problem: str | None,
) -> tuple[list[str], str | None]:
    if problem is not None:
        return [], problem
    eligible, provisional = _observed_prices(symbol, observations)
    if not eligible and not provisional:
        return [], "alpaca_no_observed_bar"
    evidence: list[str] = []
    if provisional:
        evidence.append(
            f"NY当日受領のみの観測 {len(provisional)}件（最終 {provisional[-1]}）は途中集計扱い。"
            "候補判定とSMAには含めない。"
        )
    if not eligible:
        return evidence, "alpaca_prior_observed_bar_missing"
    latest, source = eligible[-1]
    evidence += [
        (
            f"IEX分割調整済み日次集計の最新観測: {latest.trade_date} USD {latest.close}/株"
            "（途中集計の可能性があり、公式引け・発注価格ではない）"
        ),
        (
            f"同観測を含む受領: {source.received_at.isoformat()}; "
            f"SHA `{source.body_sha256}`; 行 `{source.json_pointer}`"
        ),
    ]
    if len(eligible) < 20:
        return evidence, "alpaca_fewer_than_20_observed_closes"
    series = [PriceBar(row.trade_date, float(row.close), None) for row, _ in eligible[-20:]]
    if any(not isfinite(bar.price) or bar.price <= 0 for bar in series):
        return evidence, "alpaca_selected_window_out_of_calculation_range"
    try:
        sma = simple_moving_average(series, window_bars=20)
    except (ValueError, OverflowError):
        return evidence, "alpaca_observed_sma_unavailable"
    if (
        sma["status"] != "available"
        or not isinstance(sma["value"], float)
        or not isinstance(sma["gap_ratio"], float)
    ):
        return evidence, "alpaca_observed_sma_unavailable"
    evidence.append(
        f"観測20本のSMA: USD {sma['value']:.2f}（{series[0].traded_at}〜{latest.trade_date}）、"
        f"最新値の乖離 {sma['gap_ratio']:+.2%}（取引暦の充足は未確認）"
    )
    return evidence, None


def _label(value: object) -> str:
    # References can be human-provided; leave them plain and on a single Markdown line.
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing fixed evidence reference")
    return " ".join(value.split()).replace("`", "'")


def _fixed_scope(
    bundle: FixedReceiptRecord, *, max_subjects: int
) -> tuple[list[FixedReceiptRecord], tuple[str, ...], datetime]:
    if bundle["schema"] != _SCHEMA:
        raise ValueError("unknown fixed receipt schema")
    subjects = bundle["subjects"]
    if not isinstance(subjects, list) or not 1 <= len(subjects) <= max_subjects:
        raise ValueError(f"choose between 1 and {max_subjects} fixed research subjects")
    symbols = tuple(subject["symbol"] for subject in subjects)
    cutoff = read_fixed_receipt_clock(bundle["cutoff"])
    # Validate the native labels even if there is no usable page.
    DailyBarsQuery(symbols, cutoff.date(), cutoff.date(), "-", "split")
    return subjects, symbols, cutoff


def _accept_iex_session(
    bundle: FixedReceiptRecord, load: FixedBodyLoader, *, expected: date
) -> tuple[str, bool]:
    _, symbols, cutoff = _fixed_scope(bundle, max_subjects=4)
    observations, problem = _alpaca(bundle["alpaca"], symbols, load, cutoff)
    lines = [
        "# 米国株 IEX取引日確認（発注なし）",
        f"期待NY取引日: {expected}",
        f"評価cutoff: {cutoff.isoformat()}",
        "IEX観測の日付だけを照合する。公式引け・売買判断は確認しない。",
    ]
    if problem is not None:
        lines.append(f"- 受領不備: `{problem}`")
        return "\n".join(lines) + "\n", False
    all_matched = True
    for symbol in symbols:
        eligible, provisional = _observed_prices(symbol, observations)
        latest = eligible[-1][0].trade_date if eligible else None
        matched = latest == expected
        all_matched = all_matched and matched
        status = "一致" if matched else "不一致"
        lines.append(f"- {symbol}: {status}（採用最終日: {latest or 'なし'}）")
        if expected in provisional:
            lines.append(f"  - {expected}はNY当日受領のみのため途中集計扱い。")
    return "\n".join(lines) + "\n", all_matched


def render_research(bundle: FixedReceiptRecord, load: FixedBodyLoader) -> str:
    """Compose actual provider adapters without executing a provider request or writing state."""
    subjects, symbols, cutoff = _fixed_scope(bundle, max_subjects=3)
    observations, problem = _alpaca(bundle["alpaca"], symbols, load, cutoff)
    origin = "指定された固定受領と銘柄対応によるリサーチ。元の取得・公開事実を再認証しない。"
    lines = ["# 米国株 リサーチ候補（発注なし）", "", origin, f"評価cutoff: {cutoff.isoformat()}"]
    for subject in subjects:
        symbol = subject["symbol"]
        cik = SecEdgarQuery("companyfacts", subject["cik"]).cik
        price_notes, price_problem = _price(symbol, observations, problem)
        identity = _ticker_identity(subject, symbol, cik, load, cutoff)
        sec_notes, sec_problem = (
            ([], identity) if isinstance(identity, str) else _sec(subject, load, cutoff)
        )
        reasons = [reason for reason in (price_problem, sec_problem) if reason is not None]
        state = "hold_for_evidence" if reasons else "research_candidate"
        lines.extend(["", f"## {symbol} | {state}", f"- 照会した発行体 CIK `{cik}`。"])
        if not isinstance(identity, str):
            lines.append(
                f"- SEC提出一覧の銘柄対応: `{identity.identity_ref}` "
                f"（受領 {identity.received_at.isoformat()}）。市場・株式クラスは表紙で別確認。"
            )
        lines.extend(f"- {note}" for note in price_notes + sec_notes)
        if reasons:
            lines.append(f"- 未充足: `{', '.join(reasons)}`")
            lines.append("- 次の調査: 不足した受領・公開根拠・観測窓を確認してから比較する。")
        else:
            lines.append(
                "- 次の調査: 売上が株主に帰属するキャッシュへどうつながるかを比較決算で検証する。"
            )
        lines.append(
            "- 売買判断: 未実施（調査のみ）。この集計と売上だけでは、"
            "一株価値・保有資金・執行条件を判断できない。"
        )
    return "\n".join(lines) + "\n"


def _compare_sec_report(
    bundle: FixedReceiptRecord, load: FixedBodyLoader, args: Sequence[str]
) -> str:
    if bundle["schema"] != _SCHEMA:
        raise ValueError("unknown fixed receipt schema")
    comparison: SecComparisonPeriods
    match args:
        case [cik, "FY", start, end]:
            comparison = SecReportedDuration(read_fixed_iso_day(start), read_fixed_iso_day(end))
        case [cik, ("Q1" | "Q2" | "Q3") as quarter, start, end, fiscal_start, previous_start]:
            comparison = (
                quarter,
                SecReportedDuration(read_fixed_iso_day(start), read_fixed_iso_day(end)),
                read_fixed_iso_day(fiscal_start),
                read_fixed_iso_day(previous_start),
            )
        case _:
            raise ValueError("specify FY and its prior dates, or Q1-Q3 and both fiscal starts")
    issuer = SecEdgarQuery("companyfacts", cik).cik
    fields = ("period_start", "period_end", "companyfacts", "filing")
    fixed = []
    for subject in bundle["subjects"]:
        try:
            subject_issuer = SecEdgarQuery("companyfacts", subject["cik"]).cik
        except ValueError:
            continue
        if subject_issuer == issuer:
            entry = {"cik": issuer, **{field: subject.get(field) for field in fields}}
            filing = entry["filing"]
            if isinstance(filing, dict) and isinstance(issuer_cik := filing.get("issuer_cik"), str):
                try:
                    filing_cik = SecEdgarQuery("companyfacts", issuer_cik).cik
                except ValueError:
                    pass  # Leave invalid evidence to the normal SEC interpretation.
                else:
                    entry["filing"] = {**filing, "issuer_cik": filing_cik}
            fixed.append(entry)
    # Mapping equality conflates JSON booleans and numbers used by receipt validation.
    if len({json.dumps(entry, sort_keys=True, allow_nan=False) for entry in fixed}) != 1:
        raise ValueError("one fixed filing per SEC comparison")
    notes, problem = _sec(
        fixed[0],
        load,
        read_fixed_receipt_clock(bundle["cutoff"]),
        compare=comparison,
    )
    if problem is not None:
        notes.append(f"- 未採用: `{problem}`")
    return "# SEC同一提出の発行体財務比較（株価・売買判定なし）\n\n" + "\n".join(notes) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--bundle",
        type=Path,
        required=True,
        help="fixed JSON manifest and adjacent original response byte files",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--compare-sec",
        nargs="+",
        metavar="ARG",
        help=(
            "CIK FY PRIOR_START PRIOR_END, or CIK Q1/Q2/Q3 PRIOR_START PRIOR_END "
            "CURRENT_FY_START PRIOR_FY_START"
        ),
    )
    modes.add_argument(
        "--accept-iex-session",
        type=read_fixed_iso_day,
        metavar="YYYY-MM-DD",
        help="check each subject's latest eligible IEX date against the expected NY session",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    manifest: Path = args.bundle
    exit_code = 0
    try:
        read_native = adjacent_body_loader(manifest)
        bundle = json.loads(
            manifest.read_text(encoding="utf-8"), object_pairs_hook=unique_json_object
        )
        if args.accept_iex_session is not None:
            report, matched = _accept_iex_session(
                bundle, read_native, expected=args.accept_iex_session
            )
            exit_code = 0 if matched else 1
        elif args.compare_sec is not None:
            report = _compare_sec_report(bundle, read_native, args.compare_sec)
        else:
            report = render_research(bundle, read_native)
    except (KeyError, TypeError, ValueError, OSError, ArithmeticError):
        parser.error("invalid fixed US research receipt bundle")
    print(report, end="")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

"""Build a private, no-order US research proposal from fixed provider receipts."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from math import isfinite
from pathlib import Path
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from httpx2 import ByteStream, Headers, MockTransport, Request, Response

from baibai_engine.data_collection.providers.alpaca import (
    PAGE_LIMIT,
    AlpacaBarsFeed,
    BarsCapture,
    BarsResponse,
    DailyBarsQuery,
    capture_daily_bars,
)
from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
    SecReportedTicker,
    capture_sec_edgar,
    observe_reported_ticker,
)
from baibai_engine.machine_analysis.models.company_financials.reported_comparisons import (
    sec_reported_change,
)
from baibai_engine.machine_analysis.models.technical_analysis.calculations import (
    simple_moving_average,
)
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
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

_SCHEMA = "us-research-receipts-v1"
_NY = ZoneInfo("America/New_York")
_CONTENT_HEADERS = {
    "content-type",
    "content-length",
    "content-encoding",
    "content-range",
    "transfer-encoding",
}
type _Record = dict[str, Any]
type _Loader = Callable[[str], bytes]


def _unique_manifest_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field in fixed US research receipt manifest")
    return result


def _clock(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None or not re.search(r"(?:Z|[+-][0-9]{2}:[0-5][0-9])\Z", value):
        raise ValueError("fixed receipt clocks require a Z or ±HH:MM offset")
    # fromisoformat silently truncates; do not collapse a later receipt into the cutoff.
    if any(fraction[6:].strip("0") for fraction in re.findall(r"[.,]([0-9]+)", value)):
        raise ValueError("fixed receipt clocks require exact microsecond precision")
    return stamp.astimezone(UTC)


def _day(value: str) -> date:
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("fixed periods require ISO dates")
    return day


def _native(row: _Record, load: _Loader) -> tuple[bytes, int, datetime]:
    body = load(row["file"])
    if sha256(body).hexdigest() != row["sha256"]:
        raise ValueError("raw body SHA-256 mismatch")
    status = row["status"]
    if type(status) is not int or not 100 <= status <= 599:
        raise ValueError("invalid captured HTTP status")
    return body, status, _clock(row["received_at"])


def _content_headers(record: _Record) -> Headers:
    raw = record.get("headers", {})
    if not isinstance(raw, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in raw.items()
    ):
        raise ValueError("invalid captured response headers")
    return Headers({key: value for key, value in raw.items() if key.lower() in _CONTENT_HEADERS})


def _whole_identity_headers(record: _Record, body: bytes) -> Headers:
    """Check recorded wire claims about these fixed, unencoded original bytes."""
    headers = _content_headers(record)
    length = headers.get("Content-Length")
    transfer = headers.get("Transfer-Encoding")
    if (
        "Content-Range" in headers
        or headers.get("Content-Encoding", "identity").strip().lower() != "identity"
        or (transfer is not None and (transfer.strip().lower() != "chunked" or length is not None))
        or (length is not None and (length.strip().lstrip("0") or "0") != str(len(body)))
    ):
        raise ValueError("incomplete, encoded or inconsistent original response")
    return headers


def _recorded_sec(
    query: SecEdgarQuery, record: _Record, load: _Loader
) -> SecEdgarReceipt | Literal["transport_error"]:
    attempt_id = record["attempt_id"]
    if not isinstance(attempt_id, str):
        raise ValueError("a fixed SEC attempt ID must be a UUID string")
    body, status, received = _native(record, load)
    headers = _content_headers(record)

    def recorded_response(request: Request) -> Response:
        return Response(status, stream=ByteStream(body), headers=headers, request=request)

    return capture_sec_edgar(
        query,
        transport=MockTransport(recorded_response),
        contact_email="offline-replay@example.invalid",
        attempt_id=UUID(attempt_id),
        clock=lambda: received,
    )


def _complete_single_hop(record: _Record, url: str) -> bool:
    return (
        record.get("request_url") == record.get("response_url") == url
        and record.get("complete") is True
        and record.get("redirected") is False
    )


def _ticker_identity(
    subject: _Record, symbol: str, cik: str, load: _Loader, cutoff: datetime
) -> SecReportedTicker | str:
    record = subject.get("submissions")
    if record is None:
        return "sec_identity:submissions_receipt_missing"
    try:
        if _clock(record["received_at"]) > cutoff:
            return "sec_identity:not_yet_received"
        query = SecEdgarQuery("submissions", cik)
        if not _complete_single_hop(record, query.url):
            return "sec_identity:submissions_response_scope_unverified"
        receipt = _recorded_sec(query, record, load)
        if isinstance(receipt, str):
            return f"sec_identity:{receipt}"
        observed = observe_reported_ticker(receipt, symbol=symbol, expected_cik=cik, cutoff=cutoff)
        return f"sec_identity:{observed}" if isinstance(observed, str) else observed
    except (KeyError, TypeError, ValueError, OSError, ArithmeticError):
        return "sec_identity:invalid_fixed_submissions"


def _fixed_alpaca_capture(
    spec: _Record,
    symbols: tuple[str, ...],
    load: _Loader,
    cutoff: datetime,
    *,
    adjustment: Literal["raw", "split"] = "split",
    feed: AlpacaBarsFeed = "iex",
    page_limit: int = PAGE_LIMIT,
    end_at: datetime | None = None,
) -> BarsCapture | str:
    try:
        pages = spec["pages"]
        if not isinstance(pages, list) or not pages:
            return "alpaca_receipt_missing"
        # Even an empty terminal page defines completeness. Do not read future bodies.
        if any(_clock(page["received_at"]) > cutoff for page in pages):
            return "alpaca_chain_not_yet_received"
        query = DailyBarsQuery(
            symbols,
            _day(spec["start"]),
            _day(spec["end"]),
            "-",
            adjustment,
            feed=feed,
            page_limit=page_limit,
            end_at=end_at,
        )
        receipts = iter(pages)

        def recorded_response(url: str) -> BarsResponse:
            page = next(receipts, None)
            if page is None:
                raise OSError("no fixed receipt for next page")
            if not _complete_single_hop(page, url):
                raise ValueError("Alpaca page was not fully received from the fixed query")
            body, status, received = _native(page, load)
            if status == 200:
                _whole_identity_headers(page, body)
            return BarsResponse(status, received, body)

        capture = capture_daily_bars(
            query, request_id=spec["request_id"], transport=recorded_response
        )
        if capture.failure is not None:
            return f"alpaca_incomplete:{capture.failure}"
        if next(receipts, None) is not None:
            return "alpaca_invalid_fixed_receipt"
        return capture
    except (KeyError, TypeError, ValueError, OSError, ArithmeticError):
        return "alpaca_invalid_fixed_receipt"


def _alpaca(
    spec: _Record, symbols: tuple[str, ...], load: _Loader, cutoff: datetime
) -> tuple[tuple[AlpacaDailyObservation, ...], str | None]:
    capture = _fixed_alpaca_capture(spec, symbols, load, cutoff)
    if isinstance(capture, str):
        return (), capture
    try:
        return normalize_alpaca_daily_bars(capture), None
    except (ValueError, ArithmeticError):
        return (), "alpaca_invalid_fixed_receipt"


def _filing(record: _Record) -> SecFilingWitness:
    form = record["form"]
    if form not in ("10-Q", "10-Q/A", "10-K"):
        raise ValueError("requires an independently pinned supported periodic filing")
    published = record["published_at"]
    return SecFilingWitness(
        issuer_cik=record["issuer_cik"],
        accession=record["accession"],
        form=form,
        receipt_id=record["receipt_id"],
        accepted_at=_clock(record["accepted_at"]),
        received_at=_clock(record["received_at"]),
        published_at=None if published is None else _clock(published),
        publication_ref=record["publication_ref"],
    )


def _public_index(
    record: _Record | None, load: _Loader, filing: SecFilingWitness, cutoff: datetime
) -> SecPublicFilingObservation | None:
    if record is None or (observed_at := _clock(record["received_at"])) > cutoff:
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
            headers=tuple(_content_headers(record).multi_items()),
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
    subject: _Record,
    load: _Loader,
    cutoff: datetime,
    *,
    compare: SecComparisonPeriods | None = None,
) -> tuple[list[str], str | None]:
    source = subject.get("companyfacts")
    if source is None:
        return [], "sec_companyfacts_receipt_missing"
    evidence: list[str] = []
    try:
        if _clock(source["received_at"]) > cutoff:
            return [], "sec_companyfacts_not_yet_received"
        query = SecEdgarQuery("companyfacts", subject["cik"])
        if not _complete_single_hop(source, query.url):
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
        if _clock(filing_record["received_at"]) > cutoff:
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
        period = SecReportedDuration(_day(subject["period_start"]), _day(subject["period_end"]))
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
                if row.metric == "ppe_cash_paid":
                    continue  # 取得支出は原額のみ。成長やFCFとは扱わない。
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
    bundle: _Record, *, max_subjects: int
) -> tuple[list[_Record], tuple[str, ...], datetime]:
    if bundle["schema"] != _SCHEMA:
        raise ValueError("unknown fixed receipt schema")
    subjects = bundle["subjects"]
    if not isinstance(subjects, list) or not 1 <= len(subjects) <= max_subjects:
        raise ValueError(f"choose between 1 and {max_subjects} fixed research subjects")
    symbols = tuple(subject["symbol"] for subject in subjects)
    cutoff = _clock(bundle["cutoff"])
    # Validate the native labels even if there is no usable page.
    DailyBarsQuery(symbols, cutoff.date(), cutoff.date(), "-", "split")
    return subjects, symbols, cutoff


def _accept_iex_session(bundle: _Record, load: _Loader, *, expected: date) -> tuple[str, bool]:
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


def render_research(bundle: _Record, load: _Loader, *, synthetic: bool) -> str:
    """Compose actual provider adapters without executing a provider request or writing state."""
    subjects, symbols, cutoff = _fixed_scope(bundle, max_subjects=3)
    observations, problem = _alpaca(bundle["alpaca"], symbols, load, cutoff)
    origin = (
        "合成fixture。実データ・売買判断ではない。"
        if synthetic
        else "指定された固定受領と銘柄対応によるリサーチ。元の取得・公開事実を再認証しない。"
    )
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


def _fixture() -> tuple[_Record, dict[str, bytes]]:
    files: dict[str, bytes] = {}
    at = "2026-11-21T06:00:00Z"
    start = date(2026, 10, 22)
    days = [
        start + timedelta(days=i) for i in range(30) if (start + timedelta(days=i)).weekday() < 5
    ]
    bars = [
        {
            "t": datetime(day.year, day.month, day.day, tzinfo=_NY).astimezone(UTC).isoformat(),
            "o": 90 + i,
            "h": 92 + i,
            "l": 89 + i,
            "c": 91 + i,
            "v": 700 + i,
        }
        for i, day in enumerate(days)
    ]

    def add(name: str, body: object, **meta: object) -> _Record:
        raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        files[name] = raw
        return {
            "file": name,
            "sha256": sha256(raw).hexdigest(),
            "status": 200,
            "received_at": at,
            **meta,
        }

    def submissions(symbol: str, cik: str, attempt: int) -> _Record:
        url = SecEdgarQuery("submissions", cik).url
        return add(
            f"{symbol}-submissions.json",
            {
                "cik": cik,
                "tickers": [symbol],
                "filings": {
                    "recent": {"accessionNumber": [], "form": [], "acceptanceDateTime": []},
                    "files": [],
                },
            },
            request_url=url,
            response_url=url,
            attempt_id=str(UUID(int=attempt)),
            complete=True,
            redirected=False,
        )

    query = DailyBarsQuery(("AAPL", "NVDA"), start, days[-1], "-", "split")
    page = add(
        "alpaca.json",
        # The native terminal-page cursor is JSON null, not a credential.
        {"bars": {"AAPL": bars, "NVDA": bars[-1:]}, "next_page_token": None},  # nosec B105
        request_url=query.url(),
        response_url=query.url(),
        complete=True,
        redirected=False,
    )
    accession = "0000000000-26-000001"
    fact = {
        "accn": accession,
        "form": "10-Q",
        "start": "2026-07-01",
        "end": "2026-09-30",
        "val": 1234567890,
    }
    companyfacts_url = SecEdgarQuery("companyfacts", "0000320193").url
    companyfacts = add(
        "apple.json",
        {
            "cik": 320193,
            "facts": {
                "us-gaap": {
                    "RevenueFromContractWithCustomerExcludingAssessedTax": {
                        "units": {"USD": [fact]}
                    }
                }
            },
        },
        attempt_id="00000000-0000-0000-0000-000000000001",
        request_url=companyfacts_url,
        response_url=companyfacts_url,
        complete=True,
        redirected=False,
    )
    period = {"period_start": fact["start"], "period_end": fact["end"]}
    return {
        "schema": _SCHEMA,
        "cutoff": "2026-11-21T06:00:00Z",
        "alpaca": {
            "request_id": "fixture-us-mvp",
            "start": start.isoformat(),
            "end": days[-1].isoformat(),
            "pages": [page],
        },
        "subjects": [
            {
                "symbol": "AAPL",
                "cik": "0000320193",
                "submissions": submissions("AAPL", "320193", 2),
                **period,
                "companyfacts": companyfacts,
                "filing": {
                    "issuer_cik": "0000320193",
                    "accession": accession,
                    "form": "10-Q",
                    "receipt_id": "fixture-filing",
                    "accepted_at": "2026-11-04T20:45:00Z",
                    "published_at": "2026-11-04T21:00:00Z",
                    "publication_ref": "fixture-publication",
                    "received_at": "2026-11-04T21:02:00Z",
                },
            },
            {
                "symbol": "NVDA",
                "cik": "0001045810",
                "submissions": submissions("NVDA", "1045810", 3),
                **period,
                "companyfacts": None,
                "filing": None,
            },
        ],
    }, files


def _compare_sec_report(bundle: _Record, load: _Loader, args: Sequence[str]) -> str:
    if bundle["schema"] != _SCHEMA:
        raise ValueError("unknown fixed receipt schema")
    comparison: SecComparisonPeriods
    match args:
        case [cik, "FY", start, end]:
            comparison = SecReportedDuration(_day(start), _day(end))
        case [cik, ("Q1" | "Q2" | "Q3") as quarter, start, end, fiscal_start, previous_start]:
            comparison = (
                quarter,
                SecReportedDuration(_day(start), _day(end)),
                _day(fiscal_start),
                _day(previous_start),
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
        _clock(bundle["cutoff"]),
        compare=comparison,
    )
    if problem is not None:
        notes.append(f"- 未採用: `{problem}`")
    return "# SEC同一提出の発行体財務比較（株価・売買判定なし）\n\n" + "\n".join(notes) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--bundle", type=Path, help="fixed JSON manifest and adjacent original response byte files"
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
        type=_day,
        metavar="YYYY-MM-DD",
        help="check each subject's latest eligible IEX date against the expected NY session",
    )
    return parser


def _adjacent_loader(manifest: Path) -> _Loader:
    root = manifest.resolve().parent

    def read_native(name: str) -> bytes:
        if Path(name).name != name or name in ("", ".", ".."):
            raise ValueError("provider body file must be adjacent to the manifest")
        path = (root / name).resolve()
        if path.parent != root:
            raise ValueError("provider body file escapes the designated directory")
        return path.read_bytes()

    return read_native


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    manifest: Path | None = args.bundle
    if args.compare_sec is not None and manifest is None:
        parser.error("--compare-sec requires --bundle")
    if args.accept_iex_session is not None and manifest is None:
        parser.error("--accept-iex-session requires --bundle")
    exit_code = 0
    try:
        if manifest is None:
            bundle, fixtures = _fixture()
            report = render_research(bundle, fixtures.__getitem__, synthetic=True)
        else:
            read_native = _adjacent_loader(manifest)
            bundle = json.loads(
                manifest.read_text(encoding="utf-8"), object_pairs_hook=_unique_manifest_object
            )
            if args.accept_iex_session is not None:
                report, matched = _accept_iex_session(
                    bundle, read_native, expected=args.accept_iex_session
                )
                exit_code = 0 if matched else 1
            elif args.compare_sec is not None:
                report = _compare_sec_report(bundle, read_native, args.compare_sec)
            else:
                report = render_research(bundle, read_native, synthetic=False)
    except (KeyError, TypeError, ValueError, OSError, ArithmeticError):
        parser.error("invalid fixed US research receipt bundle")
    print(report, end="")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

"""Narrow primary evidence for a reported zero ordinary-share treasury balance."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

from baibai_engine.data_collection.providers.edinet.fields import filing_submitted_at
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EDINET_CB_DISPOSAL_ELEMENT,
    EDINET_POST_PERIOD_ISSUE_ELEMENT,
    EDINET_TREASURY_DISPOSAL_ELEMENT,
    EdinetCompletedPostPeriodIssue,
    EdinetCompletedPostPeriodTreasuryDisposal,
    EdinetOrdinaryShareBasis,
)
from baibai_engine.primitives.dates import add_months_clamped

_ANNUAL_NOTE = "jpcrp_cor:NotesRegardingIssuedSharesAndTreasurySharesTextBlock"
_MAJOR_SHAREHOLDERS = "jpcrp_cor:MajorShareholdersTextBlock"
_YEAR_END = "jpcrp_cor:NumberOfIssuedSharesAsOfFiscalYearEndIssuedSharesTotalNumberOfSharesEtc"
_FILING_DATE = "jpcrp_cor:NumberOfIssuedSharesAsOfFilingDateIssuedSharesTotalNumberOfSharesEtc"
_SUMMARY = "jpcrp_cor:TotalNumberOfIssuedSharesSummaryOfBusinessResults"
_NOTE_CONTEXT: Final = "CurrentYearDuration_NonConsolidatedMember"
_ORDINARY = "FilingDateInstant_OrdinaryShareMember"
_FILING: Final = "FilingDateInstant"


def _source_value(
    rows: Sequence[Mapping[str, str]], element: str, context: str, unit: str
) -> str | None:
    selected = [
        row for row in rows if row.get("要素ID") == element and row.get("コンテキストID") == context
    ]
    if not selected or any(row.get("ユニットID") != unit for row in selected):
        return None
    values = {(row.get("値") or "").strip() for row in selected}
    return next(iter(values)) if len(values) == 1 else None


def _positive_shares(rows: Sequence[Mapping[str, str]], element: str, context: str) -> int | None:
    value = _source_value(rows, element, context, "shares")
    if value is None or re.fullmatch(r"[0-9]{1,16}", value) is None:
        return None
    amount = int(value)
    return amount if 0 < amount <= 2**53 else None


def _unchanged_ordinary_gross(rows: Sequence[Mapping[str, str]]) -> int | None:
    # Reported year-end and filing-date ordinary/all-class counts agree.
    issued = _positive_shares(rows, _YEAR_END, _ORDINARY)
    if issued is None or any(
        _positive_shares(rows, element, context) != issued
        for element, context in (
            (_YEAR_END, _FILING),
            (_FILING_DATE, _ORDINARY),
            (_FILING_DATE, _FILING),
            (_SUMMARY, "CurrentYearInstant_NonConsolidatedMember"),
        )
    ):
        return None
    if any(
        row.get("要素ID") in {_YEAR_END, _FILING_DATE}
        and (row.get("コンテキストID") or "").startswith(f"{_FILING}_")
        and row.get("コンテキストID") != _ORDINARY
        and (row.get("値") or "").strip() not in {"", "0", "－"}
        for row in rows
    ):
        return None
    return issued


def ordinary_share_basis(
    rows: Sequence[Mapping[str, str]],
    *,
    content: bytes,
    doc_type: str,
    period_end: date | None,
    submit_datetime: str | None,
) -> EdinetOrdinaryShareBasis | None:
    # Implement only the proven standalone annual JP form. A voting-rights
    # table, a prior-year note, a dash, or a missing note cannot prove treasury 0.
    if doc_type not in {"120", "130"} or period_end is None or submit_datetime is None:
        return None
    try:
        filing_date = datetime.fromisoformat(submit_datetime).date()
    except ValueError:
        return None
    if filing_date < period_end or any(
        _source_value(rows, f"jpdei_cor:{tag}", _FILING, "－") != expected
        for tag, expected in (
            ("AccountingStandardsDEI", "Japan GAAP"),
            ("WhetherConsolidatedFinancialStatementsArePreparedDEI", "false"),
            ("CurrentPeriodEndDateDEI", period_end.isoformat()),
            ("CurrentFiscalYearEndDateDEI", period_end.isoformat()),
        )
    ):
        return None
    note = _source_value(rows, _ANNUAL_NOTE, _NOTE_CONTEXT, "－")
    if note is None:
        return None
    text = _compact(note)
    annual_note_proven = (
        "発行済株式に関する事項" in text
        and "普通株式" in text
        and re.search(r"(?<![0-9])2\.?自己株式に関する事項該当事項はありません。?$", text)
        is not None
    )
    issued = _unchanged_ordinary_gross(rows)
    if issued is None:
        return None
    if not annual_note_proven and not _major_shareholders_no_treasury(
        rows, text, period_end, issued
    ):
        return None
    return EdinetOrdinaryShareBasis(
        issued_shares=issued,
        reported_filing_date_shares=issued,
        archive_sha256=hashlib.sha256(content).hexdigest(),
        treasury_shares=0,
        source_context=_NOTE_CONTEXT if annual_note_proven else _FILING,
        method=(
            "annual_note_no_treasury"
            if annual_note_proven
            else "annual_major_shareholders_no_treasury"
        ),
    )


_VOTING: Final = "jpcrp_cor:IssuedSharesVotingRightsTextBlock"
_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3}){1,5}|[0-9]{1,16})"
_DASH = r"[-‐‑‒–—―−]"
_PLACEHOLDERS = rf"(?:\s*{_DASH}){{3}}\s*"
_TWO_PLACEHOLDERS = rf"(?:\s*{_DASH}){{2}}"
_UNIT_NOTE = (
    "完全議決権株式であり、権利内容に何ら限定のない当社における標準となる株式であります。"
    r"なお、単元株式数は(?P<unit>[1-9][0-9]{0,15})株であります。"
)


class ReportedOrdinaryShareBounds(BaseModel):
    """Bounds on the reported date, not a treasury balance or current share count."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    measurement_date: date
    filing_date: date
    ordinary_shares_ex_treasury_lower_bound: int
    ordinary_shares_ex_treasury_upper_bound: int
    reported_filing_date_ordinary_shares: int
    reported_odd_lot_ordinary_shares: int
    reported_other_voting_rights: int
    unit_shares: int
    share_class: Literal["ordinary"] = "ordinary"
    source_concept: Literal["jpcrp_cor:IssuedSharesVotingRightsTextBlock"] = _VOTING
    source_context: Literal["FilingDateInstant"] = "FilingDateInstant"
    read_semantics: Literal["reported_period_bounds_not_current_or_exact_share_count"] = (
        "reported_period_bounds_not_current_or_exact_share_count"
    )


def _voting_shares(raw: str, period_end: date, issued: int) -> tuple[int, int, int, int] | None:
    # The two retained type=5 layouts put the vote count before or after the
    # share count. Do not split adjacent numbers or derive shares from votes.
    text = unicodedata.normalize("NFKC", raw)
    header = (
        rf"1\s*【発行済株式】\s*{period_end.year}年0?{period_end.month}月0?{period_end.day}日現在"
        r"\s*区分株式数\(株\)議決権の数\(個\)内容無議決権株式"
        + _PLACEHOLDERS
        + r"議決権制限株式\(自己株式等\)"
        + _PLACEHOLDERS
        + r"議決権制限株式\(その他\)"
        + _PLACEHOLDERS
        + r"完全議決権株式\(自己株式等\)"
        + _PLACEHOLDERS
        + r"完全議決権株式\(その他\)普通株式"
    )
    match = re.match(header, text)
    if match is None:
        return None
    rows = re.fullmatch(
        r"(?P<full>.*?)単元未満株式普通株式(?P<odd>.*?)発行済株式総数\s*"
        rf"(?P<total>{_NUMBER}){_TWO_PLACEHOLDERS}\s*総株主の議決権"
        rf"\s*{_DASH}\s*(?P<votes>{_NUMBER})\s*{_DASH}\s*",
        text[match.end() :],
        flags=re.DOTALL,
    )
    if rows is None:
        return None
    layouts = (
        (
            rf"(?P<shares>{_NUMBER})\s+(?P<votes>{_NUMBER})\s*{_UNIT_NOTE}",
            rf"(?P<odd>{_NUMBER}){_TWO_PLACEHOLDERS}",
        ),
        (
            rf"(?P<votes>{_NUMBER})\s*{_UNIT_NOTE}\s*(?P<shares>{_NUMBER})",
            rf"{_TWO_PLACEHOLDERS}\s*(?P<odd>{_NUMBER})",
        ),
    )
    found = [
        (full, odd)
        for full_pattern, odd_pattern in layouts
        if (full := re.fullmatch(full_pattern, rows["full"].strip())) is not None
        and (odd := re.fullmatch(odd_pattern, rows["odd"].strip())) is not None
    ]
    if len(found) != 1:
        return None
    full, odd = found[0]
    shares, votes, unit, odd_lot, total, total_votes = (
        int(value.replace(",", ""))
        for value in (
            full["shares"],
            full["votes"],
            full["unit"],
            odd["odd"],
            rows["total"],
            rows["votes"],
        )
    )
    if (
        not 0 < shares <= issued
        or shares + odd_lot != issued
        or total != issued
        or votes != total_votes
        or shares != votes * unit
    ):
        return None
    return shares, odd_lot, votes, unit


def ordinary_share_voting_bounds(
    rows: Sequence[Mapping[str, str]], *, period_end: date, filed_on: date
) -> ReportedOrdinaryShareBounds | None:
    """Read the proven standalone JP interim layouts solely for research.

    Independent of the annual no-treasury proof: an ordinary share owned by a
    different holder with full voting rights belongs in the lower bound. The
    separately reported ordinary issued total is the upper bound. Neither a
    dash nor the odd-lot total identifies how many shares the issuer holds.
    """
    if filed_on < period_end or any(
        _source_value(rows, f"jpdei_cor:{tag}", _FILING, "－") != expected
        for tag, expected in (
            ("AccountingStandardsDEI", "Japan GAAP"),
            ("WhetherConsolidatedFinancialStatementsArePreparedDEI", "false"),
            ("CurrentPeriodEndDateDEI", period_end.isoformat()),
        )
    ):
        return None
    issued = _positive_shares(rows, _YEAR_END, _ORDINARY)
    filed = _positive_shares(rows, _FILING_DATE, _ORDINARY)
    if (
        issued is None
        or filed is None
        or _positive_shares(rows, _YEAR_END, _FILING) != issued
        or _positive_shares(rows, _SUMMARY, "InterimInstant_NonConsolidatedMember") != issued
        or _positive_shares(rows, _FILING_DATE, _FILING) != filed
    ):
        return None
    if any(
        row.get("要素ID") in {_YEAR_END, _FILING_DATE}
        and (row.get("コンテキストID") or "").startswith(f"{_FILING}_")
        and row.get("コンテキストID") != _ORDINARY
        and (row.get("値") or "").strip() not in {"", "0", "－"}
        for row in rows
    ):
        return None
    note = _source_value(rows, _VOTING, _FILING, "－")
    counts = _voting_shares(note, period_end, issued) if note is not None else None
    if counts is None:
        return None
    shares, odd_lot, votes, unit = counts
    return ReportedOrdinaryShareBounds(
        measurement_date=period_end,
        filing_date=filed_on,
        ordinary_shares_ex_treasury_lower_bound=shares,
        ordinary_shares_ex_treasury_upper_bound=issued,
        reported_filing_date_ordinary_shares=filed,
        reported_odd_lot_ordinary_shares=odd_lot,
        reported_other_voting_rights=votes,
        unit_shares=unit,
    )


_ISSUED_TABLE = "jpcrp_cor:IssuedSharesTotalNumberOfSharesEtcTextBlock"
_ISSUED_CLASS = "jpcrp_cor:ClassIssuedSharesTotalNumberOfSharesEtc"
_VOTES_SHARES = "jpcrp_cor:NumberOfSharesIssuedSharesVotingRights"
_DATE = r"(20[0-9]{2})年([0-9]{1,2})月([0-9]{1,2})日"
_FULL_TREASURY = "InterimInstant_OrdinarySharesSharesWithFullVotingRightsTreasurySharesEtcMember"
_FULL_OTHER = "InterimInstant_OrdinarySharesSharesWithFullVotingRightsOtherMember"
_ODD_LOT = "InterimInstant_OrdinarySharesSharesLessThanOneUnitMember"


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _date_parts(parts: Sequence[str]) -> date:
    return date(*(int(part) for part in parts))


def _major_shareholders_no_treasury(
    rows: Sequence[Mapping[str, str]], annual_note: str, period_end: date, issued: int
) -> bool:
    """Require the observed dated explicit statement AND its annual equity note.

    FilingDateInstant is a form context, not the date measured by this table.
    Only the actual section's terminal statement proves zero; the dash cells
    merely corroborate it and must not be used for deduction on their own.
    """
    reported = _source_value(rows, _MAJOR_SHAREHOLDERS, _FILING, "－")
    if reported is None:
        return False
    text = _compact(reported)
    header = re.match(
        r"\([1-9][0-9]?\)【大株主の状況】"
        + _DATE
        + r"現在氏名又は名称住所所有株式数\(株\)発行済株式\(自己株式を除く。\)"
        r"の総数に対する所有株式数の割合\(%\)",
        text,
    )
    footer = (
        "(注)1.当社は、自己株式を保有しておりません。"
        "2.発行済株式(自己株式を除く。)の総数に対する所有株式数の割合は、"
        "小数点第3位を四捨五入しております。"
    )
    if header is None or not text.endswith(footer):
        return False
    try:
        if _date_parts(header.groups()) != period_end:
            return False
    except ValueError:
        return False
    table = text[header.end() : -len(footer)]
    if (
        not table
        or re.search(_DATE, table) is not None
        or any(mark in table for mark in ("【", "】", "(注)", "自己株式"))
        or re.search(r"計" + _DASH + r"[0-9,]+\.[0-9]{2}$", table) is None
    ):
        return False

    # Match the one proven comma-grouped layout, with independently repeated
    # totals and a single stated movement. Do not split adjacent bare digits.
    shares = r"[1-9][0-9]{0,2}(?:,[0-9]{3}){1,5}"
    equity = re.fullmatch(
        r"1\.発行済株式の種類及び総数並びに自己株式の種類及び株式数に関する事項"
        r"株式の種類当事業年度期首株式数\(株\)当事業年度増加株式数\(株\)"
        r"当事業年度減少株式数\(株\)当事業年度末株式数\(株\)発行済株式普通株式\(注\)"
        rf"(?P<start>{shares})(?P<increase>{shares}){_DASH}(?P<end>{shares})"
        rf"合計(?P=start)(?P=increase){_DASH}(?P=end)"
        rf"自己株式普通株式{_DASH}{{4}}合計{_DASH}{{4}}"
        r"\(注\)普通株式の発行済株式数の増加(?P=increase)株は、"
        r"新株予約権の行使による増加(?P=increase)株であります。",
        annual_note,
    )
    if equity is None:
        return False
    start, increase, end = (
        int(equity[name].replace(",", "")) for name in ("start", "increase", "end")
    )
    return start + increase == end == issued


def _period_end_treasury(
    rows: Sequence[Mapping[str, str]], period_end: date, period_issued: int
) -> int | None:
    """An own-share note accounts for odd lots; a voting-rights total alone does not."""
    note = _source_value(rows, _VOTING, _FILING, "－")
    if note is None:
        return None
    text = _compact(note)
    dated = re.match(r"1【発行済株式】" + _DATE + "現在", text)
    if dated is None:
        return None
    try:
        if _date_parts(dated.groups()) != period_end:
            return None
    except ValueError:
        return None
    fields = (
        _FULL_TREASURY,
        _FULL_OTHER,
        _ODD_LOT,
        "InterimInstant",
    )
    values = [_source_value(rows, _VOTES_SHARES, context, "shares") for context in fields]
    if any(value is None or re.fullmatch(r"[0-9]{1,16}", value) is None for value in values):
        return None
    # Re-read the narrowed values; no dash is transformed into zero.
    numbers = [int(value) for value in values if value is not None]
    full, other, odd, total = numbers
    if full + other + odd != total or total != period_issued:
        return None
    exact_full = re.findall(
        r"「完全議決権株式\(自己株式等\)」欄の普通株式には、当社所有の自己株式が("
        + _NUMBER
        + r")株含まれております。",
        text,
    )
    exact_odd = re.findall(
        r"「単元未満株式」欄の普通株式には、当社所有の自己株式が("
        + _NUMBER
        + r")株含まれております。",
        text,
    )
    if len(exact_full) != 1 or len(exact_odd) != 1:
        return None
    full_note, odd_note = (int(value[0].replace(",", "")) for value in (exact_full, exact_odd))
    if full_note != full or not 0 <= odd_note <= odd:
        return None
    return full + odd_note


def completed_post_period_issue_basis(
    rows: Sequence[Mapping[str, str]],
    *,
    ticker: str,
    content: bytes,
    doc_type: str,
    period_start: date | None,
    period_end: date | None,
    submit_datetime: str | None,
    archive_received_at_utc: datetime | None,
) -> EdinetCompletedPostPeriodIssue | None:
    """The retained, realized consolidated JP interim layout, not generic event NLP.

    Both typed ordinary totals must agree with their all-class totals, and the
    independently dated completion and amount table must agree with their delta.
    Filing-date outstanding shares and period-end treasury are never one exact pair.
    """
    if (
        doc_type != "160"
        or period_start is None
        or period_end is None
        or submit_datetime is None
        or archive_received_at_utc is None
        or archive_received_at_utc.utcoffset() != timedelta(0)
    ):
        return None
    try:
        submitted = filing_submitted_at(submit_datetime)
        filed = submitted.date()
        raw_end = _source_value(rows, "jpdei_cor:CurrentPeriodEndDateDEI", _FILING, "－")
        interim_end = date.fromisoformat(raw_end) if raw_end is not None else None
        if (
            interim_end is None
            or interim_end != add_months_clamped(period_start, 6) - timedelta(days=1)
            or not interim_end < filed <= period_end
            or archive_received_at_utc < submitted
        ):
            return None
    except (ValueError, OverflowError):
        return None
    if (
        any(
            _source_value(rows, f"jpdei_cor:{tag}", _FILING, "－") != expected
            for tag, expected in (
                ("SecurityCodeDEI", ticker + "0"),
                ("AccountingStandardsDEI", "Japan GAAP"),
                ("WhetherConsolidatedFinancialStatementsArePreparedDEI", "true"),
                ("TypeOfCurrentPeriodDEI", "HY"),
                ("CurrentFiscalYearStartDateDEI", period_start.isoformat()),
                ("CurrentFiscalYearEndDateDEI", period_end.isoformat()),
                ("AmendmentFlagDEI", "false"),
            )
        )
        or _source_value(rows, _ISSUED_CLASS, _ORDINARY, "－") != "普通株式"
    ):
        return None
    issued = _positive_shares(rows, _YEAR_END, _ORDINARY)
    filed_issued = _positive_shares(rows, _FILING_DATE, _ORDINARY)
    if (
        issued is None
        or filed_issued is None
        or filed_issued <= issued
        or _positive_shares(rows, _YEAR_END, _FILING) != issued
        or _positive_shares(rows, _FILING_DATE, _FILING) != filed_issued
        or any(
            row.get("要素ID") in {_YEAR_END, _FILING_DATE}
            and (row.get("コンテキストID") or "").startswith(f"{_FILING}_")
            and row.get("コンテキストID") != _ORDINARY
            and (row.get("値") or "").strip() not in {"", "0", "－"}
            for row in rows
        )
    ):
        return None
    table = _source_value(rows, _ISSUED_TABLE, _FILING, "－")
    subsequent = _source_value(rows, EDINET_POST_PERIOD_ISSUE_ELEMENT, "InterimDuration", "－")
    if table is None or subsequent is None:
        return None
    table, subsequent = _compact(table), _compact(subsequent)
    decision = re.match(
        r"\(重要な後発事象\)\([^)]*\)当社は、(.*?)"
        r"第三者割当による新株式の発行\(以下「本第三者割当」といいます。\)を行うことを決議し",
        subsequent,
    )
    table_dates = re.findall(
        r"中間会計期間末現在発行数\(株\)\(" + _DATE + r"\)(?:\(注\)[0-9]+)?"
        r"提出日現在発行数\(株\)\(" + _DATE + r"\)",
        table,
    )
    completed = list(
        re.finditer(
            r"その後、"
            + _DATE
            + r"付で本第三者割当に係る払込みが完了し、資本金及び資本準備金がそれぞれ("
            + _NUMBER
            + r")円、発行済株式総数が("
            + _NUMBER
            + r")株増加しております。",
            subsequent,
        )
    )
    terms = re.findall(
        r"\([0-9]+\)本第三者割当の概要発行新株式数普通株式("
        + _NUMBER
        + r")株発行価額1株につき("
        + _NUMBER
        + r")円調達資金の額("
        + _NUMBER
        + r")円割当方法及び割当先第三者割当の方法",
        subsequent,
    )
    execution_dates = re.findall(r"[0-9]+\.本第三者割当及び本売出しの実行日" + _DATE, subsequent)
    table_issue = re.findall(
        _DATE + r"を払込期日とする第三者割当による新株式の発行により、"
        r"発行済株式総数が(" + _NUMBER + r")株増加しております。",
        table,
    )
    if not (
        len(table_dates)
        == len(completed)
        == len(terms)
        == len(execution_dates)
        == len(table_issue)
        == 1
        and decision is not None
        and "子会社" not in decision[1]
        and decision.end() < completed[0].start()
    ):
        return None
    try:
        if (
            _date_parts(table_dates[0][:3]) != interim_end
            or _date_parts(table_dates[0][3:]) != filed
        ):
            return None
        paid = _date_parts(completed[0].groups()[:3])
        if (
            not interim_end < paid <= filed
            or _date_parts(execution_dates[0]) != paid
            or _date_parts(table_issue[0][:3]) != paid
        ):
            return None
        capital, quantity = (int(value.replace(",", "")) for value in completed[0].groups()[3:])
        term_quantity, price, gross = (int(value.replace(",", "")) for value in terms[0])
        if (
            quantity != filed_issued - issued
            or quantity != term_quantity
            or quantity != int(table_issue[0][3].replace(",", ""))
            or not 0 < price <= 2**53
            or not 0 < gross <= 2**53
            or gross != quantity * price
            or gross != capital * 2
        ):
            return None
    except ValueError:
        return None
    return EdinetCompletedPostPeriodIssue(
        period_start=period_start,
        period_end=interim_end,
        fiscal_year_end=period_end,
        filed_on=filed,
        paid_on=paid,
        period_end_ordinary_shares=issued,
        filing_date_ordinary_shares=filed_issued,
        issued_shares_delta=quantity,
        period_end_treasury_shares=_period_end_treasury(rows, interim_end, issued),
        issue_price_yen=price,
        gross_proceeds_yen=gross,
        archive_sha256=hashlib.sha256(content).hexdigest(),
        archive_received_at_utc=archive_received_at_utc,
    )


def completed_post_period_treasury_disposal_basis(
    rows: Sequence[Mapping[str, str]],
    *,
    ticker: str,
    content: bytes,
    doc_type: str,
    period_start: date | None,
    period_end: date | None,
    submit_datetime: str | None,
    archive_received_at_utc: datetime | None,
) -> EdinetCompletedPostPeriodTreasuryDisposal | None:
    """The retained JP consolidated annual face-cash CB settlement layout only."""
    if (
        doc_type != "120"
        or period_start is None
        or period_end is None
        or submit_datetime is None
        or archive_received_at_utc is None
        or archive_received_at_utc.utcoffset() != timedelta(0)
    ):
        return None
    try:
        submitted = filing_submitted_at(submit_datetime)
        filed = submitted.date()
    except ValueError:
        return None
    if (
        not period_start <= period_end < filed
        or archive_received_at_utc < submitted
        or any(
            _source_value(rows, f"jpdei_cor:{tag}", _FILING, "－") != expected
            for tag, expected in (
                ("SecurityCodeDEI", ticker + "0"),
                ("AccountingStandardsDEI", "Japan GAAP"),
                ("WhetherConsolidatedFinancialStatementsArePreparedDEI", "true"),
                ("TypeOfCurrentPeriodDEI", "FY"),
                ("CurrentFiscalYearStartDateDEI", period_start.isoformat()),
                ("CurrentFiscalYearEndDateDEI", period_end.isoformat()),
                ("CurrentPeriodEndDateDEI", period_end.isoformat()),
                ("AmendmentFlagDEI", "false"),
            )
        )
        or _source_value(rows, _ISSUED_CLASS, _ORDINARY, "－") != "普通株式"
    ):
        return None
    issued = _unchanged_ordinary_gross(rows)
    if issued is None:
        return None
    table = _source_value(rows, _ISSUED_TABLE, _FILING, "－")
    cb = _source_value(rows, EDINET_CB_DISPOSAL_ELEMENT, _FILING, "－")
    treasury = _source_value(rows, EDINET_TREASURY_DISPOSAL_ELEMENT, _FILING, "－")
    if table is None or cb is None or treasury is None:
        return None
    table, cb, treasury = _compact(table), _compact(cb), _compact(treasury)
    gross_text = f"{issued:,}{issued:,}"
    if f"普通株式{gross_text}" not in table or f"計{gross_text}" not in table:
        return None
    table_dates = re.findall(
        r"事業年度末現在発行数\(株\)\(" + _DATE + r"\)提出日現在発行数\(株\)\(" + _DATE + r"\)",
        table,
    )
    completed = re.findall(
        r"当該決議に基づき、当社は"
        + _DATE
        + r"付で本新株予約権付社債の全部を取得し、同日付で消却した。"
        r"取得の対価として、本社債の額面金額相当額の金銭("
        + _NUMBER
        + r")百万円及び当社普通株式("
        + _NUMBER
        + r")株\(自己株式を充当\)を交付した。",
        cb,
    )
    treasury_completion = re.findall(
        _DATE + r"付で[^。]*?新株予約権付社債を取得した際に、"
        r"その対価の一部として自己株式を交付したものであります。",
        treasury,
    )
    excluded_dates = re.findall(
        r"当期間における取得自己株式数には、"
        + _DATE
        + r"から有価証券報告書提出日までに取得した株式数は含めておりません。",
        treasury,
    )
    if not (
        len(table_dates) == len(completed) == len(treasury_completion) == len(excluded_dates) == 1
        and "取得条項(額面現金決済型)" in cb
        and "本有価証券報告書提出日現在、本新株予約権付社債の残高はない。" in cb
    ):
        return None
    try:
        if (
            _date_parts(table_dates[0][:3]) != period_end
            or _date_parts(table_dates[0][3:]) != filed
        ):
            return None
        delivered = _date_parts(completed[0][:3])
        excluded = _date_parts(excluded_dates[0])
        if (
            not period_end < delivered <= filed
            or _date_parts(treasury_completion[0]) != delivered
            or not period_end < excluded <= filed
        ):
            return None
        cash_million, shares = (int(value.replace(",", "")) for value in completed[0][3:])
        if not 0 < shares <= 2**53 or not 0 < cash_million <= 2**53 // 1_000_000:
            return None
        # The flattened Type5 table has no separator between quantities. Match
        # the independently stated share quantity before reading the adjacent
        # disposal amount; do not infer it from the price or cash consideration.
        share_text = re.escape(completed[0][-1])
        reported = re.findall(
            r"その他\(新株予約権付社債の取得に伴う自己株式の交付\)"
            + _TWO_PLACEHOLDERS
            + share_text
            + r"("
            + _NUMBER
            + r")保有自己株式数("
            + _NUMBER
            + r")"
            + _DASH
            + r"("
            + _NUMBER
            + r")"
            + _DASH,
            treasury,
        )
        if len(reported) != 1:
            return None
        disposal_million, old_treasury, partial_treasury = (
            int(value.replace(",", "")) for value in reported[0]
        )
        if (
            not 0 < disposal_million <= 2**53 // 1_000_000
            or not 0 < old_treasury < issued
            or not 0 <= partial_treasury < issued
            or old_treasury - shares != partial_treasury
        ):
            return None
    except ValueError:
        return None
    return EdinetCompletedPostPeriodTreasuryDisposal(
        period_start=period_start,
        period_end=period_end,
        filed_on=filed,
        delivered_on=delivered,
        period_end_ordinary_shares=issued,
        filing_date_ordinary_shares=issued,
        period_end_treasury_shares=old_treasury,
        reported_subsequent_treasury_shares=partial_treasury,
        ordinary_shares_delivered=shares,
        cash_consideration_yen=cash_million * 1_000_000,
        reported_disposal_amount_yen=disposal_million * 1_000_000,
        treasury_acquisitions_excluded_from=excluded,
        archive_sha256=hashlib.sha256(content).hexdigest(),
        archive_received_at_utc=archive_received_at_utc,
    )

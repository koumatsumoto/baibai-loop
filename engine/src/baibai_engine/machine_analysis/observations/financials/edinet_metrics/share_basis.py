"""Narrow primary evidence for a reported zero ordinary-share treasury balance."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetOrdinaryShareBasis,
)

_ANNUAL_NOTE = "jpcrp_cor:NotesRegardingIssuedSharesAndTreasurySharesTextBlock"
_YEAR_END = "jpcrp_cor:NumberOfIssuedSharesAsOfFiscalYearEndIssuedSharesTotalNumberOfSharesEtc"
_FILING_DATE = "jpcrp_cor:NumberOfIssuedSharesAsOfFilingDateIssuedSharesTotalNumberOfSharesEtc"
_SUMMARY = "jpcrp_cor:TotalNumberOfIssuedSharesSummaryOfBusinessResults"
_NOTE_CONTEXT: Final = "CurrentYearDuration_NonConsolidatedMember"
_ORDINARY = "FilingDateInstant_OrdinaryShareMember"
_FILING = "FilingDateInstant"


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
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", note))
    if (
        "発行済株式に関する事項" not in text
        or "普通株式" not in text
        or re.search(r"(?<![0-9])2\.?自己株式に関する事項該当事項はありません。?$", text) is None
    ):
        return None
    issued = _positive_shares(rows, _YEAR_END, _ORDINARY)
    # The total and ordinary class must agree. Two dated filing columns are
    # reported counts; the filing-date column can omit unreported option exercise.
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
    return EdinetOrdinaryShareBasis(
        issued_shares=issued,
        reported_filing_date_shares=issued,
        archive_sha256=hashlib.sha256(content).hexdigest(),
        treasury_shares=0,
        source_context=_NOTE_CONTEXT,
        method="annual_note_no_treasury",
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

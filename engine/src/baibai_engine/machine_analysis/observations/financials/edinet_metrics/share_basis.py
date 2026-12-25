"""Narrow primary evidence for a reported zero ordinary-share treasury balance."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Final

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

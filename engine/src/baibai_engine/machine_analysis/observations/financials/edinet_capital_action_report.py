"""Read an explicitly retained completed ordinary issuance/treasury-disposal report.

Only the observed original statutory form is supported, not arbitrary major
shareholder changes, corrections, current balances or selection.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from baibai_engine.data_collection.providers.edinet.archive_native import NativeArchive
from baibai_engine.data_collection.providers.edinet.list_native import NativeListReceipt
from baibai_engine.machine_analysis.observations.financials.edinet_facts.xbrl import (
    Instance,
    SourceFormatError,
)
from baibai_engine.machine_analysis.observations.financials.edinet_report_sources import (
    ExplicitReportForm,
    compact_text,
    element_text,
    text_block_fragment,
)

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element  # nosec B405 -- type only

_FORM = ExplicitReportForm("180", "053000", "190", "capital_pair", "第19条第2項第4号")
_DAY = r"([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日"
_AMOUNT = r"(0|[1-9][0-9]{0,2}(?:,[0-9]{3})+|[1-9][0-9]*)"
_REASON = (
    _DAY + r"を払込期日とする第三者割当による新株式の発行及び自己株式の処分により、"
    r"当社の主要株主及び主要株主である筆頭株主に異動がありましたので、"
    r"金融商品取引法第24条の5第4項及び企業内容等の開示に関する内閣府令"
    r"第19条第2項第4号の規定に基づき、本臨時報告書を提出するものであります。"
)
_BEFORE = (
    r"1\.異動前の総株主等の議決権に対する割合は、"
    + _DAY
    + r"現在の株主名簿に基づく当社の総株主の議決権の数"
    + _AMOUNT
    + r"個を分母として算出しております。当該議決権の数は、同日現在の発行済株式総数"
    + _AMOUNT
    + r"株から、当社が所有する自己株式"
    + _AMOUNT
    + r"株及び単元未満株式"
    + _AMOUNT
    + r"株を控除した"
    + _AMOUNT
    + r"株に係るものであります。"
)
_AFTER = (
    r"2\.異動後の総株主等の議決権に対する割合は、本第三者割当後の当社の総株主の議決権の数"
    + _AMOUNT
    + r"個を分母として算出しております。当該議決権の数は、本第三者割当後の発行済株式総数"
    + _AMOUNT
    + r"株から、当社が所有する自己株式"
    + _AMOUNT
    + r"株及び単元未満株式"
    + _AMOUNT
    + r"株を控除した"
    + _AMOUNT
    + r"株に係るものであり、上記\(注\)1の議決権の数"
    + _AMOUNT
    + r"個に、本第三者割当による新株式の発行に係る議決権の数"
    + _AMOUNT
    + r"個及び自己株式の処分に係る議決権の数"
    + _AMOUNT
    + r"個を加えたものであります。"
)


class ReportedOrdinaryShareCounts(BaseModel):
    """A dated report observation, not an independently updated current balance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    measured_on: date
    issued_shares: int
    treasury_shares: int
    ordinary_shares_ex_treasury: int
    odd_lot_shares_excluded_from_voting: int
    voting_shares: int
    voting_units: int


class EdinetCompletedOrdinaryPairReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    edinet_code: str
    doc_id: str
    doc_type: Literal["180"] = "180"
    submitted_at: AwareDatetime
    list_receipt_id: str
    list_day: date
    list_received_at: AwareDatetime
    list_sha256: str
    archive_sha256: str
    archive_received_at: AwareDatetime
    as_of: date
    known_at: AwareDatetime
    completed_on: date
    before_share_register: ReportedOrdinaryShareCounts
    after_reported_allocation: ReportedOrdinaryShareCounts
    issued_share_increase: int
    disposed_treasury_shares: int
    voting_unit_size: int
    read_semantics: Literal["explicit_original_dated_share_pair_not_latest"] = (
        "explicit_original_dated_share_pair_not_latest"
    )


def _date(parts: tuple[str, ...]) -> date:
    try:
        return date(*map(int, parts))
    except (TypeError, ValueError) as exc:
        raise SourceFormatError("capital_pair_date_invalid") from exc


def _report_instance(
    archive: NativeArchive, ticker: str, edinet: str, submitted: datetime
) -> tuple[Instance, str]:
    instance = _FORM.instance(archive, edinet, submitted)
    dei = _FORM.namespace(instance, "jpdei_cor", "jpdei")
    esr = _FORM.namespace(instance, "jpcrp-esr_cor", "jpcrp-esr")
    if (
        _FORM.fact(instance, dei, "EDINETCodeDEI") != edinet
        or _FORM.security_code(_FORM.fact(instance, dei, "SecurityCodeDEI")) != ticker
        or _FORM.fact(instance, dei, "AmendmentFlagDEI") != "false"
        or _FORM.fact(instance, dei, "ReportAmendmentFlagDEI") != "false"
        or _FORM.fact(instance, dei, "XBRLAmendmentFlagDEI") != "false"
        or _FORM.fact(instance, dei, "NumberOfSubmissionDEI") != "1"
        or compact_text(_FORM.fact(instance, dei, "DocumentTypeDEI")) != "第五号の三様式"
        or _FORM.fact(instance, esr, "FilingDateCoverPage") != submitted.date().isoformat()
    ):
        raise SourceFormatError("capital_pair_filing_identity_mismatch")
    return instance, esr


def _unique_paragraph(children: list[Element], prefix: str, pattern: str) -> re.Match[str]:
    matches = [
        node
        for child in children
        for node in child.iter("p")
        if element_text(node).startswith(prefix)
    ]
    match = (
        re.fullmatch(pattern, element_text(matches[0]))
        if len(matches) == 1 and matches[0] in children
        else None
    )
    if match is None:
        raise SourceFormatError("capital_pair_paragraph_unproved")
    return match


def _section(children: list[Element], heading: str) -> int:
    matches = [
        node for child in children for node in child.iter("p") if element_text(node) == heading
    ]
    if len(matches) != 1 or matches[0] not in children:
        raise SourceFormatError("capital_pair_section_unproved")
    return children.index(matches[0])


def _counts(on: date, parts: tuple[str, ...]) -> ReportedOrdinaryShareCounts:
    votes, issued, treasury, odd, voting = (int(value.replace(",", "")) for value in parts)
    if not (issued > treasury and voting > 0 and votes > 0 and issued - treasury - odd == voting):
        raise SourceFormatError("capital_pair_counts_unreconciled")
    return ReportedOrdinaryShareCounts(
        measured_on=on,
        issued_shares=issued,
        treasury_shares=treasury,
        ordinary_shares_ex_treasury=issued - treasury,
        odd_lot_shares_excluded_from_voting=odd,
        voting_shares=voting,
        voting_units=votes,
    )


def _read_pair(
    instance: Instance, esr: str, filed_on: date
) -> tuple[date, ReportedOrdinaryShareCounts, ReportedOrdinaryShareCounts, int]:
    reason = text_block_fragment(_FORM.fact(instance, esr, "ReasonForFilingTextBlock"))
    reason_paragraphs = [p for p in reason if p.tag == "p" and element_text(p)]
    match = (
        re.fullmatch(_REASON, element_text(reason_paragraphs[0]))
        if len(reason_paragraphs) == 1
        and element_text(reason) == element_text(reason_paragraphs[0])
        else None
    )
    if match is None:
        raise SourceFormatError("capital_pair_completion_reason_unproved")
    completed = _date(match.groups())
    changes = list(
        text_block_fragment(_FORM.fact(instance, esr, "ChangesInMajorShareholderTextBlock"))
    )
    section2 = _section(
        changes,
        "(2)当該異動の前後における当該主要株主の所有議決権の数及びその総株主等の議決権に対する割合",
    )
    section3 = _section(changes, "(3)当該異動の年月日")
    section4 = _section(changes, "(4)本報告書提出日現在の資本金の額及び発行済株式総数")
    if not section2 < section3 < section4:
        raise SourceFormatError("capital_pair_section_order_invalid")
    notes = changes[section2 + 1 : section3]
    prior_match = _unique_paragraph(notes, "1.異動前", _BEFORE)
    post_match = _unique_paragraph(notes, "2.異動後", _AFTER)
    past = _date(prior_match.groups()[:3])
    before = _counts(past, prior_match.groups()[3:])
    after = _counts(completed, post_match.groups()[:5])
    repeated_votes, issue_votes, disposal_votes = (
        int(value.replace(",", "")) for value in post_match.groups()[5:]
    )
    date_nodes = [
        node
        for child in changes[section3 + 1 : section4]
        for node in child.iter("p")
        if element_text(node)
    ]
    days = [re.fullmatch(_DAY, element_text(node)) for node in date_nodes]
    if (
        len(days) != 1
        or days[0] is None
        or date_nodes[0] not in changes[section3 + 1 : section4]
        or _date(days[0].groups()) != completed
        or completed != filed_on
        or past >= completed
    ):
        raise SourceFormatError("capital_pair_event_date_unproved")
    gross = [
        re.fullmatch(r"普通株式" + _AMOUNT + r"株", cells[1]) if len(cells) == 2 else None
        for section in changes[section4 + 1 :]
        for row in section.iter("tr")
        if (cells := [element_text(cell) for cell in row if cell.tag in {"td", "th"}])
        and cells[0] == "発行済株式総数"
    ]
    if (
        len(gross) != 1
        or gross[0] is None
        or int(gross[0][1].replace(",", "")) != after.issued_shares
    ):
        raise SourceFormatError("capital_pair_filing_ordinary_total_unproved")
    unit, remainder = divmod(before.voting_shares, before.voting_units)
    if (
        unit <= 0
        or remainder
        or after.voting_shares != after.voting_units * unit
        or before.odd_lot_shares_excluded_from_voting != after.odd_lot_shares_excluded_from_voting
        or repeated_votes != before.voting_units
        or issue_votes <= 0
        or disposal_votes <= 0
        or before.voting_units + issue_votes + disposal_votes != after.voting_units
        or after.issued_shares - before.issued_shares != issue_votes * unit
        or before.treasury_shares - after.treasury_shares != disposal_votes * unit
    ):
        raise SourceFormatError("capital_pair_voting_and_shares_unreconciled")
    return completed, before, after, unit


def read_completed_ordinary_pair_report(
    list_receipt: NativeListReceipt,
    archive: NativeArchive,
    *,
    as_of: date,
    known_at: datetime,
) -> EdinetCompletedOrdinaryPairReport:
    """Read one explicit supported original; no later corrections/ownership inference."""
    ticker, edinet, submitted = _FORM.source(list_receipt, archive, as_of, known_at)
    received = archive.metadata.received_at_utc
    assert received is not None
    instance, esr = _report_instance(archive, ticker, edinet, submitted)
    completed, before, after, unit = _read_pair(instance, esr, submitted.date())
    return EdinetCompletedOrdinaryPairReport(
        ticker=ticker,
        edinet_code=edinet,
        doc_id=archive.metadata.doc_id,
        submitted_at=submitted,
        list_receipt_id=list_receipt.receipt_id,
        list_day=list_receipt.doc_date,
        list_received_at=list_receipt.received_at,
        list_sha256=sha256(list_receipt.body_gzip).hexdigest(),
        archive_sha256=archive.metadata.sha256,
        archive_received_at=received,
        as_of=as_of,
        known_at=known_at,
        completed_on=completed,
        before_share_register=before,
        after_reported_allocation=after,
        issued_share_increase=after.issued_shares - before.issued_shares,
        disposed_treasury_shares=before.treasury_shares - after.treasury_shares,
        voting_unit_size=unit,
    )

"""Read expressly completed ordinary capital events in retained major-shareholder reports.

A filing-day gross total is distinct from a dated allocation pair and neither
is an independently updated current net balance.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from hashlib import sha256
from typing import TYPE_CHECKING

from baibai_engine.data_collection.providers.edinet.archive_native import NativeArchive
from baibai_engine.data_collection.providers.edinet.list_native import NativeListReceipt
from baibai_engine.machine_analysis.observations.financials.edinet_facts.xbrl import (
    Instance,
    SourceFormatError,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetCompletedOrdinaryIssueTotalReport,
    EdinetCompletedOrdinaryPairReport,
    EdinetCompletedOrdinaryReport,
    ReportedOrdinaryShareCounts,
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
_ISSUE_TOTAL_REASON = (
    _DAY + r"開催の当社取締役会において決議しました、[^、。()]+を割当先とする第三者割当による"
    r"新株式の発行\(以下「本第三者割当」といいます。\)に関し、"
    + _DAY
    + r"に払込手続が完了しました。これに伴い、当社の主要株主に異動がありましたので、"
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


def _read_issue_total(
    reason: Element, instance: Instance, esr: str, filed_on: date
) -> tuple[date, int]:
    children = [node for node in reason if element_text(node)]
    if (
        len(children) != 2
        or children[0].tag != "h3"
        or element_text(children[0]) != "1【提出理由】"
        or children[1].tag != "p"
        or element_text(reason) != element_text(children[0]) + element_text(children[1])
    ):
        raise SourceFormatError("capital_issue_completion_reason_unproved")
    completed_reason = re.fullmatch(_ISSUE_TOTAL_REASON, element_text(children[1]))
    if completed_reason is None:
        raise SourceFormatError("capital_issue_completion_reason_unproved")
    decided = _date(completed_reason.groups()[:3])
    completed = _date(completed_reason.groups()[3:])
    changes = list(
        text_block_fragment(_FORM.fact(instance, esr, "ChangesInMajorShareholderTextBlock"))
    )
    section3 = _section(changes, "(3)当該異動の年月日")
    section4 = _section(changes, "(4)本報告書提出日現在の資本金の額及び発行済株式総数")
    event_rows = [node for node in changes[section3 + 1 : section4] if element_text(node)]
    event_day = (
        re.fullmatch(_DAY, element_text(event_rows[0]))
        if len(event_rows) == 1 and event_rows[0].tag == "p"
        else None
    )
    if (
        not section3 < section4
        or event_day is None
        or _date(event_day.groups()) != completed
        or not decided <= completed == filed_on
    ):
        raise SourceFormatError("capital_issue_event_date_unproved")
    # This form reports the total as text, not an allocation/register table.
    # Section (2) computes voting rights from an older register; never convert
    # its voting units into issued, treasury, or ordinary net shares.
    rows = [node for node in changes[section4 + 1 :] if element_text(node)]
    if (
        len(rows) != 3
        or any(node.tag != "p" for node in rows)
        or re.fullmatch(r"資本金の額" + _AMOUNT + r"円", element_text(rows[0])) is None
        or element_text(rows[2]) != "以上"
    ):
        raise SourceFormatError("capital_issue_filing_ordinary_total_unproved")
    total = re.fullmatch(r"発行済株式総数普通株式" + _AMOUNT + r"株", element_text(rows[1]))
    if total is None or not 0 < (issued := int(total[1].replace(",", ""))) <= 2**53:
        raise SourceFormatError("capital_issue_filing_ordinary_total_unproved")
    return completed, issued


def read_completed_ordinary_capital_report(
    list_receipt: NativeListReceipt,
    archive: NativeArchive,
    *,
    as_of: date,
    known_at: datetime,
) -> EdinetCompletedOrdinaryReport:
    """Read the supported original without manufacturing missing share counts."""
    ticker, edinet, submitted = _FORM.source(list_receipt, archive, as_of, known_at)
    received = archive.metadata.received_at_utc
    assert received is not None
    instance, esr = _report_instance(archive, ticker, edinet, submitted)
    reason = text_block_fragment(_FORM.fact(instance, esr, "ReasonForFilingTextBlock"))
    # A gross-only form has its reason heading in the escaped text block.
    # Do not fall back to it after a malformed or unproved allocation pair.
    common = {
        "ticker": ticker,
        "edinet_code": edinet,
        "doc_id": archive.metadata.doc_id,
        "submitted_at": submitted,
        "list_receipt_id": list_receipt.receipt_id,
        "list_day": list_receipt.doc_date,
        "list_received_at": list_receipt.received_at,
        "list_sha256": sha256(list_receipt.body_gzip).hexdigest(),
        "archive_sha256": archive.metadata.sha256,
        "archive_received_at": received,
        "as_of": as_of,
        "known_at": known_at,
    }
    report: EdinetCompletedOrdinaryReport
    if len(reason) and reason[0].tag == "h3":
        completed, issued = _read_issue_total(reason, instance, esr, submitted.date())
        report = EdinetCompletedOrdinaryIssueTotalReport.model_validate(
            {**common, "completed_on": completed, "issued_shares": issued}
        )
    else:
        completed, before, after, unit = _read_pair(instance, esr, submitted.date())
        report = EdinetCompletedOrdinaryPairReport.model_validate(
            {
                **common,
                "completed_on": completed,
                "before_share_register": before,
                "after_reported_allocation": after,
                "issued_share_increase": after.issued_shares - before.issued_shares,
                "disposed_treasury_shares": before.treasury_shares - after.treasury_shares,
                "voting_unit_size": unit,
            }
        )
    if report.after_as_of(as_of):
        raise SourceFormatError("capital_report_receipt_after_as_of")
    return report

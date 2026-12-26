"""One explicitly retained Japanese issuer's monthly treasury-share report.

The statutory stock observation is not a fiscal statement or a buyback plan.
The native type-1 instance preserves table cells in escaped XHTML which the
CSV text-block translation can flatten. This reader neither selects the latest
report across documents nor projects any past or current financial statement.
"""

from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import date, datetime
from hashlib import sha256
from typing import Literal
from xml.etree.ElementTree import Element
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict

from baibai_engine.data_collection.providers.edinet.archive_native import NativeArchive
from baibai_engine.data_collection.providers.edinet.fields import (
    filing_submitted_at,
    is_usable_filing_status,
    parse_sec_code,
)
from baibai_engine.data_collection.providers.edinet.list_native import NativeListReceipt
from baibai_engine.data_collection.providers.edinet.list_projection import decode_list_response
from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError
from baibai_engine.machine_analysis.observations.financials.edinet_facts.xbrl import (
    XSI,
    Instance,
    SourceFormatError,
    read_instance,
    xml_root,
)

_JST = ZoneInfo("Asia/Tokyo")
_CONTEXT = "FilingDateInstant"
_DAY = r"([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日"


class ReportedTreasuryPurchase(BaseModel):
    """One execution disclosed by the issuer, not a confirmed cash settlement."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    trade_date: date
    quantity: int
    consideration_yen: int
    basis: Literal["trade_date"] = "trade_date"
    resolution: Literal["board", "shareholders"]


class EdinetOwnShareReport(BaseModel):
    """An original report's settlement-basis month-end stock and trade observations."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    edinet_code: str
    doc_id: str
    doc_type: Literal["220"] = "220"
    submitted_at: AwareDatetime
    list_receipt_id: str
    list_day: date
    list_received_at: AwareDatetime
    list_sha256: str
    archive_sha256: str
    archive_received_at: AwareDatetime
    as_of: date
    known_at: AwareDatetime
    month_start: date
    month_end: date
    share_class: Literal["ordinary"] = "ordinary"
    issued_shares: int
    treasury_shares: int
    ordinary_shares: int
    settlement_basis: Literal["settlement_date"] = "settlement_date"
    treasury_includes_odd_lots: bool | None
    purchases: tuple[ReportedTreasuryPurchase, ...] | None
    purchase_evidence_unavailable_reason: str | None
    disposals_reported_none: bool | None


def _compact(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def _text(element: Element) -> str:
    return _compact("".join(element.itertext()))


def _namespace(instance: Instance, prefix: str, taxonomy: str) -> str:
    uri = instance.namespaces.get(prefix, "")
    if not re.fullmatch(
        rf"http://disclosure\.edinet-fsa\.go\.jp/taxonomy/{taxonomy}/[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}/{prefix}",
        uri,
    ):
        raise SourceFormatError("own_shares_taxonomy_unsupported")
    return uri


def _fact(instance: Instance, uri: str, name: str) -> str:
    facts = instance.root.findall(f"{{{uri}}}{name}")
    if (
        len(facts) != 1
        or facts[0].get("contextRef") != _CONTEXT
        or facts[0].get(f"{{{XSI}}}nil") in {"true", "1"}
        or len(facts[0]) != 0
        or not facts[0].text
    ):
        raise SourceFormatError("own_shares_fact_absent_or_ambiguous:" + name)
    return facts[0].text or ""


def _fragment(value: str) -> Element:
    # Escaped XHTML is a second XML document. Use the same bounded, DTD-free parser.
    return xml_root(("<root>" + value + "</root>").encode("utf-8"))[0]


def _dates(value: str) -> tuple[date, date]:
    match = re.fullmatch(r"自" + _DAY + r"至" + _DAY, _compact(value))
    if not match:
        raise SourceFormatError("own_shares_reporting_period_unknown")
    try:
        y1, m1, d1, y2, m2, d2 = map(int, match.groups())
        start, end = date(y1, m1, d1), date(y2, m2, d2)
    except ValueError as exc:
        raise SourceFormatError("own_shares_reporting_period_invalid") from exc
    if start.day != 1 or (y1, m1) != (y2, m2) or end.day != calendar.monthrange(y2, m2)[1]:
        raise SourceFormatError("own_shares_reporting_period_not_calendar_month")
    return start, end


def _heading_date(fragment: Element, expected: date) -> None:
    dates = {
        match.groups()
        for cell in fragment.iter("td")
        if (match := re.fullmatch(_DAY + "現在", _text(cell)))
    }
    if len(dates) != 1 or tuple(map(int, next(iter(dates)))) != (
        expected.year,
        expected.month,
        expected.day,
    ):
        raise SourceFormatError("own_shares_table_date_mismatch")


def _rows(table: Element) -> list[tuple[str, ...]]:
    # In the observed form, cell boundaries survive colspans; no inference from
    # merged text, and no generic reconstruction of arbitrary spanning layouts.
    return [
        tuple(_text(cell) for cell in row if cell.tag in {"td", "th"})
        for section in table
        if section.tag in {"thead", "tbody"}
        for row in section.findall("tr")
    ]


def _table_rows(fragment: Element, header: tuple[str, ...]) -> list[tuple[str, ...]]:
    matches: list[list[tuple[str, ...]]] = []
    for table in fragment.iter("table"):
        rows = _rows(table)
        if rows and rows[0] == header:
            matches.append(rows[1:])
    if len(matches) != 1:
        raise SourceFormatError("own_shares_table_header_missing_or_ambiguous")
    return matches[0]


def _amount(value: str) -> int:
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)", value):
        raise SourceFormatError("own_shares_amount_unknown")
    return int(value.replace(",", ""))


def _holding(fragment: Element, month_end: date) -> tuple[int, int, bool | None]:
    _heading_date(fragment, month_end)
    rows = _table_rows(fragment, ("報告月末日における保有状況", "株式数(株)"))
    fields: dict[str, int] = {}
    for name in ("発行済株式総数", "保有自己株式数"):
        matches = [row for row in rows if row and row[0] == name]
        if len(matches) != 1 or len(matches[0]) != 2:
            raise SourceFormatError("own_shares_holding_pair_missing_or_ambiguous")
        fields[name] = _amount(matches[0][1])
    issued, treasury = fields["発行済株式総数"], fields["保有自己株式数"]
    if not 0 <= treasury < issued:
        raise SourceFormatError("own_shares_invalid_issued_treasury_pair")
    content = _text(fragment)
    if "「保有自己株式数」は、受渡日基準で記載しております。" not in content:
        raise SourceFormatError("own_shares_settlement_basis_unknown")
    return (
        issued,
        treasury,
        True if "単元未満株式の買取請求により取得した自己株式を含んで" in content else None,
    )


def _explicit_none(fragment: Element) -> bool:
    return next(fragment.iter("table"), None) is None and any(
        _text(p) == "該当事項はありません。" for p in fragment.iter("p")
    )


def _purchase_date(value: str, start: date, end: date) -> date:
    matched = re.fullmatch(r"([0-9]{1,2})月([0-9]{1,2})日", value)
    if not matched:
        raise SourceFormatError("own_shares_trade_date_unknown")
    try:
        day = date(start.year, int(matched[1]), int(matched[2]))
    except ValueError as exc:
        raise SourceFormatError("own_shares_trade_date_invalid") from exc
    if not start <= day <= end:
        raise SourceFormatError("own_shares_trade_outside_report_month")
    return day


def _purchases(
    fragment: Element,
    start: date,
    end: date,
    resolution: Literal["board", "shareholders"],
) -> tuple[ReportedTreasuryPurchase, ...]:
    if _explicit_none(fragment):
        return ()
    _heading_date(fragment, end)
    if "「報告月における取得自己株式(取得日)」は、約定日基準で記載しております。" not in _text(
        fragment
    ):
        raise SourceFormatError("own_shares_trade_basis_unknown")
    rows = _table_rows(fragment, ("区分", "株式数(株)", "価額の総額(円)"))
    trades: list[ReportedTreasuryPurchase] = []
    totals: list[tuple[int, int]] = []
    for row in rows:
        if row and row[0] in {"報告月における取得自己株式(取得日)", "計"} and len(row) != 4:
            raise SourceFormatError("own_shares_purchase_row_shape_unknown")
        if len(row) == 4 and row[0] == "報告月における取得自己株式(取得日)":
            q, v = _amount(row[2]), _amount(row[3])
            if q <= 0 or v <= 0:
                raise SourceFormatError("own_shares_trade_amount_unknown")
            trades.append(
                ReportedTreasuryPurchase(
                    trade_date=_purchase_date(row[1], start, end),
                    quantity=q,
                    consideration_yen=v,
                    resolution=resolution,
                )
            )
        elif len(row) == 4 and row[0] == "計":
            totals.append((_amount(row[2]), _amount(row[3])))
    if len(totals) != 1 or totals[0] != (
        sum(row.quantity for row in trades),
        sum(row.consideration_yen for row in trades),
    ):
        raise SourceFormatError("own_shares_monthly_purchase_totals_unreconciled")
    return tuple(trades)


def _security_code(value: object) -> str:
    try:
        return parse_sec_code(value)
    except EDINETProviderError as exc:
        raise SourceFormatError("own_shares_security_identity_invalid") from exc


def _required_source(
    receipt: NativeListReceipt,
    archive: NativeArchive,
    as_of: date,
    known_at: datetime,
) -> tuple[str, str, datetime]:
    meta = archive.metadata
    received = meta.received_at_utc
    if (
        known_at.utcoffset() is None
        or as_of > known_at.astimezone(_JST).date()
        or received is None
        or received > known_at
        or receipt.received_at > known_at
        or meta.source_type != 1
    ):
        raise SourceFormatError("own_shares_source_time_or_type_invalid")
    rows = decode_list_response(receipt.decoded().body, doc_date=receipt.doc_date)[1]
    matched = [row for row in rows if row.get("docID") == meta.doc_id]
    if len(matched) != 1:
        raise SourceFormatError("own_shares_list_identity_missing_or_ambiguous")
    row = matched[0]
    # Explicit original only. A correction can be a partial amendment; never
    # read it as a complete replacement or call this original the latest report.
    if (
        row.get("docTypeCode") != "220"
        or row.get("ordinanceCode") != "010"
        or row.get("formCode") != "170000"
        or row.get("parentDocID") is not None
        or row.get("docInfoEditStatus") != "0"
        or row.get("xbrlFlag") != "1"
        or not is_usable_filing_status(
            row.get("legalStatus"), row.get("disclosureStatus"), row.get("withdrawalStatus")
        )
    ):
        raise SourceFormatError("own_shares_original_list_source_unsupported")
    if any(
        other.get("parentDocID") == meta.doc_id
        and (other.get("docTypeCode") == "230" or other.get("withdrawalStatus") == "1")
        for other in rows
    ):
        raise SourceFormatError("own_shares_known_correction_or_withdrawal")
    ticker = _security_code(row.get("secCode"))
    edinet = row.get("edinetCode")
    if not isinstance(edinet, str) or not re.fullmatch(r"E[0-9]{5}", edinet):
        raise SourceFormatError("own_shares_issuer_identity_missing")
    submitted_value = row.get("submitDateTime")
    if not isinstance(submitted_value, str):
        raise SourceFormatError("own_shares_submission_unknown")
    submitted = filing_submitted_at(submitted_value)
    if (
        submitted.date() != receipt.doc_date
        or submitted.date() > as_of
        or submitted > receipt.received_at
        or submitted > received
    ):
        raise SourceFormatError("own_shares_submission_time_mismatch")
    return ticker, edinet, submitted


def read_own_share_report(
    list_receipt: NativeListReceipt,
    archive: NativeArchive,
    *,
    as_of: date,
    known_at: datetime,
) -> EdinetOwnShareReport:
    """Read one source-verified original 220 report, not a current-capital resolver."""
    ticker, edinet, submitted = _required_source(list_receipt, archive, as_of, known_at)
    received = archive.metadata.received_at_utc
    assert received is not None  # checked in _required_source
    instance = read_instance(archive.content, include_labels=False)
    context = instance.contexts.get(_CONTEXT)
    if (
        context is None
        or context.issuer_id != edinet + "-000"
        or context.period_start is not None
        or context.period_end != submitted.date().isoformat()
        or context.dimensions
    ):
        raise SourceFormatError("own_shares_filing_context_mismatch")
    dei = _namespace(instance, "jpdei_cor", "jpdei")
    sbr = _namespace(instance, "jpcrp-sbr_cor", "jpcrp-sbr")
    if (
        _fact(instance, dei, "EDINETCodeDEI") != edinet
        or _security_code(_fact(instance, dei, "SecurityCodeDEI")) != ticker
        or _fact(instance, dei, "AmendmentFlagDEI") != "false"
        or _compact(_fact(instance, dei, "DocumentTypeDEI")) != "第十七号様式"
        or _fact(instance, sbr, "FilingDateCoverPage") != submitted.date().isoformat()
    ):
        raise SourceFormatError("own_shares_filing_identity_mismatch")
    if _text(_fragment(_fact(instance, sbr, "ClassesOfSharesTextBlock"))) != "株式の種類普通株式":
        raise SourceFormatError("own_shares_ordinary_class_unproved")
    start, end = _dates(_fact(instance, sbr, "ReportingPeriodCoverPage"))
    if end >= submitted.date() or end > as_of:
        raise SourceFormatError("own_shares_month_after_cutoff")
    issued, treasury, includes_odd_lots = _holding(
        _fragment(_fact(instance, sbr, "HoldingOfTreasurySharesTextBlock")), end
    )
    purchase_reason: str | None = None
    purchases: tuple[ReportedTreasuryPurchase, ...] | None = None
    try:
        purchases = (
            *_purchases(
                _fragment(
                    _fact(
                        instance, sbr, "AcquisitionsByResolutionOfBoardOfDirectorsMeetingTextBlock"
                    )
                ),
                start,
                end,
                "board",
            ),
            *_purchases(
                _fragment(
                    _fact(instance, sbr, "AcquisitionsByResolutionOfShareholdersMeetingTextBlock")
                ),
                start,
                end,
                "shareholders",
            ),
        )
    except SourceFormatError as error:
        purchase_reason = str(error)
    try:
        disposals_none = (
            _explicit_none(_fragment(_fact(instance, sbr, "DisposalsOfTreasurySharesTextBlock")))
            or None
        )
    except SourceFormatError:
        disposals_none = None
    return EdinetOwnShareReport(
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
        month_start=start,
        month_end=end,
        issued_shares=issued,
        treasury_shares=treasury,
        ordinary_shares=issued - treasury,
        treasury_includes_odd_lots=includes_odd_lots,
        purchases=purchases,
        purchase_evidence_unavailable_reason=purchase_reason,
        disposals_reported_none=disposals_none,
    )

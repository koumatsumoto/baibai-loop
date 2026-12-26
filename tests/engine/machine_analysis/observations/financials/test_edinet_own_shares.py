"""Synthetic legal-form structure, anonymized values; no retained original in Git."""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime
from html import escape
from typing import Any, Literal

import pytest

from baibai_engine.data_collection.providers.edinet.archive_native import NativeArchive
from baibai_engine.data_collection.providers.edinet.list_native import NativeListReceipt
from baibai_engine.data_collection.providers.edinet.models import EdinetResponse
from baibai_engine.machine_analysis.observations.financials.edinet_facts.xbrl import (
    SourceFormatError,
)
from baibai_engine.machine_analysis.observations.financials.edinet_own_shares import (
    EdinetOwnShareReport,
    read_own_share_report,
)

_DOC_ID = "STEST220"
_LIST_DAY = date(2026, 4, 1)
_AS_OF = date(2026, 4, 2)
_CUTOFF = datetime(2026, 4, 2, 4, tzinfo=UTC)
_LIST_TIME = datetime(2026, 4, 1, 1, tzinfo=UTC)
_ARCHIVE_TIME = datetime(2026, 4, 2, 1, tzinfo=UTC)
_HEADING = "<table><tbody><tr><td>2026年3月31日現在</td></tr></tbody></table>"
_HOLDING = (
    _HEADING
    + "<table><thead><tr><td>報告月末日における保有状況</td><td>株式数（株）</td></tr></thead>"
    "<tbody><tr><td>発行済株式総数</td><td>1,000,000</td></tr>"
    "<tr><td>保有自己株式数</td><td>50,003</td></tr></tbody></table>"
    "<p>（注）１．「保有自己株式数」は、受渡日基準で記載しております。</p>"
    "<p>２．「保有自己株式数」には、単元未満株式の買取請求により取得した自己株式を含んでおります。</p>"
)
_BOARD = (
    _HEADING
    + "<table><thead><tr><td>区分</td><td colspan='2'>株式数（株）</td><td>価額の総額（円）</td>"
    "</tr></thead><tbody>"
    "<tr><td>取締役会での決議状況</td><td colspan='2'>20,000</td><td>30,000,000</td></tr>"
    "<tr><td>報告月における取得自己株式（取得日）</td><td>3月16日</td><td>1,000</td><td>1,200,000</td></tr>"
    "<tr><td>計</td><td>－</td><td>1,000</td><td>1,200,000</td></tr>"
    "<tr><td>報告月末現在の累計取得自己株式</td><td colspan='2'>3,000</td><td>3,600,000</td></tr>"
    "<tr><td>自己株式取得の進捗状況（％）</td><td colspan='2'>15.0</td><td>12.0</td></tr>"
    "</tbody></table><p>「取得期間」及び「報告月における取得自己株式（取得日）」は、約定日基準で記載しております。</p>"
)
_NONE = "<p>該当事項はありません。</p>"


def _fact(prefix: str, name: str, text: str) -> str:
    return f'<{prefix}:{name} contextRef="FilingDateInstant">{escape(text)}</{prefix}:{name}>'


def _xbrl(
    *,
    holding: str = _HOLDING,
    board: str = _BOARD,
    shareholders: str = _NONE,
    disposals: str = _NONE,
    share_class: str = "普通株式",
    cover: str = "自　2026年3月１日　至　2026年3月31日",
) -> str:
    dei = "jpdei_cor"
    sbr = "jpcrp-sbr_cor"
    facts = [
        _fact(dei, "EDINETCodeDEI", "E12345"),
        _fact(dei, "SecurityCodeDEI", "12340"),
        _fact(dei, "AmendmentFlagDEI", "false"),
        _fact(dei, "DocumentTypeDEI", "第十七号様式"),
        _fact(sbr, "FilingDateCoverPage", _LIST_DAY.isoformat()),
        _fact(sbr, "ClassesOfSharesTextBlock", "<span>株式の種類</span>　" + share_class),
        _fact(sbr, "ReportingPeriodCoverPage", cover),
        _fact(sbr, "HoldingOfTreasurySharesTextBlock", holding),
        _fact(sbr, "AcquisitionsByResolutionOfBoardOfDirectorsMeetingTextBlock", board),
        _fact(sbr, "AcquisitionsByResolutionOfShareholdersMeetingTextBlock", shareholders),
        _fact(sbr, "DisposalsOfTreasurySharesTextBlock", disposals),
    ]
    return (
        '<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" '
        'xmlns:jpdei_cor="http://disclosure.edinet-fsa.go.jp/taxonomy/jpdei/2013-08-31/jpdei_cor" '
        'xmlns:jpcrp-sbr_cor="http://disclosure.edinet-fsa.go.jp/taxonomy/jpcrp-sbr/2021-11-01/jpcrp-sbr_cor">'
        '<xbrli:context id="FilingDateInstant"><xbrli:entity>'
        '<xbrli:identifier scheme="http://disclosure.edinet-fsa.go.jp">E12345-000</xbrli:identifier>'
        "</xbrli:entity><xbrli:period><xbrli:instant>2026-04-01</xbrli:instant></xbrli:period>"
        "</xbrli:context>" + "".join(facts) + "</xbrli:xbrl>"
    )


def own_share_inputs(
    *,
    row_changes: dict[str, Any] | None = None,
    extra_rows: tuple[dict[str, Any], ...] = (),
    transform: Callable[[str], str] = lambda text: text,
    list_received_at: datetime = _LIST_TIME,
    archive_received_at: datetime = _ARCHIVE_TIME,
    source_type: Literal[1, 5] = 1,
    xml_options: dict[str, str] | None = None,
) -> tuple[NativeListReceipt, NativeArchive]:
    row = {
        "seqNumber": 1,
        "docID": _DOC_ID,
        "edinetCode": "E12345",
        "secCode": "12340",
        "docTypeCode": "220",
        "ordinanceCode": "010",
        "formCode": "170000",
        "periodStart": None,
        "periodEnd": None,
        "submitDateTime": "2026-04-01 09:19",
        "parentDocID": None,
        "legalStatus": "1",
        "withdrawalStatus": "0",
        "docInfoEditStatus": "0",
        "disclosureStatus": "0",
        "xbrlFlag": "1",
        "csvFlag": "1",
    } | (row_changes or {})
    rows = [row, *extra_rows]
    payload = {
        "metadata": {
            "parameter": {"date": _LIST_DAY.isoformat()},
            "resultset": {"count": len(rows)},
            "status": "200",
        },
        "results": rows,
    }
    receipt = NativeListReceipt.from_response(
        _LIST_DAY,
        EdinetResponse(list_received_at, json.dumps(payload).encode()),
        receipt_id="00000000000000000000000000000001",
    )
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        z.writestr("XBRL/PublicDoc/synthetic.xbrl", transform(_xbrl(**(xml_options or {}))))
    assert source_type in (1, 5)
    archive = NativeArchive.from_response(
        _DOC_ID,
        source_type,
        EdinetResponse(archive_received_at, raw.getvalue()),
    )
    return receipt, archive


def _read(**kwargs: Any) -> EdinetOwnShareReport:
    return read_own_share_report(*own_share_inputs(**kwargs), as_of=_AS_OF, known_at=_CUTOFF)


def test_current_month_is_not_filing_date_and_trade_is_not_settlement_or_plan():
    receipt, archive = own_share_inputs()
    report = read_own_share_report(receipt, archive, as_of=_AS_OF, known_at=_CUTOFF)
    assert report.doc_id == _DOC_ID
    assert report.ticker == "1234"
    assert report.month_start == date(2026, 3, 1)
    assert report.month_end == date(2026, 3, 31)
    assert report.submitted_at.date() == _LIST_DAY
    assert report.issued_shares == 1_000_000
    assert report.treasury_shares == 50_003
    assert report.ordinary_shares == 949_997
    assert report.settlement_basis == "settlement_date"
    assert report.treasury_includes_odd_lots is True
    assert report.purchases is not None
    assert len(report.purchases) == 1
    assert report.purchases[0].trade_date == date(2026, 3, 16)
    assert report.purchases[0].quantity == 1_000
    assert report.purchases[0].consideration_yen == 1_200_000
    assert report.purchases[0].basis == "trade_date"
    assert report.purchases[0].resolution == "board"
    assert report.original_disposals_reported_none is True
    assert report.archive_sha256 == archive.metadata.sha256
    assert report.archive_received_at == _ARCHIVE_TIME
    assert report.list_received_at == _LIST_TIME


@pytest.mark.parametrize(
    "changes",
    [
        {"docTypeCode": "230", "parentDocID": "STEST219"},
        {"parentDocID": "STEST219"},
        {"withdrawalStatus": "2"},
        {"docInfoEditStatus": "2"},
        {"disclosureStatus": "2"},
        {"legalStatus": "0"},
        {"xbrlFlag": "0"},
        {"formCode": "180000"},
        {"secCode": None},
        {"docID": "STEST999"},
    ],
)
def test_unsupported_original_or_known_amendment_is_not_accepted(changes):
    with pytest.raises(SourceFormatError):
        _read(row_changes=changes)


def test_known_same_list_correction_prevents_an_original_being_read_as_source():
    correction = {"seqNumber": 2, "docID": "STEST230", "docTypeCode": "230", "parentDocID": _DOC_ID}
    with pytest.raises(SourceFormatError, match="known_correction"):
        _read(extra_rows=(correction,))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"archive_received_at": datetime(2026, 4, 2, 5, tzinfo=UTC)},
        {"list_received_at": datetime(2026, 4, 2, 5, tzinfo=UTC)},
        {"source_type": 5},
    ],
)
def test_receipt_clock_and_source_kind_must_be_available(kwargs):
    with pytest.raises(SourceFormatError, match="source_time_or_type"):
        _read(**kwargs)


def test_explicit_asof_and_known_at_are_not_inferred():
    with pytest.raises(SourceFormatError, match="submission_time"):
        read_own_share_report(*own_share_inputs(), as_of=date(2026, 3, 31), known_at=_CUTOFF)
    with pytest.raises(SourceFormatError, match="source_time_or_type"):
        read_own_share_report(*own_share_inputs(), as_of=_AS_OF, known_at=datetime(2026, 4, 2, 3))  # noqa: DTZ001


@pytest.mark.parametrize(
    "transform",
    [
        lambda value: value.replace("E12345-000", "E12346-000"),
        lambda value: value.replace(">12340<", ">12350<"),
        lambda value: value.replace(">false<", ">true<"),
        lambda value: value.replace('contextRef="FilingDateInstant"', 'contextRef="OtherInstant"'),
        lambda value: value.replace(">2026-04-01</xbrli:instant>", ">2026-03-31</xbrli:instant>"),
    ],
)
def test_other_issuer_wrong_context_or_amendment_is_not_ordinary_share_fact(transform):
    with pytest.raises(SourceFormatError):
        _read(transform=transform)


@pytest.mark.parametrize(
    "options",
    [
        {"share_class": "優先株式"},
        {"cover": "自　2026年3月2日　至　2026年3月31日"},
        {"holding": _HOLDING.replace("3月31日現在", "3月30日現在")},
        {"holding": _HOLDING.replace("株式数（株）", "株式数（千株）")},
        {"holding": _HOLDING.replace("50,003", "1,000,000")},
        {"holding": _HOLDING.replace("50,003", "-")},
        {"holding": _HOLDING.replace("受渡日基準", "約定日基準")},
        {
            "holding": _HOLDING.replace(
                "</tbody></table><p>",
                "<tr><td>発行済株式総数</td><td>1</td></tr></tbody></table><p>",
            )
        },
        {"holding": "<!DOCTYPE root [<!ENTITY x SYSTEM 'file:///not-read'>]><p>&x;</p>"},
    ],
)
def test_missing_or_uncertain_month_end_pair_is_rejected(options):
    with pytest.raises(SourceFormatError):
        _read(xml_options=options)


@pytest.mark.parametrize(
    "board",
    [
        _BOARD.replace("<td>1,000</td><td>1,200,000</td></tr>", "<td>10001,200,000</td></tr>", 1),
        _BOARD.replace("3月16日</td>", "2月16日</td>"),
        _BOARD.replace("約定日基準", "受渡日基準"),
        _BOARD.replace("計</td><td>－</td><td>1,000", "計</td><td>－</td><td>900"),
        _BOARD.replace("<td>価額の総額（円）</td>", "<td>価額の総額（千円）</td>"),
    ],
)
def test_uncertain_trade_amount_does_not_erase_a_valid_month_end_pair(board):
    result = _read(xml_options={"board": board})
    assert result.ordinary_shares == 949_997
    assert result.purchases is None
    assert result.purchase_evidence_unavailable_reason is not None


def test_explicit_no_acquisition_is_not_unknown_and_missing_disposition_is_unknown():
    result = _read(xml_options={"board": _NONE, "disposals": "<p>別の情報</p>"})
    assert result.purchases == ()
    assert result.purchase_evidence_unavailable_reason is None
    assert result.original_disposals_reported_none is None


def test_unknown_odd_lot_note_does_not_invent_false():
    result = _read(xml_options={"holding": _HOLDING.split("<p>２．")[0]})
    assert result.ordinary_shares == 949_997
    assert result.treasury_includes_odd_lots is None


_ALT_HOLDING = (
    "<table><tr><td colspan='2'>2026年3月31日現在</td></tr>"
    "<tr><td>報告月末日における保有状況</td><td>株式数(株)</td></tr>"
    "<tr><td>発行済株式総数</td><td>1,000,000</td></tr>"
    "<tr><td>保有自己株式数</td><td>50,003</td></tr></table>"
    "<p>保有自己株式数には、単元未満株式の買取りにより取得した自己株式を含んでおります。</p>"
)
_ALT_BOARD = (
    "<table><tr><td colspan='4'>2026年3月31日現在</td></tr>"
    "<tr><td>区分</td><td colspan='2'>株式数(株)</td><td>価額の総額(円)</td></tr>"
    "<tr><td>取締役会での決議状況</td><td></td><td>20,000</td><td>30,000,000</td></tr>"
    "<tr><td>報告月における取得自己株式(取得日)</td><td>3月16日</td><td>1,000</td><td>1,200,000</td></tr>"
    "<tr><td></td><td>3月17日</td><td>200</td><td>230,000</td></tr>"
    "<tr><td>計</td><td>―</td><td>1,200</td><td>1,430,000</td></tr>"
    "<tr><td>報告月末現在の累計取得自己株式</td><td></td><td>3,000</td><td>3,600,000</td></tr>"
    "</table><p>（注）１．取得日は約定日ベースで記載しております。</p>"
)
_DISPOSAL = (
    "<table><tr><td colspan='4'>2026年3月31日現在</td></tr>"
    "<tr><td>区分</td><td colspan='2'>報告月における処分株式数(株)</td><td>処分価額の総額(円)</td></tr>"
    "<tr><td>引き受ける者の募集を行った取得自己株式</td><td>(処分日)3月1日</td><td>20</td><td>25,000</td></tr>"
    "<tr><td>計</td><td>―</td><td>20</td><td>25,000</td></tr>"
    "<tr><td>消却の処分を行った取得自己株式</td><td>(消却日)－月－日</td><td>―</td><td>―</td></tr>"
    "<tr><td>計</td><td>―</td><td></td><td>―</td></tr>"
    "<tr><td>合併、株式交換、株式交付、会社分割に係る移転を行った取得自己株式</td><td>(移転日)－月－日</td><td></td><td>―</td></tr>"
    "<tr><td>計</td><td>―</td><td></td><td></td></tr>"
    "<tr><td>その他</td><td>(処分日)－月－日</td><td></td><td></td></tr>"
    "<tr><td>計</td><td>―</td><td></td><td></td></tr>"
    "<tr><td>合計</td><td></td><td>20</td><td>25,000</td></tr></table>"
)
_CORRECTION_DAY = date(2026, 4, 3)
_CORRECTION_TIME = datetime(2026, 4, 3, 2, tzinfo=UTC)
_CORRECTION_ID = "STEST230"


def linked_own_share_inputs(
    *,
    correction_row_changes: dict[str, Any] | None = None,
    correction_transform: Callable[[str], str] = lambda text: text,
    correction_options: dict[str, str] | None = None,
    original_options: dict[str, str] | None = None,
) -> tuple[NativeListReceipt, NativeArchive, NativeListReceipt, NativeArchive]:
    """Synthetic first amendment of an otherwise identical retained original instance."""
    options = {"holding": _ALT_HOLDING, "board": _ALT_BOARD} | (original_options or {})
    original_receipt, original_archive = own_share_inputs(xml_options=options)
    row = {
        "seqNumber": 1,
        "docID": _CORRECTION_ID,
        "edinetCode": "E12345",
        "secCode": "12340",
        "docTypeCode": "230",
        "ordinanceCode": "010",
        "formCode": "170001",
        "periodStart": None,
        "periodEnd": None,
        "submitDateTime": "2026-04-03 09:19",
        "parentDocID": _DOC_ID,
        "legalStatus": "1",
        "withdrawalStatus": "0",
        "docInfoEditStatus": "0",
        "disclosureStatus": "0",
        "xbrlFlag": "1",
    } | (correction_row_changes or {})
    payload = {
        "metadata": {
            "parameter": {"date": _CORRECTION_DAY.isoformat()},
            "resultset": {"count": 1},
            "status": "200",
        },
        "results": [row],
    }
    correction_receipt = NativeListReceipt.from_response(
        _CORRECTION_DAY,
        EdinetResponse(datetime(2026, 4, 3, 1, tzinfo=UTC), json.dumps(payload).encode()),
        receipt_id="00000000000000000000000000000002",
    )
    x = _xbrl(**(options | {"disposals": _DISPOSAL} | (correction_options or {})))
    x = x.replace("2026-04-01</xbrli:instant>", "2026-04-03</xbrli:instant>").replace(
        ">false</jpdei_cor:AmendmentFlagDEI>", ">true</jpdei_cor:AmendmentFlagDEI>"
    )
    x = x.replace(
        "</xbrli:xbrl>",
        "".join(
            (
                _fact("jpdei_cor", "IdentificationOfDocumentSubjectToAmendmentDEI", _DOC_ID),
                _fact("jpdei_cor", "ReportAmendmentFlagDEI", "true"),
                _fact("jpdei_cor", "XBRLAmendmentFlagDEI", "false"),
                _fact("jpdei_cor", "NumberOfSubmissionDEI", "2"),
            )
        )
        + "</xbrli:xbrl>",
    )
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        z.writestr("XBRL/PublicDoc/synthetic-amendment.xbrl", correction_transform(x))
    correction_archive = NativeArchive.from_response(
        _CORRECTION_ID, 1, EdinetResponse(_CORRECTION_TIME, raw.getvalue())
    )
    return original_receipt, original_archive, correction_receipt, correction_archive


def _read_linked(**kwargs: Any) -> EdinetOwnShareReport:
    receipt, archive, correction_receipt, correction_archive = linked_own_share_inputs(**kwargs)
    return read_own_share_report(
        receipt,
        archive,
        as_of=_CORRECTION_DAY,
        known_at=_CORRECTION_TIME,
        correction_list_receipt=correction_receipt,
        correction_archive=correction_archive,
    )


def test_reported_month_end_without_settlement_convention_and_multirow_trade():
    result = _read(xml_options={"holding": _ALT_HOLDING, "board": _ALT_BOARD})
    assert result.ordinary_shares == 949_997
    assert result.settlement_basis == "reported_month_end"
    assert result.treasury_includes_odd_lots is True
    assert result.purchases is not None
    assert [(p.trade_date, p.quantity, p.consideration_yen) for p in result.purchases] == [
        (date(2026, 3, 16), 1_000, 1_200_000),
        (date(2026, 3, 17), 200, 230_000),
    ]


def test_continuation_cannot_be_inferred_without_prior_monthly_label():
    board = _ALT_BOARD.replace("報告月における取得自己株式(取得日)", "")
    result = _read(xml_options={"holding": _ALT_HOLDING, "board": board})
    assert result.purchases is None
    assert result.ordinary_shares == 949_997


def test_linked_disposal_correction_preserves_original_holding_and_purchase_observations():
    receipt, archive, correction_receipt, correction_archive = linked_own_share_inputs()
    result = read_own_share_report(
        receipt,
        archive,
        as_of=_CORRECTION_DAY,
        known_at=_CORRECTION_TIME,
        correction_list_receipt=correction_receipt,
        correction_archive=correction_archive,
    )
    original = read_own_share_report(receipt, archive, as_of=_AS_OF, known_at=_CUTOFF)
    assert result.archive_sha256 == original.archive_sha256
    assert result.ordinary_shares == original.ordinary_shares
    assert result.purchases == original.purchases
    assert result.settlement_basis == "reported_month_end"
    assert result.original_disposals_reported_none is True
    assert result.correction is not None
    assert result.correction.parent_doc_id == original.doc_id
    assert result.correction.archive_received_at == _CORRECTION_TIME
    assert result.correction.archive_sha256 != original.archive_sha256
    assert result.correction.scope == "disposals_only_verified"
    assert len(result.correction.disposals) == 1
    disposition = result.correction.disposals[0]
    assert disposition.reported_date == date(2026, 3, 1)
    assert disposition.quantity == 20
    assert disposition.consideration_yen == 25_000
    assert disposition.kind == "placement"


def test_correction_source_pair_and_cutoff_must_be_explicit():
    receipt, archive, correction_receipt, correction_archive = linked_own_share_inputs()
    with pytest.raises(SourceFormatError, match="requires_both_sources"):
        read_own_share_report(
            receipt,
            archive,
            as_of=_CORRECTION_DAY,
            known_at=_CORRECTION_TIME,
            correction_list_receipt=correction_receipt,
        )
    with pytest.raises(SourceFormatError, match="source_time_or_type"):
        read_own_share_report(
            receipt,
            archive,
            as_of=_CORRECTION_DAY,
            known_at=datetime(2026, 4, 3, 1, 59, 59, 999999, tzinfo=UTC),
            correction_list_receipt=correction_receipt,
            correction_archive=correction_archive,
        )
    with pytest.raises(SourceFormatError):
        read_own_share_report(
            correction_receipt, correction_archive, as_of=_CORRECTION_DAY, known_at=_CORRECTION_TIME
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"parentDocID": "STEST999"},
        {"docTypeCode": "220"},
        {"formCode": "170000"},
        {"edinetCode": "E12346"},
        {"secCode": "12350"},
        {"withdrawalStatus": "2"},
    ],
)
def test_correction_must_be_linked_to_exact_original_issuer_family(changes):
    with pytest.raises(SourceFormatError):
        _read_linked(correction_row_changes=changes)


@pytest.mark.parametrize(
    "transform",
    [
        lambda x: x.replace(">STEST220<", ">STEST999<"),
        lambda x: x.replace(">2026-04-03</xbrli:instant>", ">2026-04-01</xbrli:instant>"),
        lambda x: x.replace(
            ">2026-04-01</jpcrp-sbr_cor:FilingDateCoverPage>",
            ">2026-04-03</jpcrp-sbr_cor:FilingDateCoverPage>",
        ),
        lambda x: x.replace(
            ">true</jpdei_cor:ReportAmendmentFlagDEI>", ">false</jpdei_cor:ReportAmendmentFlagDEI>"
        ),
        lambda x: x.replace(
            ">false</jpdei_cor:XBRLAmendmentFlagDEI>", ">true</jpdei_cor:XBRLAmendmentFlagDEI>"
        ),
        lambda x: x.replace(
            ">2</jpdei_cor:NumberOfSubmissionDEI>", ">3</jpdei_cor:NumberOfSubmissionDEI>"
        ),
    ],
)
def test_correction_dei_context_and_first_report_amendment_must_match(transform):
    with pytest.raises(SourceFormatError):
        _read_linked(correction_transform=transform)


@pytest.mark.parametrize(
    "options",
    [
        {"holding": _ALT_HOLDING.replace("50,003", "50,004")},
        {"board": _ALT_BOARD.replace("230,000", "230,001")},
        {"share_class": "優先株式"},
        {"cover": "自2026年2月1日至2026年2月28日"},
        {"shareholders": "<p>not identical</p>"},
    ],
)
def test_amendment_must_not_modify_original_holdings_or_purchase_blocks(options):
    with pytest.raises(SourceFormatError, match="changes_original_basis_or_purchases"):
        _read_linked(correction_options=options)


@pytest.mark.parametrize(
    "disposal",
    [
        _DISPOSAL.replace("(処分日)3月1日", "(処分日)2月1日"),
        _DISPOSAL.replace("<td>合計</td><td></td><td>20", "<td>合計</td><td></td><td>21"),
        _DISPOSAL.replace("<td>計</td><td>―</td><td>20", "<td>計</td><td>―</td><td>21"),
        _DISPOSAL.replace("<td>(消却日)－月－日</td><td>―", "<td>(消却日)3月1日</td><td>3"),
        _NONE,
    ],
)
def test_amended_disposal_requires_observed_placement_and_reconciled_totals(disposal):
    with pytest.raises(SourceFormatError):
        _read_linked(correction_options={"disposals": disposal})


def test_correction_requires_original_explicit_no_disposition():
    with pytest.raises(SourceFormatError, match="original_disposition_not_explicit_none"):
        _read_linked(original_options={"disposals": "<p>unresolved</p>"})

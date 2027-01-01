"""Type 1 text-block examples: synthetic pair and source-derived gross total."""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from html import escape
from pathlib import Path
from typing import Any, Literal

import pytest

from baibai_engine.cli import opportunity
from baibai_engine.data_collection.providers.edinet.archive_native import NativeArchive
from baibai_engine.data_collection.providers.edinet.list_native import NativeListReceipt
from baibai_engine.data_collection.providers.edinet.models import EdinetResponse
from baibai_engine.machine_analysis.observations.financials.edinet_capital_action_report import (
    read_completed_ordinary_capital_report,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.xbrl import (
    SourceFormatError,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetCompletedOrdinaryIssueTotalReport,
    EdinetCompletedOrdinaryPairReport,
)

_DAY = date(2026, 11, 30)
_LIST_TIME = datetime(2026, 11, 30, 20, tzinfo=UTC)
_ARCHIVE_TIME = datetime(2026, 12, 1, 1, tzinfo=UTC)
_KNOWN = datetime(2026, 12, 1, 2, tzinfo=UTC)
_DOC = "STEST180"
_REASON = (
    "<p>2026年11月30日を払込期日とする第三者割当による新株式の発行及び自己株式の処分により、"
    "当社の主要株主及び主要株主である筆頭株主に異動がありましたので、"
    "金融商品取引法第24条の5第4項及び企業内容等の開示に関する内閣府令第19条第2項第4号の規定に基づき、"
    "本臨時報告書を提出するものであります。</p>"
)
_BEFORE = (
    "<p><span>1．異動前の総株主等の議決権に対する割合は、2026年9月30日現在の株主名簿に基づく"
    "当社の総株主の議決権の数8,999個を分母として算出しております。当該議決権の数は、"
    "同日現在の発行済株式総数1,000,000株から、当社が所有する自己株式100,003株及び単元未満株式97株を控除した"
    "899,900株に係るものであります。</span></p>"
)
_AFTER = (
    "<p>2．異動後の総株主等の議決権に対する割合は、本第三者割当後の当社の総株主の議決権の数"
    "10,999個を分母として算出しております。当該議決権の数は、本第三者割当後の発行済株式総数"
    "1,100,000株から、当社が所有する自己株式3株及び単元未満株式97株を控除した1,099,900株に係るものであり、"
    "上記(注)1の議決権の数8,999個に、本第三者割当による新株式の発行に係る議決権の数1,000個及び"
    "自己株式の処分に係る議決権の数1,000個を加えたものであります。</p>"
)
_CHANGES = (
    "<p>(1) 当該異動に係る主要株主の氏名又は名称</p><p>株式会社架空</p>"
    "<p>(2) 当該異動の前後における当該主要株主の所有議決権の数及びその総株主等の議決権に対する割合</p>"
    "<p>(注)</p>" + _BEFORE + _AFTER + "<p>3．割合は小数点以下を切り捨て。</p>"
    "<p>(3) 当該異動の年月日</p><p>2026年11月30日</p>"
    "<p>(4) 本報告書提出日現在の資本金の額及び発行済株式総数</p>"
    "<div><table><tbody><tr><td>項目</td><td>内容</td></tr>"
    "<tr><td>資本金の額</td><td>1,000,000円</td></tr>"
    "<tr><td>発行済株式総数</td><td>普通株式　1,100,000株</td></tr></tbody></table></div><p>以上</p>"
)


def _xbrl(reason: str, changes: str) -> str:
    facts = {
        "jpdei_cor:EDINETCodeDEI": "E12345",
        "jpdei_cor:SecurityCodeDEI": "12340",
        "jpdei_cor:NumberOfSubmissionDEI": "1",
        "jpdei_cor:AmendmentFlagDEI": "false",
        "jpdei_cor:ReportAmendmentFlagDEI": "false",
        "jpdei_cor:XBRLAmendmentFlagDEI": "false",
        "jpdei_cor:DocumentTypeDEI": "第五号の三様式",
        "jpcrp-esr_cor:FilingDateCoverPage": _DAY.isoformat(),
        "jpcrp-esr_cor:ReasonForFilingTextBlock": reason,
        "jpcrp-esr_cor:ChangesInMajorShareholderTextBlock": changes,
    }
    return (
        '<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" '
        'xmlns:jpdei_cor="http://disclosure.edinet-fsa.go.jp/taxonomy/jpdei/2013-08-31/jpdei_cor" '
        'xmlns:jpcrp-esr_cor="http://disclosure.edinet-fsa.go.jp/taxonomy/jpcrp-esr/2024-11-01/jpcrp-esr_cor">'
        '<xbrli:context id="FilingDateInstant"><xbrli:entity>'
        '<xbrli:identifier scheme="http://disclosure.edinet-fsa.go.jp">E12345-000</xbrli:identifier>'
        f"</xbrli:entity><xbrli:period><xbrli:instant>{_DAY}</xbrli:instant></xbrli:period></xbrli:context>"
        + "".join(
            f'<{name} contextRef="FilingDateInstant">{escape(value)}</{name}>'
            for name, value in facts.items()
        )
        + "</xbrli:xbrl>"
    )


def _inputs(
    *,
    row_changes: dict[str, Any] | None = None,
    extra_rows: tuple[dict[str, Any], ...] = (),
    reason: str = _REASON,
    changes: str = _CHANGES,
    transform: Callable[[str], str] = lambda text: text,
    source_type: Literal[1, 5] = 1,
) -> tuple[NativeListReceipt, NativeArchive]:
    row = {
        "seqNumber": 1,
        "docID": _DOC,
        "edinetCode": "E12345",
        "secCode": "12340",
        "docTypeCode": "180",
        "ordinanceCode": "010",
        "formCode": "053000",
        "currentReportReason": "第19条第2項第4号",
        "parentDocID": None,
        "submitDateTime": "2026-11-30 15:31",
        "legalStatus": "1",
        "withdrawalStatus": "0",
        "docInfoEditStatus": "0",
        "disclosureStatus": "0",
        "xbrlFlag": "1",
    } | (row_changes or {})
    rows = [row, *extra_rows]
    receipt = NativeListReceipt.from_response(
        _DAY,
        EdinetResponse(
            _LIST_TIME,
            json.dumps(
                {
                    "metadata": {
                        "parameter": {"date": _DAY.isoformat()},
                        "resultset": {"count": len(rows)},
                        "status": "200",
                    },
                    "results": rows,
                }
            ).encode(),
        ),
        receipt_id="00000000000000000000000000000001",
    )
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as bundle:
        bundle.writestr("XBRL/PublicDoc/synthetic.xbrl", transform(_xbrl(reason, changes)))
    archive = NativeArchive.from_response(
        _DOC, source_type, EdinetResponse(_ARCHIVE_TIME, raw.getvalue())
    )
    return receipt, archive


def test_read_dated_pair_retains_share_register_and_voting_basis_separately():
    receipt, archive = _inputs()
    result = read_completed_ordinary_capital_report(
        receipt, archive, as_of=date(2026, 12, 1), known_at=_KNOWN
    )
    assert isinstance(result, EdinetCompletedOrdinaryPairReport)
    assert result.before_share_register.measured_on == date(2026, 9, 30)
    assert result.completed_on == result.after_reported_allocation.measured_on == _DAY
    assert result.before_share_register.ordinary_shares_ex_treasury == 899_997
    assert result.after_reported_allocation.ordinary_shares_ex_treasury == 1_099_997
    assert result.after_reported_allocation.voting_shares == 1_099_900
    assert result.issued_share_increase == result.disposed_treasury_shares == 100_000
    assert result.voting_unit_size == 100
    assert result.read_semantics == "explicit_original_dated_share_pair_not_latest"
    assert result.list_sha256 == sha256(receipt.body_gzip).hexdigest()
    assert result.archive_sha256 == archive.metadata.sha256


@pytest.mark.parametrize(
    ("row_changes", "extra_rows", "source_type"),
    [
        ({"docTypeCode": "190"}, (), 1),
        ({"currentReportReason": "第19条第2項第3号"}, (), 1),
        ({"withdrawalStatus": "1"}, (), 1),
        (
            {},
            ({"seqNumber": 2, "docID": "STEST190", "parentDocID": _DOC, "docTypeCode": "190"},),
            1,
        ),
        ({}, (), 5),
    ],
)
def test_reject_wrong_document_reasons_and_correction_without_interpretation(
    row_changes, extra_rows, source_type
):
    with pytest.raises(SourceFormatError):
        read_completed_ordinary_capital_report(
            *_inputs(row_changes=row_changes, extra_rows=extra_rows, source_type=source_type),
            as_of=date(2026, 12, 1),
            known_at=_KNOWN,
        )


@pytest.mark.parametrize(
    ("reason", "changes", "transform"),
    [
        (_REASON.replace("異動がありました", "異動が見込まれる"), _CHANGES, lambda x: x),
        (_REASON, _CHANGES.replace("2026年9月30日現在", "2026年11月30日現在"), lambda x: x),
        (_REASON, _CHANGES.replace("1,099,900株", "1,099,997株"), lambda x: x),
        (
            _REASON,
            _CHANGES.replace(
                "自己株式の処分に係る議決権の数1,000個", "自己株式の処分に係る議決権の数999個"
            ),
            lambda x: x,
        ),
        (_REASON, _CHANGES.replace("普通株式　1,100,000株", "優先株式　1,100,000株"), lambda x: x),
        (
            _REASON,
            _CHANGES.replace(
                "<p>2026年11月30日</p>", "<p>2026年11月30日</p><div><p>2026年11月29日</p></div>"
            ),
            lambda x: x,
        ),
        (_REASON, _CHANGES.replace(_BEFORE, _BEFORE + "<div>" + _BEFORE + "</div>"), lambda x: x),
        (
            _REASON,
            _CHANGES.replace(
                "<p>(3) 当該異動の年月日</p>",
                "<p>(3) 当該異動の年月日</p><div><p>(3) 当該異動の年月日</p></div>",
            ),
            lambda x: x,
        ),
        (_REASON, _CHANGES, lambda x: x.replace("E12345-000", "E99999-000")),
    ],
)
def test_reject_missing_or_mismatched_completed_pair(reason, changes, transform):
    with pytest.raises(SourceFormatError):
        read_completed_ordinary_capital_report(
            *_inputs(reason=reason, changes=changes, transform=transform),
            as_of=date(2026, 12, 1),
            known_at=_KNOWN,
        )


def test_local_cli_checks_native_receipt_and_rejects_future_archive(tmp_path, capsys):
    receipt, archive = _inputs()
    files = {
        "list-body": receipt.body_gzip,
        "list-receipt": json.dumps(
            {
                "receipt_id": receipt.receipt_id,
                "doc_date": receipt.doc_date.isoformat(),
                "received_at_utc": receipt.received_at.isoformat(),
                "sha256": sha256(receipt.body_gzip).hexdigest(),
            }
        ).encode(),
        "archive": archive.content,
        "archive-metadata": archive.metadata.model_dump_json().encode(),
    }
    args = ["retained-edinet-capital-action", "--as-of", "2026-12-01"]
    for name, content in files.items():
        target = tmp_path / name
        target.write_bytes(content)
        args.extend(("--" + name, str(target)))
    assert opportunity.main([*args, "--known-at", _KNOWN.isoformat()]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["after_reported_allocation"]["ordinary_shares_ex_treasury"] == 1_099_997
    assert opportunity.main([*args, "--known-at", _LIST_TIME.isoformat()]) == 1
    assert capsys.readouterr().out == ""
    assert {name: (tmp_path / name).read_bytes() for name in files} == files
    (tmp_path / "archive").write_bytes(b"changed")
    assert opportunity.main([*args, "--known-at", _KNOWN.isoformat()]) == 1
    assert capsys.readouterr().out == ""


_GROSS_DAY = date(2026, 12, 24)
_GROSS_LIST_TIME = datetime(2026, 12, 25, 2, 0, 43, 295385, tzinfo=UTC)
_GROSS_ARCHIVE_TIME = datetime(2027, 1, 1, 20, 2, 5, 470083, tzinfo=UTC)
_GROSS_AS_OF = date(2027, 1, 2)
_GROSS_KNOWN = datetime(2027, 1, 2, 8, tzinfo=UTC)
_GROSS_FIXTURE = Path(__file__).parents[4] / "fixtures" / "edinet" / "research" / "S100ZQIG.xbrl"


def _gross_inputs(transform=lambda text: text):
    # The XBRL excerpt retains the official fact/context and both text blocks.
    # The list and ZIP envelopes are test reconstructions, not captured receipts.
    row = {
        "seqNumber": 1,
        "docID": "S100ZQIG",
        "edinetCode": "E04869",
        "secCode": "96580",
        "docTypeCode": "180",
        "ordinanceCode": "010",
        "formCode": "053000",
        "currentReportReason": "第19条第2項第4号",
        "parentDocID": None,
        "submitDateTime": "2026-12-24 13:52",
        "legalStatus": "1",
        "withdrawalStatus": "0",
        "docInfoEditStatus": "0",
        "disclosureStatus": "0",
        "xbrlFlag": "1",
    }
    receipt = NativeListReceipt.from_response(
        _GROSS_DAY,
        EdinetResponse(
            _GROSS_LIST_TIME,
            json.dumps(
                {
                    "metadata": {
                        "parameter": {"date": _GROSS_DAY.isoformat()},
                        "resultset": {"count": 1},
                        "status": "200",
                    },
                    "results": [row],
                }
            ).encode(),
        ),
    )
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as bundle:
        bundle.writestr("XBRL/PublicDoc/S100ZQIG.xbrl", transform(_GROSS_FIXTURE.read_text()))
    return receipt, NativeArchive.from_response(
        "S100ZQIG", 1, EdinetResponse(_GROSS_ARCHIVE_TIME, raw.getvalue())
    )


def test_actual_gross_issue_report_is_not_a_share_register():
    receipt, archive = _gross_inputs()
    report = read_completed_ordinary_capital_report(
        receipt, archive, as_of=_GROSS_AS_OF, known_at=_GROSS_KNOWN
    )
    assert isinstance(report, EdinetCompletedOrdinaryIssueTotalReport)
    assert (report.ticker, report.doc_id, report.completed_on) == ("9658", "S100ZQIG", _GROSS_DAY)
    assert report.issued_shares == 38_715_600
    assert report.list_receipt_id == receipt.receipt_id
    assert report.archive_sha256 == archive.metadata.sha256
    assert report.read_semantics == "explicit_original_dated_gross_not_current_net"
    assert "treasury_shares" not in report.model_dump()
    assert "ordinary_shares_ex_treasury" not in report.model_dump()


@pytest.mark.parametrize(
    "transform",
    [
        lambda x: x.replace("払込手続が完了しました", "払込手続が完了する予定です"),
        lambda x: x.replace("普通株式　38,715,600株", "優先株式　38,715,600株"),
        lambda x: x.replace("普通株式　38,715,600株", "普通株式　0株"),
        lambda x: x.replace("&gt;2026年12月24日&lt;/p&gt;", "&gt;2026年12月23日&lt;/p&gt;"),
        lambda x: x.replace(
            "普通株式　38,715,600株&lt;/p&gt;",
            "普通株式　38,715,600株&lt;/p&gt;&lt;p&gt;発行済株式総数 普通株式 38,715,601株&lt;/p&gt;",
        ),
    ],
)
def test_reject_unproved_gross_issue(transform):
    original = _GROSS_FIXTURE.read_text()
    # Ensure the negative fixture actually changes the source text.
    assert transform(original) != original
    with pytest.raises(SourceFormatError):
        read_completed_ordinary_capital_report(
            *_gross_inputs(transform), as_of=_GROSS_AS_OF, known_at=_GROSS_KNOWN
        )


def test_gross_issue_respects_both_receipt_clocks():
    receipt, archive = _gross_inputs()
    with pytest.raises(SourceFormatError):
        read_completed_ordinary_capital_report(
            receipt,
            archive,
            as_of=_GROSS_AS_OF,
            known_at=_GROSS_ARCHIVE_TIME - timedelta(seconds=1),
        )
    with pytest.raises(SourceFormatError, match="capital_report_receipt_after_as_of"):
        read_completed_ordinary_capital_report(
            receipt, archive, as_of=date(2026, 12, 30), known_at=_GROSS_KNOWN
        )

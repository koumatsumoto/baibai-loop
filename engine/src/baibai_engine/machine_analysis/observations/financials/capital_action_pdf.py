"""Read completed share changes and separate signed listed-successor plans from JPX PDFs."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import sqlite3
import unicodedata
from calendar import monthrange
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from fractions import Fraction
from typing import TYPE_CHECKING, Literal

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from baibai_engine.machine_analysis.observations.disclosures.listed_successor import (
    ListedSuccessorPlanEvidence,
    extract_listed_successor_plan,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetCompletedOrdinaryIssueTotalReport,
    EdinetCompletedOrdinaryPairReport,
    EdinetCompletedPostPeriodIssue,
    EdinetCompletedPostPeriodTreasuryDisposal,
    EdinetPaidPairCorrectionBarrier,
)
from baibai_engine.primitives.dates import add_months_clamped
from baibai_engine.primitives.jpx_disclosure import disclosure_identity
from baibai_engine.primitives.time import JST

CAPITAL_ACTION_REVISION = "capital-actions-v5-preferred-conversion-table"
_DATE = r"(20\d{2})年(\d{1,2})月(\d{1,2})日"

if TYPE_CHECKING:
    import duckdb


@dataclass(frozen=True, slots=True)
class CapitalAction:
    ticker: str
    issued_shares: int
    effective_date: date
    received_at: datetime
    source_url: str
    source_sha256: str
    disclosure_number: str
    description: str
    # Older/manual observations do not establish a separate publication date.
    published_on: date | None = None

    def after_as_of(self, as_of: date) -> bool:
        return self.effective_date > as_of or (
            self.published_on is not None and self.published_on > as_of
        )


@dataclass(frozen=True, slots=True)
class CompletedOrdinaryIssueDelta:
    """A completed post-period increase, not an observed current share total."""

    ticker: str
    issued_shares_delta: int
    source_period_end: date
    paid_on: date
    received_at: datetime
    source_url: str
    source_sha256: str
    disclosure_number: str
    published_on: date
    description: str = "completed_post_period_ordinary_issue_delta"

    @property
    def effective_date(self) -> date:
        return self.paid_on

    def after_as_of(self, as_of: date) -> bool:
        return self.paid_on > as_of or self.published_on > as_of


@dataclass(frozen=True, slots=True)
class EdinetCompletedOrdinaryIssueAction:
    """A retained EDINET issue witness, with date-specific issued/treasury evidence."""

    ticker: str
    source_doc_id: str
    source_submit_datetime: str
    issue: EdinetCompletedPostPeriodIssue
    corroborating_jpx_issues: tuple[CompletedOrdinaryIssueDelta, ...] = ()

    @property
    def effective_date(self) -> date:
        return self.issue.paid_on

    def after_as_of(self, as_of: date) -> bool:
        return self.issue.filed_on > as_of or self.effective_date > as_of


@dataclass(frozen=True, slots=True)
class EdinetCompletedTreasuryDisposalAction:
    """A retained completed treasury delivery, not a current ordinary net balance."""

    ticker: str
    source_doc_id: str
    source_submit_datetime: str
    disposal: EdinetCompletedPostPeriodTreasuryDisposal
    description: str = "completed_post_period_treasury_disposal"

    @property
    def effective_date(self) -> date:
        return self.disposal.delivered_on

    def after_as_of(self, as_of: date) -> bool:
        return (
            self.disposal.filed_on > as_of
            or self.effective_date > as_of
            or self.disposal.archive_received_at_utc.astimezone(JST).date() > as_of
        )


@dataclass(frozen=True, slots=True)
class ExistingConsolidationEvidence:
    """A completed exchange's separately retained pre-exchange relationship witness."""

    source_doc_id: str
    source_archive_sha256: str
    source_submitted_at: datetime
    source_received_at: datetime
    source_concept: str
    source_context: str
    source_value_sha256: str
    source_period_start: date
    source_period_end: date
    contract_on: date
    planned_effective_on: date
    reported_relationship: str


@dataclass(frozen=True, slots=True)
class CompletedStockExchange:
    """Completed ordinary attribution change; allotment is neither issuance nor net shares."""

    ticker: str
    effective_date: date
    received_at: datetime
    source_url: str
    source_sha256: str
    disclosure_number: str
    documented_on: date
    parent_legal_name: str
    child_legal_name: str
    ordinary_shares_delivered: int | None
    new_consolidation: bool | None
    description: str
    existing_consolidation_evidence: ExistingConsolidationEvidence | None = None

    @property
    def legal_event_identity(self) -> tuple[date, str, str, str]:
        return (
            self.effective_date,
            self.ticker,
            _compact_legal_name(self.parent_legal_name),
            _compact_legal_name(self.child_legal_name),
        )

    def after_as_of(self, as_of: date) -> bool:
        # A signed document date is not the official publication timestamp.
        # This receipt has no separately anchored publication clock.
        return (
            self.effective_date > as_of
            or self.documented_on > as_of
            or self.received_at.astimezone(JST).date() > as_of
            or (
                self.existing_consolidation_evidence is not None
                and self.existing_consolidation_evidence.source_received_at.astimezone(JST).date()
                > as_of
            )
        )


@dataclass(frozen=True, slots=True)
class CompletedOrdinaryTreasuryPurchase:
    """Reported completed buyback, not a settlement-date share balance or cancellation."""

    ticker: str
    purchased_on: date
    documented_on: date
    ordinary_shares_purchased: int
    reported_unit_price_yen: int
    reported_consideration_amount: int
    reported_consideration_unit: Literal["円", "千円"]
    received_at: datetime
    source_url: str
    source_sha256: str
    disclosure_number: str
    description: str = "completed_ordinary_treasury_purchase"

    @property
    def effective_date(self) -> date:
        return self.purchased_on

    def after_as_of(self, as_of: date) -> bool:
        return (
            self.purchased_on > as_of
            or self.documented_on > as_of
            or self.received_at.astimezone(JST).date() > as_of
        )


type JpxCompletedCapitalAction = (
    CapitalAction
    | CompletedOrdinaryIssueDelta
    | CompletedStockExchange
    | CompletedOrdinaryTreasuryPurchase
)
type EdinetCompletedCapitalAction = (
    EdinetCompletedOrdinaryIssueAction | EdinetCompletedTreasuryDisposalAction
)
type CompletedCapitalAction = (
    JpxCompletedCapitalAction
    | EdinetCompletedCapitalAction
    | EdinetCompletedOrdinaryPairReport
    | EdinetCompletedOrdinaryIssueTotalReport
    | EdinetPaidPairCorrectionBarrier
)


def combine_completed_capital_witnesses(
    actions: Sequence[CompletedCapitalAction], issue: EdinetCompletedCapitalAction | None
) -> tuple[CompletedCapitalAction, ...]:
    """Retain separate event evidence; merge corroborating issue witnesses only."""
    if issue is None:
        return tuple(actions)
    if isinstance(issue, EdinetCompletedTreasuryDisposalAction):
        return (*actions, issue)
    matching = tuple(
        action
        for action in actions
        if isinstance(action, CompletedOrdinaryIssueDelta)
        and action.ticker == issue.ticker
        and action.paid_on == issue.effective_date
        and action.source_period_end == issue.issue.period_end
        and action.issued_shares_delta == issue.issue.issued_shares_delta
    )
    return (
        *(action for action in actions if action not in matching),
        EdinetCompletedOrdinaryIssueAction(
            ticker=issue.ticker,
            source_doc_id=issue.source_doc_id,
            source_submit_datetime=issue.source_submit_datetime,
            issue=issue.issue,
            corroborating_jpx_issues=matching,
        ),
    )


def _subsequent_conversion(texts: Sequence[str], *, issuer: str | None) -> tuple[int, date] | None:
    if issuer is None:
        return None
    candidates: list[tuple[int, date]] = []
    for text in texts:
        if "重要な後発事象" not in text:
            continue
        completed = re.findall(
            r"当社は、[^。]*?当社が発行する([A-Z]種優先株式)について、[^。]*?"
            + _DATE
            + r"付で\1[\d,]+株を取得し、同日、取得した\1"
            r"(?:全て|すべて)を消却(?:いたしました|しました)",
            text,
        )
        if not completed:
            continue
        if len(completed) != 1:
            return None
        kind, year, month, day = completed[0]
        try:
            effective = date(int(year), int(month), int(day))
        except ValueError:
            return None
        # The completed class and exercise date must belong to the conversion
        # table on this page, not an earlier resolution or a separate cash call.
        sections = re.findall(r"転換の内容(.*?)\d+\.取得の内容", text)
        if len(sections) != 1 or set(re.findall(r"[A-Z]種優先株式", sections[0])) != {kind}:
            return None
        section = sections[0]
        if any(term in section for term in ("予定", "見込", "未定")):
            return None
        owners = re.findall(r"取得株式の種類(.*?)\d+取得請求権行使日", section)
        if owners != [issuer + kind]:
            return None
        dates = re.findall(r"取得請求権行使日" + _DATE, section)
        totals = re.findall(r"増加後の発行済み普通株式総数([\d,]+)株", section)
        increases = re.findall(r"転換により増加する普通株式数([\d,]+)株", section)
        if dates != [(year, month, day)] or len(totals) != 1 or len(increases) != 1:
            return None
        total, increase = (int(values[0].replace(",", "")) for values in (totals, increases))
        if not 0 < increase < total:
            return None
        candidates.append((total, effective))
    return candidates[0] if len(candidates) == 1 else None


_REIWA_DATE = r"令和([1-9][0-9]?)年([0-9]{1,2})月([0-9]{1,2})日"


def _reiwa_date(parts: Sequence[str]) -> date:
    year, month, day = map(int, parts)
    return date(2018 + year, month, day)


def _subsequent_full_preferred_conversion(
    texts: Sequence[str],
) -> tuple[int, date, date] | None:
    """Read the dated H1 full 1:1 conversion table, not a scheduled resolution."""
    header = texts[0]
    cover = re.match(
        r"令和([1-9][0-9]?)年([0-9]{1,2})月期第2四半期\(中間期\)決算短信〔日本基準〕"
        r"\((?:連結|非連結)\)" + _REIWA_DATE + r"上場会社名(.+?)上場取引所",
        header,
    )
    dates = re.findall(
        r"第2四半期\(中間期\)の業績\(" + _REIWA_DATE + r"~" + _REIWA_DATE + r"\)",
        header,
    )
    events = [
        text.split("(重要な後発事象)", 1)[1] for text in texts if "(重要な後発事象)当社は、" in text
    ]
    if cover is None or len(dates) != 1 or len(events) != 1:
        return None
    event = events[0]
    accepted = re.match(
        r"当社は、" + _REIWA_DATE + r"付で当社定款第[0-9]+条に基づき、親会社の[^。]+より"
        r"優先株式の全部を、1株につき普通株式1株の割合で普通株式に転換する請求を受理しました。",
        event,
    )
    if accepted is None:
        return None
    try:
        start, end = _reiwa_date(dates[0][:3]), _reiwa_date(dates[0][3:])
        published = _reiwa_date(cover.groups()[2:5])
        effective = _reiwa_date(accepted.groups())
    except ValueError:
        return None
    if not start <= end < effective < published or any(
        term in event for term in ("予定", "見込", "未定")
    ):
        return None
    # Independently reported period-end ordinary issued count must reconcile
    # the delivered shares with the final ordinary total. Treasury is not part
    # of this witness, and the cancellation's future wording is not execution.
    issuer = re.escape(cover[6])
    share_rows = re.findall(
        r"発行済株式数\(普通株式\)1期末発行済株式数\(自己株式を含む\)"
        + re.escape(f"{cover[1]}年{cover[2]}月期中間期")
        + r"("
        + _ISSUE_SHARES
        + r")株",
        "".join(texts),
    )
    tables = event.split("2.転換状況")
    if len(share_rows) != 1 or len(tables) != 2:
        return None
    day = re.escape(f"令和{accepted[1]}年{accepted[2]}月{accepted[3]}日")
    match = re.fullmatch(
        r"1\.銘柄名:" + issuer + r"(?P<kind>[A-Z]種優先株式)"
        r"2\.転換請求前の交付株式数:(?P<shares>" + _ISSUE_SHARES + r")株"
        r"3\.転換請求による転換株式数:(?P=shares)株"
        r"4\.転換請求前の未転換株式数:(?P=shares)株5\.転換請求後の未転換株式数:0株"
        r"6\.交付株式数:普通株式(?P=shares)株"
        r"3\.自己株式\(優先株式\)の消却優先株式の普通株式への転換請求により取得した"
        r"優先株式の消却を実施いたします。1\.消却する株式の銘柄名:"
        + issuer
        + r"(?P=kind)2\.消却する株式数:(?P=shares)株"
        r"4\.普通株式への転換および自己株式消却後の発行済株式の総数"
        r"普通株式数(?P<issued>" + _ISSUE_SHARES + r")株(?P=kind)数0株発行済株式総数(?P=issued)株"
        r"5\.日程転換請求受理日"
        + day
        + r"転換実施日"
        + day
        + r"自己株式消却日"
        + day
        + r"\(転換実施日と同日\)",
        tables[1],
    )
    if match is None:
        return None
    issued, shares = (int(match[key].replace(",", "")) for key in ("issued", "shares"))
    if int(share_rows[0].replace(",", "")) + shares != issued:
        return None
    return issued, effective, published


def _capital_pdf_texts(content: bytes, *, layout: bool = False) -> list[str]:
    try:
        return [
            re.sub(
                r"\s+",
                "",
                unicodedata.normalize(
                    "NFKC",
                    (page.extract_text(extraction_mode="layout") if layout else page.extract_text())
                    or "",
                ),
            )
            for page in PdfReader(io.BytesIO(content)).pages
        ]
    except (PdfReadError, ValueError):
        return []


def _extract_completed_conversion(
    content: bytes, *, texts: Sequence[str], source_url: str, received_at: datetime, as_of: date
) -> CapitalAction | None:
    ticker, disclosure_number = disclosure_identity(source_url)
    if received_at.utcoffset() is None:
        raise ValueError("capital action receipt requires a timezone")
    if not texts:
        return None
    header = texts[0]
    if not re.search(r"コード(?:番号|:)" + re.escape(ticker) + r"(?:URL|[^0-9A-Z]|$)", header):
        return None
    match = re.search(_DATE, header)
    if match is None:
        subsequent_full = _subsequent_full_preferred_conversion(texts)
        if subsequent_full is None:
            return None
        issued, effective, published = subsequent_full
        description = "completed_post_period_common_share_conversion_total"
    else:
        try:
            published = date(*(int(part) for part in match.groups()))
        except ValueError:
            return None
        text = "".join(texts)
        issuers = re.findall(r"上場会社名(.+?)上場取引所", header)
        subsequent = _subsequent_conversion(texts, issuer=issuers[0] if len(issuers) == 1 else None)
        same_day = re.findall(
            r"本日、本株式交付の効力が発生(?:し[、,]|しました[。.]|いたしました[。.])", text
        )
        if same_day:
            values = re.findall(
                r"本転換の結果、当(?:行|社)普通株式の発行済株式数は([\d,]+)株となり", text
            )
            # The overview and results can repeat completion of the same share
            # delivery. Count final totals, not mentions of that completion.
            if len(values) != 1 or "重要な後発事象" in text:
                return None
            issued, effective = int(values[0].replace(",", "")), published
            description = "completed_common_share_conversion_total"
        elif subsequent is not None:
            issued, effective = subsequent
            description = "completed_post_period_common_share_conversion_total"
        else:
            return None
    # Disclosure-day and actual receipt vintage are separate cutoffs.
    if (
        published > min(as_of, received_at.astimezone(JST).date())
        or issued <= 0
        or effective > published
    ):
        return None
    return CapitalAction(
        ticker=ticker,
        issued_shares=issued,
        effective_date=effective,
        received_at=received_at,
        source_url=source_url,
        source_sha256=hashlib.sha256(content).hexdigest(),
        disclosure_number=disclosure_number,
        description=description,
        published_on=published,
    )


_ISSUE_COVER = (
    r"(20\d{2})年(\d{1,2})月期(第1四半期)?決算短信〔日本基準〕"
    r"\((?:連結|非連結)\)" + _DATE + r"上場会社名(.+?)上場取引所"
)
_ISSUE_HEADING = (
    r"\(重要な後発事象(?:の注記)?\)"
    r"\((一般募集|第三者割当)による新株式の発行\)"
)
_ISSUE_QUANTITY_LABEL = r"(?:発行する株式の種類及び数|募集株式の種類及び数)"
_ISSUE_SHARES = r"(?:[1-9][0-9]{0,2}(?:,[0-9]{3})+|[1-9][0-9]*)"
_ISSUE_ITEM = r"(?:\([0-9]+\)|[0-9]+)"


def _completed_issue_delta(
    texts: Sequence[str], *, ticker: str, published_cutoff: date
) -> tuple[int, date, date, date] | None:
    if not texts:
        return None
    cover = re.match(_ISSUE_COVER, texts[0])
    if cover is None or not re.search(
        r"コード番号" + re.escape(ticker) + r"(?:URL|[^0-9A-Z]|$)", texts[0]
    ):
        return None
    year, month, quarter, pub_year, pub_month, pub_day, issuer = cover.groups()
    periods = re.findall(
        year
        + r"年"
        + month
        + r"月期"
        + (quarter or "")
        + r"の(?:連結)?業績\("
        + _DATE
        + r"[~〜～]"
        + _DATE
        + r"\)",
        texts[0],
    )
    if len(periods) != 1:
        return None
    try:
        published = date(int(pub_year), int(pub_month), int(pub_day))
        fiscal_end = date(int(year), int(month), monthrange(int(year), int(month))[1])
        start = date(*map(int, periods[0][:3]))
        end = date(*map(int, periods[0][3:]))
        if (
            start != add_months_clamped(fiscal_end.replace(day=1), -11)
            or end != (add_months_clamped(start, 3) - timedelta(days=1) if quarter else fiscal_end)
            or not end < published <= published_cutoff
        ):
            return None
    except (ValueError, OverflowError):
        return None

    sections = [(page, match) for page in texts for match in re.finditer(_ISSUE_HEADING, page)]
    if len(sections) != 1:
        return None
    page, heading = sections[0]
    if issuer + "(" + ticker + ")" not in page or page.count("重要な後発事象") != 1:
        return None
    # Text extraction can return a table before its heading. Bind one unique
    # table and completion to the same issuer page, not a second issue or plan.
    if len(re.findall(_ISSUE_QUANTITY_LABEL, page)) != 1 or page.count("払込期日") != 1:
        return None
    paragraph = page[heading.end() :]
    completion = _DATE + r"に払込が完了(?:いたしました|しました)。"
    if len(re.findall(completion, paragraph)) != 1:
        return None
    sentence = re.match(
        r"当社は、(.*?)新株式の発行を(?:下記のとおり)?決議し、" + completion, paragraph
    )
    if sentence is None or any(word in sentence[1] for word in ("子会社", "新株予約権")):
        return None
    if heading[1] == "一般募集":
        quantity_label, following_price, following_paid = (
            "発行する株式の種類及び数",
            "発行価格",
            "資金の使途",
        )
    else:
        quantity_label, following_price, following_paid = (
            "募集株式の種類及び数",
            "払込金額",
            "割当先",
        )
    quantity = re.search(
        quantity_label
        + r":?普通株式("
        + _ISSUE_SHARES
        + r")株(?="
        + _ISSUE_ITEM
        + following_price
        + r")",
        page,
    )
    paid_date = re.search(
        r"払込期日:?" + _DATE + r"(?=" + _ISSUE_ITEM + following_paid + r")", page
    )
    if quantity is None or paid_date is None or paid_date.groups() != tuple(sentence.groups()[1:]):
        return None
    # The two items must be part of one contiguous table on either side of the
    # actual completed-issue paragraph, not on opposite sides of another event.
    if not (
        quantity.end() < paid_date.start()
        and (
            paid_date.end() <= heading.start() or quantity.start() >= heading.end() + sentence.end()
        )
    ):
        return None
    try:
        paid = date(*map(int, paid_date.groups()))
        amount = int(quantity[1].replace(",", ""))
    except ValueError:
        return None
    if not end < paid <= published or not 0 < amount <= 2**53:
        return None
    return amount, end, paid, published


def _extract_completed_ordinary_issue(
    content: bytes, *, texts: Sequence[str], source_url: str, received_at: datetime, as_of: date
) -> CompletedOrdinaryIssueDelta | None:
    ticker, disclosure_number = disclosure_identity(source_url)
    if received_at.utcoffset() is None:
        raise ValueError("capital action receipt requires a timezone")
    if not content.startswith(b"%PDF-") or len(content) > 16 * 1024 * 1024 or len(texts) > 80:
        return None
    terms = _completed_issue_delta(
        texts, ticker=ticker, published_cutoff=min(as_of, received_at.astimezone(JST).date())
    )
    if terms is None:
        return None
    amount, end, paid, published = terms
    return CompletedOrdinaryIssueDelta(
        ticker=ticker,
        issued_shares_delta=amount,
        source_period_end=end,
        paid_on=paid,
        received_at=received_at,
        source_url=source_url,
        source_sha256=hashlib.sha256(content).hexdigest(),
        disclosure_number=disclosure_number,
        published_on=published,
    )


def _completed_exchange_notice(
    texts: Sequence[str], ticker: str
) -> tuple[date, date, str, str, bool | None] | None:
    header = texts[0]
    if "株式交換の完了" not in header or not re.search(
        r"コード(?:番号|:):?" + re.escape(ticker) + r"(?:[^0-9A-Z]|$)", header
    ):
        return None
    documented_match = re.search(_DATE, header)
    issuer = re.search(r"会社名([^。]+?株式会社)代表者名", header)
    completion = re.search(
        r"本日"
        + _DATE
        + r"を効力発生日として、当社を[^。]{0,120}?\(株式交換完全親会社\)、"
        + r"([^、。]+?)を[^。]{0,120}?\(株式交換完全子会社\)とする株式交換"
        + r"(?:\(以下「本株式交換」といいます。\))?を完了(?:いたしました|しました)。",
        header,
    )
    if not documented_match or not issuer or not completion:
        return None
    try:
        documented = date(*map(int, documented_match.groups()))
        effective = date(*map(int, completion.groups()[:3]))
    except ValueError:
        return None
    child = completion[4]
    if effective != documented or not child.startswith("株式会社"):
        return None
    expanded = True if "新たに" + child + "を連結子会社とし" in header else None
    return documented, effective, issuer[1], child, expanded


def _completed_exchange_post(
    texts: Sequence[str],
) -> tuple[date, date, str, str, int] | None:
    # A signed legal-post document can appear under either participant's archive
    # code. Resolve both named legal roles here; the retained master binds the
    # parent identity before it is allowed to affect a model.
    cover = texts[0]
    if not re.search(r"株式交換に(?:係る|関する)事後開示(?:書面|書類)", cover):
        return None
    documented_match = re.search(_DATE, cover)
    if documented_match is None:
        return None
    names = cover[documented_match.end() :]
    text = "".join(texts[1:])
    effective_matches = re.findall(r"(?:本)?株式交換が効力を生じた日\([^)]{0,70}\)" + _DATE, text)
    if len(effective_matches) != 1:
        return None
    try:
        documented = date(*map(int, documented_match.groups()))
        effective = date(*map(int, effective_matches[0]))
    except ValueError:
        return None
    if documented < effective:
        return None
    # Cover includes the two signed companies, without a code. Bind the listed
    # aliases to those exact names and the completed contract, not ordering.
    candidates = []
    for index in range(5, len(names) - 4):
        pair = (names[:index], names[index:])
        if not all(name.startswith("株式会社") or name.endswith("株式会社") for name in pair):
            continue
        aliases = [
            re.search(re.escape(name) + r"\(.{0,150}?以下、?「([^」]+)」", text) for name in pair
        ]
        if any(alias is None for alias in aliases):
            continue
        for parent, child, parent_match, child_match in (
            (pair[0], pair[1], aliases[0], aliases[1]),
            (pair[1], pair[0], aliases[1], aliases[0]),
        ):
            assert parent_match is not None
            assert child_match is not None
            p, c = map(re.escape, (parent_match[1], child_match[1]))
            role = (
                p
                + r"を(?:[^。]{0,100}?\(株式交換完全親会社\)|株式交換完全親会社)"
                + r"(?:とし)?、"
                + c
                + r"を(?:[^。]{0,100}?\(株式交換完全子会社\)|株式交換完全子会社)"
                + r"とする株式交換(?:\(以下、?「本株式交換」といいます。\))?を行いました。"
            )
            # A date may be zero-padded in the original; the legal effective
            # heading and the actual past-tense execution bind the same event.
            actual = re.search(
                r"(?:" + _DATE + r"を効力発生日として|効力発生日を" + _DATE + r"として)、" + role,
                text,
            )
            if actual is None:
                continue
            date_parts = actual.groups()[:3] if actual[1] is not None else actual.groups()[3:6]
            try:
                if date(*map(int, date_parts)) != effective:
                    continue
            except ValueError:
                continue
            quantities = re.findall(
                p + r"が割当交付した[^。]{0,40}?普通株式の(?:総数|合計|数の合計)は([\d,]+)株です。",
                text,
            )
            # The parent can also report an explicit delivered total with
            # its issuance/treasury split. Retain the reported total, never
            # use the tally as a current gross or treasury share observation.
            split_delivery = re.findall(
                p
                + r"が交付した普通株式の総数は([\d,]+)株であり、このうち"
                + r"([\d,]+)株は"
                + p
                + r"が保有する自己株式を充当し、"
                + r"残る([\d,]+)株について新たに普通株式を発行しました。",
                text,
            )
            if len(quantities) + len(split_delivery) != 1:
                continue
            if split_delivery:
                amount, used_treasury, newly_issued = (
                    int(value.replace(",", "")) for value in split_delivery[0]
                )
                if amount != used_treasury + newly_issued:
                    continue
            else:
                amount = int(quantities[0].replace(",", ""))
            if 0 < amount <= 2**53:
                candidates.append((documented, effective, parent, child, amount))
    return candidates[0] if len(candidates) == 1 else None


def _completed_exchange_treasury_post(
    texts: Sequence[str],
) -> tuple[date, date, str, str, int] | None:
    # The signed cover of this legal-post form also contains the execution
    # paragraph and the separate effective-date article (3386, 12/25).
    cover = texts[0]
    header = re.match(
        r"株式交換に関する事後開示書類"
        r"\(会社法第791条第1項第2号及び会社法施行規則第190条に基づく開示事項\)" + _DATE,
        cover,
    )
    if header is None:
        return None
    names = re.findall(r"号([^()、。]{1,80}?株式会社)代表取締役社長", cover[header.end() :])
    if len(names) != 2 or names[0] == names[1]:
        return None
    parent, child = names
    agreements = re.findall(
        re.escape(parent)
        + r"\(以下「完全親会社」といいます。\)及び"
        + re.escape(child)
        + r"\(以下「完全子会社」といいます。\)は、"
        + _DATE
        + r"付株式交換契約\(以下「本株式交換契約」といいます。\)に基づき、"
        r"完全親会社を株式交換完全親会社、完全子会社を株式交換完全子会社とする"
        r"株式交換\(以下「本株式交換」といいます。\)を行いました。",
        cover,
    )
    effective_days = re.findall(
        r"第1条\(株式交換が効力を生じた日\)\(会社法施行規則第190条第1号\)"
        r"本株式交換は、" + _DATE + r"に効力を生じました。",
        cover,
    )
    text = "".join(texts[1:])
    transferred = re.findall(
        r"第4条\(完全親会社に移転した完全子会社の株式の数\)"
        r"\(会社法施行規則第190条第4号\)"
        r"本株式交換により完全親会社に移転した完全子会社の株式は、第一種優先株式("
        + _ISSUE_SHARES
        + r")株です。普通株式の移転はありません。",
        text,
    )
    deliveries = re.findall(
        r"第5条\(その他本株式交換に関する重要な事項\)\(会社法施行規則第190条第5号\)"
        r"1\.交付した対価完全親会社は、本株式交換に際し、完全子会社の第一種優先株式("
        + _ISSUE_SHARES
        + r")株を保有していた[^()、。]{1,80}?株式会社に対し、その対価として、"
        r"完全親会社が保有する自己株式である完全親会社の普通株式("
        + _ISSUE_SHARES
        + r")株\(第一種優先株式1株につき([0-9]+(?:\.[0-9]+)?)株\)を交付しました。"
        r"完全親会社が保有していた完全子会社の普通株式については、対価を交付していません。"
        r"本株式交換により増加した完全親会社の資本金及び準備金の額は、いずれも0円です。",
        text,
    )
    registration = (
        "5.登記本株式交換は完全親会社の自己株式を対価とするものであるため、"
        "完全親会社においては本株式交換を原因とする登記事項の変更は生じていません。"
    )
    if (
        len(agreements) != 1
        or len(effective_days) != 1
        or len(transferred) != 1
        or len(deliveries) != 1
        or text.count(registration) != 1
    ):
        return None
    try:
        documented = date(*map(int, header.groups()))
        contract = date(*map(int, agreements[0]))
        effective = date(*map(int, effective_days[0]))
        child_quantity = int(transferred[0].replace(",", ""))
        priority_shares, ordinary_shares, ratio = deliveries[0]
        delivered = int(ordinary_shares.replace(",", ""))
        if (
            not contract <= effective <= documented
            or not 0 < child_quantity <= 2**53
            or not 0 < delivered <= 2**53
            or int(priority_shares.replace(",", "")) != child_quantity
            or Fraction(ratio) * child_quantity != delivered
        ):
            return None
    except ValueError:
        return None
    # Keep only the completed ordinary attribution boundary. The reported
    # delivery does not reconstruct the current share or treasury total.
    return documented, effective, parent, child, delivered


def _extract_completed_stock_exchange(
    content: bytes, *, texts: Sequence[str], source_url: str, received_at: datetime, as_of: date
) -> CompletedStockExchange | None:
    if not texts or len(texts) > 80 or not content.startswith(b"%PDF-"):
        return None
    ticker, disclosure_number = disclosure_identity(source_url)
    released = _completed_exchange_notice(texts, ticker)
    if released is not None:
        documented, effective, parent, child, expanded = released
        delivered = None
        description = "completed_stock_exchange_notice"
    else:
        signed = _completed_exchange_post(texts) or _completed_exchange_treasury_post(texts)
        if signed is None:
            return None
        documented, effective, parent, child, delivered = signed
        expanded = None
        description = "completed_stock_exchange_legal_post"
    received_on = received_at.astimezone(JST).date()
    if documented > received_on or received_on > as_of:
        return None
    return CompletedStockExchange(
        ticker=ticker,
        effective_date=effective,
        received_at=received_at,
        source_url=source_url,
        source_sha256=hashlib.sha256(content).hexdigest(),
        disclosure_number=disclosure_number,
        documented_on=documented,
        parent_legal_name=parent,
        child_legal_name=child,
        ordinary_shares_delivered=delivered,
        new_consolidation=expanded,
        description=description,
    )


_TREASURY_PURCHASE_TITLE = re.compile(
    r"(?:自己株式の取得及び)?自己株式立会外買付取引\(ToSTNeT-3\)による"
    r"自己株式の取得結果(?:及び取得終了並びに自己株式の消却)?に関するお知らせ"
)


def _extract_completed_treasury_purchase(
    content: bytes, *, texts: Sequence[str], source_url: str, received_at: datetime, as_of: date
) -> CompletedOrdinaryTreasuryPurchase | None:
    # The two observed one-page formats contain an actual purchase table and
    # a separately marked cancellation plan or prior authorization table.
    if len(texts) != 1 or not content.startswith(b"%PDF-"):
        return None
    text = texts[0]
    title = _TREASURY_PURCHASE_TITLE.search(text)
    if title is None:
        return None
    if title[0].startswith("自己株式の取得及び"):
        # The 3153 form's PDF text stream places the actual quantity/amount/date
        # after the authorization's cells. Only the visual table preserves rows.
        layout = _capital_pdf_texts(content, layout=True)
        if len(layout) != 1:
            return None
        text = layout[0]
        title = _TREASURY_PURCHASE_TITLE.search(text)
        if title is None:
            return None

    ticker, disclosure_number = disclosure_identity(source_url)
    header = text[: title.start()]
    dates = re.findall(_DATE, header)
    if len(dates) != 1 or not re.search(
        r"コード(?:番号|:)?:?" + re.escape(ticker) + r"(?:[^0-9A-Z]|$)", header
    ):
        return None
    body = text[title.end() :]
    completed = re.match(
        r"当社は、" + _DATE + r"にお知らせしました自己株式の取得について、"
        r"(?:下記のとおり買付けを行いましたのでお知らせいたします。"
        r"|本日実施いたしましたので、下記のとおりお知らせいたします。)",
        body,
    )
    sections = re.findall(
        r"2\.(?:自己株式の取得の内容|取得の内容)(.*?)"
        r"(?=3\.消却に関する事項の内容|\(ご参考\)自己株式の取得に関する決議内容)",
        body,
    )
    if completed is None or len(sections) != 1:
        return None
    method = (
        r"\(5\)取得方法東京証券取引所の自己株式立会外買付取引"
        r"\(ToSTNeT-3\)による買付け"
    )
    separate = re.fullmatch(
        r"\(1\)取得対象株式の種類普通株式"
        r"\(2\)取得した株式の総数([\d,]+)株"
        r"\(3\)1株当たりの取得価額([\d,]+)円"
        r"\(4\)株式の取得価額の総額([\d,]+)千円\(4\)取得日" + _DATE + method,
        sections[0],
    )
    combined = re.fullmatch(
        r"\(1\)取得した株式の種類当社普通株式"
        r"\(2\)取得した株式の総数([\d,]+)株"
        r"\(3\)株式取得価額の総額([\d,]+)円\(1株につき([\d,]+)円\)"
        r"\(4\)取得日" + _DATE + method,
        sections[0],
    )
    if separate is not None:
        quantity, price, amount = separate.groups()[:3]
        purchased_parts = separate.groups()[3:]
        unit: Literal["円", "千円"] = "千円"
    elif combined is not None:
        quantity, amount, price = combined.groups()[:3]
        purchased_parts = combined.groups()[3:]
        unit = "円"
    else:
        return None
    try:
        documented = date(*map(int, dates[0]))
        prior = date(*map(int, completed.groups()))
        purchased = date(*map(int, purchased_parts))
        count, unit_price, consideration = (
            int(value.replace(",", "")) for value in (quantity, price, amount)
        )
    except ValueError:
        return None
    scale = 1000 if unit == "千円" else 1
    if (
        not prior < purchased == documented <= received_at.astimezone(JST).date() <= as_of
        or not 0 < count <= 2**53
        or unit_price <= 0
        or not consideration * scale <= count * unit_price < (consideration + 1) * scale
    ):
        return None
    return CompletedOrdinaryTreasuryPurchase(
        ticker=ticker,
        purchased_on=purchased,
        documented_on=documented,
        ordinary_shares_purchased=count,
        reported_unit_price_yen=unit_price,
        reported_consideration_amount=consideration,
        reported_consideration_unit=unit,
        received_at=received_at,
        source_url=source_url,
        source_sha256=hashlib.sha256(content).hexdigest(),
        disclosure_number=disclosure_number,
    )


def _compact_legal_name(name: str) -> str:
    # Preserve legal affixes between two signed names; normalize only the
    # observed punctuation glyph and display spacing/width.
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", name)).replace("\u2212", "-")


def _legal_entity_name(name: str) -> str:
    # J-Quants master display may omit the legal entity affix.
    return _compact_legal_name(name).removeprefix("株式会社").removesuffix("株式会社")


def extract_capital_action_observation(
    content: bytes, *, source_url: str, received_at: datetime, as_of: date, known_at: datetime
) -> JpxCompletedCapitalAction | ListedSuccessorPlanEvidence | None:
    """Classify one retained original without mapping a plan to an actual share change."""
    if known_at.utcoffset() is None or received_at.utcoffset() is None:
        raise ValueError("capital action clocks require timezones")
    if received_at > known_at:
        return None
    texts = _capital_pdf_texts(content)
    action = _extract_completed_conversion(
        content, texts=texts, source_url=source_url, received_at=received_at, as_of=as_of
    )
    if action is not None:
        return action
    issue = _extract_completed_ordinary_issue(
        content, texts=texts, source_url=source_url, received_at=received_at, as_of=as_of
    )
    if issue is not None:
        return issue
    exchange = _extract_completed_stock_exchange(
        content, texts=texts, source_url=source_url, received_at=received_at, as_of=as_of
    )
    if exchange is not None:
        return exchange
    purchase = _extract_completed_treasury_purchase(
        content, texts=texts, source_url=source_url, received_at=received_at, as_of=as_of
    )
    if purchase is not None:
        return purchase
    return extract_listed_successor_plan(
        content,
        source_url=source_url,
        received_at=received_at,
        as_of=as_of,
        known_at=known_at,
    )


@dataclass(frozen=True, slots=True)
class CapitalActionObservations:
    completed: dict[str, tuple[CompletedCapitalAction, ...]]
    listed_successor_plans: dict[str, ListedSuccessorPlanEvidence]


def _plan_terms(plan: ListedSuccessorPlanEvidence) -> tuple[object, ...]:
    return (
        tuple(sorted(plan.participants, key=lambda participant: participant.ticker)),
        plan.initial_agreement_on,
        plan.successor_legal_name,
        plan.planned_effective_date,
        plan.planned_last_trading_date,
        plan.planned_delisting_date,
        plan.planned_listing_date,
        plan.listing_market,
        tuple(sorted(plan.conditions)),
    )


def _latest_observed_plans(
    candidates: dict[str, list[ListedSuccessorPlanEvidence]],
) -> dict[str, ListedSuccessorPlanEvidence]:
    result = {}
    for ticker, observations in candidates.items():
        identities = {
            (
                tuple(sorted(participant.ticker for participant in plan.participants)),
                plan.initial_agreement_on,
            )
            for plan in observations
        }
        if len(identities) != 1:
            # A different signed agreement is not an established supersession.
            # The singular observation cannot resolve independent plans.
            continue
        latest = max(plan.published_on for plan in observations)
        latest_terms = tuple(plan for plan in observations if plan.published_on == latest)
        if len({_plan_terms(plan) for plan in latest_terms}) != 1:
            # Capture order is not disclosure order. Conflicting signed terms on
            # the same publication date cannot identify one observed plan.
            continue
        # Both parties may publish the same plan. Choose their own exact original
        # where available, never duplicate the economic event or infer execution.
        result[ticker] = min(
            latest_terms,
            key=lambda plan: (
                plan.source_ticker != ticker,
                plan.received_at,
                plan.disclosure_number,
                plan.source_sha256,
            ),
        )
    return result


def read_capital_action_observations(
    connection: sqlite3.Connection | duckdb.DuckDBPyConnection,
    *,
    as_of: date,
    tickers: Sequence[str],
    known_at: datetime,
    issuer_names: Mapping[str, str] | None = None,
) -> CapitalActionObservations:
    """Read retained originals once, preserving completed and planned meanings separately."""
    if known_at.utcoffset() is None:
        raise ValueError("capital action cutoff requires timezone")
    selected = set(tickers)
    if not selected:
        return CapitalActionObservations({}, {})
    completed: dict[str, list[CompletedCapitalAction]] = {}
    plans: dict[str, list[ListedSuccessorPlanEvidence]] = {}
    rows = connection.execute(
        "SELECT b.expected_resources_json, b.completed_at_utc, r.resource_name, r.requested_url, "
        "r.received_at_utc, r.content_type, r.body_gzip FROM jpx_source_bundles b "
        "JOIN jpx_source_responses r ON r.bundle_id=b.bundle_id "
        "WHERE b.collection_name='capital_actions' AND b.completed_at_utc IS NOT NULL "
        "ORDER BY r.received_at_utc, b.bundle_id, r.resource_name"
    )
    while batch := rows.fetchmany(8):
        for manifest, completed_at, resource, url, received, media_type, compressed in batch:
            ticker, disclosure = disclosure_identity(str(url))
            try:
                timestamp = datetime.fromisoformat(str(received))
                bundle_complete = datetime.fromisoformat(str(completed_at))
                if timestamp.utcoffset() is None or bundle_complete.utcoffset() is None:
                    raise ValueError("capital action receipt has no timezone")
                # A finite packet exists at its last captured original, not
                # when the first document of its expected membership arrived.
                if timestamp > known_at or bundle_complete > known_at:
                    continue
                if (
                    dict(json.loads(str(manifest))).get(resource) != url
                    or resource != "pdf:" + disclosure
                ):
                    raise ValueError("capital action original differs from source manifest")
                if str(media_type).split(";", 1)[0].strip().lower() != "application/pdf":
                    raise ValueError("capital action PDF has an incompatible media type")
            except ValueError:
                # A valid jointly disclosed plan can also be observed from the
                # other participant's original. Unrelated malformed receipts are
                # not evidence for a selected issuer.
                if ticker in selected:
                    raise
                continue
            observation = extract_capital_action_observation(
                gzip.decompress(bytes(compressed)),
                source_url=str(url),
                received_at=timestamp,
                as_of=as_of,
                known_at=known_at,
            )
            if isinstance(observation, CompletedStockExchange):
                if observation.description == "completed_stock_exchange_legal_post" and (
                    issuer_names is None
                    or ticker not in issuer_names
                    or _legal_entity_name(issuer_names[ticker])
                    != _legal_entity_name(observation.parent_legal_name)
                ):
                    continue
                if ticker in selected and not observation.after_as_of(as_of):
                    completed.setdefault(ticker, []).append(observation)
            elif isinstance(
                observation,
                (CapitalAction, CompletedOrdinaryIssueDelta, CompletedOrdinaryTreasuryPurchase),
            ):
                if ticker in selected and not observation.after_as_of(as_of):
                    completed.setdefault(ticker, []).append(observation)
            elif observation is not None:
                for participant in observation.participants:
                    if participant.ticker in selected:
                        plans.setdefault(participant.ticker, []).append(observation)
    return CapitalActionObservations(
        completed={ticker: tuple(actions) for ticker, actions in completed.items()},
        listed_successor_plans=_latest_observed_plans(plans),
    )

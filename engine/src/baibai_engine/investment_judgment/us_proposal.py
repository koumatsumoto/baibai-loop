"""Reviewed USD analysis and non-executable US investment decisions."""

from __future__ import annotations

import re
import sqlite3
import zlib
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timezone
from decimal import Context, Decimal, localcontext
from hashlib import sha256
from pathlib import Path
from typing import Annotated, ClassVar, Literal, Self, cast
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapValidator,
    field_validator,
    model_validator,
)

from baibai_engine.data_collection.providers.alpaca import BARS_URL, BarsCapture
from baibai_engine.data_collection.providers.alpaca_auctions import (
    NasdaqOfficialClose,
    NasdaqOfficialCloseQuery,
    SipAuctionReceipt,
    read_nasdaq_official_close,
)
from baibai_engine.data_collection.providers.alpaca_calendar import (
    CALENDAR_URL,
    AlpacaCalendarReading,
)
from baibai_engine.data_collection.providers.alpaca_sip_native import SavedAlpacaSIPDay
from baibai_engine.data_collection.providers.nasdaq_symbols import PrimaryUSVenue
from baibai_engine.investment_judgment.contracts import PerspectiveAssessment, PerspectiveModel
from baibai_engine.investment_judgment.independent_review.lifecycle import review_is_in_order
from baibai_engine.investment_judgment.us_research_admission import require_us_price_session
from baibai_engine.machine_analysis.observations.prices.alpaca_normalization import (
    normalize_alpaca_daily_bars,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.primitives.numbers import finite_decimal
from baibai_engine.storage.sqlite.application.write import connect_existing

_ET = ZoneInfo("America/New_York")
# These are the only supported direct listing-exchange citations. Other MICs
# use the verified Paper calendar and the same raw SIP source as the daily path.
_EXCHANGE_HOST: dict[PrimaryUSVenue, str] = {"XNAS": "nasdaq.com", "XNYS": "nyse.com"}
_TICKER_PATTERN = r"^[A-Z][A-Z0-9]*(?:\.[A-Z0-9]+)?$"
_TICKER_MAX_LENGTH = 8

type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
type ReportId = Annotated[str, Field(pattern=r"^us-report-[a-z0-9-]{1,64}$")]
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_USD_INPUT_DIGITS = 16
# Align the largest admitted integer and fractional scales, with one carry digit.
_USD_SCENARIO_CONTEXT = Context(prec=2 * _USD_INPUT_DIGITS + 1)


def _exact_usd(value: object, validate: ValidatorFunctionWrapHandler) -> Decimal:
    amount = finite_decimal(value)
    if amount:
        # Pydantic's fallback Decimal.normalize() can round before counting.
        # Count without arithmetic and keep the original Decimal for serialization.
        _, digits, exponent = amount.as_tuple()
        assert isinstance(exponent, int)
        significant = len(digits)
        while digits[significant - 1] == 0:
            significant -= 1
            exponent += 1
        if max(significant + max(0, exponent), -exponent) > _USD_INPUT_DIGITS:
            raise ValueError(f"Decimal input should have no more than {_USD_INPUT_DIGITS} digits")
    with localcontext(_USD_SCENARIO_CONTEXT):
        return cast("Decimal", validate(amount))


type USD = Annotated[
    Decimal,
    BeforeValidator(finite_decimal),
    Field(ge=0, max_digits=_USD_INPUT_DIGITS),
    WrapValidator(_exact_usd),
]
type Price = Annotated[USD, Field(gt=0)]


def _exact_report_clock(value: object) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif (
        isinstance(value, str)
        and not value.endswith("-00:00")
        and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{1,6}0*)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
            value,
        )
    ):
        stamp = datetime.fromisoformat(value)
    else:
        raise ValueError("report requires an exact, offset-aware time")
    offset = stamp.utcoffset()
    if offset is None:
        raise ValueError("report requires an exact, offset-aware time")
    try:
        utc = stamp.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("observation time outside representable UTC range") from exc
    # Preserve the serialized offset that existing review digests bind. A fixed offset
    # also compares the two occurrences of a local DST hour as distinct instants.
    # Sub-minute offsets cannot round-trip in Pydantic JSON; keep that instant in UTC.
    return (
        utc
        if offset.seconds % 60 or offset.microseconds
        else stamp.replace(tzinfo=timezone(offset))
    )


type _ReportClock = Annotated[AwareDatetime, BeforeValidator(_exact_report_clock)]


def _exchange_date(stamp: datetime) -> date:
    """A UTC-representable instant may still fall before the first New York date."""
    try:
        return stamp.astimezone(_ET).date()
    except OverflowError as exc:
        raise ValueError("clock has no representable New York date") from exc


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _IEXBand(_Record):
    feed: Literal["alpaca_iex"]
    basis: Literal["split_adjusted_closes"]
    manifest_sha256: Digest
    received_at: _ReportClock
    first_session_et: date
    last_session_et: date
    observations: Annotated[int, Field(strict=True, ge=2)]
    low_usd: Price
    high_usd: Price
    last_usd: Price

    @model_validator(mode="after")
    def _window(self) -> Self:
        if (
            self.observations > (self.last_session_et - self.first_session_et).days + 1
            or not self.low_usd <= self.last_usd <= self.high_usd
            or _exchange_date(self.received_at) <= self.last_session_et
        ):
            raise ValueError("invalid split-adjusted IEX observation window")
        return self


class _UnadjustedClose(_Record):
    basis: Literal["regular_session_unadjusted"]
    session_et: date
    price_usd: Price
    source_url: HttpUrl
    observed_at: _ReportClock


class _OfficialClose(_UnadjustedClose):
    """The original direct listing-exchange evidence shape."""

    origin: ClassVar[Literal["listing_exchange"]] = "listing_exchange"


class _NasdaqSipClose(_UnadjustedClose):
    origin: Literal["alpaca_sip_nasdaq_official_close"]
    venue: Literal["XNAS"]
    symbol: Text
    price_unit: Literal["USD_per_share"]
    native_response_sha256: Digest
    source_json_pointer: Text
    event_at_rfc3339: Text
    exchange_code: Literal["Q"]
    sale_condition: Literal["M"]


class _AlpacaSipDailyPrice(_Record):
    origin: Literal["alpaca_sip_daily_close"]
    symbol: Text
    session_et: date
    price_usd: Price
    observed_at: _ReportClock
    native_response_sha256: Digest


class _AlpacaSipDailyClose(_AlpacaSipDailyPrice):
    basis: Literal["vendor_daily_aggregate_unadjusted"]
    source_json_pointer: Text


class _RetainedAlpacaSipDailyClose(_AlpacaSipDailyPrice):
    basis: Literal["retained_l1_daily_aggregate_unadjusted"]
    venue: PrimaryUSVenue
    instrument_id: Text


type _DailyClose = Annotated[
    _AlpacaSipDailyClose | _RetainedAlpacaSipDailyClose, Field(discriminator="basis")
]


class _FinancialEvidence(_Record):
    source_url: HttpUrl
    period_end: date
    observed_at: _ReportClock
    fact_and_scope: Text


class _Scenario(_Record):
    terminal_value_usd_per_share: USD
    eligible_distributions_usd_per_share: USD
    assumptions: Annotated[tuple[Text, ...], Field(min_length=1)]

    @property
    def total(self) -> Decimal:
        with localcontext(_USD_SCENARIO_CONTEXT):
            return self.terminal_value_usd_per_share + self.eligible_distributions_usd_per_share

    def difference_from_cash(self, cash_usd_per_share: Decimal) -> Decimal:
        with localcontext(_USD_SCENARIO_CONTEXT):
            return self.total - cash_usd_per_share


class _Comparison(_Record):
    horizon_et: date
    cash_basis: Literal["same_usd_no_interest_tax_or_fees"]
    base: _Scenario
    downside: _Scenario


def _public_https(url: HttpUrl) -> bool:
    return url.scheme == "https" and url.username is None and url.password is None


def _listing_https(url: HttpUrl, venue: PrimaryUSVenue) -> bool:
    host, listing_host = url.host or "", _EXCHANGE_HOST.get(venue)
    return (
        listing_host is not None
        and _public_https(url)
        and (host == listing_host or host.endswith("." + listing_host))
    )


class _ScreeningBasis(_Record):
    generation_id: Text
    screening_selection_id: Text
    selection_sha256: Digest
    price_session: date | None = Field(default=None, exclude_if=lambda day: day is None)


class ReportDraft(_Record):
    kind: Literal["us_stock_analytical_report"]
    report_id: ReportId
    author_identity: Text
    venue: PrimaryUSVenue
    ticker: Annotated[str, Field(pattern=_TICKER_PATTERN, max_length=_TICKER_MAX_LENGTH)]
    cik: Annotated[str, Field(min_length=10, max_length=10, pattern=r"^0*[1-9][0-9]*$")]
    share_class: Text
    currency: Literal["USD"]
    cutoff_at: _ReportClock
    prepared_at: _ReportClock
    expected_session_et: date
    session_close_at: _ReportClock
    calendar_source_url: HttpUrl
    screening_basis: _ScreeningBasis | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    iex_band: _IEXBand | None = None
    official_close: _OfficialClose | _NasdaqSipClose | None = None
    daily_close: _DailyClose | None = Field(default=None, exclude_if=lambda value: value is None)
    financial_evidence: Annotated[tuple[_FinancialEvidence, ...], Field(min_length=1)]
    thesis: Text
    strongest_countercase: Text
    comparison: _Comparison | None
    unresolved: tuple[Text, ...]

    @property
    def uses_only_alpaca_price_evidence(self) -> bool:
        return self.venue not in _EXCHANGE_HOST

    @property
    def requires_daily_handoff(self) -> bool:
        return self.uses_only_alpaca_price_evidence and self.daily_close is not None

    @model_validator(mode="after")
    def _evidence(self) -> Self:
        calendar_cited = str(self.calendar_source_url) == CALENDAR_URL or _listing_https(
            self.calendar_source_url, self.venue
        )
        if (
            self.prepared_at < self.cutoff_at
            or self.session_close_at > self.cutoff_at
            or _exchange_date(self.session_close_at) != self.expected_session_et
            or not calendar_cited
        ):
            raise ValueError("invalid report cutoff or calendar citation")
        if any(
            fact.observed_at > self.cutoff_at
            or fact.period_end > _exchange_date(fact.observed_at)
            or not _public_https(fact.source_url)
            for fact in self.financial_evidence
        ):
            raise ValueError("financial evidence is unavailable at cutoff")
        band = self.iex_band
        if band is not None and (
            band.last_session_et != self.expected_session_et or band.received_at > self.cutoff_at
        ):
            raise ValueError("IEX window does not establish the expected session at cutoff")
        daily = self.daily_close
        close = self.official_close
        if self.uses_only_alpaca_price_evidence and daily is None and band is not None:
            raise ValueError("IEX does not replace a missing raw SIP daily close")
        if daily is not None and (
            close is not None
            or daily.symbol != self.ticker
            or daily.session_et != self.expected_session_et
            or not self.session_close_at <= daily.observed_at <= self.cutoff_at
        ):
            raise ValueError("daily price requires one matching closed session at cutoff")
        if isinstance(daily, _RetainedAlpacaSipDailyClose) and (
            daily.venue != self.venue or self.screening_basis is None
        ):
            raise ValueError("retained daily price requires the selected US listing")
        if close is not None:
            if (
                close.session_et != self.expected_session_et
                or not self.session_close_at <= close.observed_at <= self.cutoff_at
            ):
                raise ValueError(
                    "official observation requires a matching closed session at cutoff"
                )
            if isinstance(close, _NasdaqSipClose):
                if (
                    close.venue != self.venue
                    or close.symbol != self.ticker
                    or not _public_https(close.source_url)
                ):
                    raise ValueError(
                        "relayed official observation requires the matching XNAS listing"
                    )
            elif not _listing_https(close.source_url, self.venue):
                raise ValueError(
                    "official observation requires a matching listing-exchange citation"
                )
        comparison = self.comparison
        if comparison is not None and (
            self.comparison_price is None
            or comparison.horizon_et <= _exchange_date(self.cutoff_at)
            or comparison.downside.total > comparison.base.total
        ):
            raise ValueError("cash comparison requires a price basis and coherent scenarios")
        if comparison is None and not self.unresolved:
            raise ValueError("missing price or comparison requires an explicit limitation")
        return self

    @property
    def comparison_price(self) -> _OfficialClose | _NasdaqSipClose | _DailyClose | None:
        """The single observed, non-execution price used in the scenario comparison."""
        return self.daily_close or self.official_close


def _require_screening_basis(
    draft: ReportDraft, path: Path | None, *, checked_at: datetime
) -> None:
    ref = draft.screening_basis
    if ref is None:
        if isinstance(draft.daily_close, _RetainedAlpacaSipDailyClose):
            raise ValueError("retained daily price requires the selected US listing")
        if path is not None:
            raise ValueError("a pinned Runs requires an explicit US report screening basis")
        return
    if path is None:
        raise ValueError("a screening-based US report requires its pinned Runs")
    from baibai_engine.investment_judgment.workflow.us_selection_context import (
        require_saved_us_candidate,
    )

    try:
        instrument = require_saved_us_candidate(
            path,
            generation_id=ref.generation_id,
            selection_id=ref.screening_selection_id,
            selection_sha256=ref.selection_sha256,
            session=draft.expected_session_et,
            selection_session=ref.price_session,
            checked_at=checked_at,
            known_at=draft.cutoff_at,
            listing=(draft.venue, draft.ticker),
            issuer_cik=draft.cik,
            financial_citations=tuple(
                (str(f.source_url), f.observed_at) for f in draft.financial_evidence
            ),
        )
    except (EOFError, zlib.error) as error:
        raise ValueError("the pinned US screening result is unreadable") from error
    if (
        isinstance(draft.daily_close, _RetainedAlpacaSipDailyClose)
        and draft.daily_close.instrument_id != instrument
    ):
        raise ValueError("retained daily price differs from the selected instrument")


def admit_new_us_report(
    draft: ReportDraft,
    calendar: AlpacaCalendarReading,
    *,
    checked_at: datetime,
    runs_path: Path | None = None,
    checked_calendar: AlpacaCalendarReading | None = None,
) -> ReportDraft:
    """Check the actual price session and optional discovery evidence for this report."""
    if checked_at.utcoffset() is None or draft.prepared_at > checked_at:
        raise ValueError("US Research draft is after the admission instant")
    require_us_price_session(
        calendar,
        cutoff=draft.cutoff_at,
        checked_at=checked_at,
        price_session=draft.expected_session_et,
        session_close_at=draft.session_close_at,
        checked_calendar=checked_calendar,
    )
    _require_screening_basis(draft, runs_path, checked_at=checked_at)
    return draft


@dataclass(frozen=True, slots=True)
class SipCloseProof:
    """Separate capture inputs, never proof manufactured by the report author."""

    query: NasdaqOfficialCloseQuery
    receipt: SipAuctionReceipt


def sip_official_close_fields(observation: NasdaqOfficialClose) -> dict[str, object]:
    """Project the validated provider observation without altering its precision or source."""
    return _NasdaqSipClose.model_validate(observation, from_attributes=True).model_dump(mode="json")


type CloseProof = SipCloseProof | BarsCapture | SavedAlpacaSIPDay


class SIPDailyCloseZeroVolume(ValueError):
    """The matching post-close bar was observed, but supplied no trading volume."""


class SIPRetainedCloseUnavailable(ValueError):
    """A fixed retained day did not show a usable close for the selected listing."""

    def __init__(
        self,
        reason: Literal[
            "not_saved", "zero_volume", "not_returned", "capture_unverified", "outside_scope"
        ],
    ) -> None:
        self.reason = reason
        super().__init__(reason)


def sip_daily_close_fields(
    capture: BarsCapture,
    *,
    ticker: str,
    session_et: date,
    session_close_at: datetime,
    cutoff_at: datetime,
) -> dict[str, object]:
    """Project the fixed current-session SIP daily close, never a listing-exchange price."""
    query = capture.query
    if (
        query.feed != "sip"
        or query.adjustment != "raw"
        or query.symbol_asof != "-"
        or ticker not in query.symbols
        or not capture.complete
        or any(page.response.received_at > cutoff_at for page in capture.pages)
    ):
        raise ValueError(
            "daily close requires complete literal raw SIP capture available at cutoff"
        )
    for row in normalize_alpaca_daily_bars(capture):
        if row.requested_symbol == ticker and row.trade_date == session_et:
            source = row.sources[0]
            if source.received_at < session_close_at:
                break
            if row.volume == 0:
                raise SIPDailyCloseZeroVolume("raw SIP close requires nonzero observed volume")
            return _AlpacaSipDailyClose(
                origin="alpaca_sip_daily_close",
                basis="vendor_daily_aggregate_unadjusted",
                symbol=ticker,
                session_et=session_et,
                price_usd=row.close,
                observed_at=source.received_at,
                native_response_sha256=source.body_sha256,
                source_json_pointer=source.json_pointer,
            ).model_dump(mode="json")
    raise ValueError("daily close requires the target bar received after the session close")


def _require_matching_direct_nasdaq_link(draft: ReportDraft, close: _OfficialClose) -> None:
    if close.source_url.host not in {"nasdaq.com", "www.nasdaq.com"}:
        return
    path = (close.source_url.path or "").removesuffix("/")
    # Split before decoding so an encoded slash cannot become a route separator.
    parts = tuple(unquote(part) for part in path.split("/"))
    if parts[:3] != ("", "market-activity", "stocks") or len(parts) < 4:
        return
    ticker, section = parts[3], parts[4:]
    symbol = ticker.upper() if ticker.isascii() else ""
    # An ordinary page can contradict the ticker, never establish an official close.
    # The screener is a listing-wide page at the same depth as a stock overview.
    if section not in (("historical-nocp",), ("historical",)) and (
        section
        or symbol == "SCREENER"
        or len(symbol) > _TICKER_MAX_LENGTH
        or re.fullmatch(_TICKER_PATTERN, symbol) is None
    ):
        return
    if symbol != draft.ticker:
        raise ValueError("direct Nasdaq stock link does not match the report ticker")


def _require_retained_sip_close(
    draft: ReportDraft, close: _RetainedAlpacaSipDailyClose, proof: SavedAlpacaSIPDay
) -> None:
    day = proof.day
    if day.session != draft.expected_session_et or day.closed_at != draft.session_close_at:
        raise ValueError("retained SIP close does not describe the verified session")
    for bar in (*day.bars, *day.zero_volume):
        if bar.instrument_id != close.instrument_id:
            continue
        if (bar.mic, bar.symbol) != (close.venue, close.symbol):
            raise ValueError("retained SIP price differs from the selected listing")
        if not day.closed_at <= bar.received_at <= draft.cutoff_at:
            raise ValueError("retained SIP close was not received by the draft cutoff")
        if bar.volume == 0:
            raise SIPRetainedCloseUnavailable("zero_volume")
        if (bar.close, bar.received_at, bar.receipt_sha256) != (
            close.price_usd,
            close.observed_at,
            close.native_response_sha256,
        ):
            raise ValueError("retained SIP close differs from the cited observation")
        return
    if close.instrument_id in {f"us:alpaca:{item}" for item in day.missing}:
        raise SIPRetainedCloseUnavailable("not_returned")
    if close.instrument_id in {f"us:alpaca:{item}" for item in day.unverified}:
        raise SIPRetainedCloseUnavailable("capture_unverified")
    raise SIPRetainedCloseUnavailable("outside_scope")


def require_close_receipt(draft: ReportDraft, sip_proof: CloseProof | None = None) -> None:
    """Revalidate the chosen price evidence before new report or decision admission."""
    daily = draft.daily_close
    if isinstance(daily, _RetainedAlpacaSipDailyClose):
        if not isinstance(sip_proof, SavedAlpacaSIPDay):
            raise ValueError("retained daily close requires its fixed L1 SIP day")
        _require_retained_sip_close(draft, daily, sip_proof)
        return
    if isinstance(daily, _AlpacaSipDailyClose):
        if not isinstance(sip_proof, BarsCapture):
            raise ValueError("daily close requires its fixed SIP bars capture")
        observation = sip_daily_close_fields(
            sip_proof,
            ticker=draft.ticker,
            session_et=draft.expected_session_et,
            session_close_at=draft.session_close_at,
            cutoff_at=draft.cutoff_at,
        )
        # A display scale is not a different price. Other evidence remains exactly as cited.
        if daily.price_usd != finite_decimal(observation.pop("price_usd")) or observation != (
            daily.model_dump(mode="json", exclude={"price_usd"})
        ):
            raise ValueError("daily close differs from the fixed SIP bars capture")
        return
    close = draft.official_close
    if not isinstance(close, _NasdaqSipClose):
        if sip_proof is not None:
            raise ValueError("SIP receipt requires the explicit relayed close variant")
        if isinstance(close, _OfficialClose):
            _require_matching_direct_nasdaq_link(draft, close)
        return
    if not isinstance(sip_proof, SipCloseProof):
        raise ValueError("relayed close requires its original SIP auction receipt")
    if sip_proof.query.symbol != draft.ticker:
        raise ValueError("SIP receipt requires the report's literal ticker")
    observed = read_nasdaq_official_close(
        sip_proof.query,
        sip_proof.receipt,
        listing_venue=draft.venue,
        session_et=draft.expected_session_et,
        session_close_at=draft.session_close_at,
        cutoff_at=draft.cutoff_at,
    )
    if sip_official_close_fields(observed) != close.model_dump(mode="json"):
        raise ValueError("relayed close differs from the accepted original SIP observation")


class ReportReview(_Record):
    report_id: ReportId
    draft_sha256: Digest
    reviewer_identity: Text
    reviewed_at: _ReportClock
    conclusion: Literal["pass"]
    notes: Text


class ReviewedReport(_Record):
    draft: ReportDraft
    review: ReportReview
    rendered_sha256: Digest


def _digest(value: bytes) -> str:
    return sha256(value).hexdigest()


def draft_digest(draft: ReportDraft) -> str:
    return _digest(canonical_json(draft.model_dump(mode="json")).encode())


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _line(text: str) -> str:
    return _one_line(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _bind_report_review(draft: ReportDraft, review: ReportReview) -> str:
    digest = draft_digest(draft)
    author_name = _one_line(draft.author_identity).casefold()
    reviewer_name = _one_line(review.reviewer_identity).casefold()
    if (
        review.report_id != draft.report_id
        or review.draft_sha256 != digest
        or reviewer_name == author_name
        or not review_is_in_order(draft.prepared_at, review.reviewed_at)
    ):
        raise ValueError("review does not bind this exact independent draft")
    return digest


def render(draft: ReportDraft, review: ReportReview) -> bytes:
    digest = _bind_report_review(draft, review)
    lines = [
        f"# {draft.ticker} 米国株 調査・比較（正式提案未発行）",
        "",
        f"- レポートID: {draft.report_id}",
        f"- 原稿SHA-256: {digest}",
        f"- 対象: {draft.venue} / {_line(draft.share_class)} / CIK {draft.cik}",
        f"- 情報締切: {draft.cutoff_at.isoformat()}、対象立会日（ET）: {draft.expected_session_et}",
        f"- 対象立会の終了: {draft.session_close_at.isoformat()}",
        f"- 日付・時刻根拠: {draft.calendar_source_url}",
        "- USD建ての資料。口座・保有・注文可否・執行条件を示しません。",
        "",
        "## 観測価格と評価",
    ]
    if draft.screening_basis is not None and draft.screening_basis.price_session is not None:
        lines.insert(
            5, f"- 調査候補を選んだ選抜の価格日（ET）: {draft.screening_basis.price_session}"
        )
    band = draft.iex_band
    if band is None:
        if draft.daily_close is None:
            lines.append("- IEX観測帯: 未確認。")
    else:
        lines.extend(
            [
                (
                    f"- Alpaca IEX・分割調整済み終値 {band.observations} 観測"
                    f"（{band.first_session_et} ～ {band.last_session_et} ET）: "
                    f"USD {band.low_usd} ～ {band.high_usd} / 株、末尾 USD {band.last_usd} / 株。"
                ),
                f"- IEX受領: {band.received_at.isoformat()}",
                f"- 受領manifest SHA-256: {band.manifest_sha256}",
            ]
        )
    close = draft.comparison_price
    if close is None:
        lines.append("- 上場取引所の無調整終値: 未確認。IEXで代用していません。")
    elif isinstance(close, _AlpacaSipDailyPrice):
        provenance = (
            f"原本SHA-256: {close.native_response_sha256}、該当箇所: {close.source_json_pointer}"
            if isinstance(close, _AlpacaSipDailyClose)
            else f"保持L1日足の原応答SHA-256: {close.native_response_sha256}"
        )
        lines.extend(
            [
                (
                    f"- Alpaca SIPの無調整日足終値: USD {close.price_usd} / 株 "
                    f"（{close.session_et} ET、受領 {close.observed_at.isoformat()}）: {BARS_URL}"
                ),
                (f"- 取引所の公式終値・約定値ではありません。{provenance}"),
            ]
        )
    elif isinstance(close, _NasdaqSipClose):
        lines.extend(
            [
                (
                    f"- Nasdaqの無調整公式終値（Alpaca SIP経由）: USD {close.price_usd} / 株 "
                    f"（{close.session_et} ET、受領 {close.observed_at.isoformat()}）: "
                    f"{close.source_url}"
                ),
                (
                    f"- Q/M: {close.event_at_rfc3339}、"
                    f"原本SHA-256: {close.native_response_sha256}、"
                    f"該当箇所: {close.source_json_pointer}"
                ),
            ]
        )
    else:
        lines.append(
            f"- 上場取引所の無調整終値: USD {close.price_usd} / 株 "
            f"（{close.session_et} ET、取得 {close.observed_at.isoformat()}）: {close.source_url}"
        )
    lines.extend(["", "## 財務・事業の根拠"])
    for fact in draft.financial_evidence:
        lines.append(
            f"- {_line(fact.fact_and_scope)}（期末 {fact.period_end}、"
            f"取得 {fact.observed_at.isoformat()}）: {fact.source_url}"
        )
    lines.extend(
        [
            f"- 仮説: {_line(draft.thesis)}",
            f"- 最強の反対材料: {_line(draft.strongest_countercase)}",
        ]
    )
    lines.extend(["", "## 同期間のUSD現金との比較"])
    comparison = draft.comparison
    if comparison is None:
        lines.append("- 判断保留: 価格条件または比較の前提が未確認です。")
    else:
        assert close is not None
        lines.append(
            f"- {comparison.horizon_et} ETまで。無利息のUSD現金 USD {close.price_usd} / 株相当。"
            "税・費用・為替は含めず、約定・現金残高を仮定しません。"
        )
        for label, scenario in (("基本", comparison.base), ("下振れ", comparison.downside)):
            lines.append(
                f"- {label}: 終価 USD {scenario.terminal_value_usd_per_share}、"
                f"取得権のある分配 USD {scenario.eligible_distributions_usd_per_share}、"
                f"現金との差 USD {scenario.difference_from_cash(close.price_usd):+f}"
                "（各1株当たりの仮定）。"
            )
            lines.extend(f"  - 仮定: {_line(value)}" for value in scenario.assumptions)
    if draft.unresolved:
        lines.extend(["", "## 不足と見直し条件", *(f"- {_line(x)}" for x in draft.unresolved)])
    lines.extend(
        [
            "",
            f"- 別担当の査読: {_line(review.reviewer_identity)}",
            f"- 査読時刻: {review.reviewed_at.isoformat()}",
            f"- 査読所見: {_line(review.notes)}",
        ]
    )
    return ("\n".join(lines) + "\n").encode()


def reviewed_report(
    draft: ReportDraft, review: ReportReview, *, sip_proof: CloseProof | None = None
) -> ReviewedReport:
    require_close_receipt(draft, sip_proof)
    return ReviewedReport(
        draft=draft, review=review, rendered_sha256=_digest(render(draft, review))
    )


def render_reviewed_report(report: ReviewedReport) -> bytes:
    content = render(report.draft, report.review)
    if _digest(content) != report.rendered_sha256:
        raise ValueError("saved render digest differs")
    return content


type USProposalId = Annotated[str, Field(pattern=r"^us-proposal-[a-z0-9-]{1,64}$")]
_US_PROPOSAL_ID: TypeAdapter[str] = TypeAdapter(USProposalId)


class _PerspectiveSource(_Record):
    """A public, human-findable citation. The private source document is not a Web field."""

    label: Annotated[Text, Field(max_length=180)]
    observed_at: _ReportClock

    @field_validator("label")
    @classmethod
    def _no_raw_url(cls, value: str) -> str:
        if "://" in value:
            raise ValueError("cite the public document title and section, not its raw URL")
        return value

    @field_validator("observed_at")
    @classmethod
    def _source_clock(cls, stamp: datetime) -> datetime:
        return stamp.astimezone(UTC)


class _USProposalPerspective(_Record):
    model: PerspectiveModel
    assessment: PerspectiveAssessment
    # Twenty complete decisions share one serving object. Publish a brief and key citations,
    # not all underlying research; the private report is unaffected by these limits.
    summary: Annotated[Text, Field(max_length=480)]
    sources: Annotated[tuple[_PerspectiveSource, ...], Field(max_length=4)]

    @model_validator(mode="after")
    def _citations(self) -> Self:
        if self.assessment not in {"insufficient", "not_applicable"} and not self.sources:
            raise ValueError("assessed model perspective requires a public source citation")
        return self


type USProposalAction = Literal["buy", "hold", "sell", "no_action", "defer", "price_watch"]


class _USPositionFact(_Record):
    """Owner-attested as-of state, not an account, order, or balance."""

    source: Literal["owner_confirmation"]
    venue: PrimaryUSVenue
    ticker: Annotated[str, Field(pattern=_TICKER_PATTERN, max_length=_TICKER_MAX_LENGTH)]
    share_class: Text
    confirmed_at: _ReportClock
    state: Literal["held", "not_held"]


class _USConditionalEntry(_Record):
    kind: Literal["price_conditional_entry"]
    position: _USPositionFact
    valuation_ceiling_usd_per_share: Price


class _USPriceConditionalValue(_Record):
    kind: Literal["price_conditional_value"]
    valuation_ceiling_usd_per_share: Price


class _USHoldingJudgment(_Record):
    kind: Literal[
        "thesis_intact",
        "sufficient_remaining_reward",
        "thesis_invalidated",
        "insufficient_remaining_reward",
    ]
    position: _USPositionFact
    original_thesis: Text
    # One of the facts already included in the independently reviewed analysis.
    financial_evidence_number: Annotated[int, Field(strict=True, ge=1)]


type _USActionBasis = Annotated[
    _USConditionalEntry | _USPriceConditionalValue | _USHoldingJudgment, Field(discriminator="kind")
]


class USProposalDraft(_Record):
    proposal_id: USProposalId
    author_identity: Text
    prepared_at: _ReportClock
    action: USProposalAction
    reason: Text
    revisit_when: Text
    # Absent authored rows must not change the digest of an existing reviewed decision.
    model_perspectives: tuple[_USProposalPerspective, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    action_basis: _USActionBasis | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def comparison_required(self) -> bool:
        return self.action in {"no_action", "buy", "price_watch"} or (
            isinstance(self.action_basis, _USHoldingJudgment)
            and self.action_basis.kind
            in {"sufficient_remaining_reward", "insufficient_remaining_reward"}
        )

    @model_validator(mode="after")
    def _unique_perspectives(self) -> Self:
        models = [row.model for row in self.model_perspectives]
        if len(models) != len(set(models)):
            raise ValueError("a US decision may review each model only once")
        return self


class USProposalReview(_Record):
    proposal_id: USProposalId
    draft_sha256: Digest
    reviewer_identity: Text
    reviewed_at: _ReportClock
    conclusion: Literal["pass"]
    notes: Text


def _validate_decision(draft: USProposalDraft, analysis: ReviewedReport) -> None:
    if any(
        source.observed_at > analysis.draft.cutoff_at.astimezone(UTC)
        for row in draft.model_perspectives
        for source in row.sources
    ):
        raise ValueError("US perspective citation was not observed by the report cutoff")
    if draft.prepared_at < analysis.review.reviewed_at:
        raise ValueError("decision must follow the analysis review")
    report = analysis.draft
    if (
        report.uses_only_alpaca_price_evidence
        and report.daily_close is None
        and draft.action != "defer"
    ):
        raise ValueError("this venue's raw SIP daily close is required")
    if draft.comparison_required and report.comparison is None:
        raise ValueError(f"{draft.action} requires a comparison with observed price evidence")
    if (
        draft.action in {"buy", "hold", "sell", "price_watch"}
        and draft.comparison_required
        and report.daily_close is None
    ):
        raise ValueError(f"{draft.action} requires the verified raw SIP daily close")
    basis = draft.action_basis
    if draft.action in {"no_action", "defer"}:
        if basis is not None:
            raise ValueError("US inaction does not have an active action basis")
        return
    if isinstance(basis, _USConditionalEntry | _USPriceConditionalValue):
        expected = "buy" if isinstance(basis, _USConditionalEntry) else "price_watch"
        if draft.action != expected:
            raise ValueError("US conditional value basis must match the decision action")
        assert report.comparison is not None
        if report.comparison.base.difference_from_cash(basis.valuation_ceiling_usd_per_share) <= 0:
            raise ValueError("US entry valuation ceiling must be below the base case value")
        if isinstance(basis, _USPriceConditionalValue):
            return
    if draft.action == "price_watch":
        raise ValueError("US price watch requires a non-personal valuation basis")
    if basis is None:
        raise ValueError("US buy, hold and sell require an action basis")
    position = basis.position
    if (position.venue, position.ticker, position.share_class) != (
        report.venue,
        report.ticker,
        report.share_class,
    ):
        raise ValueError("US position confirmation must identify the reviewed listing")
    if not report.session_close_at <= position.confirmed_at <= draft.prepared_at:
        raise ValueError("US position confirmation must be between session close and decision")
    if isinstance(basis, _USConditionalEntry):
        if position.state != "not_held":
            raise ValueError("US conditional entry requires a confirmed unheld listing")
        return
    expected = "hold" if basis.kind in {"thesis_intact", "sufficient_remaining_reward"} else "sell"
    if draft.action != expected or position.state != "held":
        raise ValueError("US holding reassessment requires a matching action and confirmed holding")
    if basis.financial_evidence_number > len(report.financial_evidence):
        raise ValueError("US holding reassessment must refer to reviewed financial evidence")
    if basis.kind == "sufficient_remaining_reward":
        comparison, close = report.comparison, report.comparison_price
        assert comparison is not None
        assert close is not None
        if comparison.base.difference_from_cash(close.price_usd) <= 0:
            raise ValueError("US sufficient remaining reward must exceed cash in the base case")


def _require_future_horizon(
    draft: USProposalDraft, analysis: ReviewedReport, *, at: datetime
) -> None:
    comparison = analysis.draft.comparison
    if (
        draft.comparison_required
        and comparison is not None
        and comparison.horizon_et <= _exchange_date(at)
    ):
        raise ValueError(f"{draft.action} requires a comparison horizon after the recorded ET date")


def _decision_digest(draft: USProposalDraft, analysis: ReviewedReport) -> str:
    return _digest(
        canonical_json(
            {
                "decision": draft.model_dump(mode="json"),
                "analysis": analysis.model_dump(mode="json"),
            }
        ).encode()
    )


type USProposalCurrentInputs = AlpacaCalendarReading


class USProposalPriceUnverified(ValueError):
    """A price-incomplete private report does not authorize a new formal defer."""


def _require_current_us_proposal(
    draft: USProposalDraft,
    analysis: ReviewedReport,
    current: USProposalCurrentInputs,
    *,
    checked_at: datetime,
) -> None:
    if checked_at.utcoffset() is None or draft.prepared_at > checked_at:
        raise ValueError("US decision draft is after the admission instant")
    report = analysis.draft
    require_us_price_session(
        current,
        cutoff=checked_at,
        checked_at=checked_at,
        price_session=report.expected_session_et,
        session_close_at=report.session_close_at,
    )
    if draft.action == "defer" and report.comparison_price is None:
        raise USProposalPriceUnverified("recover the verified US close before saving a defer")


def prepare_us_proposal(
    draft: USProposalDraft,
    analysis: ReviewedReport,
    *,
    current: USProposalCurrentInputs,
    checked_at: datetime,
    sip_proof: CloseProof | None = None,
    runs_path: Path | None = None,
) -> str:
    require_close_receipt(analysis.draft, sip_proof)
    _validate_decision(draft, analysis)
    _require_current_us_proposal(draft, analysis, current, checked_at=checked_at)
    _require_screening_basis(analysis.draft, runs_path, checked_at=checked_at)
    _require_future_horizon(draft, analysis, at=checked_at)
    render_reviewed_report(analysis)
    return _decision_digest(draft, analysis)


class USProposal(_Record):
    decision: USProposalDraft
    analysis: ReviewedReport
    review: USProposalReview
    published_at: _ReportClock

    @property
    def price_condition_met_at_recorded_close(self) -> bool | None:
        """Compare only the saved close and opinion ceiling, never an execution quote."""
        basis, close = self.decision.action_basis, self.analysis.draft.comparison_price
        if not isinstance(basis, _USConditionalEntry | _USPriceConditionalValue) or close is None:
            return None
        return close.price_usd <= basis.valuation_ceiling_usd_per_share

    @model_validator(mode="after")
    def _review_matches_decision(self) -> Self:
        draft, review = self.decision, self.review
        _validate_decision(draft, self.analysis)
        _bind_report_review(self.analysis.draft, self.analysis.review)
        if (
            draft.proposal_id != review.proposal_id
            or _decision_digest(draft, self.analysis) != review.draft_sha256
            or _one_line(draft.author_identity).casefold()
            == _one_line(review.reviewer_identity).casefold()
            or not review_is_in_order(draft.prepared_at, review.reviewed_at, by=self.published_at)
        ):
            raise ValueError("independent review does not bind the exact US decision")
        _require_future_horizon(draft, self.analysis, at=self.published_at)
        return self


def _published_key(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="microseconds")


def save_us_proposal(
    path: Path,
    draft: USProposalDraft,
    analysis: ReviewedReport,
    review: USProposalReview,
    *,
    read_current: Callable[[], USProposalCurrentInputs],
    clock: Callable[[], datetime],
    sip_proof: CloseProof | None = None,
    runs_path: Path | None = None,
) -> USProposal:
    """Check the caller's current local pin after acquiring the App write lock."""
    require_close_receipt(analysis.draft, sip_proof)
    render_reviewed_report(analysis)
    with closing(connect_existing(path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        current = read_current()
        # A wait for the writer or file decoding can cross the NY session boundary.
        published_at = clock()
        _require_current_us_proposal(draft, analysis, current, checked_at=published_at)
        _require_screening_basis(analysis.draft, runs_path, checked_at=published_at)
        proposal = USProposal(
            decision=draft, analysis=analysis, review=review, published_at=published_at
        )
        payload = canonical_json(proposal.model_dump(mode="json"))
        connection.execute(
            "INSERT INTO us_equity_proposal(proposal_id, published_at, payload) VALUES (?, ?, ?)",
            (draft.proposal_id, _published_key(proposal.published_at), payload),
        )
    return proposal


def _load_row(row: sqlite3.Row | None) -> USProposal | None:
    if row is None:
        return None
    proposal = USProposal.model_validate_json(row[2])
    if proposal.decision.proposal_id != row[0] or _published_key(proposal.published_at) != row[1]:
        raise ValueError("stored US decision identity or publication time differs")
    return proposal


def load_us_proposal(connection: sqlite3.Connection, proposal_id: str) -> USProposal | None:
    """Read the exact saved US decision; never look in the Japan proposal tables."""
    return _load_row(
        connection.execute(
            "SELECT proposal_id, published_at, payload FROM us_equity_proposal WHERE proposal_id=?",
            (proposal_id,),
        ).fetchone()
    )


def published_us_proposal_ids(
    connection: sqlite3.Connection, *, limit: int
) -> tuple[str | None, ...]:
    """List bounded publication slots; a malformed ID is an unnamed unreadable slot."""
    if limit < 1:
        raise ValueError("US publication list needs a positive limit")
    ids: list[str | None] = []
    known: set[str] = set()
    for (raw_id,) in connection.execute(
        "SELECT proposal_id FROM us_equity_proposal "
        "ORDER BY published_at DESC, proposal_id DESC LIMIT ?",
        (limit,),
    ):
        try:
            proposal_id = _US_PROPOSAL_ID.validate_python(raw_id, strict=True)
        except ValidationError:
            ids.append(None)
            continue
        if proposal_id in known:
            raise ValueError("duplicate US publication ID")
        known.add(proposal_id)
        ids.append(proposal_id)
    return tuple(ids)


def load_latest_us_proposal(connection: sqlite3.Connection) -> USProposal | None:
    """Read the latest US decision by UTC publication, without falling back if unreadable."""
    return _load_row(
        connection.execute(
            "SELECT proposal_id, published_at, payload FROM us_equity_proposal "
            "ORDER BY published_at DESC, proposal_id DESC LIMIT 1"
        ).fetchone()
    )

"""Reviewed, per-share economic assessments. No order, portfolio or account inputs."""

import hashlib
import re
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from typing import Annotated, Any, Literal, Self
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    field_validator,
    model_validator,
)

from baibai_engine.primitives.json import encode_json
from baibai_engine.primitives.perspectives import PerspectiveModel
from baibai_engine.primitives.stocks import PrimaryUSVenue, normalize_ticker


def _decimal_input(value: object) -> object:
    if not isinstance(value, (str, Decimal)):
        raise ValueError("financial quantities must be decimal strings")
    if isinstance(value, str) and len(value) > 64:
        raise ValueError("financial quantity exceeds supported precision")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid decimal quantity") from exc
    exponent = number.as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -18 or number.adjusted() >= 30:
        raise ValueError("financial quantity must be finite and fit 30 integer / 18 decimal places")
    return number


def _number(value: Decimal) -> str:
    if not value:
        return "0"
    # Do not normalize() through the arithmetic context: it may round the stored input.
    result = format(value, "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


Text = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1)]
Amount = Annotated[
    Decimal, BeforeValidator(_decimal_input), PlainSerializer(_number, when_used="json")
]
Positive = Annotated[Amount, Field(gt=0)]
Nonnegative = Annotated[Amount, Field(ge=0)]
Probability = Annotated[Amount, Field(ge=0, le=1)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


# These are public disclosure/statistics routes, not a trust rule for arbitrary storage URLs.
_PUBLIC_SOURCE_PATHS: dict[str, tuple[str, ...]] = {
    "www.sec.gov": ("/Archives/edgar/data/",),
    "www.jpx.co.jp": (
        "/markets/",
        "/listing/",
        "/equities/",
        "/corporate/",
        "/sicc/",
        "/news/",
        "/english/",
    ),
    "www2.jpx.co.jp": ("/disc/", "/tseHpFront/"),
    "www.fsa.go.jp": ("/policy/", "/news/", "/common/", "/en/"),
    "disclosure2.edinet-fsa.go.jp": ("/guide/", "/weee", "/WEEE", "/WZEK"),
    "www.federalreserve.gov": (
        "/releases/",
        "/monetarypolicy/",
        "/newsevents/",
        "/publications/",
        "/econres/",
        "/feeds/",
    ),
    "fred.stlouisfed.org": ("/series/",),
    "www.boj.or.jp": ("/statistics/", "/research/", "/mopo/", "/announcements/", "/rss/", "/en/"),
    "www.mof.go.jp": (
        "/jgbs/",
        "/statistics/",
        "/policy/",
        "/tax_policy/",
        "/public_relations/",
        "/english/",
    ),
    "www.ecb.europa.eu": ("/stats/", "/press/", "/pub/", "/mopo/", "/rss/"),
}


class Evidence(_Record):
    label: Text
    public_url: str | None = None

    @field_validator("public_url")
    @classmethod
    def public_permalink(cls, value: str | None) -> str | None:
        if value is None:
            return None
        url = urlsplit(value)
        host = url.hostname
        if (
            url.scheme != "https"
            or not host
            or re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}", host) is None
            or host.endswith(
                (".localhost", ".local", ".internal", ".test", ".invalid", ".lan", ".home.arpa")
            )
            or url.username is not None
            or url.password is not None
            or url.port not in (None, 443)
            or url.query
            or url.fragment
            or "\\" in value
            or any(c.isspace() or ord(c) < 32 for c in value)
        ):
            raise ValueError("use a public HTTPS permalink without credentials, or label only")
        return value

    def public_view(self) -> dict[str, str | None]:
        link = self.public_url
        if link:
            url = urlsplit(link)
            if url.hostname == "disclosure2dl.edinet-fsa.go.jp":
                public_path = bool(re.fullmatch(r"/searchdocument/pdf/S[0-9A-Z]{7}\.pdf", url.path))
            elif url.hostname == "www.jpx.co.jp" and url.path.startswith("/automation/"):
                public_path = bool(
                    re.fullmatch(
                        r"/automation/markets/statistics-equities/daily/files/([0-9]{6})/"
                        r"stq_\1[0-9]{2}\.pdf",
                        url.path,
                    )
                )
            elif url.hostname == "www.pmi.spglobal.com":
                # Same canonical public release as the PMI source; not its site or PDF contents.
                public_path = bool(
                    re.fullmatch(
                        r"https://www\.pmi\.spglobal\.com/Public/Home/PressRelease/[0-9a-f]{32}",
                        link,
                    )
                )
            elif url.hostname == "www.mhlw.go.jp":
                # Published press releases, official attachments and policy pages.
                public_path = bool(
                    re.fullmatch(
                        r"/(?:stf/newpage_[0-9]+\.html|content/[0-9]{8}/[0-9]{9}\.pdf|"
                        r"stf/seisakunitsuite/bunya/[a-zA-Z0-9_/-]+\.html)",
                        url.path,
                    )
                )
            elif url.hostname == "www2.census.gov":
                public_path = link == f"https://www2.census.gov{url.path}" and bool(
                    re.fullmatch(
                        r"/retail/releases/historical/marts/adv[0-9]{2}(?:0[1-9]|1[0-2])\.pdf",
                        url.path,
                    )
                )
            elif url.hostname == "www.federalregister.gov":
                public_path = link == f"https://www.federalregister.gov{url.path}" and bool(
                    re.fullmatch(
                        r"/documents/[0-9]{4}/(?:0[1-9]|1[0-2])/(?:0[1-9]|[12][0-9]|3[01])/"
                        r"[0-9]{4}-[0-9]{5}/[a-z0-9]+(?:-[a-z0-9]+)*",
                        url.path,
                    )
                )
            else:
                public_path = url.path.startswith(_PUBLIC_SOURCE_PATHS.get(url.hostname or "", ()))
            if not public_path or ".." in unquote(url.path).split("/"):
                link = None
        return {"label": self.label, "public_url": link}


class Scenario(_Record):
    label: Text
    # Future price and eligible, not-already-included cash BY THE HORIZON,
    # per original share, in the assessment's quote currency (including any split adjustment).
    terminal_value: Nonnegative
    distributions: Nonnegative
    probability: Probability | None = None

    def profit_per_share(self, quote: Decimal) -> Decimal:
        return self.terminal_value + self.distributions - quote


class ModelAssessment(_Record):
    """L3の執筆者が、この価格での割安仮説への作用と根拠の確かさを別々に記す。"""

    model_id: PerspectiveModel
    strength: Annotated[int, Field(strict=True, ge=-2, le=2)]
    confidence: Literal["low", "medium", "high"]
    summary: Text


class ExDistributionComparison(_Record):
    """Remove only the reviewed present value of the same eligible distributions."""

    excluded_eligible_distribution_pv_per_share: Nonnegative
    evidence_label: Text


class ReportContext(_Record):
    """評価の前に事業と稼ぐ力を伝える。価格や売買判断はここに書かない。"""

    # 誰に何を売って稼ぐ会社か。主な製品・収益源と事業の強みを伝える。
    company_overview: Text
    # 現在の事業や競争優位を理解するための、原典に基づく沿革・ブランド・理念。
    # 未収録の旧稿には何も補わず、査読済みの原稿のバイト列を変えない。
    company_background: Text | None = Field(
        default=None, exclude_if=lambda background: background is None
    )
    # 稼ぐ力がどう変わったか。実績と見通しを区別し、判断に効く事実を残す。
    finance_and_growth: Text


class OpportunityAssessment(_Record):
    """A new research finding, not a migration of an order label or a position."""

    market: Literal["JP", "US"]
    ticker: Annotated[Text, Field(pattern=r"^[A-Z0-9]+(?:[.-][A-Z0-9]+)*$")]
    company_name: Text | None = Field(default=None, exclude_if=lambda name: name is None)
    sector: Text | None = Field(default=None, exclude_if=lambda sector: sector is None)
    share_class: Text
    primary_mic: PrimaryUSVenue | None = Field(default=None, exclude_if=lambda mic: mic is None)
    currency: Literal["JPY", "USD"]
    as_of: date
    quote_date: date
    quote_price: Positive
    horizon_end: date
    author: Text
    conclusion: Literal["supported", "not_supported", "undetermined"]
    report_context: ReportContext | None = Field(
        default=None, exclude_if=lambda context: context is None
    )
    # 現在の価格で割安の仮説を支持できるか。その判断を変える理由。
    rationale: Text
    countercase: Text
    revisit_when: Text
    evidence: tuple[Evidence, ...]
    # 世界・業界の変化がこの企業の需要・費用・資金調達に効く経路。
    gi_effect: Text | None = None
    # Missing perspectives are not neutral marks; keep a report without marks byte-identical.
    model_assessments: tuple[ModelAssessment, ...] = Field(
        default=(), exclude_if=lambda rows: not rows
    )
    current_value_per_share: Nonnegative | None = None
    # Absence is unknown, and must not change the signed bytes of an older assessment.
    ex_distribution_comparison: ExDistributionComparison | None = Field(
        default=None, exclude_if=lambda basis: basis is None
    )
    scenarios: tuple[Scenario, ...] = ()
    probability_kind: Literal["subjective", "observed"] | None = None
    probability_basis: Text | None = None

    @field_validator("share_class")
    @classmethod
    def canonical_share_class(cls, value: str) -> str:
        # Identifiers come from the market source: never infer class from a ticker or display name.
        if not re.fullmatch(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*", value):
            raise ValueError("share_class must be a single stable source identifier")
        return value.upper() if len(value) == 1 else value.lower()

    @field_validator("as_of", "quote_date", "horizon_end", mode="before")
    @classmethod
    def calendar_date(cls, value: object) -> date:
        if type(value) is date:
            return value
        if isinstance(value, str) and len(value) == 10:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() == value:
                return parsed
        raise ValueError("market calendar dates must be ISO YYYY-MM-DD")

    @model_validator(mode="after")
    def coherent_inputs(self) -> Self:
        if self.currency != {"JP": "JPY", "US": "USD"}[self.market]:
            raise ValueError("quote and outcomes must use the market's native currency")
        if self.primary_mic is not None and self.market != "US":
            raise ValueError("primary_mic identifies a US listing")
        if not self.quote_date <= self.as_of < self.horizon_end:
            raise ValueError("dates must satisfy quote_date <= as_of < horizon_end")
        if len({row.model_id for row in self.model_assessments}) != len(self.model_assessments):
            raise ValueError("model_assessments must contain at most one assessment per model")
        if not self.evidence and (
            self.conclusion != "undetermined"
            or self.report_context is not None
            or self.company_name is not None
            or self.sector is not None
            or self.primary_mic is not None
            or self.current_value_per_share is not None
            or self.scenarios
            or self.model_assessments
        ):
            raise ValueError(
                "an issuer, listing, conclusion or valuation requires attributed evidence"
            )
        if (basis := self.ex_distribution_comparison) is not None:
            if self.current_value_per_share is None:
                raise ValueError("ex_distribution_comparison requires current_value_per_share")
            if sum(source.label == basis.evidence_label for source in self.evidence) != 1:
                raise ValueError(
                    "ex_distribution_comparison must identify one existing evidence label"
                )
            if basis.excluded_eligible_distribution_pv_per_share >= self.quote_price:
                raise ValueError("comparison_quote_price must be positive")
        weights = [s.probability for s in self.scenarios if s.probability is not None]
        if weights:
            if len(weights) != len(self.scenarios) or sum(weights) != 1:
                raise ValueError("scenario weights must be complete and sum to one")
            if self.probability_kind is None or self.probability_basis is None:
                raise ValueError("weighted scenarios require probability kind and basis")
        elif self.probability_kind is not None or self.probability_basis is not None:
            raise ValueError("probability provenance requires scenario weights")
        return self

    @property
    def comparison_quote_price(self) -> Decimal | None:
        if (basis := self.ex_distribution_comparison) is None:
            return None
        # Both inputs may have 30 integer and 18 fractional places. Keep their difference exact.
        with localcontext() as context:
            context.prec = 48
            return self.quote_price - basis.excluded_eligible_distribution_pv_per_share

    def require_new_reviewed_inputs(self) -> None:
        if self.market == "JP":
            normalize_ticker(self.ticker)
        if self.current_value_per_share is not None:
            if self.ex_distribution_comparison is None:
                raise ValueError("a valued assessment requires ex_distribution_comparison")
            if self.report_context is None:
                raise ValueError("a valued assessment requires report_context")

    def digest(self) -> str:
        canonical = encode_json(self.model_dump(mode="json"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def draft_public_view(self) -> dict[str, Any]:
        """Show an unsigned preview of this assessment's public fields."""
        return _public_assessment_view(self, self.digest())


class OpportunityReview(_Record):
    assessment_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    reviewer: Text
    reviewed_at: AwareDatetime


class ReviewedOpportunity(_Record):
    assessment: OpportunityAssessment
    review: OpportunityReview

    @model_validator(mode="after")
    def bound_review(self) -> Self:
        if self.assessment.author.casefold() == self.review.reviewer.casefold():
            raise ValueError("the reviewer must be different from the author")
        if self.assessment.digest() != self.review.assessment_sha256:
            raise ValueError("review does not match the exact assessment")
        zone = ZoneInfo("Asia/Tokyo" if self.assessment.market == "JP" else "America/New_York")
        if self.review.reviewed_at.astimezone(zone).date() < self.assessment.as_of:
            raise ValueError("review precedes the assessment date in its market")
        return self

    @property
    def assessment_id(self) -> str:
        return self.review.assessment_sha256

    def public_view(self) -> dict[str, Any]:
        """Project only public fields; percentage-like results are fractional decimal strings."""
        return _public_assessment_view(self.assessment, self.assessment_id)


def _public_assessment_view(a: OpportunityAssessment, assessment_id: str) -> dict[str, Any]:
    quote = a.quote_price
    out = a.model_dump(
        mode="json",
        include={
            "market",
            "ticker",
            "company_name",
            "sector",
            "share_class",
            "primary_mic",
            "currency",
            "as_of",
            "quote_date",
            "quote_price",
            "horizon_end",
            "conclusion",
            "report_context",
            "rationale",
            "countercase",
            "revisit_when",
            "gi_effect",
            "model_assessments",
            "current_value_per_share",
            "probability_kind",
            "probability_basis",
        },
    )
    values = []
    weighted_profit = Decimal(0)
    gain_probability = Decimal(0)
    for scenario in a.scenarios:
        profit = scenario.profit_per_share(quote)
        values.append(
            {
                **scenario.model_dump(mode="json"),
                "profit_per_share": _number(profit),
                "return_fraction": _number(profit / quote),
            }
        )
        if scenario.probability is not None:
            weighted_profit += scenario.probability * profit
            if profit > 0:  # breaking even is not a gain
                gain_probability += scenario.probability
    weighted = a.probability_kind is not None
    v = a.current_value_per_share
    comparison = a.comparison_quote_price
    return {
        **out,
        "assessment_id": assessment_id,
        "evidence": [source.public_view() for source in a.evidence],
        "scenarios": values,
        "comparison_quote_price": _number(comparison) if comparison is not None else None,
        "value_discount": _number((v - comparison) / v)
        if comparison is not None and v is not None and v > 0
        else None,
        "value_upside": _number((v - comparison) / comparison)
        if comparison is not None and v is not None
        else None,
        "expected_profit_per_share": _number(weighted_profit) if weighted else None,
        "expected_return": _number(weighted_profit / quote) if weighted else None,
        "probability_of_gain": _number(gain_probability) if weighted else None,
    }

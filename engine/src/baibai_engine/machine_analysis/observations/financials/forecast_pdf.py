"""明示された会社予想のPDF観測。実績比較・予想判定・価格換算とは別の責務。"""

from __future__ import annotations

import hashlib
import io
import re
import unicodedata
from collections.abc import Sequence
from datetime import date, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from baibai_engine.machine_analysis.observations.financials.pdf_statements import (
    disclosure_identity,
)
from baibai_engine.primitives.time import JST

REVISION = "issuer-forecast-pdf-v1"
type ForecastKind = Literal[
    "point",
    "range",
    "withdrawn",
    "not_disclosed",
    "scope_transition",
    "scope_reference",
    "short_result",
    "reaffirmed",
    "supplemental",
]
type Basis = Literal["consolidated", "nonconsolidated"]
type Standard = Literal["JP", "IFRS"]
type Metric = Literal["sales", "operating_profit", "ordinary_profit", "profit", "eps"]
_DATE = r"(\d{4})年(\d{1,2})月(\d{1,2})日"
_NUMBER = r"[△−-]?\d[\d,]*(?:\.\d+)?"
_CELL = rf"{_NUMBER}(?:\s*[~〜～]\s*{_NUMBER})?"
_JP_FIELDS: tuple[Metric, ...] = ("sales", "operating_profit", "ordinary_profit", "profit", "eps")
_IFRS_FIELDS: tuple[Metric, ...] = ("sales", "operating_profit", "profit", "eps")


class ForecastBound(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    metric: Metric
    lower: float
    upper: float
    unit: Literal["JPY_million", "JPY_per_share"]


class ForecastPdfEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    ticker: str
    disclosure_number: str
    source_url: str
    source_sha256: str
    bundle_id: str
    resource_name: str
    received_at: AwareDatetime
    published_on: date | None = None
    period_start: date | None = None
    period_end: date | None = None
    statement_basis: Basis | None = None
    accounting_standard: Standard | None = None
    kind: ForecastKind | None = None
    # 観測値は原本の表示単位のまま保持する。中点や前年比を円額に変換しない。
    bounds: tuple[ForecastBound, ...] = ()
    rounding: Literal["truncate_below_unit", "round_to_unit", "unspecified"] = "unspecified"
    reference_on: date | None = None
    evidence_page: int | None = None
    extractor_revision: str = REVISION
    reason: str | None = None


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _day(parts: Sequence[str]) -> date:
    return date(*(int(v) for v in parts))


def _numeric(value: str) -> float:
    return float(value.replace(",", "").replace("△", "-").replace("−", "-"))


def _bound(metric: Metric, text: str) -> ForecastBound:
    values = [_numeric(value) for value in re.split(r"\s*[~〜～]\s*", text)]
    if values[0] > values[-1]:
        raise ValueError("forecast_range_order_invalid")
    return ForecastBound(
        metric=metric,
        lower=values[0],
        upper=values[-1],
        unit="JPY_per_share" if metric == "eps" else "JPY_million",
    )


def _annual_period(match: re.Match[str]) -> tuple[date, date]:
    start, end = _day(match.groups()[-6:-3]), _day(match.groups()[-3:])
    if not start <= end:
        raise ValueError("forecast_period_invalid")
    return start, end


def _annual_table(first: str, compact: str, standard: Standard) -> tuple[ForecastBound, ...] | None:
    # 表見出し・額と増減率の列順が明示された定型短信に限定する。
    headers = {
        "JP": "売上高営業利益経常利益親会社株主に帰属する当期純利益1株当たり当期純利益",
        "IFRS": "売上収益営業利益親会社の所有者に帰属する当期利益基本的1株当たり当期利益",
    }
    fields = _JP_FIELDS if standard == "JP" else _IFRS_FIELDS
    if headers[standard] + "百万円%" * (len(fields) - 1) + "円銭" not in compact:
        return None
    pattern = (
        r"(?m)^\s*通期\s+"
        + r"\s+".join(rf"({_CELL}|[―−-])" for _ in range(2 * len(fields) - 1))
        + r"(?=\s*(?:\(注\)|$|\n[123]\.))"
    )
    rows = list(re.finditer(pattern, first))
    if len(rows) != 1:
        return None
    values = rows[0].groups()[::2]
    return tuple(
        _bound(metric, text)
        for metric, text in zip(fields, values, strict=True)
        if text not in {"―", "−", "-"}
    )


def extract_forecast_pages(base: ForecastPdfEvidence, pages: Sequence[str]) -> ForecastPdfEvidence:
    """明示された通期の表・撤回・予想対象変更のみを観測する。未知の文面は推測しない。"""
    try:
        if not pages:
            raise ValueError("forecast_pdf_pages_missing")
        first = unicodedata.normalize("NFKC", pages[0])
        compact = _compact(first)
        # URLのissuerとの一致、本文公表日の確定。ファイル名の日付ではない。
        identity = re.search(
            r"コ\s*ー\s*ド(?:\s*番\s*号)?\s*:?\s*([0-9A-Z]{4})(?=\s|東証|名証|[)])", first
        )
        if identity is None or identity[1] != base.ticker:
            raise ValueError("forecast_pdf_issuer_mismatch")
        days = re.findall(r"(?m)^ *([0-9]{4}) *年 *([0-9]{1,2}) *月 *([0-9]{1,2}) *日 *$", first)
        if len(days) != 1:
            raise ValueError("forecast_pdf_publication_date_unknown")
        published = _day(days[0])
        if published > base.received_at.astimezone(JST).date():
            raise ValueError("forecast_pdf_publication_after_receipt")
        base = base.model_copy(update={"published_on": published, "evidence_page": 1})
        annual = list(
            re.finditer(
                r"3\.\d{4}年\d{1,2}月期の(連結|個別)業績予想\("
                + _DATE
                + r"[~〜～]"
                + _DATE
                + r"\)",
                compact,
            )
        )
        standard: Standard | None = (
            "JP"
            if "決算短信〔日本基準〕" in compact
            else "IFRS"
            if "決算短信〔IFRS〕" in compact
            else None
        )
        if len(annual) == 1 and standard is not None:
            match = annual[0]
            start, end = _annual_period(match)
            basis: Basis = "consolidated" if match[1] == "連結" else "nonconsolidated"
            section = compact[match.end() :]
            # 連結予想を記載しない理由が、明示された通期個別予想への移行の場合。
            scope = re.search(
                r"非連結決算へ移行するため、連結業績予想は記載しておりません。"
                r"連結決算から非連結決算へ移行することによる業績予想の修正については、"
                + _DATE
                + r"公表",
                section,
            )
            current = base.model_copy(
                update={
                    "period_start": start,
                    "period_end": end,
                    "statement_basis": basis,
                    "accounting_standard": standard,
                    "rounding": "truncate_below_unit"
                    if "百万円未満切捨て" in compact
                    else "round_to_unit"
                    if "百万円未満四捨五入" in compact
                    else "unspecified",
                }
            )
            if scope is not None:
                reference = _day(scope.groups())
                if reference >= published:
                    raise ValueError("forecast_scope_reference_after_publication")
                return current.model_copy(
                    update={
                        "kind": "scope_reference",
                        "statement_basis": "nonconsolidated",
                        "reference_on": reference,
                    }
                )
            if re.search(r"通期業績予想.{0,160}取り下げることといたします", section):
                return current.model_copy(update={"kind": "withdrawn"})
            if re.search(r"(?:連結)?業績予想は(?:開示|記載)しておりません", section):
                return current.model_copy(update={"kind": "not_disclosed"})
            values = _annual_table(first, compact, standard)
            if values:
                kind = "range" if any(v.lower != v.upper for v in values) else "point"
                return current.model_copy(update={"kind": kind, "bounds": values})
            raise ValueError("forecast_pdf_annual_table_unsupported")
        transition = re.search(
            r"通期個別業績予想数値の修正\(" + _DATE + r"[~〜～]" + _DATE + r"\)", compact
        )
        if (
            transition is not None
            and "非連結決算への移行及び通期個別業績予想の修正" in compact
            and re.search(r"連結子会社が存在しなくなるため、.{0,50}非連結決算へ移行", compact)
        ):
            start, end = _annual_period(transition)
            # 当該個別予想の今回B行のみ。参考連結値・旧値・増減額の行は使わない。
            pattern = (
                r"(?m)^\s*今回修正予想\s*\(?B\)?\s+"
                + r"\s+".join(rf"({_NUMBER})" for _ in range(5))
                + r"\s*$"
            )
            rows = list(re.finditer(pattern, first))
            if (
                len(rows) != 1
                or "(単位:百万円)売上高営業利益経常利益当期純利益1株当たり当期純利益"
                not in compact[transition.end() :]
            ):
                raise ValueError("forecast_pdf_scope_point_unknown")
            return base.model_copy(
                update={
                    "kind": "scope_transition",
                    "period_start": start,
                    "period_end": end,
                    "statement_basis": "nonconsolidated",
                    # 通期個別の表示単位は確認済みだが、本開示自身には会計基準・丸めの明記がない。
                    "bounds": tuple(
                        _bound(field, value)
                        for field, value in zip(_JP_FIELDS, rows[0].groups(), strict=True)
                    ),
                }
            )
        short = re.search(
            r"第[123]四半期連結決算速報値\(" + _DATE + r"[~〜～]" + _DATE + r"\)", compact
        )
        if (
            short is not None
            and re.search(r"第[123]四半期連結決算速報", compact)
            and not re.search(r"(?:通期|年間)(?:連結|個別)?業績予想", _compact("".join(pages)))
        ):
            start, end = _annual_period(short)
            if end > published:
                raise ValueError("forecast_short_period_after_publication")
            return base.model_copy(
                update={
                    "kind": "short_result",
                    "period_start": start,
                    "period_end": end,
                    "statement_basis": "consolidated",
                }
            )
        reaffirmed = re.search(_DATE + r"付[「]業績予想の修正に関するお知らせ[」]のとおり", compact)
        if (
            reaffirmed is not None
            and "期末配当予想の修正" in compact
            and re.search(r"当期純利益の予想を.{0,80}に(?:上方|下方)修正しております", compact)
        ):
            return base.model_copy(
                update={
                    "kind": "reaffirmed",
                    "reference_on": _day(reaffirmed.groups()),
                }
            )
        if (
            "数値データ(XBRL)の一部訂正について" in compact
            and "通期個別業績予想数値の修正" in compact
            and "開示資料(PDFファイル)および開示数値につきましては、訂正はございません" in compact
        ):
            return base.model_copy(update={"kind": "supplemental"})
        raise ValueError("forecast_pdf_layout_unsupported")
    except (ValueError, IndexError) as error:
        return base.model_copy(update={"reason": str(error), "kind": None, "bounds": ()})


def extract_forecast_pdf(
    *,
    content: bytes,
    source_url: str,
    received_at: datetime,
    bundle_id: str,
    resource_name: str,
) -> ForecastPdfEvidence:
    ticker, disclosure = disclosure_identity(source_url)
    base = ForecastPdfEvidence(
        ticker=ticker,
        disclosure_number=disclosure,
        source_url=source_url,
        source_sha256=hashlib.sha256(content).hexdigest(),
        received_at=received_at,
        bundle_id=bundle_id,
        resource_name=resource_name,
    )
    if len(content) > 16 * 1024 * 1024 or not content.startswith(b"%PDF-"):
        return base.model_copy(update={"reason": "forecast_pdf_format_or_size_unsupported"})
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(content))
        if len(reader.pages) > 80:
            return base.model_copy(update={"reason": "forecast_pdf_page_limit"})
        pages = [reader.pages[0].extract_text()] if len(reader.pages) else []
        # 通常短信の表は第1頁。短期速報の同時通期修正を除外するときだけ全文を確認。
        if pages and "決算速報" in _compact(pages[0]):
            pages.extend(page.extract_text() for page in reader.pages[1:])
        return extract_forecast_pages(base, pages)
    except (PdfReadError, ValueError, KeyError) as error:
        return base.model_copy(
            update={"reason": "forecast_pdf_read_failed:" + type(error).__name__}
        )

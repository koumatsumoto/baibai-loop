"""明示された会社予想のPDF観測。実績比較・予想判定・価格換算とは別の責務。"""

from __future__ import annotations

import hashlib
import io
import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from itertools import pairwise
from math import isfinite
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from baibai_engine.machine_analysis.observations.financials.forecast_units import (
    ForecastDividendSplitBasis,
    ForecastEpsSplitBasis,
)
from baibai_engine.primitives.jpx_disclosure import disclosure_identity
from baibai_engine.primitives.time import JST

if TYPE_CHECKING:
    from pypdf import PageObject

REVISION = "issuer-forecast-pdf-v4"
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
_CONTINUED_ORDINARY_SPLIT_PLAN = (
    _DATE + r"(?:を効力発生日として、|付で)普通株式(\d+)株につき(\d+)株の割合で株式分割"
    r"(?:を実施する予定です。|を行う予定です。|を行うことを決議いたしました。|を行います。)"
)
# Match the whole table shape first, including a malformed competing row.
_NUMBER = r"[△−-]?\d[\d,]*(?:\.\d+)?"
_CELL = rf"{_NUMBER}(?:\s*[~〜～]\s*{_NUMBER})?"
_VALID_NUMBER = r"[△−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_VALID_CELL = re.compile(rf"{_VALID_NUMBER}(?:\s*[~〜～]\s*{_VALID_NUMBER})?")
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
    eps_split_basis: ForecastEpsSplitBasis | None = None
    dividend_split_basis: ForecastDividendSplitBasis | None = None
    reference_on: date | None = None
    evidence_page: int | None = None
    extractor_revision: str = REVISION
    reason: str | None = None


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _day(parts: Sequence[str]) -> date:
    return date(*(int(v) for v in parts))


def _numeric(value: str) -> float:
    if re.fullmatch(_VALID_NUMBER, value) is None:
        raise ValueError("forecast_pdf_number_grouping_invalid")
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


@dataclass(frozen=True, slots=True)
class _PositionedText:
    text: str
    x: float
    y: float


def _positioned_text(page: PageObject) -> tuple[_PositionedText, ...]:
    """Use only upright first-page visitor fragments, not a layout-reordered text stream."""
    from pypdf.errors import PdfReadError

    try:
        if page.rotation != 0:
            return ()
        left, bottom, right, top = map(float, page.cropbox)
    except (PdfReadError, ValueError, KeyError, IndexError, TypeError):
        return ()
    if not all(map(isfinite, (left, bottom, right, top))) or not (left < right and bottom < top):
        return ()
    fragments: list[_PositionedText] = []
    invalid = False

    def visit(text: str, cm: list[float], tm: list[float], font: object, size: float) -> None:
        nonlocal invalid
        compact = _compact(text)
        if not compact:
            return
        if len(cm) != 6 or len(tm) != 6:
            invalid = True
            return
        # Compose the text and current transformation matrices. Raw tm offsets
        # are local to the text object and need not be page coordinates.
        a, b = tm[0] * cm[0] + tm[1] * cm[2], tm[0] * cm[1] + tm[1] * cm[3]
        c, d = tm[2] * cm[0] + tm[3] * cm[2], tm[2] * cm[1] + tm[3] * cm[3]
        x, y = tm[4] * cm[0] + tm[5] * cm[2] + cm[4], tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        if (
            not all(map(isfinite, (a, b, c, d, x, y, size)))
            or not (a > 0 and d > 0 and b == c == 0 and size > 0)
            or not (left <= x <= right and bottom <= y <= top)
        ):
            invalid = True
            return
        fragments.append(_PositionedText(compact, x, y))

    try:
        page.extract_text(visitor_text=visit)
    except (PdfReadError, ValueError, KeyError, IndexError, TypeError):
        # A failed optional positional witness cannot discard the independent note.
        return ()
    return () if invalid else tuple(fragments)


def _reordered_annual_table(
    compact: str,
    heading: str,
    columns: tuple[str, ...],
    units: tuple[str, ...],
    cells: tuple[str, ...],
    fragments: tuple[_PositionedText, ...],
) -> bool:
    # One valid table may be serialized before its heading (7812 original).
    # Only establish its physical association; do not reorder or extract new values.
    words = tuple(fragment.text for fragment in fragments)
    if "".join(words) != compact or words.count(heading) != 1:
        return False
    table = (*columns, *units, "通期", *map(_compact, cells))
    tables = [i for i in range(len(words)) if words[i : i + len(table)] == table]
    title_i = words.index(heading)
    if len(tables) != 1 or tables[0] + len(table) > title_i:
        return False
    start = tables[0]
    labels = fragments[start : start + len(columns)]
    unit_row = fragments[start + len(columns) : start + len(columns) + len(units)]
    row = fragments[start + len(columns) + len(units) : start + len(table)]
    title = fragments[title_i]
    unit_y, row_y = unit_row[0].y, row[0].y
    if not (
        title.y > max(label.y for label in labels)
        and min(label.y for label in labels) > unit_y > row_y
        and all(item.y == unit_y for item in unit_row)
        and all(item.y == row_y for item in row)
        and title.x <= row[0].x < min(unit_row[0].x, row[1].x)
        and all(a.x < b.x for a, b in pairwise(labels))
        and all(
            max(unit.x, value.x) < min(next_unit.x, next_value.x)
            for unit, value, next_unit, next_value in zip(
                unit_row, row[1:], unit_row[1:], row[2:], strict=False
            )
        )
    ):
        return False
    # The column headings must occupy their own ordered unit/value groups.
    for i, label in enumerate(labels):
        lower = row[0].x if i == 0 else max(unit_row[2 * i - 1].x, row[2 * i].x)
        if i + 1 < len(labels):
            upper = min(unit_row[2 * i + 2].x, row[2 * i + 3].x)
            if not lower < label.x < upper:
                return False
        elif not lower < label.x <= max(unit_row[-1].x, row[-1].x):
            return False
    # No other section may intervene, including text serialized before this
    # title but physically below it. The template's rate legend is independent.
    table_indices = range(start, start + len(table))
    rate_legend_seen = False
    for i, item in enumerate(fragments):
        if i == title_i or i in table_indices:
            continue
        if (
            not rate_legend_seen
            and item.text == "(%表示は、対前期増減率)"
            and title.y > item.y > max(label.y for label in labels)
        ):
            rate_legend_seen = True
            continue
        if row_y <= item.y <= title.y or (i < title_i and item.y < title.y):
            return False
    # This recognized same-table format has its own forecast revision note
    # immediately below the row, not an unrelated section's table.
    below = [(i, item) for i, item in enumerate(fragments) if item.y < row_y]
    if not below:
        return False
    note_y = max(item.y for _, item in below)
    notes = [(i, item) for i, item in below if item.y == note_y]
    return (
        len(notes) == 1
        and notes[0][0] > title_i
        and bool(
            re.fullmatch(
                r"\(注\)直近に公表されている業績予想からの修正の有無:[有無]", notes[0][1].text
            )
        )
    )


def _annual_table(
    first: str,
    heading: re.Match[str],
    standard: Standard,
    positioned: Callable[[], tuple[_PositionedText, ...]] | None,
) -> tuple[ForecastBound, ...] | None:
    # 表見出し・額と増減率の列順が明示された定型短信に限定する。
    columns = {
        "JP": (
            "売上高",
            "営業利益",
            "経常利益",
            "親会社株主に帰属する当期純利益",
            "1株当たり当期純利益",
        ),
        "IFRS": (
            "売上収益",
            "営業利益",
            "親会社の所有者に帰属する当期利益",
            "基本的1株当たり当期利益",
        ),
    }[standard]
    fields = _JP_FIELDS if standard == "JP" else _IFRS_FIELDS
    units = ("百万円", "%") * (len(fields) - 1) + ("円銭",)
    header = "".join((*columns, *units))
    pattern = (
        r"(?m)^\s*通期\s+"
        + r"\s+".join(rf"({_CELL}|[―−-])" for _ in range(2 * len(fields) - 1))
        + r"(?=\s*(?:\(注\)|$|\n[123]\.))"
    )
    rows = list(re.finditer(pattern, first))
    if len(rows) != 1:
        return None
    row = rows[0]
    cells = row.groups()
    if any(value not in {"―", "−", "-"} and not _VALID_CELL.fullmatch(value) for value in cells):
        return None
    prefix = _compact(first[: row.start()])
    if header not in prefix[heading.end() :]:
        compact = _compact(first)
        if not (
            positioned is not None
            and prefix.endswith(header)
            and compact.count(header) == 1
            and len(_compact(first[: row.end()])) <= heading.start()
            and not re.search(r"予想は(?:次頁|次ページ)", compact[heading.end() :])
            and _reordered_annual_table(compact, heading[0], columns, units, cells, positioned())
        ):
            return None
    values = cells[::2]
    return tuple(
        _bound(metric, text)
        for metric, text in zip(fields, values, strict=True)
        if text not in {"―", "−", "-"}
    )


def _announced_eps_split(
    section: str,
    *,
    bounds: tuple[ForecastBound, ...],
    published: date,
    end: date,
    basis: Basis,
) -> ForecastEpsSplitBasis | None:
    # 配当欄ではなく、この年度の業績予想欄の分割後EPSと明示された分割前の金額だけ。
    eps = next((v for v in bounds if v.metric == "eps" and v.lower == v.upper), None)
    if eps is None:
        return None
    plans = list(
        re.finditer(
            _DATE + r"を効力発生日として、普通株式(\d+)株につき(\d+)株の割合で"
            r"株式分割を実施する予定です。",
            section,
        )
    )
    label = "連結" if basis == "consolidated" else "個別"
    notes = list(
        re.finditer(
            rf"{end.year}年0?{end.month}月期の{label}業績予想における1株当たり当期純利益については、"
            r"株式分割の影響を考慮しております。なお、株式分割の影響を考慮しない場合の"
            r"1株当たり当期純利益は([△−-]?)([\d,]+)円(\d{2})銭となります。",
            section,
        )
    )
    if len(plans) != 1 or len(notes) != 1 or plans[0].end() > notes[0].start():
        return None
    plan, note = plans[0], notes[0]
    try:
        effective_on = _day(plan.groups()[:3])
        before_eps = _numeric(f"{note[1]}{note[2]}.{note[3]}")
    except ValueError:
        return None
    before_units, after_units = int(plan[4]), int(plan[5])
    return _validated_eps_split(
        before_eps=before_eps,
        after_eps=eps.lower,
        effective_on=effective_on,
        before_units=before_units,
        after_units=after_units,
        published=published,
        end=end,
    )


def _validated_eps_split(
    *,
    before_eps: float,
    after_eps: float,
    effective_on: date,
    before_units: int,
    after_units: int,
    published: date,
    end: date,
) -> ForecastEpsSplitBasis | None:
    if not (published < effective_on <= end and 0 < before_units < after_units):
        return None
    # 両方が銭単位に丸められた同一EPSと整合するか。表示金額は換算せず原文のまま。
    old_cents = round(before_eps * 100)
    new_cents = round(after_eps * 100)
    if 2 * abs(old_cents * before_units - new_cents * after_units) > before_units + after_units:
        return None
    return ForecastEpsSplitBasis(
        before_eps_yen=before_eps,
        after_eps_yen=after_eps,
        effective_on=effective_on,
        before_units=before_units,
        after_units=after_units,
    )


# 実際の短信では非連結の表題に「個別」がなく、前頁の注記から折り返した
# 予想表と年度見出しがPDFの抽出順で逆になる場合がある。二頁の分割注記と
# 同じ通期の明示された前EPSが揃う場合だけ、既存の通期予想と同じ型を作る。
def _split_point_row(
    page: str, basis: Basis
) -> tuple[re.Match[str], tuple[ForecastBound, ...]] | None:
    profit_header = "親会社株主に帰属する当期純利益" if basis == "consolidated" else "当期純利益"
    header = "売上高営業利益経常利益" + profit_header + "1株当たり当期純利益"
    rows = list(
        re.finditer(
            r"(?m)^[ \t]*通期[ \t]+"
            + r"[ \t]+".join(rf"({_NUMBER})" for _ in range(9))
            + r"[ \t]*$",
            page,
        )
    )
    if len(rows) != 1 or not _compact(page[: rows[0].start()]).endswith(
        header + "百万円%" * 4 + "円銭"
    ):
        return None
    row = rows[0]
    if any(not re.fullmatch(_VALID_NUMBER, value) for value in row.groups()):
        return None
    return row, tuple(
        _bound(metric, amount) for metric, amount in zip(_JP_FIELDS, row.groups()[::2], strict=True)
    )


def _two_page_split_point(
    base: ForecastPdfEvidence, first: str, second: str, *, published: date
) -> ForecastPdfEvidence | None:
    first_compact, second_compact = _compact(first), _compact(second)
    if "決算短信〔日本基準〕" not in first_compact:
        return None

    # 予想期、普通株分割の効力日と比率、および前後の予想EPSを同一資料から結ぶ。
    heading = r"3\.(\d{4}年\d{1,2}月期)の(連結)?業績予想\(" + _DATE + r"[~〜～]" + _DATE + r"\)"
    headings = list(re.finditer(heading, first_compact + second_compact))
    if len(headings) != 1:
        return None
    period = headings[0]
    start, end = _annual_period(period)
    label = f"{end.year}年{end.month}月期"
    if period[1] not in {label, f"{end.year}年{end.month:02}月期"}:
        return None
    basis: Basis = "consolidated" if period[2] else "nonconsolidated"
    if (
        f"決算短信〔日本基準〕({'連結' if basis == 'consolidated' else '非連結'})"
        not in first_compact
    ):
        return None
    plan = _CONTINUED_ORDINARY_SPLIT_PLAN
    yen_sen = r"([△−-]?\d[\d,]*)円(\d{2})銭"

    if basis == "nonconsolidated":
        # 表は第1頁、同時に配当を記載する第2頁の比較表では業績予想の行だけ。
        if period.end() > len(first_compact):
            return None
        parsed = _split_point_row(first, basis)
        if parsed is None or period[0] not in _compact(first[: parsed[0].start()]):
            return None
        if (
            f"{label}の通期の業績予想における1株当たり当期純利益につきましては、"
            "株式分割の影響を考慮しております。"
        ) not in first_compact[period.end() :]:
            return None
        note_section = second_compact.partition("(株式分割後の配当および業績予想について)")[2]
        plans = list(re.finditer(plan, note_section))
        notes = list(
            re.finditer(
                rf"株式分割を考慮しない場合の{label}の配当予想および業績予想は以下の通りであります。"
                rf"{label}の配当予想1株当たり配当金期末[△−-]?\d[\d,]*円\d{{2}}銭"
                rf"{label}の業績予想1株当たり当期純利益{yen_sen}",
                note_section,
            )
        )
        if len(plans) != 1 or len(notes) != 1 or plans[0].end() > notes[0].start():
            return None
        split = plans[0]
        before_eps = _numeric(f"{notes[0][1]}.{notes[0][2]}")
    else:
        # 中間短信の改頁では予想行の直後に普通株数3行、次に同年度の予想見出し。
        if period.start() < len(first_compact):
            return None
        parsed = _split_point_row(second, basis)
        if parsed is None:
            return None
        after_table = _compact(second[parsed[0].end() :])
        second_heading = after_table.find(period[0])
        shares = (
            r"1期末発行済株式数\(自己株式を含む\)\d{4}年\d{1,2}月期中間期[\d,]+株"
            r"\d{4}年\d{1,2}月期[\d,]+株"
            r"2期末自己株式数\d{4}年\d{1,2}月期中間期[\d,]+株\d{4}年\d{1,2}月期[\d,]+株"
            r"3期中平均株式数\(中間期\)\d{4}年\d{1,2}月期中間期[\d,]+株"
            r"\d{4}年\d{1,2}月期中間期[\d,]+株"
        )
        if second_heading < 0 or re.fullmatch(shares, after_table[:second_heading]) is None:
            return None
        section = after_table[second_heading + len(period[0]) :].partition("※注記事項")[0]
        plans = list(re.finditer(plan, section))
        notes = list(
            re.finditer(
                rf"(?:{label}の1株当たり当期純利益については、当該株式分割を考慮した金額を記載しております。"
                rf"なお、当該株式分割を考慮しない場合の{label}の1株当たり当期純利益は"
                rf"|{label}の連結業績予想における1株当たり当期純利益については、当該株式分割の影響を"
                r"考慮しています。当該株式分割を考慮しない場合の1株当たり当期純利益は、)"
                rf"{yen_sen}となります。",
                section,
            )
        )
        if len(plans) == len(notes) == 1 and plans[0].end() <= notes[0].start():
            split = plans[0]
            # 同じ効力日の別記載で分割比率が明確に矛盾する場合は、単位を確定しない。
            if any(
                _day(previous.groups()[:3]) == _day(split.groups()[:3])
                and int(previous[4]) * int(split[5]) != int(split[4]) * int(previous[5])
                for previous in re.finditer(plan, first_compact)
            ):
                return None
            before_eps = _numeric(f"{notes[0][1]}.{notes[0][2]}")
        else:
            # 前頁に明記した分割をそのまま参照する。同じ前頁の配当額はEPSには用いない。
            plans = list(re.finditer(plan, first_compact))
            notes = list(
                re.finditer(
                    rf"{label}の連結業績予想における1株当たり当期純利益については、前述の株式分割が"
                    r"行われたと仮定し、算出しています。なお、当該株式分割を考慮しない場合の"
                    rf"1株当たり当期純利益は、({_NUMBER})円となります。",
                    section,
                )
            )
            if len(plans) != 1 or len(notes) != 1 or re.search(plan, section):
                return None
            split = plans[0]
            before_eps = _numeric(notes[0][1])
    split_basis = _validated_eps_split(
        before_eps=before_eps,
        after_eps=parsed[1][-1].lower,
        effective_on=_day(split.groups()[:3]),
        before_units=int(split[4]),
        after_units=int(split[5]),
        published=published,
        end=end,
    )
    if split_basis is None:
        return None
    return base.model_copy(
        update={
            "period_start": start,
            "period_end": end,
            "statement_basis": basis,
            "accounting_standard": "JP",
            "rounding": "truncate_below_unit"
            if "百万円未満切捨て" in first_compact
            else "unspecified",
            "kind": "point",
            "bounds": parsed[1],
            "eps_split_basis": split_basis,
            "evidence_page": 2,
        }
    )


def _annual_dividend_split(
    first: str, *, published: date, end: date
) -> ForecastDividendSplitBasis | None:
    # 配当欄の明示年額だけ。期末予想の額や中間と期末の合算は年額としない。
    section = first.partition("2.配当の状況")[2]
    section = re.split(r"3\.\d{4}年\d{1,2}月期の(?:連結|個別)?業績予想\(", section, maxsplit=1)[0]
    if "直近に公表されている配当予想からの修正の有無:有" not in section:
        return None
    plans = list(re.finditer(_CONTINUED_ORDINARY_SPLIT_PLAN, section))
    year = rf"{end.year}年0?{end.month}月期\(予想\)"
    terminal = r"\d[\d,]*円(?:\d{2}銭)?"
    annual = r"(\d[\d,]*)円(?:(\d{2})銭)?となります。"
    prefixes = (
        (
            rf"{year}の1株当たり期末配当金については、株式分割の影響を考慮した金額を記載し、"
            r"年間配当金合計は「-」として記載しております。なお、株式分割の影響を考慮しない場合の"
            rf"期末配当金の金額は{terminal}、年間配当金合計の金額は"
        ),
        (
            rf"{year}の1株当たり期末配当金については、当該株式分割を考慮した金額を記載し、"
            r"年間配当金合計は「-」と記載しております。なお、当該株式分割を考慮しない場合の"
            rf"{year}の1株当たり年間配当金は"
        ),
        (
            rf"{year}の1株当たり期末配当金については、当該株式分割の影響を考慮した金額を記載し、"
            r"年間配当金合計は「-」と記載しています。(?:当該)?株式分割を考慮しない場合の"
            rf"{year}の期末配当金は{terminal}、年間配当金は"
        ),
    )
    notes = [note for prefix in prefixes for note in re.finditer(prefix + annual, section)]
    if len(plans) != 1 or len(notes) != 1 or plans[0].end() > notes[0].start():
        return None
    plan, note = plans[0], notes[0]
    try:
        effective_on = _day(plan.groups()[:3])
        annual_amount = _numeric(f"{note[1]}.{note[2] or '00'}")
    except ValueError:
        return None
    before_units, after_units = int(plan[4]), int(plan[5])
    if not (published < effective_on <= end and 0 < before_units < after_units):
        return None
    return ForecastDividendSplitBasis(
        annual_before_split_yen=annual_amount,
        effective_on=effective_on,
        before_units=before_units,
        after_units=after_units,
    )


def extract_forecast_pages(base: ForecastPdfEvidence, pages: Sequence[str]) -> ForecastPdfEvidence:
    """Read the earnings table and the independent, explicit annual dividend note."""
    return _extract_forecast_pages(base, pages)


def _extract_forecast_pages(
    base: ForecastPdfEvidence,
    pages: Sequence[str],
    *,
    positioned: Callable[[], tuple[_PositionedText, ...]] | None = None,
) -> ForecastPdfEvidence:
    evidence = _extract_earnings_forecast_pages(base, pages, positioned=positioned)
    dividend = (
        _annual_dividend_split(
            _compact(pages[0]), published=evidence.published_on, end=evidence.period_end
        )
        if pages and evidence.published_on is not None and evidence.period_end is not None
        else None
    )
    return evidence.model_copy(update={"dividend_split_basis": dividend})


def _extract_earnings_forecast_pages(
    base: ForecastPdfEvidence,
    pages: Sequence[str],
    *,
    positioned: Callable[[], tuple[_PositionedText, ...]] | None,
) -> ForecastPdfEvidence:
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
                r"3\.(\d{4})年(\d{1,2})月期の(連結|個別)業績予想\("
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
            if (int(match[1]), int(match[2])) != (end.year, end.month):
                raise ValueError("forecast_period_invalid")
            basis: Basis = "consolidated" if match[3] == "連結" else "nonconsolidated"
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
            values = _annual_table(first, match, standard, positioned)
            if values:
                kind = "range" if any(v.lower != v.upper for v in values) else "point"
                return current.model_copy(
                    update={
                        "kind": kind,
                        "bounds": values,
                        "eps_split_basis": _announced_eps_split(
                            section, bounds=values, published=published, end=end, basis=basis
                        ),
                    }
                )
            # The dated annual header can still witness the independent dividend note.
            return current.model_copy(update={"reason": "forecast_pdf_annual_table_unsupported"})
        if len(pages) >= 2 and "株式分割" in compact:
            split_point = _two_page_split_point(
                base, first, unicodedata.normalize("NFKC", pages[1]), published=published
            )
            if split_point is not None:
                return split_point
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
        # 決算短信の分割注記が続く場合は第2頁も読む。短期速報は別の通期修正の有無を全文で確認。
        if pages and "決算速報" in _compact(pages[0]):
            pages.extend(page.extract_text() for page in reader.pages[1:])
        elif pages and len(reader.pages) > 1 and "株式分割" in _compact(pages[0]):
            pages.append(reader.pages[1].extract_text())
        return _extract_forecast_pages(
            base, pages, positioned=lambda: _positioned_text(reader.pages[0])
        )
    except (PdfReadError, ValueError, KeyError) as error:
        return base.model_copy(
            update={"reason": "forecast_pdf_read_failed:" + type(error).__name__}
        )

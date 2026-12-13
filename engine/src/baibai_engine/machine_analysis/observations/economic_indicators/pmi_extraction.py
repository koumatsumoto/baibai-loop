from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from datetime import date, timedelta

__all__ = ["PmiExtractionError", "extract_pmi_value"]

_PLAUSIBLE_MIN = 0.0
_PLAUSIBLE_MAX = 100.0

# PDFでは小数点の前後が空くことがある。年や小数第2位まである別の数値の一部は拾わない。
_VALUE = r"(?<![\d.])\d{1,3}\s?\.\s?\d(?!\d)"
# "from 53.2 ... to 51.6" の小数点を文末と取り違えない。
_SAME_SENTENCE = r"(?:[^.]|(?<=\d)\.(?=\d))"
# "compared to 52.0" の to は変化の着地点を示さない。
_MOVEMENT_REACH = rf"(?:(?!compared|close|relative|similar|prior){_SAME_SENTENCE}){{0,60}}?"

_STATING_VERBS = (
    r"posted|posting|registered|registering|recorded|recording|"
    r"reached|reaching|hit|hitting|came in at|stood at"
)
_MOVEMENT_VERBS = (
    r"rose|rising|fell|falling|climbed|climbing|dropped|dropping|slipped|slipping|"
    r"declined|declining|increased|increasing|decreased|decreasing|improved|improving|"
    r"worsened|worsening|moved|moving|dipped|dipping|slumped|slumping|jumped|jumping|"
    r"eased|easing|edged\s+(?:up|down)|edging\s+(?:up|down)"
)
_RECORD_LEVEL = r"(?:a\s+[\w-]+\s+(?:high|low)\s+of\s+)?"

_HEADLINE_INDEX = re.compile(
    r"the headline\b|Business Activity Index|Purchasing Managers[’'`]?\s*Index|"
    r"Manufacturing PMI|Services PMI|\bthe PMI\b|\bthe(?:\s+[\w’'-]+){0,3}\s+index\b",
    re.IGNORECASE,
)
# 雇用や受注への言及だけで本文を捨てないよう、内訳は指数名で見分ける。
_SUB_INDEX = re.compile(
    r"\bComposite\s+(?:PMI(?:\s+Output\s+Index)?|(?:Output\s+)?Index)\b|"
    r"(?:New Orders|New Business|New Export (?:Orders|Business)|Employment|Output|"
    r"Suppliers[’'`]?\s*Delivery Times|Stocks of (?:Purchases|Finished Goods)|"
    r"Quantity of Purchases|Input Prices|Prices Charged|Output Charges|Selling Prices|"
    r"Backlogs of Work|Future Output|Business Expectations)\s+Index",
    re.IGNORECASE,
)
_CARRIES_STATEMENT_ON = re.compile(
    r"\bthe\s+(?:[\w’'-]+\s+){0,2}(?:index|reading|figure|PMI)\b",
    re.IGNORECASE,
)

# 英文の月名は実行環境のロケールに依存しない。
_MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_ANY_MONTH = "(?:" + "|".join(_MONTH_NAMES) + ")"

# 比較の基準値・速報値・期間平均は、対象月の確報値とは限らない。
_COMPARISON_VALUE = re.compile(
    rf"\b(?:above|below|beneath|under|over)\s+(?:the\s+)?"
    rf"(?:crucial\s+|critical\s+|key\s+)?{_VALUE}",
    re.IGNORECASE,
)
_FLASH_VALUE = re.compile(
    rf"[‘'’]?flash[’'‘]?\s+(?:estimate|reading|figure|projection)\s+of\s+{_VALUE}",
    re.IGNORECASE,
)
_SPAN_AVERAGE = re.compile(
    rf"\b(?:trended|trending|averaged|averaging)\s+(?:at\s+)?{_VALUE}",
    re.IGNORECASE,
)
_NOT_A_READING = (_COMPARISON_VALUE, _FLASH_VALUE, _SPAN_AVERAGE)


class PmiExtractionError(RuntimeError):
    """同じ箇所で候補が食い違うか、指数の範囲を外れる。"""


def extract_pmi_value(
    normalized_text: str,
    *,
    expected_observed_at: date,
    release_observed_at: date | None,
) -> float | None:
    """空白を正規化したS&P Globalの公表文から、対象月のPMIを読む。

    対象月 (expected_observed_at) を明記した箇所を優先する。
    公表資料の対象月 (release_observed_at) が不明な場合は、月の明示が必須。
    候補がなければ None。最初の該当箇所で値が食い違うか範囲外なら PmiExtractionError。
    同じ規則では、最初に該当した箇所を後の図表や再掲より優先する。
    """

    text = _readable_text(normalized_text)
    windows = _statement_windows(text)
    for read in _readers(expected=expected_observed_at, reported=release_observed_at):
        for window in windows:
            candidates = read(window)
            if candidates:
                return _single_reading(candidates, expected=expected_observed_at)
    return None


def _readers(*, expected: date, reported: date | None) -> Iterator[Callable[[str], set[float]]]:
    # 翌月の資料で前月値を読むことがあるため、月のない記述を常に当月値とは扱えない。
    month = _month_pattern(expected)
    yield lambda window: {
        _to_float(match["value"]) for match in _month_anchors(window, month=month)
    }
    if expected == reported:
        yield _introduced_reading
    elif reported is not None and expected == _previous_month(reported):
        yield lambda window: _restated_previous(window, reported=_month_pattern(reported))


def _month_anchors(window: str, *, month: str) -> Iterator[re.Match[str]]:
    # "from 47.2 in March to 49.6" の3月は起点。動詞と月の間に数字があれば終点に結ばない。
    # 基準値との一致は明言が必要で、"broadly in line with" などの近似は除く。
    patterns = (
        rf"(?P<value>{_VALUE})\s+(?:(?:in|for|during)\s+)?{month}\b",
        rf"\b{month}(?:['’]s)?\s+(?P<value>{_VALUE})\b",
        # 基準値との比較を除いた後も、文頭の水準と同じ文の対象月は対応する。
        (
            rf"^At\s+(?P<value>{_VALUE}),\s+the headline S&P Global (?:US|Japan) Services "
            r"PMI\s*®?\s+Business Activity Index remained(?: well)?\s+"
            rf"no[-\s]change mark in {month}\b"
        ),
        (
            rf"\b(?:{_MOVEMENT_VERBS})\b[^.\d]{{0,60}}?"
            rf"\bin\s+{month}\s+to\s+{_RECORD_LEVEL}(?P<value>{_VALUE})\b"
        ),
        (
            rf"\b(?:{_STATING_VERBS}|came in|was)\s+in\s+line\s+with\s+the\s+"
            rf"(?P<value>{_VALUE})\s+no[-\s]change\s+mark\s+(?:in|for|during)\s+{month}\b"
        ),
    )
    for pattern in patterns:
        yield from re.finditer(pattern, window, re.IGNORECASE)


def _introduced_reading(window: str) -> set[float]:
    patterns = (
        rf"\b(?:{_STATING_VERBS})\s+{_RECORD_LEVEL}(?P<value>{_VALUE})\b",
        rf"\b(?:{_MOVEMENT_VERBS})\b{_MOVEMENT_REACH}\bto\s+{_RECORD_LEVEL}(?P<value>{_VALUE})\b",
        rf"\bat\s+{_RECORD_LEVEL}(?P<value>{_VALUE})\b",
    )
    return _undated_values(patterns, window)


def _restated_previous(window: str, *, reported: str) -> set[float]:
    # 月名のない "from 52.7" を前月値と読めるのは、公表対象月を明示した記述に限る。
    if re.search(rf"\b{reported}\b", window, re.IGNORECASE) is None:
        return set()
    return _undated_values((rf"\bfrom\s+(?P<value>{_VALUE})\b",), window)


def _statement_windows(text: str) -> tuple[str, ...]:
    # 指数名を挙げた次の文に数値が続く公表文がある。別の話題や内訳指数ならつなげない。
    sentences = re.split(r"(?<=[.!?])\s+", text)
    windows: list[str] = []
    for index, sentence in enumerate(sentences):
        if _HEADLINE_INDEX.search(sentence) is None or _SUB_INDEX.search(sentence) is not None:
            continue
        window = [sentence]
        following = sentences[index + 1] if index + 1 < len(sentences) else ""
        if _CARRIES_STATEMENT_ON.search(following) and _SUB_INDEX.search(following) is None:
            window.append(following)
        windows.append(" ".join(window))
    return tuple(windows)


def _readable_text(normalized_text: str) -> str:
    text = normalized_text
    for pattern in _NOT_A_READING:
        text = pattern.sub(" ", text)
    return text


def _undated_values(patterns: tuple[str, ...], window: str) -> set[float]:
    # 前月と当月が同値でも明記された月は片方だけのことがある。出現位置で区別する。
    dated = {match.start("value") for match in _month_anchors(window, month=_ANY_MONTH)}
    return {
        _to_float(match.group("value"))
        for pattern in patterns
        for match in re.finditer(pattern, window, re.IGNORECASE)
        if match.start("value") not in dated
    }


def _single_reading(candidates: set[float], *, expected: date) -> float:
    if len(candidates) > 1:
        raise PmiExtractionError(f"conflicting PMI values for {expected}: {sorted(candidates)}")
    value = candidates.pop()
    if not _PLAUSIBLE_MIN <= value <= _PLAUSIBLE_MAX:
        raise PmiExtractionError(
            f"PMI value outside plausible range [{_PLAUSIBLE_MIN}, {_PLAUSIBLE_MAX}]: {value}"
        )
    return value


def _to_float(raw: str) -> float:
    return float(re.sub(r"\s", "", raw))


def _month_pattern(value: date) -> str:
    return _MONTH_NAMES[value.month - 1]


def _previous_month(value: date) -> date:
    return (value.replace(day=1) - timedelta(days=1)).replace(day=1)

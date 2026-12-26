from datetime import UTC, date, datetime
from hashlib import sha256

import pytest

from baibai_engine.machine_analysis.observations.disclosures import listed_successor as subject

URL = "https://www2.jpx.co.jp/disc/12340/140120261223500001.pdf"
OTHER_URL = "https://www2.jpx.co.jp/disc/56780/140120261225500002.pdf"
CAPTURED = datetime(2026, 12, 26, 12, 20, tzinfo=UTC)
BODY = b"%PDF-synthetic-plan"

# Synthetic parties/dates/terms. Headings exercise the specific observed
# disclosure format; no copied original PDF or private research input.
PAGES = (
    (
        "2026 年 12 月 25 日\n各位\n"
        "会社名 株式会社東商店 代表者名 庄司 （コード番号 1234 東証プライム）"
        "会社名 西商店株式会社 代表者名 山本（COO）（コード番号 5678 東証プライム）\n"
        "東商店と西商店の共同持株会社設立（株式移転）による経営統合に関する"
        "経営統合契約書の締結及び株式移転計画の作成に関するお知らせ\n"
        "両社は、2026 年 4 月 12 日に両社間で締結した経営統合に関する基本合意書に基づき、"
        "2027 年 6 月 25 日（以下「効力発生日」といいます。）をもって、"
        "本株式移転により両社の完全親会社となる合同持株株式会社を設立することを決定し、"
        "経営統合契約書（以下「本経営統合契約書」といいます。）を締結するとともに、"
        "本株式移転に関する株式移転計画（以下「本株式移転計画」といいます。）を共同で作成した。"
    ),
    (
        "先に公表した株式移転比率（西商店の普通株式１株に対して本共同持株会社の普通株式１株、"
        "東商店の普通株式１株に対して本共同持株会社の普通株式1.10株）から変更し、"
        "西商店の普通株式１株に対して本共同持株会社の普通株式１株、"
        "東商店の普通株式１株に対して本共同持株会社の普通株式1.20株とすることといたしました。"
        "両社の株主総会の承認および関係当局の許認可の取得等を前提とする。"
    ),
    "新株式はテクニカル上場が申請され、東京証券取引所スタンダード市場に上場する予定。",
    (
        "東京証券取引所最終売買日（両社）2027 年6月22日（火）（予定）\n"
        "東京証券取引所上場廃止日（両社）2027 年6月23日（水）（予定）\n"
        "効力発生日（本共同持株会社設立登記日）2027 年6月25日（金）（予定）\n"
        "本共同持株会社株式上場日 2027 年6月25日（金）（予定）"
    ),
    (
        "（変更前）西商店 東商店 株式移転比率 1 1.10\n"
        "（変更後）西商店 東商店 株式移転比率 1 1.20\n"
        "（注１） 本株式移転に係る株式の割当ての詳細\n"
        "西商店の普通株式１株に対して本共同持株会社の普通株式１株を割当て交付し、"
        "東商店の普通株式１株に対して本共同持株会社の普通株式1.20株を割当て交付する予定です。"
        "（注２）その他"
    ),
)


def parse(monkeypatch, pages=PAGES, *, url=URL, as_of=date(2026, 12, 26), known=CAPTURED):
    class Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self):
            return self.text

    class Reader:
        def __init__(self, _data):
            self.pages = [Page(page) for page in pages]

    monkeypatch.setattr(subject, "PdfReader", Reader)
    return subject.extract_listed_successor_plan(
        BODY, source_url=url, received_at=CAPTURED, as_of=as_of, known_at=known
    )


def test_signed_amended_plan_binds_ordinary_share_direction_and_source(monkeypatch):
    plan = parse(monkeypatch)
    assert plan is not None
    assert plan.source_ticker == "1234"
    assert plan.participants == (
        subject.ListedSuccessorParticipant("1234", "株式会社東商店", "1.2"),
        subject.ListedSuccessorParticipant("5678", "西商店株式会社", "1"),
    )
    assert plan.source_sha256 == sha256(BODY).hexdigest()
    assert plan.source_url == URL
    assert plan.disclosure_number == "20261223500001"
    assert plan.received_at == CAPTURED
    assert plan.published_on == date(2026, 12, 25)  # Not the date-like portion of the ID.
    assert plan.initial_agreement_on == date(2026, 4, 12)
    assert plan.successor_legal_name == "合同持株株式会社"
    assert plan.planned_last_trading_date == date(2027, 6, 22)
    assert plan.planned_delisting_date == date(2027, 6, 23)
    assert plan.planned_effective_date == plan.planned_listing_date == date(2027, 6, 25)
    assert plan.listing_market == "スタンダード"
    assert plan.conditions == ("shareholder_approval", "regulatory_approval")
    assert not hasattr(plan, "issued_shares")
    assert not hasattr(plan, "effective_date")
    other = parse(monkeypatch, url=OTHER_URL)
    assert other is not None
    assert other.source_ticker == "5678"
    assert other.participants == plan.participants
    assert other.disclosure_number != plan.disclosure_number


@pytest.mark.parametrize(
    ("page", "old", "new"),
    [
        (0, "経営統合契約書の締結", "経営統合の検討"),
        (0, "本株式移転計画」といいます。）を共同で作成", "本株式移転計画」といいます。）を検討"),
        (0, "5678", "1234"),
        (0, "2026 年 12 月 25 日", "2026 年 12 月 27 日"),
        (0, "2027 年 6 月 25 日", "2027 年 6 月 24 日"),
        (1, "1.10株）から変更", "1.20株）から変更"),
        (1, "両社の株主総会の承認", "株主への説明"),
        (1, "関係当局の許認可の取得等を前提", "関係当局の許認可は不要"),
        (2, "市場に上場する予定", "市場に上場した"),
        (3, "6月23日（水）（予定）", "6月21日（月）（予定）"),
        (3, "6月25日（金）（予定）", "6月25日（金）（確定）"),
        (4, "1.20株を割当て", "1.10株を割当て"),
        (4, "普通株式1.20株", "優先株式1.20株"),
        (
            4,
            "西商店の普通株式１株に対して本共同持株会社の普通株式１株",
            "西商店の普通株式２株に対して本共同持株会社の普通株式１株",
        ),
        (4, "（変更後）", "（変更前）"),
        (4, "株式移転比率 1 1.20", "株式移転比率 1.20 1"),
        (4, "株式移転比率 1 1.10", "株式移転比率 1 1.12"),
    ],
)
def test_no_terms_from_ambiguous_or_unproven_shape(monkeypatch, page, old, new):
    assert old in PAGES[page]
    pages = list(PAGES)
    pages[page] = pages[page].replace(old, new)
    assert parse(monkeypatch, pages) is None


def test_different_source_ticker_or_historical_cutoff_cannot_adopt_plan(monkeypatch):
    assert parse(monkeypatch, url=URL.replace("12340", "43210")) is None
    assert parse(monkeypatch, as_of=date(2026, 12, 24)) is None
    assert parse(monkeypatch, known=CAPTURED.replace(hour=11)) is None
    # A past planned date is still an observation, never evidence of completion.
    later = parse(monkeypatch, as_of=date(2027, 6, 30), known=CAPTURED.replace(year=2027))
    assert later is not None
    assert later.planned_effective_date == date(2027, 6, 25)

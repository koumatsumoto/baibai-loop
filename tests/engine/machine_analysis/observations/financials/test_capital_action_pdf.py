import json
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from baibai_engine.data_collection.providers.jpx.models import JPXResponse
from baibai_engine.data_collection.providers.jpx.receipts import (
    complete_bundle,
    create_bundle,
    retain_bundle_response,
)
from baibai_engine.machine_analysis.observations.financials import capital_action_pdf as subject
from baibai_engine.storage.sqlite.source_cache.schema import open_connection

URL = "https://www2.jpx.co.jp/disc/58380/140120260930543771.pdf"
CLOCK = datetime(2026, 10, 2, tzinfo=UTC)
HEADER = "2026 年 10 月 1 日 （コード：5838 東証プライム市場）"
COMPLETED = "本日、本株式交付の効力が発生いたしました。"
TOTAL = "本転換の結果、当行普通株式の発行済株式数は 223,936,153 株となり"


def parse(monkeypatch, content):
    class Page:
        def extract_text(self):
            return content

    class Reader:
        def __init__(self, data):
            self.pages = [Page()]

    monkeypatch.setattr(subject, "PdfReader", Reader)
    return subject.extract_capital_action_observation(
        b"%PDF-synthetic", source_url=URL, received_at=CLOCK, as_of=CLOCK.date(), known_at=CLOCK
    )


def test_completed_conversion_keeps_source_and_does_not_manufacture_treasury(monkeypatch):
    value = parse(monkeypatch, HEADER + COMPLETED + TOTAL)
    assert value is not None
    assert (value.ticker, value.issued_shares, value.effective_date.isoformat()) == (
        "5838",
        223936153,
        "2026-10-01",
    )
    assert value.published_on == date(2026, 10, 1)
    assert value.source_url == URL
    assert not hasattr(value, "treasury_shares")


@pytest.mark.parametrize(
    "overview", [COMPLETED, "本日、本株式交付の効力が発生し、完全子会社となりました。"]
)
def test_repeated_completion_with_one_final_total_is_one_observation(monkeypatch, overview):
    action = parse(monkeypatch, HEADER + overview + COMPLETED + TOTAL)
    assert action is not None
    assert (action.issued_shares, action.effective_date, action.published_on) == (
        223936153,
        date(2026, 10, 1),
        date(2026, 10, 1),
    )


@pytest.mark.parametrize(
    "content",
    [
        HEADER + TOTAL,
        HEADER + "本日、本株式交付の効力が発生する予定です。" + TOTAL,
        HEADER + "本日、本株式交付の効力が発生します。" + TOTAL,
        HEADER + COMPLETED + TOTAL + TOTAL,
        HEADER + COMPLETED + COMPLETED + TOTAL + TOTAL.replace("223,936,153", "300,000,000"),
        HEADER.replace("5838", "9999") + COMPLETED + TOTAL,
    ],
)
def test_unconfirmed_or_ambiguous_action_is_not_observed(monkeypatch, content):
    assert parse(monkeypatch, content) is None


def test_reader_only_uses_retained_evidence_known_at_cutoff(tmp_path, monkeypatch):
    action = parse(monkeypatch, HEADER + COMPLETED + COMPLETED + TOTAL)
    assert action is not None
    with closing(open_connection(tmp_path / "market.sqlite")) as conn, conn:
        bundle = create_bundle(
            conn, "capital_actions", CLOCK.date(), CLOCK, (("pdf:20260930543771", URL),)
        )
        retain_bundle_response(
            conn,
            bundle,
            "pdf:20260930543771",
            JPXResponse(URL, CLOCK, "application/pdf", b"%PDF-synthetic"),
        )
        complete_bundle(conn, bundle)
        assert not subject.read_capital_action_observations(
            conn, as_of=CLOCK.date(), tickers=["5838"], known_at=CLOCK.replace(day=1)
        ).completed
        assert not subject.read_capital_action_observations(
            conn, as_of=CLOCK.date().replace(day=30, month=9), tickers=["5838"], known_at=CLOCK
        ).completed
        assert subject.read_capital_action_observations(
            conn, as_of=CLOCK.date(), tickers=["5838"], known_at=CLOCK
        ).completed["5838"] == (action,)


@pytest.fixture
def subsequent_fixture():
    path = Path(__file__).parents[4] / "fixtures/jpx/7640_completed_post_period_conversion.json"
    return json.loads(path.read_text())


def parse_subsequent(
    monkeypatch,
    fixture,
    *,
    texts=None,
    as_of=date(2026, 11, 12),
    received_at=datetime(2026, 11, 12, 12, tzinfo=UTC),
    known_at=None,
):
    class Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self):
            return self.text

    class Reader:
        def __init__(self, data):
            self.pages = [Page(text) for text in (fixture["texts"] if texts is None else texts)]

    monkeypatch.setattr(subject, "PdfReader", Reader)
    return subject.extract_capital_action_observation(
        b"%PDF-synthetic-excerpts",
        source_url=fixture["source_url"],
        received_at=received_at,
        as_of=as_of,
        known_at=received_at if known_at is None else known_at,
    )


def test_completed_subsequent_event_separates_effective_disclosure_and_receipt(
    monkeypatch, subsequent_fixture
):
    action = parse_subsequent(monkeypatch, subsequent_fixture)
    assert action is not None
    assert (action.ticker, action.issued_shares, action.effective_date) == (
        "7640",
        17972552,
        date(2026, 8, 31),
    )
    assert action.published_on == date(2026, 9, 10)
    assert action.received_at == datetime(2026, 11, 12, 12, tzinfo=UTC)
    assert action.disclosure_number == "20260909533860"
    assert action.description == "completed_post_period_common_share_conversion_total"
    assert not hasattr(action, "treasury_shares")
    assert parse_subsequent(monkeypatch, subsequent_fixture, as_of=date(2026, 9, 1)) is None
    assert parse_subsequent(monkeypatch, subsequent_fixture, as_of=date(2026, 9, 10)) == action


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("消却いたしました", "消却する予定です"),
        ("2026年8月31日付で", "2026年8月30日付で"),
        ("2026年8月31日", "2026年9月11日"),
        ("2026年8月31日", "2026年2月31日"),
        ("17,972,552株", "0株"),
        ("17,972,552株", "17,972,552株(予定)"),
        ("1,758,152株", "1,758,152株(見込み)"),
        ("取得請求権行使日2026年8月31日", "取得請求権行使日2026年8月31日(予定)"),
        ("転換の内容", "転換の内容(未定)"),
        ("当社は、", "当社の連結子会社は、"),
        ("当社が発行する", "当社の連結子会社が発行する"),
        ("取得株式の種類株式会社トップカルチャー", "取得株式の種類株式会社別の連結子会社"),
        ("上場会社名株式会社トップカルチャー", "上場会社名株式会社別の親会社"),
        ("1,758,152株", "0株"),
        ("コード番号7640", "コード番号76400"),
        ("取得するA種優先株式数", "取得するB種優先株式数"),
        ("増加後の発行済み普通株式総数", "転換後の株数見込み"),
    ],
)
def test_subsequent_plans_mismatches_invalid_or_missing_totals_are_unclassified(
    monkeypatch, subsequent_fixture, before, after
):
    texts = [text.replace(before, after) for text in subsequent_fixture["texts"]]
    assert texts != subsequent_fixture["texts"]
    assert parse_subsequent(monkeypatch, subsequent_fixture, texts=texts) is None


def test_multiple_completed_events_are_not_silently_combined(monkeypatch, subsequent_fixture):
    texts = subsequent_fixture["texts"]
    assert parse_subsequent(monkeypatch, subsequent_fixture, texts=[*texts, texts[1]]) is None
    mixed = [texts[0], texts[1] + COMPLETED + TOTAL]
    assert parse_subsequent(monkeypatch, subsequent_fixture, texts=mixed) is None


def test_late_disclosure_reader_respects_both_publication_and_exact_receipt_cutoffs(
    tmp_path, monkeypatch, subsequent_fixture
):
    action = parse_subsequent(monkeypatch, subsequent_fixture)
    assert action is not None
    receipt = action.received_at
    url = subsequent_fixture["source_url"]
    resource = "pdf:20260909533860"
    with closing(open_connection(tmp_path / "market.sqlite")) as conn, conn:
        bundle = create_bundle(conn, "capital_actions", receipt.date(), receipt, ((resource, url),))
        retain_bundle_response(
            conn,
            bundle,
            resource,
            JPXResponse(url, receipt, "application/pdf", b"%PDF-synthetic-excerpts"),
        )
        complete_bundle(conn, bundle)
        assert not subject.read_capital_action_observations(
            conn, as_of=date(2026, 9, 1), tickers=["7640"], known_at=receipt
        ).completed
        assert not subject.read_capital_action_observations(
            conn,
            as_of=date(2026, 11, 12),
            tickers=["7640"],
            known_at=receipt.replace(hour=11, minute=59, second=59, microsecond=999999),
        ).completed
        assert subject.read_capital_action_observations(
            conn, as_of=date(2026, 11, 12), tickers=["7640"], known_at=receipt
        ).completed["7640"] == (action,)


# Reduced native-text fixture from the retained 8836 H1 (20261111573756).
# It represents the reported gross ordinary total only, not treasury or cash.
FULL_PREFERRED = {
    "source_url": "https://www2.jpx.co.jp/disc/88360/140120261111573756.pdf",
    "texts": [
        (
            "令和9年3月期第2四半期(中間期)決算短信〔日本基準〕(非連結)"
            "令和8年11月13日上場会社名株式会社RISE上場取引所東コード番号8836URL"
            "第2四半期(中間期)の業績(令和8年4月1日~令和8年9月30日)"
        ),
        (
            "(3)発行済株式数(普通株式)1期末発行済株式数(自己株式を含む)"
            "9年3月期中間期96,013,277株8年3月期96,013,277株2期末自己株式数9年3月期中間期66株"
        ),
        (
            "(重要な後発事象)当社は、令和8年10月28日付で当社定款第15条に基づき、"
            "親会社のJTMホールディングス株式会社より優先株式の全部を、"
            "1株につき普通株式1株の割合で普通株式に転換する請求を受理しました。"
            "また、令和8年10月28日開催の当社取締役会において、会社法第178条の規定に基づき"
            "自己株式(優先株式)の消却を下記のとおり決議しております。"
            "記1.転換請求者(親会社)の概要"
            "2.転換状況1.銘柄名:株式会社RISEA種優先株式"
            "2.転換請求前の交付株式数:6,244,307株3.転換請求による転換株式数:6,244,307株"
            "4.転換請求前の未転換株式数:6,244,307株5.転換請求後の未転換株式数:0株"
            "6.交付株式数:普通株式6,244,307株3.自己株式(優先株式)の消却"
            "優先株式の普通株式への転換請求により取得した優先株式の消却を実施いたします。"
            "1.消却する株式の銘柄名:株式会社RISEA種優先株式2.消却する株式数:6,244,307株"
            "4.普通株式への転換および自己株式消却後の発行済株式の総数普通株式数102,257,584株"
            "A種優先株式数0株発行済株式総数102,257,584株5.日程転換請求受理日令和8年10月28日"
            "転換実施日令和8年10月28日自己株式消却日令和8年10月28日(転換実施日と同日)"
        ),
    ],
}
FULL_PREFERRED_CLOCK = datetime(2026, 12, 31, 9, 14, 20, 831945, tzinfo=UTC)


def test_full_preferred_conversion_keeps_effective_publication_and_receipt_separate(monkeypatch):
    args = {"received_at": FULL_PREFERRED_CLOCK, "as_of": date(2026, 12, 31)}
    action = parse_subsequent(monkeypatch, FULL_PREFERRED, **args)
    assert action is not None
    assert isinstance(action, subject.CapitalAction)
    assert (action.ticker, action.issued_shares, action.effective_date, action.published_on) == (
        "8836",
        102_257_584,
        date(2026, 10, 28),
        date(2026, 11, 13),
    )
    assert action.disclosure_number == "20261111573756"
    assert action.received_at == FULL_PREFERRED_CLOCK
    assert action.description == "completed_post_period_common_share_conversion_total"
    assert not hasattr(action, "treasury_shares")
    assert (
        parse_subsequent(
            monkeypatch, FULL_PREFERRED, received_at=FULL_PREFERRED_CLOCK, as_of=date(2026, 11, 12)
        )
        is None
    )
    assert (
        parse_subsequent(
            monkeypatch,
            FULL_PREFERRED,
            **args,
            known_at=FULL_PREFERRED_CLOCK - timedelta(microseconds=1),
        )
        is None
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("5.日程", "5.日程(予定)"),
        ("受理しました。", "受理する予定です。"),
        ("銘柄名:株式会社RISEA種優先株式", "銘柄名:株式会社別会社A種優先株式"),
        ("転換請求後の未転換株式数:0株", "転換請求後の未転換株式数:1株"),
        ("交付株式数:普通株式6,244,307株", "交付株式数:普通株式6,244,308株"),
        ("102,257,584株", "102,257,585株"),
        ("A種優先株式数0株", "A種優先株式数1株"),
        ("転換実施日令和8年10月28日", "転換実施日令和8年10月29日"),
        ("令和8年9月30日", "令和8年10月31日"),
        ("令和8年10月28日", "令和8年2月30日"),
        ("1期末発行済株式数(自己株式を含む)", "1期末発行済株式数"),
    ],
)
def test_full_preferred_conversion_rejects_plans_or_inconsistent_facts(monkeypatch, before, after):
    texts = [text.replace(before, after) for text in FULL_PREFERRED["texts"]]
    assert texts != FULL_PREFERRED["texts"]
    assert (
        parse_subsequent(
            monkeypatch,
            FULL_PREFERRED,
            texts=texts,
            received_at=FULL_PREFERRED_CLOCK,
            as_of=date(2026, 12, 31),
        )
        is None
    )


# Synthetic equivalents of the two observed table orders. No inferred treasury
# or gross totals are emitted by either source format.
ISSUE_HEADER = (
    "2026年6月期決算短信〔日本基準〕(非連結)2026年8月10日"
    "上場会社名株式会社例示上場取引所東コード番号5838URLhttps://example.invalid"
    "1.2026年6月期の業績(2025年7月1日～2026年6月30日)"
)
ISSUE_Q1_HEADER = (
    "2027年6月期第１四半期決算短信〔日本基準〕(非連結)2026年11月10日"
    "上場会社名株式会社例示上場取引所東コード番号5838URLhttps://example.invalid"
    "1.2027年6月期第1四半期の業績(2026年7月1日～2026年9月30日)"
)
ISSUE_FY_PAGE = (
    "株式会社例示（5838）(重要な後発事象)(一般募集による新株式の発行)"
    "当社は、上場にあたり、次のとおり新株式の発行を決議し、2026年7月5日に払込が完了いたしました。"
    "2発行する株式の種類及び数:普通株式15,000株3発行価格:100円"
    "9払込期日:2026年7月5日10資金の使途:運転資金"
)
ISSUE_Q1_PAGE = (
    "(1)募集株式の種類及び数普通株式21,500株(2)払込金額1株につき100円"
    "(3)払込期日2026年10月5日(4)割当先及び割当株式数証券会社21,500株"
    "(重要な後発事象の注記)(第三者割当による新株式の発行)"
    "当社は、上場いたしました。この上場にあたり、第三者割当増資による"
    "新株式の発行を下記のとおり決議し、2026年10月5日に払込が完了いたしました。"
    "株式会社例示（5838）"
)
ISSUE_CLOCK = datetime(2026, 11, 12, tzinfo=UTC)


def _issue_pdf(monkeypatch, texts):
    class Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self):
            return self.text

    class Reader:
        def __init__(self, data):
            self.pages = [Page(text) for text in texts]

    monkeypatch.setattr(subject, "PdfReader", Reader)


def parse_issue(monkeypatch, texts, *, as_of=date(2026, 11, 12), known_at=ISSUE_CLOCK):
    _issue_pdf(monkeypatch, texts)
    return subject.extract_capital_action_observation(
        b"%PDF-synthetic-issue",
        source_url=URL,
        received_at=ISSUE_CLOCK,
        as_of=as_of,
        known_at=known_at,
    )


@pytest.mark.parametrize(
    ("header", "page", "quantity", "period_end", "paid_on", "published_on"),
    [
        (
            ISSUE_HEADER,
            ISSUE_FY_PAGE,
            15000,
            date(2026, 6, 30),
            date(2026, 7, 5),
            date(2026, 8, 10),
        ),
        (
            ISSUE_Q1_HEADER,
            ISSUE_Q1_PAGE,
            21500,
            date(2026, 9, 30),
            date(2026, 10, 5),
            date(2026, 11, 10),
        ),
    ],
)
def test_completed_ordinary_issue_is_delta_not_total(
    monkeypatch, header, page, quantity, period_end, paid_on, published_on
):
    value = parse_issue(monkeypatch, [header, page])
    assert isinstance(value, subject.CompletedOrdinaryIssueDelta)
    assert (
        value.issued_shares_delta,
        value.source_period_end,
        value.paid_on,
        value.published_on,
    ) == (quantity, period_end, paid_on, published_on)
    assert value.effective_date == paid_on
    assert value.received_at == ISSUE_CLOCK
    assert value.disclosure_number == "20260930543771"
    assert not hasattr(value, "issued_shares")
    assert not hasattr(value, "treasury_shares")
    assert parse_issue(monkeypatch, [header, page], as_of=paid_on) is None
    assert parse_issue(monkeypatch, [header, page], known_at=ISSUE_CLOCK.replace(day=11)) is None


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("払込が完了いたしました", "払込を予定しております"),
        ("2026年7月5日に", "2026年7月6日に"),
        ("2026年7月5日", "2026年6月30日"),
        ("2026年7月5日", "2026年8月11日"),
        ("普通株式15,000株", "優先株式15,000株"),
        ("普通株式15,000株", "普通株式0株"),
        ("普通株式15,000株", "普通株式1,50株"),
        ("普通株式15,000株", "普通株式15,000株(予定)"),
        ("当社は、", "当社の子会社は、"),
        ("当社は、", "当社は、連結子会社の"),
        ("株式会社例示（5838）", "株式会社他社（5838）"),
        ("(重要な後発事象)", "(株主資本の金額に著しい変動があった場合の注記)"),
        ("(一般募集による新株式の発行)", "(新株予約権の発行)"),
        ("(一般募集による新株式の発行)", "(第三者割当による新株式の発行)"),
    ],
)
def test_issue_delta_requires_actual_issuer_ordinary_payment_after_period(
    monkeypatch, before, after
):
    assert parse_issue(monkeypatch, [ISSUE_HEADER, ISSUE_FY_PAGE.replace(before, after)]) is None


def test_ordinary_issue_rejects_ambiguous_period_and_multiple_tables(monkeypatch):
    assert (
        parse_issue(
            monkeypatch, [ISSUE_HEADER.replace("2026年6月30日", "2026年7月1日"), ISSUE_FY_PAGE]
        )
        is None
    )
    assert (
        parse_issue(monkeypatch, [ISSUE_HEADER.replace("5838URL", "5839URL"), ISSUE_FY_PAGE])
        is None
    )
    assert parse_issue(monkeypatch, [ISSUE_HEADER, ISSUE_FY_PAGE, ISSUE_FY_PAGE]) is None
    assert (
        parse_issue(
            monkeypatch,
            [ISSUE_HEADER, ISSUE_FY_PAGE + "2発行する株式の種類及び数:普通株式8,000株3発行価格"],
        )
        is None
    )


def test_reader_classifies_completed_ordinary_delta_only_after_receipt(tmp_path, monkeypatch):
    action = parse_issue(monkeypatch, [ISSUE_HEADER, ISSUE_FY_PAGE])
    assert isinstance(action, subject.CompletedOrdinaryIssueDelta)
    with closing(open_connection(tmp_path / "market.sqlite")) as conn, conn:
        bundle = create_bundle(
            conn, "capital_actions", ISSUE_CLOCK.date(), ISSUE_CLOCK, (("pdf:20260930543771", URL),)
        )
        retain_bundle_response(
            conn,
            bundle,
            "pdf:20260930543771",
            JPXResponse(URL, ISSUE_CLOCK, "application/pdf", b"%PDF-synthetic-issue"),
        )
        complete_bundle(conn, bundle)
        prior = subject.read_capital_action_observations(
            conn, as_of=ISSUE_CLOCK.date(), tickers=["5838"], known_at=ISSUE_CLOCK.replace(day=11)
        )
        assert prior.completed == prior.listed_successor_plans == {}
        current = subject.read_capital_action_observations(
            conn, as_of=ISSUE_CLOCK.date(), tickers=["5838"], known_at=ISSUE_CLOCK
        )
        assert current.completed["5838"] == (action,)
        assert not current.listed_successor_plans


def test_completed_classification_extracts_pages_once(monkeypatch):
    count = 0

    def texts(content):
        nonlocal count
        count += 1
        return [ISSUE_HEADER, ISSUE_FY_PAGE.replace("（", "(").replace("）", ")")]

    monkeypatch.setattr(subject, "_capital_pdf_texts", texts)
    # The helper normally normalizes source text; use the same canonical period separator.
    value = subject.extract_capital_action_observation(
        b"%PDF-synthetic-issue",
        source_url=URL,
        received_at=ISSUE_CLOCK,
        as_of=ISSUE_CLOCK.date(),
        known_at=ISSUE_CLOCK,
    )
    assert isinstance(value, subject.CompletedOrdinaryIssueDelta)
    assert count == 1


# Selected exact wording of the completed 6086 issuer notice and the signed
# joint legal-post forms of 2689 and 6533. Actual PDF bytes are independently
# checked at the source handoff, not embedded in this text fixture.
EXCHANGE_NOTICE = (
    "2026年12月1日株式交換の完了、商号変更及び新コーポレートロゴの決定"
    "本日2026年12月1日を効力発生日として、当社を会社法767条の定める"
    "「発行済株式の全部を取得する株式会社」(株式交換完全親会社)、株式会社三機サービスを"
    "会社法768条第1項第1号の定める「株式交換をする株式会社」(株式交換完全子会社)"
    "とする株式交換(以下「本株式交換」といいます。)を完了いたしました。"
    "新たに株式会社三機サービスを連結子会社とし、3社を中核事業会社とする新たなグループ体制へ移行いたしました。"
    "会社名三機シンメンテホールディングス株式会社代表者名代表取締役社長(コード番号:6086東証グロース)"
)
EXCHANGE_URL = "https://www2.jpx.co.jp/disc/60860/140120261201589271.pdf"
EXCHANGE_CLOCK = datetime(2026, 12, 31, 4, 29, 41, 815443, tzinfo=UTC)


def exchange_post(*, orchestra=False):
    if orchestra:
        parent, child = "株式会社OrchestraHoldings", "株式会社SharingInnovations"
        p, c = "OrchestraHoldings", "SharingInnovations"
        day, n = "2026年11月30日", "510,790"
        quantity = f"{p}が割当交付した普通株式の数の合計は{n}株です。"
        url = "https://www2.jpx.co.jp/disc/65330/140120261124585467.pdf"
        ticker = "6533"
        roles = f"{p}を株式交換完全親会社とし、{c}を株式交換完全子会社"
    else:
        parent, child = "オルバディーブイエックスヘルスケア株式会社", "ディーブイエックス株式会社"
        p, c = "オルバ", "ディーブイエックス"
        day, n = "2026年9月1日", "4,403,178"
        quantity = f"{p}が割当交付した普通株式の総数は{n}株です。"
        url = "https://www2.jpx.co.jp/disc/26890/140120260831528400.pdf"
        ticker = "2689"
        roles = f"{p}を株式交換完全親会社、{c}を株式交換完全子会社"
    return (
        [
            f"株式交換に関する事後開示書類(会社法第791条第1項第2号){day}{parent}{child}",
            (
                f"{parent}(以下「{p}」といいます。)及び{child}(以下「{c}」といいます。)"
                f"は、株式交換契約に基づき、{day}を効力発生日として、{roles}"
                "とする株式交換(以下「本株式交換」といいます。)を行いました。"
                f"本株式交換が効力を生じた日(会社法施行規則第190条第1号){day}"
            ),
            quantity,
        ],
        url,
        ticker,
        parent,
        int(n.replace(",", "")),
    )


def test_completed_exchange_observes_legal_boundary_not_share_quantity(monkeypatch):
    monkeypatch.setattr(subject, "_capital_pdf_texts", lambda _: [EXCHANGE_NOTICE])
    action = subject.extract_capital_action_observation(
        b"%PDF-synthetic",
        source_url=EXCHANGE_URL,
        received_at=EXCHANGE_CLOCK,
        as_of=EXCHANGE_CLOCK.date(),
        known_at=EXCHANGE_CLOCK,
    )
    assert isinstance(action, subject.CompletedStockExchange)
    assert action.effective_date == date(2026, 12, 1)
    assert action.documented_on == date(2026, 12, 1)
    assert not hasattr(action, "published_on")
    assert action.after_as_of(date(2026, 12, 30))
    assert not action.after_as_of(EXCHANGE_CLOCK.date())
    assert action.new_consolidation is True
    assert action.ordinary_shares_delivered is None
    assert not hasattr(action, "issued_shares")
    assert (
        subject.extract_capital_action_observation(
            b"%PDF-synthetic",
            source_url=EXCHANGE_URL,
            received_at=EXCHANGE_CLOCK,
            as_of=EXCHANGE_CLOCK.date(),
            known_at=EXCHANGE_CLOCK.replace(day=30),
        )
        is None
    )
    assert (
        subject.extract_capital_action_observation(
            b"%PDF-synthetic",
            source_url=EXCHANGE_URL,
            received_at=EXCHANGE_CLOCK,
            as_of=date(2026, 11, 30),
            known_at=EXCHANGE_CLOCK,
        )
        is None
    )


@pytest.mark.parametrize(
    "replacement",
    [
        ("株式交換の完了", "株式交換契約の締結"),
        ("を完了いたしました。", "を予定しています。"),
        ("本日2026年12月1日", "本日2026年12月2日"),
        ("コード番号:6086", "コード番号:6044"),
    ],
)
def test_exchange_notice_not_completed_by_title_date_or_other_issuer(monkeypatch, replacement):
    monkeypatch.setattr(
        subject, "_capital_pdf_texts", lambda _: [EXCHANGE_NOTICE.replace(*replacement)]
    )
    assert (
        subject.extract_capital_action_observation(
            b"%PDF-synthetic",
            source_url=EXCHANGE_URL,
            received_at=EXCHANGE_CLOCK,
            as_of=EXCHANGE_CLOCK.date(),
            known_at=EXCHANGE_CLOCK,
        )
        is None
    )


@pytest.mark.parametrize("orchestra", [False, True])
def test_joint_legal_post_requires_exact_parent_identity_and_keeps_delivered_only(
    tmp_path, monkeypatch, orchestra
):
    texts, url, ticker, parent, delivered = exchange_post(orchestra=orchestra)
    monkeypatch.setattr(subject, "_capital_pdf_texts", lambda _: texts)
    action = subject.extract_capital_action_observation(
        b"%PDF-synthetic",
        source_url=url,
        received_at=EXCHANGE_CLOCK,
        as_of=EXCHANGE_CLOCK.date(),
        known_at=EXCHANGE_CLOCK,
    )
    assert isinstance(action, subject.CompletedStockExchange)
    assert action.ordinary_shares_delivered == delivered
    assert action.new_consolidation is None
    assert not hasattr(action, "issued_shares")
    resource = "pdf:" + action.disclosure_number
    with closing(open_connection(tmp_path / "joint-market.sqlite")) as conn, conn:
        bundle = create_bundle(
            conn, "capital_actions", EXCHANGE_CLOCK.date(), EXCHANGE_CLOCK, ((resource, url),)
        )
        retain_bundle_response(
            conn,
            bundle,
            resource,
            JPXResponse(url, EXCHANGE_CLOCK, "application/pdf", b"%PDF-synthetic"),
        )
        complete_bundle(conn, bundle)
        for names in (None, {ticker: action.child_legal_name}):
            assert not subject.read_capital_action_observations(
                conn,
                as_of=EXCHANGE_CLOCK.date(),
                tickers=[ticker],
                known_at=EXCHANGE_CLOCK,
                issuer_names=names,
            ).completed
        assert subject.read_capital_action_observations(
            conn,
            as_of=EXCHANGE_CLOCK.date(),
            tickers=[ticker],
            known_at=EXCHANGE_CLOCK,
            issuer_names={ticker: parent.removeprefix("株式会社").removesuffix("株式会社")},
        ).completed[ticker] == (action,)


@pytest.mark.parametrize(
    ("ticker", "page_date", "parent", "child", "p", "c", "quantity", "numeric"),
    [
        (
            "2927",
            "2026年12月15日",
            "株式会社AFC-HDアムスライフサイエンス",
            "株式会社さいか屋",
            "AFC-HD",
            "さいか屋",
            "AFC-HDが割当交付した普通株式の合計は1,030,713株です。",
            1_030_713,
        ),
        (
            "9236",
            "2026年12月4日",
            "ジャパンM&Aソリューション株式会社",
            "SBI辻・本郷M&A株式会社",
            "JMA",
            "STH",
            (
                "JMAが交付した普通株式の総数は1,108,943株であり、このうち40,695株はJMAが保有する"
                "自己株式を充当し、残る1,068,248株について新たに普通株式を発行しました。"
            ),
            1_108_943,
        ),
    ],
)
def test_legal_post_literal_delivered_total_and_receipt_day_not_document_day(
    tmp_path,
    monkeypatch,
    ticker,
    page_date,
    parent,
    child,
    p,
    c,
    quantity,
    numeric,
):
    # Selected exact wording of JPX 20261221500115 and 20261204591822. Both
    # signed dates precede the actual 12/31 capture, and their current
    # publication clock is not a retained independent fact.
    heading = "株式交換に係る事後開示書面"
    punctuation = "、" if ticker == "2927" else ""
    texts = [
        heading + page_date + parent + child,
        (
            f"{parent}(以下{punctuation}「{p}」といいます。)"
            f"{child}(以下{punctuation}「{c}」といいます。)"
            f"は、株式交換契約に基づき、{page_date}を効力発生日として、{p}を株式交換完全親会社、"
            f"{c}を株式交換完全子会社とする株式交換(以下{punctuation}「本株式交換」といいます。)"
            "を行いました。"
            f"本株式交換が効力を生じた日(会社法施行規則第190条第1号){page_date}"
        ),
        quantity,
    ]
    disclosure = "20261221500115" if ticker == "2927" else "20261204591822"
    url = f"https://www2.jpx.co.jp/disc/{ticker}0/1401{disclosure}.pdf"
    received = datetime(2026, 12, 31, 5, tzinfo=UTC)

    receipt_day = received.date()

    def parse(*, as_of=receipt_day, known=received):
        return subject.extract_capital_action_observation(
            b"%PDF-synthetic",
            source_url=url,
            received_at=received,
            as_of=as_of,
            known_at=known,
        )

    monkeypatch.setattr(subject, "_capital_pdf_texts", lambda _: texts)
    action = parse()
    assert isinstance(action, subject.CompletedStockExchange)
    assert action.documented_on == action.effective_date
    assert action.ordinary_shares_delivered == numeric
    assert action.new_consolidation is None
    assert not hasattr(action, "published_on")
    assert not hasattr(action, "issued_shares")
    assert not hasattr(action, "treasury_shares")
    # The written effective date and URL identity are not publication clocks.
    assert parse(as_of=action.documented_on) is None
    assert parse(as_of=received.date().replace(day=30)) is None
    assert parse(known=received.replace(hour=4)) is None
    assert action.after_as_of(received.date().replace(day=30))
    assert not action.after_as_of(received.date())

    observed_master = (
        "ＡＦＣ−ＨＤアムスライフサイエンス" if ticker == "2927" else "ジャパンＭ＆Ａソリューション"
    )
    with closing(open_connection(tmp_path / "observed-master.sqlite")) as conn, conn:
        resource = "pdf:" + disclosure
        bundle = create_bundle(conn, "capital_actions", receipt_day, received, ((resource, url),))
        retain_bundle_response(
            conn, bundle, resource, JPXResponse(url, received, "application/pdf", b"%PDF-synthetic")
        )
        complete_bundle(conn, bundle)
        assert subject.read_capital_action_observations(
            conn,
            as_of=receipt_day,
            tickers=[ticker],
            known_at=received,
            issuer_names={ticker: observed_master},
        ).completed[ticker] == (action,)
        assert not subject.read_capital_action_observations(
            conn,
            as_of=receipt_day,
            tickers=[ticker],
            known_at=received,
            issuer_names={ticker: observed_master + "別会社"},
        ).completed

    # The pre-disclosure 2927 20261221500281 was posted together with the
    # post form. Capture after the proposed completion does not establish it.
    texts[0] = texts[0].replace("事後開示", "事前開示")
    assert parse() is None
    texts[0] = texts[0].replace("事前開示", "事後開示")
    if ticker == "9236":
        texts[2] = quantity.replace("1,068,248", "1,068,249")
        assert parse() is None


def test_legal_post_all_treasury_consideration_observes_boundary(tmp_path, monkeypatch):
    # Selected original text: JPX 140120261225503953, SHA256
    # 7ff2398b8811b1fed38235c1028a3709705e7228c194b8ff8388e0a9f12dd327.
    texts = [
        (
            "株式交換に関する事後開示書類(会社法第791条第1項第2号及び会社法施行規則第190条に基づく開示事項)"
            "2026年12月25日東京都江東区東陽二丁目2番20号コスモ・バイオ株式会社代表取締役社長柴山法彦"
            "東京都江東区東陽二丁目2番20号ビーエム機器株式会社代表取締役社長柴山法彦"
            "コスモ・バイオ株式会社(以下「完全親会社」といいます。)"
            "及びビーエム機器株式会社(以下「完全子会社」といいます。)は、"
            "2026年11月19日付株式交換契約(以下「本株式交換契約」といいます。)に基づき、"
            "完全親会社を株式交換完全親会社、完全子会社を株式交換完全子会社とする"
            "株式交換(以下「本株式交換」といいます。)を行いました。"
            "第1条(株式交換が効力を生じた日)(会社法施行規則第190条第1号)"
            "本株式交換は、2026年12月25日に効力を生じました。"
        ),
        (
            "第4条(完全親会社に移転した完全子会社の株式の数)(会社法施行規則第190条第4号)"
            "本株式交換により完全親会社に移転した完全子会社の株式は、第一種優先株式23,800株です。"
            "普通株式の移転はありません。"
            "第5条(その他本株式交換に関する重要な事項)(会社法施行規則第190条第5号)"
            "1.交付した対価完全親会社は、本株式交換に際し、完全子会社の第一種優先株式23,800株を"
            "保有していた東京中小企業投資育成株式会社に対し、その対価として、"
            "完全親会社が保有する自己株式である完全親会社の普通株式114,716株"
            "(第一種優先株式1株につき4.82株)を交付しました。"
            "完全親会社が保有していた完全子会社の普通株式については、対価を交付していません。"
            "本株式交換により増加した完全親会社の資本金及び準備金の額は、いずれも0円です。"
        ),
        (
            "5.登記本株式交換は完全親会社の自己株式を対価とするものであるため、"
            "完全親会社においては本株式交換を原因とする登記事項の変更は生じていません。"
        ),
    ]
    url = "https://www2.jpx.co.jp/disc/33860/140120261225503953.pdf"
    received = datetime(2027, 1, 2, 3, 7, 25, 833609, tzinfo=UTC)
    body = b"%PDF-synthetic"
    receipt_day = received.date()

    def parse(*, as_of=receipt_day, known=received):
        return subject.extract_capital_action_observation(
            body, source_url=url, received_at=received, as_of=as_of, known_at=known
        )

    monkeypatch.setattr(subject, "_capital_pdf_texts", lambda _: texts)
    action = parse()
    assert isinstance(action, subject.CompletedStockExchange)
    assert action.effective_date == action.documented_on == date(2026, 12, 25)
    assert action.received_at == received
    assert action.ticker == "3386"
    assert action.ordinary_shares_delivered == 114_716
    assert action.new_consolidation is None
    assert action.description == "completed_stock_exchange_legal_post"
    assert not hasattr(action, "issued_shares")
    assert not hasattr(action, "treasury_shares")
    assert parse(as_of=action.effective_date) is None
    assert parse(known=received - timedelta(seconds=1)) is None

    with closing(open_connection(tmp_path / "treasury-exchange.sqlite")) as conn, conn:
        resource = "pdf:" + action.disclosure_number
        bundle = create_bundle(
            conn, "capital_actions", received.date(), received, ((resource, url),)
        )
        retain_bundle_response(
            conn, bundle, resource, JPXResponse(url, received, "application/pdf", body)
        )
        complete_bundle(conn, bundle)
        for names in (None, {"3386": "ビーエム機器"}):
            assert not subject.read_capital_action_observations(
                conn, as_of=received.date(), tickers=["3386"], known_at=received, issuer_names=names
            ).completed
        assert subject.read_capital_action_observations(
            conn,
            as_of=received.date(),
            tickers=["3386"],
            known_at=received,
            issuer_names={"3386": "コスモ・バイオ"},
        ).completed["3386"] == (action,)

    # A plan, wrong signed identity, contradictory delivery count, or an
    # unresolved parent-share action must not establish the completed boundary.
    for index, before, after in (
        (0, "事後開示", "事前開示"),
        (0, "コスモ・バイオ株式会社代表取締役社長", "別会社株式会社代表取締役社長"),
        (0, "に効力を生じました。", "に効力を生じる予定です。"),
        (1, "第一種優先株式23,800株です。", "第一種優先株式23,799株です。"),
        (1, "普通株式114,716株", "普通株式114,717株"),
        (1, "保有する自己株式である", "発行する新株式である"),
        (2, "登記事項の変更は生じていません。", "登記事項の変更が生じました。"),
    ):
        broken = list(texts)
        broken[index] = broken[index].replace(before, after, 1)
        monkeypatch.setattr(subject, "_capital_pdf_texts", lambda _, value=broken: value)
        assert parse() is None


def test_completed_exchange_as_of_receipt_day_is_jst(monkeypatch):
    monkeypatch.setattr(subject, "_capital_pdf_texts", lambda _: [EXCHANGE_NOTICE])
    received = datetime(2026, 12, 30, 15, 30, tzinfo=UTC)
    common = dict(source_url=EXCHANGE_URL, received_at=received, known_at=received)
    assert (
        subject.extract_capital_action_observation(
            b"%PDF-synthetic", as_of=date(2026, 12, 30), **common
        )
        is None
    )
    assert isinstance(
        subject.extract_capital_action_observation(
            b"%PDF-synthetic", as_of=date(2026, 12, 31), **common
        ),
        subject.CompletedStockExchange,
    )


PURCHASE_RESULT = (
    "2026年12月1日（証券コード3933東証スタンダード市場）"
    "自己株式立会外買付取引(ToSTNeT-3)による自己株式の取得結果及び取得終了"
    "並びに自己株式の消却に関するお知らせ"
    "当社は、2026年11月30日にお知らせしました自己株式の取得について、"
    "下記のとおり買付けを行いましたのでお知らせいたします。"
    "2.自己株式の取得の内容(1)取得対象株式の種類普通株式"
    "(2)取得した株式の総数237,100株(3)1株当たりの取得価額469円"
    "(4)株式の取得価額の総額111,199千円(4)取得日2026年12月1日"
    "(5)取得方法東京証券取引所の自己株式立会外買付取引(ToSTNeT-3)による買付け"
    "3.消却に関する事項の内容(2)消却する株式の総数237,100株"
    "(3)消却予定日2026年12月15日"
)
PURCHASE_LAYOUT = (
    "2026年12月17日（コード:3153東証プライム市場）"
    "自己株式の取得及び自己株式立会外買付取引(ToSTNeT-3)による"
    "自己株式の取得結果に関するお知らせ"
    "当社は、2026年12月16日にお知らせしました自己株式の取得について、"
    "本日実施いたしましたので、下記のとおりお知らせいたします。"
    "2.取得の内容(1)取得した株式の種類当社普通株式"
    "(2)取得した株式の総数60,000株(3)株式取得価額の総額162,360,000円(1株につき2,706円)"
    "(4)取得日2026年12月17日"
    "(5)取得方法東京証券取引所の自己株式立会外買付取引(ToSTNeT-3)による買付け"
    "(ご参考)自己株式の取得に関する決議内容(2026年12月16日公表分)"
    "(2)取得する株式の総数80,000株(上限)(3)株式取得価額の総額216,480,000円(上限)"
)
BUYBACK_CLOCK = datetime(2026, 12, 31, 6, tzinfo=UTC)
BUYBACK_AS_OF = BUYBACK_CLOCK.date()
BUYBACK_URL = "https://www2.jpx.co.jp/disc/39330/140120261201589578.pdf"


def buyback(
    monkeypatch,
    text,
    *,
    url=BUYBACK_URL,
    layout=None,
    as_of=date(2026, 12, 31),
    cutoff=BUYBACK_CLOCK,
):
    reads = []

    def extract(content, *, layout=False):
        reads.append(layout)
        return [layout_text if layout else text]

    layout_text = layout
    monkeypatch.setattr(subject, "_capital_pdf_texts", extract)
    result = subject.extract_capital_action_observation(
        b"%PDF-synthetic",
        source_url=url,
        received_at=BUYBACK_CLOCK,
        as_of=as_of,
        known_at=cutoff,
    )
    return result, reads


def test_completed_treasury_purchase_does_not_include_cancellation_or_reconstruct_shares(
    monkeypatch,
):
    value, reads = buyback(monkeypatch, PURCHASE_RESULT)
    assert isinstance(value, subject.CompletedOrdinaryTreasuryPurchase)
    assert value.ticker == "3933"
    assert value.purchased_on == value.documented_on == date(2026, 12, 1)
    assert value.ordinary_shares_purchased == 237_100
    assert value.reported_unit_price_yen == 469
    assert value.reported_consideration_amount == 111_199
    assert value.reported_consideration_unit == "千円"
    assert value.received_at == BUYBACK_CLOCK
    assert value.source_url == BUYBACK_URL
    assert not hasattr(value, "issued_shares")
    assert not hasattr(value, "treasury_shares")
    assert reads == [False]


def test_layout_purchase_uses_actual_row_not_authorized_maximum(monkeypatch):
    value, reads = buyback(
        monkeypatch,
        "崩れた原本の文字順" + PURCHASE_LAYOUT.split("当社は")[0],
        url="https://www2.jpx.co.jp/disc/31530/140120261216597937.pdf",
        layout=PURCHASE_LAYOUT,
    )
    assert isinstance(value, subject.CompletedOrdinaryTreasuryPurchase)
    assert value.ordinary_shares_purchased == 60_000
    assert value.reported_consideration_amount == 162_360_000
    assert value.reported_consideration_unit == "円"
    assert value.purchased_on == date(2026, 12, 17)
    assert reads == [False, True]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("取得結果及び取得終了", "買付け"),
        ("下記のとおり買付けを行いました", "買付けを行う予定です"),
        ("取得対象株式の種類普通株式", "取得対象株式の種類優先株式"),
        ("取得した株式の総数237,100株", "取得した株式の総数0株"),
        ("取得した株式の総数237,100株", "取得した株式の総数250,000株(上限)"),
        ("111,199千円", "111,200千円"),
        ("取得日2026年12月1日", "取得日2026年12月2日"),
        ("証券コード3933", "証券コード9999"),
    ],
)
def test_plans_or_contradictory_purchase_fields_remain_unclassified(monkeypatch, before, after):
    value, _ = buyback(monkeypatch, PURCHASE_RESULT.replace(before, after))
    assert value is None


def test_purchase_does_not_backdate_source_receipt_or_cutoff(monkeypatch):
    assert buyback(monkeypatch, PURCHASE_RESULT, as_of=date(2026, 12, 30))[0] is None
    assert buyback(monkeypatch, PURCHASE_RESULT, cutoff=BUYBACK_CLOCK.replace(hour=5)) == (None, [])

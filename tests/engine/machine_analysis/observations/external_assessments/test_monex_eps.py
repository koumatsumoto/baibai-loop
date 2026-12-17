"""A selected native receipt may add fiscal context; never overwrite a model price."""

import hashlib
import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from tests.helpers.external_assessment_html import monex_eps_row as row
from tests.helpers.external_assessment_html import monex_eps_section as section
from tests.helpers.external_assessment_html import monex_html
from tests.helpers.external_assessment_responses import response

from baibai_engine.cli.external_assessment import main
from baibai_engine.data_collection.receipts.public_pages.receipts import insert_response
from baibai_engine.machine_analysis.observations.external_assessments.monex_receipt import (
    project_monex_eps,
    read_monex_eps,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization import (
    document,
    monex,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization.monex_eps import (
    reference_eps,
)
from baibai_engine.machine_analysis.observations.external_assessments.store import save_observations
from baibai_engine.storage.sqlite.source_cache.schema import open_connection

NOW = datetime(2025, 5, 5, 1, 0, 0, 123456, tzinfo=UTC)


def test_individual_fiscal_rows_and_rolling_horizon_do_not_borrow_other_context():
    eps = reference_eps(document(section()))
    assert eps.annualized_to_12_months is True
    assert eps.share_basis == "shares_at_provider_last_update"
    assert (eps.current_fy.fiscal_end_label, eps.current_fy.eps_jpy_per_share) == ("2025/09", -3.5)
    assert (eps.next_fy.fiscal_end_label, eps.next_fy.eps_jpy_per_share) == ("2026/09", 0)
    assert eps.rolling_one_year.fiscal_end_label is None
    assert eps.rolling_one_year.eps_jpy_per_share == 123.4
    assert [
        (v.analyst_count, v.provider_published_at_utc)
        for v in (eps.current_fy, eps.next_fy, eps.rolling_one_year)
    ] == [(None, None)] * 3


def test_missing_or_invalid_row_is_not_zero_company_or_rolling_eps():
    rows = [
        row("今期予想コンセンサス", "2025/09", "－"),
        row("今期会社予想", "2025/09", "713円"),
        row("1年後コンセンサス", None, "512円"),
        row("来期予想コンセンサス", "2026/13", "314円"),
    ]
    html = section(rows).replace("※EPSは", "別注記")
    eps = reference_eps(document(html))
    assert eps.current_fy.fiscal_end_label == "2025/09"
    assert eps.current_fy.eps_jpy_per_share is None
    assert eps.next_fy is None
    assert eps.annualized_to_12_months is None
    assert eps.share_basis is None
    assert eps.rolling_one_year.eps_jpy_per_share == 512


@pytest.mark.parametrize(
    "extra",
    [
        "",
        section() + section(),
        section().replace("<td>EPS</td><td>前期比</td>", "<td>前期比</td><td>EPS</td>"),
        section().replace("参考EPS", "参考PER"),
    ],
)
def test_optional_absent_or_ambiguous_table_leaves_all_four_original_prices_unchanged(extra):
    kwargs = {"ticker": "7203", "source_url": monex.public_url("7203"), "fetched_at_utc": NOW}
    assert reference_eps(document(monex_html() + extra)) is None
    assert monex.parse_html(monex_html() + extra, **kwargs) == monex.parse_html(
        monex_html(), **kwargs
    )


@pytest.mark.parametrize(
    "rows",
    [
        [
            row("今期予想コンセンサス", "2026/03", "77.7円"),
            row("来期予想コンセンサス", "2026/03", "0円"),
        ],
        [
            row("今期予想コンセンサス", "2026/03", "58.2％"),
            row("来期予想コンセンサス", None, "77円"),
        ],
        [
            row("今期予想コンセンサス", "2026/03", "4円"),
            row("今期予想コンセンサス", "2026/03", "8円"),
            row("来期予想コンセンサス", "2027/03", '<img class="summary_blur">'),
        ],
    ],
)
def test_duplicate_or_wrong_period_units_and_locked_cell_are_not_forecasts(rows):
    eps = reference_eps(document(section(rows)))
    assert (eps.current_fy, eps.next_fy, eps.rolling_one_year) == (None, None, None)


@pytest.mark.parametrize("wrapper", ["<template>{}</template>", "<div hidden>{}</div>"])
def test_inert_reference_table_is_neither_evidence_nor_a_competing_table(wrapper):
    visible = section()
    inert = wrapper.format(visible.replace("-3.5円", "876円"))
    assert reference_eps(document(inert)) is None
    assert reference_eps(document(inert + visible)) == reference_eps(document(visible))


def test_hidden_rows_cells_and_notes_do_not_supply_fiscal_context():
    hidden_current = row("今期予想コンセンサス", "2025/09", "3円").replace("<tr>", "<tr hidden>")
    hidden_next = row("来期予想コンセンサス", "2026/09", "7円").replace(
        '<td class="td_left_data">', '<td hidden class="td_left_data">'
    )
    visible_roll = row("1年後コンセンサス", None, "4円")
    lower = section([hidden_current, hidden_next, visible_roll]).replace(
        '<div class="calc_area_comments">', '<div class="calc_area_comments" hidden>'
    )
    eps = reference_eps(document(lower))
    assert (eps.current_fy, eps.next_fy, eps.annualized_to_12_months, eps.share_basis) == (
        None,
    ) * 4
    assert eps.rolling_one_year.eps_jpy_per_share == 4


def test_explicit_receipt_adds_only_opt_in_context_and_never_changes_the_store(tmp_path, capsys):
    db = tmp_path / "market.sqlite"
    body = (monex_html() + section()).encode()
    native = response("monex", "7203", body, url=monex.public_url("7203"), received_at_utc=NOW)
    with closing(open_connection(db)) as conn, conn:
        insert_response(conn, native)
    old = decode_attempt([native], expected_parser_version="monex-theory-4")
    save_observations(db, [old])
    before = hashlib.sha256(db.read_bytes()).digest()
    args = ["show", "--db", str(db), "--ticker", "7203", "--cutoff", NOW.isoformat()]
    assert main(args) == 0
    baseline = json.loads(capsys.readouterr().out)
    assert "selected_monex_eps_receipt" not in baseline
    assert main([*args, "--monex-eps-receipt-id", native.receipt_id]) == 0
    augmented = json.loads(capsys.readouterr().out)
    selected = augmented.pop("selected_monex_eps_receipt")
    assert augmented == baseline
    assert selected["receipt_id"] == native.receipt_id
    assert selected["attempt_id"] == native.attempt_id
    assert selected["body_sha256"] == hashlib.sha256(body).hexdigest()
    assert datetime.fromisoformat(selected["received_at_utc"]) == NOW
    assert selected["reference_eps"]["current_fy"]["provider_label"] == "今期予想コンセンサス"
    assert selected["reference_eps"]["next_fy"]["eps_jpy_per_share"] == 0
    assert (
        old.model_dump_json()
        == decode_attempt([native], expected_parser_version="monex-theory-4").model_dump_json()
    )
    for ticker, cutoff in [("7203", NOW - timedelta(microseconds=1)), ("130A", NOW)]:
        with pytest.raises(ValueError, match="no matching retained"):
            read_monex_eps(db, receipt_id=native.receipt_id, ticker=ticker, cutoff=cutoff)
    assert hashlib.sha256(db.read_bytes()).digest() == before


def test_projection_checks_native_identity_before_exposing_eps():
    native = response(
        "monex",
        "7203",
        (monex_html() + section()).encode(),
        url=monex.public_url("7203"),
        received_at_utc=NOW,
    )
    p = project_monex_eps(native, ticker="7203", cutoff=NOW)
    assert (p.receipt_id, p.body_sha256) == (
        native.receipt_id,
        hashlib.sha256(native.body).hexdigest(),
    )
    for wrong, reason in [
        (replace(native, source="kabumap"), "no matching retained"),
        (replace(native, role="iframe"), "only a Rakuten iframe"),
        (
            replace(native, parent_receipt_id=native.receipt_id),
            "page response cannot have a parent",
        ),
        (replace(native, requested_ticker="6758"), "no matching retained"),
        (replace(native, received_at_utc=NOW + timedelta(microseconds=1)), "no matching retained"),
        (replace(native, requested_url=monex.public_url("6758")), "source_identity"),
        (replace(native, body=(monex_html("6758") + section()).encode()), "ticker_identity"),
    ]:
        with pytest.raises(ValueError, match=reason):
            project_monex_eps(wrong, ticker="7203", cutoff=NOW)


def test_identified_dom_keeps_each_legacy_theory_section_in_order():
    html = (
        monex_html()
        + '<template><div class="second theory_summary_inner"><div hidden '
        'class="third theory_summary_inner"></div></div></template>'
        + section()
    )
    page, sections = monex.identified_page(html, ticker="7203", source_url=monex.public_url("7203"))
    original = [node for node in page.find("div") if node.has_class("theory_summary_inner")]
    assert len(sections) == len(original) == 3
    assert all(left is right for left, right in zip(sections, original, strict=True))
    assert reference_eps(page).next_fy.eps_jpy_per_share == 0


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ('<div hidden class="theory_summary_inner"></div>', "missing_theory_table"),
        (
            '<div class="theory_summary_inner"></div>'
            '<template><input id="stockCd" value="7203"></template>',
            "ticker_identity",
        ),
    ],
)
def test_exact_original_still_rejects_duplicates_in_diagnostic_order(extra, reason):
    url = monex.public_url("7203")
    original = response(
        "monex", "7203", (monex_html() + section()).encode(), url=url, received_at_utc=NOW
    )
    expected = decode_attempt((original,))
    disputed = replace(original, body=original.body + extra.encode())
    with pytest.raises(ValueError, match=reason):
        project_monex_eps(disputed, ticker="7203", cutoff=NOW, expected_prices=expected)

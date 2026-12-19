"""Source-matched earnings sensitivities through the normal research CLI."""

import json

import pytest

from baibai_engine.cli import investment_judgment

_ALPHABET = "https://www.sec.gov/Archives/edgar/data/1652044/000165204426000084/goog-20260930.htm"
_NTT = "https://group.ntt/jp/ir/library/timely_disclosure/2026/pdf/020.pdf"


def _input(*, period_start="2026-01-01", reported="248520000000"):
    return {
        "period_start": period_start,
        "period_end": "2026-09-30",
        "currency": "USD",
        "source": _ALPHABET,
        "reported_consolidated_pretax": reported,
    }


def _adjustment(period, *, amount="125693000000", inclusion="included", **changes):
    return {
        **{key: period[key] for key in ("period_start", "period_end", "currency", "source")},
        "label": "unrealized equity securities",
        "inclusion": inclusion,
        "signed_pretax_amount": amount,
        "components": ["equity-unrealized-nonmarketable", "equity-unrealized-other"],
        **changes,
    }


def _invoke(tmp_path, capsys, period, *rows):
    path = tmp_path / "earnings.json"
    payload = json.dumps({**period, "adjustments": rows})
    path.write_text(payload, encoding="utf-8")
    exit_code = investment_judgment.main(["calculate", "--earnings-sensitivity", str(path)])
    assert path.read_text(encoding="utf-8") == payload
    return exit_code, capsys.readouterr()


@pytest.mark.parametrize(
    ("start", "reported", "amount", "adjusted"),
    [
        ("2026-01-01", "248520000000", "125693000000", "122827000000"),
        ("2026-07-01", "32355000000", "-9409000000", "41764000000"),
    ],
    ids=["nine-month-gain", "quarter-loss"],
)
def test_real_us_unrealized_gain_and_loss_are_removed_symmetrically(
    tmp_path, capsys, start, reported, amount, adjusted
):
    period = _input(period_start=start, reported=reported)
    status, captured = _invoke(tmp_path, capsys, period, _adjustment(period, amount=amount))
    assert status == 0
    output = json.loads(captured.out)
    assert output["reported_consolidated_pretax"] == reported
    assert output["pretax_without_specified_effects"] == adjusted
    assert output["adjustments"][0]["source"] == _ALPHABET


def test_standalone_gain_does_not_change_a_consolidated_pretax_base(tmp_path, capsys):
    # Keep the period identical: the standalone estimate is outside consolidated earnings.
    period = {
        "period_start": "2026-10-01",
        "period_end": "2026-12-31",
        "currency": "JPY",
        "source": "synthetic statement",
        "reported_consolidated_pretax": "1234000000",
    }
    adjustment = _adjustment(
        period,
        amount="189000000000",
        inclusion="outside",
        source=_NTT,
        label="estimated standalone gain",
        components=["NEC share disposal"],
    )
    status, captured = _invoke(tmp_path, capsys, period, adjustment)
    assert status == 0
    output = json.loads(captured.out)
    assert output["adjustments"][0]["inclusion"] == "outside"
    assert output["pretax_without_specified_effects"] == "1234000000"


@pytest.mark.parametrize(
    ("changes", "fields"),
    [
        ({"period_start": "2026-07-01"}, "period_start"),
        ({"period_end": "2026-06-30"}, "period_end"),
        ({"currency": "JPY"}, "currency"),
        ({"period_start": "2026-07-01", "currency": "JPY"}, "period_start, currency"),
    ],
)
def test_included_item_from_wrong_period_or_currency_cannot_enter_calculation(
    tmp_path, capsys, changes, fields
):
    period = _input()
    status, captured = _invoke(
        tmp_path,
        capsys,
        period,
        _adjustment(period, inclusion="outside", label="not included"),
        _adjustment(period, **changes),
    )
    assert status == 2
    assert captured.out == ""
    assert f"adjustments[1]: included adjustment does not match reported {fields}" in captured.err


def test_unconfirmed_item_does_not_produce_a_partially_adjusted_result(tmp_path, capsys):
    period = _input()
    status, captured = _invoke(
        tmp_path,
        capsys,
        period,
        _adjustment(period),
        _adjustment(period, inclusion="unconfirmed", amount=None, label="unverified item"),
    )
    assert status == 0
    assert json.loads(captured.out)["pretax_without_specified_effects"] is None


@pytest.mark.parametrize("amount", [None, True, "NaN", "Infinity"])
def test_included_item_requires_a_finite_signed_amount(tmp_path, capsys, amount):
    period = _input()
    status, captured = _invoke(tmp_path, capsys, period, _adjustment(period, amount=amount))
    assert status == 2
    assert captured.out == ""


def test_same_adjustment_cannot_be_entered_twice(tmp_path, capsys):
    period = _input()
    adjustment = _adjustment(period)
    status, captured = _invoke(tmp_path, capsys, period, adjustment, adjustment)
    assert status == 2
    assert "duplicate adjustment label" in captured.err


def test_arithmetic_modes_cannot_be_combined(capsys):
    args = ["calculate", "--cash-share-cb", "cb.yaml", "--earnings-sensitivity", "pl.yaml"]
    assert investment_judgment.main(args) == 2
    assert "supply exactly one" in capsys.readouterr().err


def test_total_and_its_unrealized_subtotal_cannot_both_be_removed(tmp_path, capsys):
    period = _input()
    unrealized = ["equity-unrealized-nonmarketable", "equity-unrealized-other"]
    total = _adjustment(
        period,
        amount="127282000000",
        label="total equity gains",
        components=[*unrealized, "equity-realized"],
    )
    subtotal = _adjustment(period, components=unrealized)
    status, captured = _invoke(tmp_path, capsys, period, total, subtotal)
    assert status == 2
    assert captured.out == ""
    assert "overlapping adjustment components" in captured.err


def test_disjoint_subtotals_produce_same_result_as_the_reported_total(tmp_path, capsys):
    period = _input()
    unrealized = ["equity-unrealized-nonmarketable", "equity-unrealized-other"]
    total = _adjustment(
        period,
        amount="127282000000",
        label="total equity gains",
        components=[*unrealized, "equity-realized"],
    )
    cases = [
        (total,),
        (
            _adjustment(period, components=unrealized),
            _adjustment(
                period,
                amount="1589000000",
                label="realized gain",
                components=["equity-realized"],
            ),
        ),
    ]
    for rows in cases:
        status, captured = _invoke(tmp_path, capsys, period, *rows)
        assert status == 0
        assert json.loads(captured.out)["pretax_without_specified_effects"] == "121238000000"


def test_included_adjustment_cannot_skip_component_identification(tmp_path, capsys):
    period = _input()
    status, captured = _invoke(tmp_path, capsys, period, _adjustment(period, components=[]))
    assert status == 2
    assert "requires source components" in captured.err

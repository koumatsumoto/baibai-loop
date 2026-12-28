import json
import stat
from datetime import UTC, datetime
from hashlib import sha256

import pytest
from tools.experiments import us_research_report as cli

_CIK = "0000123456"
_ACCESSION = "0000123456-26-000001"
_URL = "https://www.sec.gov/Archives/edgar/data/123456/000012345626000001/example.htm"
_NOW = datetime(2026, 12, 28, tzinfo=UTC)
_CONCEPT = "us-gaap:LongTermDebt"


def _context(key, period, *, cik=_CIK, dims=""):
    return (
        f'<xbrli:context id="{key}"><xbrli:entity>'
        f'<xbrli:identifier scheme="http://www.sec.gov/CIK">{cik}</xbrli:identifier>{dims}'
        f"</xbrli:entity><xbrli:period>{period}</xbrli:period></xbrli:context>"
    )


def _body():
    instant = "<xbrli:instant>2026-09-30</xbrli:instant>"
    period = (
        "<xbrli:startDate>2026-07-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate>"
    )
    dim = (
        '<xbrli:segment><xbrldi:explicitMember dimension="us-gaap:DebtInstrumentAxis">'
        "issuer:RevolverMember</xbrldi:explicitMember></xbrli:segment>"
    )
    resources = (
        _context("a", instant)
        + _context("b", instant, dims=dim)
        + _context("duration", period)
        + _context("prior", "<xbrli:instant>2025-09-30</xbrli:instant>")
        + _context("other", instant, cik="0000009999")
        + _context("duplicate", instant)
        + _context("duplicate", instant)
        + '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
    )

    def fact(id_, ref, text, attrs="", concept=_CONCEPT):
        return (
            f'<ix:nonFraction id="{id_}" contextRef="{ref}" name="{concept}" '
            f'unitRef="usd" {attrs}>{text}</ix:nonFraction>'
        )

    precise = fact("first", "a", "1,975", 'scale="6" decimals="-6" format="ixt:num-dot-decimal"')
    rounded = fact("rounded", "a", "1.98", 'scale="9" decimals="-7"')
    zero = fact("zero", "b", "—", 'scale="6" format="ixt:fixed-zero"')
    duration = fact("duration", "duration", "4", 'scale="3" sign="-"')
    return (
        '<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml"'
        ' xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"'
        ' xmlns:xbrli="http://www.xbrl.org/2003/instance"'
        ' xmlns:xbrldi="http://xbrl.org/2006/xbrldi"'
        ' xmlns:us-gaap="http://fasb.org/us-gaap/2026" xmlns:issuer="https://issuer.example"'
        ' xmlns:iso4217="http://www.xbrl.org/2003/iso4217"'
        ' xmlns:ixt="http://www.xbrl.org/inlineXBRL/transformation/2020-02-12">'
        "<head><title>test</title></head><body>"
        f'<div style="display:none"><ix:header><ix:resources>{resources}'
        f"</ix:resources>{fact('hidden', 'a', '100')}</ix:header></div>"
        f'<table><tr><td>Other long-term obligations<span style="display:none">hidden</span>'
        f"</td><td>{precise}</td></tr>"
        f"<tr><td>Revolver outstanding</td><td>{zero}</td></tr></table>"
        f"<div>Rounded disclosure {rounded} billion.</div>"
        f"<div>{duration}</div>"
        f"<div>{fact('prior', 'prior', '2')}{fact('other', 'other', '3')}"
        f"{fact('ambiguous', 'duplicate', '5')}</div>"
        '<div><ix:nonNumeric id="loan-note" name="issuer:LoanNote" contextRef="b"'
        ' continuedAt="loan-note-tail">Initial fragment</ix:nonNumeric></div>'
        '<div><ix:continuation id="loan-note-tail">Remaining note</ix:continuation></div>'
        "</body></html>"
    ).encode()


def _packet(path, **changes):
    body = _body()
    packet = {
        "issuer_cik": _CIK,
        "accession": _ACCESSION,
        "period_end": "2026-09-30",
        "source_url": _URL,
        "accepted_at": "2026-10-27T10:20:25+00:00",
        "received_at": "2026-10-27T10:30:00+00:00",
        "body_sha256": sha256(body).hexdigest(),
        "original_html": body.decode(),
        **changes,
    }
    path.write_text(json.dumps(packet))
    return packet


def _args(packet, output, *extra):
    return [
        "sec-filing-facts",
        "--filing",
        str(packet),
        "--concept",
        _CONCEPT,
        "--period-end",
        "2026-09-30",
        "--output",
        str(output),
        *extra,
    ]


@pytest.fixture(autouse=True)
def no_live_source(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("local fact read must not open a source or authenticated store")

    monkeypatch.setattr(cli, "Boto3R2Store", forbidden)
    monkeypatch.setattr(cli, "HTTPTransport", forbidden)


def test_local_fact_read_keeps_display_rows_and_distinct_precision(tmp_path, capsys):
    inp, out = tmp_path / "source.json", tmp_path / "facts.json"
    packet = _packet(inp)
    assert cli.main(_args(inp, out), now=_NOW) == 0
    result = json.loads(out.read_text())
    assert result["source"] == {
        key: value for key, value in packet.items() if key != "original_html"
    }
    assert result["selection"]["period_kind"] == "instant"
    facts = result["reported_fragments"]
    assert [x["fact_id"] for x in facts] == ["first", "zero", "rounded"]
    assert [(x["display_text"], x["scale"], x["format"]) for x in facts] == [
        ("1,975", "6", "ixt:num-dot-decimal"),
        ("—", "6", "ixt:fixed-zero"),
        ("1.98", "9", None),
    ]
    assert facts[0]["source_excerpt"] == {
        "kind": "table_row",
        "cells": ["Other long-term obligations", "1,975"],
    }
    assert facts[1]["dimensions"] == [
        {
            "kind": "explicitMember",
            "axis": "us-gaap:DebtInstrumentAxis",
            "member_text": "issuer:RevolverMember",
            "typed_xml": None,
        }
    ]
    assert facts[2]["source_excerpt"] == {
        "kind": "block",
        "text": "Rounded disclosure 1.98 billion.",
    }
    assert "iso4217:USD" in facts[0]["unit_definition_xml"]
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert cli.main(_args(inp, out), now=_NOW) == 2
    assert json.loads(out.read_text()) == result
    assert "FAIL local SEC filing facts" in capsys.readouterr().err


def test_duration_selection_is_not_an_instant_or_prior_period(tmp_path):
    inp, out = tmp_path / "source.json", tmp_path / "facts.json"
    _packet(inp)
    assert cli.main(_args(inp, out, "--period-start", "2026-07-01"), now=_NOW) == 0
    result = json.loads(out.read_text())
    assert result["selection"]["period_kind"] == "duration"
    assert [row["fact_id"] for row in result["reported_fragments"]] == ["duration"]
    assert result["reported_fragments"][0]["sign"] == "-"


def test_continued_non_numeric_fact_is_an_explicit_fragment(tmp_path):
    inp, out = tmp_path / "source.json", tmp_path / "facts.json"
    _packet(inp)
    assert cli.main(_args(inp, out, "--concept", "issuer:LoanNote"), now=_NOW) == 0
    note = json.loads(out.read_text())["reported_fragments"][-1]
    assert note["qname"] == "issuer:LoanNote"
    assert note["display_text"] == "Initial fragment"
    assert note["continued_at"] == "loan-note-tail"
    assert note["source_excerpt"] == {"kind": "block", "text": "Initial fragment"}


@pytest.mark.parametrize(
    "changes",
    [
        {"body_sha256": "a" * 64},
        {
            "source_url": "https://www.sec.gov/Archives/edgar/data/999/000012345626000001/example.htm"
        },
        {"received_at": "2027-01-01T00:00:00+00:00"},
    ],
)
def test_invalid_local_packet_never_outputs_fragments(tmp_path, changes):
    inp, out = tmp_path / "source.json", tmp_path / "facts.json"
    _packet(inp, **changes)
    assert cli.main(_args(inp, out), now=_NOW) == 2
    assert not out.exists()

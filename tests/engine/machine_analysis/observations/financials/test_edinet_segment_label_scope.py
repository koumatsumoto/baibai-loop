"""Resolve each XLink arc using its own labelLink and all matching endpoints."""

from unittest.mock import Mock

import pytest
from tests.helpers.edinet_research_sources import (
    FIXTURES,
    damaged_xbrl_member,
    facts_at_test_clock,
    source_zip,
)
from tests.jobs.acquisition.test_edinet_archive_native_acquisition import DAY, filing, setup

from baibai_engine.machine_analysis.observations.financials.edinet_facts.service import (
    extract_edinet_facts_command,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.store import (
    extraction_status,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.xbrl import (
    SourceFormatError,
)
from baibai_jobs.integration.edinet_list_native import materialize_lists


def _locator(member, endpoint):
    fragment = f"jpcrp030000-asr_E00197-000_{member}ReportableSegmentsMember"
    return (
        f'<link:loc xlink:type="locator" xlink:href="S100YR5P.xsd#{fragment}" '
        f'xlink:label="{endpoint}"/>'
    )


def _label(name, *, lang="ja", role="label"):
    return (
        f'<link:label xml:lang="{lang}" xlink:type="resource" xlink:label="n" '
        f'xlink:role="http://www.xbrl.org/2003/role/{role}">{name}</link:label>'
    )


def _link(source, *endpoints):
    return (
        '<link:labelLink xlink:type="extended" xlink:role="http://www.xbrl.org/2003/role/link">'
        + "".join(endpoints)
        + f'<link:labelArc xlink:type="arc" xlink:from="{source}" xlink:to="n" '
        + 'xlink:arcrole="http://www.xbrl.org/2003/arcrole/concept-label"/></link:labelLink>'
    )


def _with_labels(*links):
    # Keep the retained issuer's instance, schema, monetary facts and members.
    original = (FIXTURES / "S100YR5P_lab.xml").read_text()
    linkbase = (
        '<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" '
        'xmlns:xlink="http://www.w3.org/1999/xlink">' + "".join(links) + "</link:linkbase>"
    )
    return facts_at_test_clock(replace={original: linkbase})


def _current_profit_names(facts):
    return {
        row.value: row.segment_name
        for row in facts.segments
        if row.segment_kind == "segment"
        and row.period_end == "2026-04-30"
        and row.metric == "segment_profit"
    }


@pytest.mark.parametrize("reverse", [False, True])
def test_endpoint_reused_in_two_links_retains_independent_labels(reverse):
    links = [
        _link("s", _locator("Hotel", "s"), _label("ホテル事業")),
        _link("s", _locator("Housing", "s"), _label("住宅事業")),
    ]
    if reverse:
        links.reverse()
    actual = _with_labels(*links)
    assert _current_profit_names(actual) == {-373000000: "ホテル事業", 3331000000: "住宅事業"}
    assert actual == facts_at_test_clock()


@pytest.mark.parametrize("reverse", [False, True])
def test_arc_reaches_both_locators_with_same_endpoint_in_one_link(reverse):
    locators = [_locator(member, "s") for member in ("Hotel", "Housing")]
    if reverse:
        locators.reverse()
    actual = _with_labels(_link("s", *locators, _label("共通事業")))
    assert _current_profit_names(actual) == {-373000000: "共通事業", 3331000000: "共通事業"}


@pytest.mark.parametrize("reverse", [False, True])
def test_disagreeing_standard_japanese_labels_at_same_endpoint_fail_closed(reverse):
    resources = [_label("ホテル事業"), _label("別事業")]
    if reverse:
        resources.reverse()
    with pytest.raises(SourceFormatError, match=r"^member_label_conflict$"):
        _with_labels(_link("s", _locator("Hotel", "s"), *resources))


def test_identical_labels_at_same_endpoint_and_other_roles_are_not_conflicts():
    actual = _with_labels(
        _link("s", _locator("Housing", "s"), _label("住宅事業")),
        _link(
            "s",
            _locator("Hotel", "s"),
            _label("ホテル事業"),
            _label("Hotel", lang="en"),
            _label("ホテル事業"),
            _label("ホテル事業の詳細", role="verboseLabel"),
        ),
    )
    assert actual == facts_at_test_clock()


@pytest.mark.parametrize("deflate", [False, True])
def test_selected_damaged_label_records_failure_then_reads_independent_issuer(tmp_path, deflate):
    docs = [filing("S100BAD", ticker="18730"), filing("S100GOOD", ticker="54100")]
    _, _, _, fixed = setup(tmp_path, docs)
    path = tmp_path / "market.sqlite"
    materialize_lists(fixed, path)
    reader = Mock()
    bodies = {
        "S100BAD": damaged_xbrl_member(source_zip(), "_lab.xml", deflate=deflate),
        "S100GOOD": source_zip("S100YCUF"),
    }
    reader.read_xbrl_zip.side_effect = bodies.__getitem__
    assert (
        extract_edinet_facts_command(asof=DAY, sqlite_path=path, reader=reader, initialize=True)
        == 1
    )
    statuses = extraction_status(path)
    assert statuses["S100BAD"][0] == "failed"
    if deflate:
        assert statuses["S100BAD"][1] == "SourceFormatError: zip_invalid"
    else:
        assert "Bad CRC-32" in statuses["S100BAD"][1]
    assert statuses["S100GOOD"][0] == "ok"
    assert reader.read_xbrl_zip.call_count == 2

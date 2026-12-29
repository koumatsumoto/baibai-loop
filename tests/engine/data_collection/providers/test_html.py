"""Checks for the shared statistical-provider HTML tree."""

import pytest


def test_html_walk_and_text_preserve_native_order_and_skipped_regions():
    from baibai_engine.data_collection.providers.html import parse_html

    tree = parse_html(
        "lead<p>A<span>B</span><br>C</p><script>script</script><style>style</style>"
        "<nav><p>navigation</p></nav><aside>aside</aside><ul><li>D<div>E</div>F</li></ul>tail"
    )
    assert [node.tag for node in tree.walk()] == [
        "root",
        "p",
        "span",
        "br",
        "script",
        "style",
        "nav",
        "p",
        "aside",
        "ul",
        "li",
        "div",
    ]
    assert tree.text() == "leadAB\nC\nDE\nF\ntail"
    for node in tree.walk():
        if node.tag in {"script", "style", "nav", "aside"}:
            assert node.text() == ""


@pytest.mark.parametrize("depth", [1200, 2400])
def test_deep_html_walk_and_text_do_not_depend_on_python_recursion_depth(depth):
    from baibai_engine.data_collection.providers.html import parse_html

    tree = parse_html("<div>" * depth + "合成本文" + "</div>" * depth + "末尾")
    assert [node.tag for node in tree.walk()] == ["root", *(["div"] * depth)]
    assert tree.text() == "合成本文" + "\n" * depth + "末尾"


def test_trailing_character_reference_buffer_is_flushed():
    from baibai_engine.data_collection.providers.html import parse_html

    assert parse_html("Synthetic policy (Q&A)").text() == "Synthetic policy (Q&A)"

from __future__ import annotations

import pytest

from sta_fw.a11y import _page_address, summarise


def test_summary_names_rule_impact_and_count() -> None:
    violations = [
        {
            "id": "color-contrast",
            "impact": "serious",
            "help": "Text needs contrast",
            "nodes": [1, 2],
        },
        {"id": "label", "impact": "critical", "help": "Inputs need labels", "nodes": [1]},
    ]

    assert summarise(violations) == (
        "- color-contrast (serious): Text needs contrast [2 element(s)]\n"
        "- label (critical): Inputs need labels [1 element(s)]"
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://shop.example/reset?token=abc#step", "https://shop.example/reset"),
        ("https://shop.example/", "https://shop.example/"),
        ("about:blank", "about:"),
        ("data:text/html,<p>secret</p>", "data:"),
    ],
    ids=["query-and-fragment-dropped", "plain-url-kept", "about-page", "data-url-content-dropped"],
)
def test_page_address_drops_query_fragment_and_inline_content(url: str, expected: str) -> None:
    assert _page_address(url) == expected

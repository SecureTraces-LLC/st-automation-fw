"""The page facts script in a real browser, where layout and computed styles exist."""

from __future__ import annotations

import pytest
from playwright.sync_api import Browser

from sta_fw.blockers import PAGE_FACTS_SCRIPT

pytestmark = [pytest.mark.integration, pytest.mark.browser]


@pytest.mark.parametrize(
    ("style", "is_code_field"),
    [
        ("", True),
        ("visibility:hidden", False),
        ("display:none", False),
    ],
)
def test_a_code_field_counts_only_while_a_person_can_see_it(
    browser: Browser, style: str, is_code_field: bool
) -> None:
    page = browser.new_page()
    try:
        page.set_content(
            f'<label>Password <input type="password"></label>'
            f'<input autocomplete="one-time-code" style="{style}">'
        )
        facts = page.evaluate(PAGE_FACTS_SCRIPT)
    finally:
        page.close()

    assert facts["codeField"] is is_code_field

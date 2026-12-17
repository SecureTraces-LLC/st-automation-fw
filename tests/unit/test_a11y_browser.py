from __future__ import annotations

import pytest
from playwright.sync_api import Page

from sta_fw.a11y import assert_accessible, wcag_violations

pytestmark = pytest.mark.browser

BROKEN = """<!doctype html><html><head><title>t</title></head><body><main>
<input type="text"><img src="data:," >
</main></body></html>"""

FIXED = """<!doctype html><html lang="en"><head><title>t</title></head><body><main>
<label for="q">Search</label><input id="q" type="text"><img src="data:," alt="">
</main></body></html>"""


def test_finds_violations_on_a_broken_page(page: Page) -> None:
    page.set_content(BROKEN)

    found = {v["id"] for v in wcag_violations(page)}

    assert {"html-has-lang", "label", "image-alt"} <= found
    with pytest.raises(AssertionError, match="image-alt"):
        assert_accessible(page)


def test_passes_a_clean_page_and_honours_known_rules(page: Page) -> None:
    page.set_content(FIXED)
    assert_accessible(page)

    page.set_content(BROKEN)
    assert_accessible(page, known=["html-has-lang", "label", "image-alt"])

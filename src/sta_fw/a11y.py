"""WCAG 2.2 AA checks through axe-core."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import Page

# axe-core tags for every WCAG level-A and level-AA rule up to 2.2.
WCAG_22_AA = ("wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa")

_axe = Axe()


def wcag_violations(page: Page) -> list[dict[str, Any]]:
    options = {
        "runOnly": {"type": "tag", "values": list(WCAG_22_AA)},
        "resultTypes": ["violations"],
    }
    results = _axe.run(page, options=options)
    violations: list[dict[str, Any]] = results.response["violations"]
    return violations


def summarise(violations: Iterable[dict[str, Any]]) -> str:
    return "\n".join(
        f"- {v['id']} ({v.get('impact')}): {v['help']} [{len(v['nodes'])} element(s)]"
        for v in violations
    )


def assert_accessible(page: Page, known: Iterable[str] = ()) -> None:
    """Fails on any WCAG 2.2 AA violation except the rule ids in `known`.

    `known` is for a site we do not own: each id listed there is a finding to
    report to that site's owner, not something this framework accepts silently.
    """
    allowed = set(known)
    found = [v for v in wcag_violations(page) if v["id"] not in allowed]
    if found:
        raise AssertionError(
            f"WCAG 2.2 AA violations on {_page_address(page.url)}:\n{summarise(found)}"
        )


def _page_address(url: str) -> str:
    # Query strings and fragments can carry tokens (a reset link), so they stay out of reports.
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.netloc else f"{parts.scheme}:"

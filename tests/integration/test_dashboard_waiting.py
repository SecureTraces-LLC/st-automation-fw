from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from playwright.sync_api import Locator, Page, expect

from sta_fw.a11y import assert_accessible
from sta_fw.database import connect_readonly, database_path
from sta_fw.desktop import can_show_browser
from tests.browser_styles import assert_readable_text
from tests.integration.test_dashboard import _running_dashboard
from tests.sign_in_server import SIGN_IN_ACTIONS, run_sign_in_site

pytestmark = [
    pytest.mark.integration,
    pytest.mark.browser,
    # The cases wait for a person only with a visible browser, which needs a display.
    pytest.mark.skipif(not can_show_browser(), reason="no display to show a browser on"),
]

_LOAD_TIMEOUT_MS = 60_000
_RUN_TIMEOUT_MS = 120_000
# Each case's own limit; the test waits longer than this before answering, so a case that
# passes shows the limit stood still while it waited.
_CASE_LIMIT_S = 20


def _case(case_id: str, name: str, title: str) -> str:
    return (
        f'@pytest.mark.case_id("{case_id}")\n'
        f"@pytest.mark.timeout({_CASE_LIMIT_S})\n"
        f"def test_{name}(shop):\n"
        f'    """{title}"""\n'
        "    shop.sign_in()\n"
    )


@dataclass(frozen=True)
class _Dashboard:
    url: str
    work: Path


@pytest.fixture(scope="module")
def dashboard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Dashboard]:
    base = tmp_path_factory.mktemp("dashboard_waiting")
    project = base / "project"
    with run_sign_in_site("code") as site:
        files = {
            "pytest.ini": "[pytest]\naddopts = -p no:faker\n",
            "automation.yaml": (
                "name: Waiting Demo\ndefault_environment: qa\nparallel_limit: 2\n"
                "allure_report: false\n"
            ),
            "environments/qa.yaml": (
                f"production: false\napps:\n  shop:\n    ui_url: {site.base_url}\n"
                "    timeout_ms: 5000\n"
            ),
            "apps/shop/__init__.py": "",
            "apps/shop/actions.py": SIGN_IN_ACTIONS.format(within=30),
            "workflows/shop/home/test_home.py": "import pytest\n\n\n"
            + _case("SIGN-1", "goes_on", "Goes on after Continue")
            + "\n\n"
            + _case("SIGN-2", "fails", "Fails after Fail"),
            "suites/sign_in.yaml": (
                "name: Sign in\ninclude:\n  - case: SIGN-1\n  - case: SIGN-2\n"
            ),
        }
        for rel_path, content in files.items():
            target = project / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        work = base / "work"
        with _running_dashboard(project, base / "output", work, base / "server.log") as port:
            yield _Dashboard(url=f"http://127.0.0.1:{port}", work=work)


def _waiting_case(page: Page, case_id: str) -> Locator:
    return page.locator(".sta-waiting-case").filter(
        has=page.get_by_role("heading", name=re.compile(rf"\({case_id}\)"))
    )


def _run_results(work: Path, run_id: str) -> tuple[str, int, dict[str, tuple[str, str]]]:
    with contextlib.closing(connect_readonly(database_path(work))) as conn:
        run = conn.execute(
            "SELECT state, browser_visible FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        rows = conn.execute(
            "SELECT case_id, status, failure_message FROM results WHERE run_id = ?", (run_id,)
        ).fetchall()
    return (
        str(run["state"]),
        int(run["browser_visible"]),
        {str(r["case_id"]): (str(r["status"]), str(r["failure_message"] or "")) for r in rows},
    )


def test_notice_on_every_page_continues_one_case_and_fails_the_other(
    page: Page, dashboard: _Dashboard
) -> None:
    page.goto(f"{dashboard.url}/cases")
    expect(page.get_by_role("status")).to_contain_text("cases loaded", timeout=_LOAD_TIMEOUT_MS)
    page.get_by_role("button", name="Run suite Sign in").click()
    show = page.get_by_role("checkbox", name="Show the browser while cases run")
    expect(show).to_be_checked()
    page.get_by_role("button", name="Start run").click()
    expect(page).to_have_url(re.compile(r"/run/[^/]+$"), timeout=_LOAD_TIMEOUT_MS)
    run_id = page.url.rsplit("/", 1)[-1]

    notice = page.locator("section.sta-waiting")
    expect(notice.get_by_role("heading", name="Waiting for you")).to_be_visible(
        timeout=_RUN_TIMEOUT_MS
    )
    expect(notice.get_by_role("button", name="Fail this case")).to_have_count(
        2, timeout=_RUN_TIMEOUT_MS
    )
    waiting_since = time.monotonic()
    expect(notice.get_by_role("alert")).to_have_text(
        "2 cases need you to finish a step in the browser."
    )
    first = _waiting_case(page, "SIGN-1")
    expect(first.get_by_text("A one-time code is needed", exact=False)).to_be_visible()
    expect(first.get_by_text("App: shop")).to_be_visible()
    expect(
        first.get_by_role("img", name="The page as it was when the case stopped")
    ).to_be_visible()
    expect(page).to_have_title(re.compile(r"^Waiting for you - Run "))
    assert_readable_text(page)
    assert_accessible(page)

    # Every page shows it, not only Run.
    page.goto(f"{dashboard.url}/history")
    expect(page.get_by_role("heading", name="Waiting for you")).to_be_visible(
        timeout=_LOAD_TIMEOUT_MS
    )
    expect(page).to_have_title(re.compile(r"^Waiting for you - "))
    assert_accessible(page)

    # Past each case's own limit: they pass or fail by the answers, never by timing out.
    page.wait_for_timeout(max(0.0, _CASE_LIMIT_S + 3 - (time.monotonic() - waiting_since)) * 1000)
    _waiting_case(page, "SIGN-1").get_by_role("button", name="Continue").click()
    _waiting_case(page, "SIGN-2").get_by_role("button", name="Fail this case").click()

    expect(page.get_by_role("heading", name="Waiting for you")).to_be_hidden(
        timeout=_RUN_TIMEOUT_MS
    )
    expect(page).not_to_have_title(re.compile(r"^Waiting for you"))
    page.goto(f"{dashboard.url}/run/{run_id}")
    expect(page.get_by_role("status")).to_contain_text("The run failed.", timeout=_RUN_TIMEOUT_MS)

    state, visible, results = _run_results(dashboard.work, run_id)
    assert state == "failed"
    assert visible == 1
    assert results["SIGN-1"] == ("passed", "")
    status, message = results["SIGN-2"]
    assert status == "failed"
    assert "Failed by a person while it waited: A one-time code is needed" in message
    assert not list((dashboard.work / "runs").rglob("waiting/*.json"))

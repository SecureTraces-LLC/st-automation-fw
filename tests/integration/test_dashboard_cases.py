from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from sta_fw.a11y import assert_accessible
from sta_fw.backup import BACKUPS_DIRNAME, save_run_backup
from sta_fw.browser_modes import MY_BROWSER_ONE_AT_A_TIME
from sta_fw.database import connect_readonly, database_path, ensure_database
from sta_fw.folders import Folders, safe_folder_name
from sta_fw.masking import Masker
from sta_fw.publish import COMPLETE_FILENAME
from sta_fw.recorder import RunMetadata, RunRecorder
from sta_fw.runlock import RunLock
from sta_fw.runs import current_machine, run_files_dir, run_month
from tests.browser_styles import assert_readable_text
from tests.integration.test_dashboard import _dashboard_process, _running_dashboard

pytestmark = [pytest.mark.integration, pytest.mark.browser]

_LOAD_TIMEOUT_MS = 60_000
_RUN_TIMEOUT_MS = 120_000
_MISSING_SECRET = "CASES_DEMO_TOKEN"
_SMALL = "Cart size (ORD-2), version small"
_SCREENSHOTS_NOTE = "Screenshots of failures are shared in the output folder."

_FILES = {
    "pytest.ini": "[pytest]\n",
    "automation.yaml": (
        "name: Cases Demo\ndefault_environment: qa\nparallel_limit: 2\nallure_report: false\n"
    ),
    "apps/shop/actions.py": "from sta_fw import App\n\n\nclass Shop(App):\n    pass\n",
    "environments/qa.yaml": "apps:\n  shop:\n    api_url: http://127.0.0.1:9\n",
    "environments/prod.yaml": (
        "production: true\napps:\n  shop:\n    api_url: http://127.0.0.1:9\n"
    ),
    "environments/staging.yaml": (
        f"apps:\n  shop:\n    api_url: http://127.0.0.1:9\n    secrets: [{_MISSING_SECRET}]\n"
    ),
    "workflows/sales/__init__.py": '"""Sales"""\n',
    "workflows/sales/orders/__init__.py": '"""Orders"""\n',
    "workflows/sales/orders/test_checkout.py": (
        '"""Checkout"""\n\n'
        "import pytest\n\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "@pytest.mark.smoke\n"
        "@pytest.mark.p1\n"
        '@pytest.mark.ref(jira="PROJ-1")\n'
        "def test_pay_by_card(shop):\n"
        '    """Pay by card"""\n'
        '    assert shop.name == "shop"\n\n\n'
        '@pytest.mark.case_id("ORD-2")\n'
        "@pytest.mark.smoke\n"
        '@pytest.mark.serial("cart")\n'
        '@pytest.mark.parametrize("size", ["small", "large"])\n'
        "def test_cart_size(size):\n"
        '    """Cart size"""\n'
        "    assert size\n\n\n"
        '@pytest.mark.case_id("ORD-3")\n'
        "@pytest.mark.p1\n"
        '@pytest.mark.serial("cart")\n'
        "def test_empty_cart():\n"
        '    """Empty cart"""\n'
        "    assert True\n"
    ),
    "workflows/sales/orders/test_stock.py": (
        '"""Stock"""\n\n'
        "from pathlib import Path\n\n"
        "import pytest\n\n"
        "from sta_fw import eventually, step\n\n\n"
        '@pytest.mark.case_id("ORD-9")\n'
        "@pytest.mark.p3\n"
        "def test_waits_for_stock():\n"
        '    """Waits for stock"""\n'
        '    flag = Path(__file__).with_name("never-created.flag")\n'
        '    with step("Wait for stock"):\n'
        '        eventually(flag.exists, within="10m", every="1s")\n'
    ),
    "workflows/billing/__init__.py": '"""Billing"""\n',
    "workflows/billing/invoices/__init__.py": '"""Invoices"""\n',
    "workflows/billing/invoices/test_send.py": (
        '"""Send invoice"""\n\n'
        "import pytest\n\n\n"
        '@pytest.mark.case_id("INV-1")\n'
        "@pytest.mark.read_only\n"
        "@pytest.mark.smoke\n"
        "def test_view_invoice():\n"
        '    """View invoice"""\n'
        "    assert True\n\n\n"
        '@pytest.mark.case_id("INV-2")\n'
        "@pytest.mark.regression\n"
        "@pytest.mark.p1\n"
        "def test_send_invoice():\n"
        '    """Send invoice"""\n'
        "    assert True\n"
    ),
    "suites/smoke.yaml": "name: Smoke\ninclude:\n  - tag: smoke\n",
    "suites/broken.yaml": "name: Broken\ninclude:\n  - billing\n  - case: ZZZ-404\n",
}


@dataclass(frozen=True)
class _Dashboard:
    url: str
    work: Path


@pytest.fixture(scope="module")
def dashboard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Dashboard]:
    base = tmp_path_factory.mktemp("dashboard_cases")
    project = base / "project"
    for rel_path, content in _FILES.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    work = base / "work"
    with _running_dashboard(
        project,
        base / "output",
        work,
        base / "server.log",
        extra_env={_MISSING_SECRET: ""},
    ) as port:
        try:
            yield _Dashboard(url=f"http://127.0.0.1:{port}", work=work)
        finally:
            # Ends a waiting case a failed test left running, so no run outlives the module.
            (project / "workflows/sales/orders/never-created.flag").touch()


def _open_cases(page: Page, dashboard: _Dashboard) -> None:
    page.goto(f"{dashboard.url}/cases")
    expect(page.get_by_role("status")).to_contain_text("cases loaded", timeout=_LOAD_TIMEOUT_MS)
    expect(page.get_by_role("heading", level=1, name="Cases Demo")).to_be_visible()


def _open_suite_summary(page: Page, suite: str) -> None:
    page.get_by_role("button", name=f"Run suite {suite}").click()
    expect(page.get_by_role("heading", name="Review run")).to_be_visible()


def _results(work: Path, run_id: str) -> tuple[str, dict[tuple[str, str], str]]:
    with contextlib.closing(connect_readonly(database_path(work))) as conn:
        state = str(
            conn.execute("SELECT state FROM runs WHERE run_id = ?", (run_id,)).fetchone()[0]
        )
        rows = conn.execute(
            "SELECT case_id, variant_id, status FROM results WHERE run_id = ?", (run_id,)
        ).fetchall()
    return state, {(str(r["case_id"]), str(r["variant_id"])): str(r["status"]) for r in rows}


def _run_id_from_url(page: Page) -> str:
    match = re.search(r"/run/([^/?#]+)$", page.url)
    assert match is not None, page.url
    return match.group(1)


def _focused_name(page: Page) -> str:
    return str(
        page.evaluate(
            """() => {
                const e = document.activeElement;
                return e ? (e.getAttribute('aria-label') || e.textContent || '').trim() : '';
            }"""
        )
    )


def _tab_to(page: Page, name: str, *, key: str = "Tab", limit: int = 80) -> None:
    for _ in range(limit):
        page.keyboard.press(key)
        if _focused_name(page) == name:
            return
    raise AssertionError(f"Keyboard focus never reached {name!r}")


def test_cases_page_tree_is_accessible_idle_and_filtered_by_two_tags(
    page: Page, dashboard: _Dashboard
) -> None:
    _open_cases(page, dashboard)

    expect(page.get_by_role("heading", level=2, name="Cases")).to_be_visible()
    expect(page.get_by_role("status")).to_have_text("7 cases loaded")
    expect(page.get_by_text("Ready to start.")).to_have_count(0)
    expect(page).to_have_title("Cases - Cases Demo")
    expect(
        page.get_by_text("Choose cases or a suite, check the summary, then start the run.")
    ).to_be_visible()
    assert_readable_text(page)
    expect(page.get_by_role("checkbox", name="Select area Sales")).to_be_visible()
    expect(page.get_by_role("checkbox", name="Select area Billing")).to_be_visible()
    expect(page.get_by_role("checkbox", name=_SMALL, exact=True)).to_be_visible()
    expect(page.get_by_role("checkbox", name="Empty cart (ORD-3)")).to_be_visible()
    assert_accessible(page)

    page.set_viewport_size({"width": 320, "height": 800})
    assert page.evaluate("document.documentElement.scrollWidth") <= 320
    assert_accessible(page)

    page.get_by_role("checkbox", name="smoke", exact=True).click()
    page.get_by_role("checkbox", name="p1", exact=True).click()

    expect(page.get_by_role("status")).to_contain_text("1 case shown after filtering.")
    expect(page.get_by_role("checkbox", name="Pay by card (ORD-1)")).to_be_visible()
    for hidden in ("Empty cart (ORD-3)", "Send invoice (INV-2)", "View invoice (INV-1)"):
        expect(page.get_by_role("checkbox", name=hidden)).to_have_count(0)
    expect(page.get_by_role("checkbox", name="Select area Billing")).to_have_count(0)
    assert_accessible(page)


def test_reference_and_app_filters_use_native_selects(page: Page, dashboard: _Dashboard) -> None:
    _open_cases(page, dashboard)

    page.get_by_label("Reference type").select_option("jira")
    page.get_by_label("Reference", exact=True).select_option("PROJ-1")

    expect(page.get_by_role("status")).to_contain_text("1 case shown after filtering.")
    expect(page.get_by_role("checkbox", name="Pay by card (ORD-1)")).to_be_visible()

    page.get_by_label("Reference type").select_option("")
    expect(page.get_by_role("status")).to_contain_text("7 cases shown after filtering.")
    page.get_by_label("App").select_option("shop")

    expect(page.get_by_role("status")).to_contain_text("1 case shown after filtering.")
    expect(page.get_by_role("checkbox", name="Empty cart (ORD-3)")).to_have_count(0)


def test_ticking_a_level_ticks_its_cases_and_shows_mixed_parents(
    page: Page, dashboard: _Dashboard
) -> None:
    _open_cases(page, dashboard)

    page.get_by_role("checkbox", name=_SMALL, exact=True).click()

    expect(page.get_by_role("checkbox", name=_SMALL, exact=True)).to_have_attribute(
        "aria-checked", "true"
    )
    expect(page.get_by_role("checkbox", name="Select case Cart size (ORD-2)")).to_have_attribute(
        "aria-checked", "mixed"
    )
    expect(page.get_by_role("checkbox", name="Select area Sales")).to_have_attribute(
        "aria-checked", "mixed"
    )
    expect(page.get_by_text("1 case selected")).to_be_visible()

    page.get_by_role("checkbox", name="Select area Sales").click()

    expect(page.get_by_role("checkbox", name="Select area Sales")).to_have_attribute(
        "aria-checked", "true"
    )
    expect(page.get_by_role("checkbox", name="Empty cart (ORD-3)")).to_have_attribute(
        "aria-checked", "true"
    )
    expect(page.get_by_text("5 cases selected")).to_be_visible()


def test_suite_entry_matching_nothing_is_shown_on_the_suite(
    page: Page, dashboard: _Dashboard
) -> None:
    _open_cases(page, dashboard)

    page.get_by_role("button", name="Run suite Broken").click()

    broken = page.get_by_role("group", name="Broken", exact=True)
    expect(
        broken.get_by_text("Suite 'Broken' has entries matching no cases: case: ZZZ-404")
    ).to_be_visible()
    expect(page.get_by_role("heading", name="Review run")).to_have_count(0)


def test_production_environment_blocks_start_and_lists_the_cases(
    page: Page, dashboard: _Dashboard
) -> None:
    _open_cases(page, dashboard)
    _open_suite_summary(page, "Smoke")
    expect(page.get_by_text("Cases: 4")).to_be_visible()
    expect(page.get_by_text("These groups run one case at a time: cart")).to_be_visible()
    expect(page.get_by_role("region", name="Review run").get_by_role("status")).to_have_text(
        "Ready to start."
    )
    expect(page.get_by_role("status").first).to_have_text("7 cases loaded")
    assert_readable_text(page)
    expect(page.get_by_text("Browser recordings stay on this computer.")).to_be_visible()
    expect(page.get_by_text(_SCREENSHOTS_NOTE)).to_be_visible()
    expect(page.get_by_role("button", name="Start run")).to_be_enabled()

    page.get_by_label("Environment").select_option("prod")

    expect(
        page.get_by_text(
            "prod is a production environment. Choose another environment or remove "
            "these cases that lack the read_only tag: ORD-1, ORD-2."
        )
    ).to_be_visible()
    expect(page.get_by_role("button", name="Start run")).to_be_disabled()
    assert_accessible(page)


def test_missing_secret_name_blocks_start(page: Page, dashboard: _Dashboard) -> None:
    _open_cases(page, dashboard)
    _open_suite_summary(page, "Smoke")

    page.get_by_label("Environment").select_option("staging")

    expect(
        page.get_by_text(
            f"Set the missing values for staging in .env or the environment: {_MISSING_SECRET}."
        )
    ).to_be_visible()
    expect(page.get_by_role("button", name="Start run")).to_be_disabled()


def test_run_started_from_the_page_ends_with_the_right_results(
    page: Page, dashboard: _Dashboard
) -> None:
    _open_cases(page, dashboard)
    _open_suite_summary(page, "Smoke")

    page.get_by_role("button", name="Start run").click()

    # Collecting again takes seconds, so the pending start is visible before the page moves on.
    for name in ("Cancel", "Refresh cases", "Run selected", "Run suite Smoke"):
        expect(page.get_by_role("button", name=name)).to_be_disabled()
    expect(page).to_have_url(re.compile(r"/run/[^/]+$"), timeout=_LOAD_TIMEOUT_MS)
    run_id = _run_id_from_url(page)
    status = page.get_by_role("status")
    expect(status).to_contain_text("The run passed.", timeout=_RUN_TIMEOUT_MS)
    expect(page.get_by_text("Cases: 4 passed")).to_be_visible()
    expect(page).to_have_title(f"Run {run_id} - Cases Demo")
    expect(
        page.get_by_text("Watch a run as it happens. Check which cases finished and how they did.")
    ).to_be_visible()
    expect(page.locator("time[datetime]")).to_have_count(1)
    # The status is read from the history as soon as pytest records the end; Stop goes once the
    # process tree has exited and the run is finalised, which takes longer on a loaded machine.
    expect(page.get_by_role("button", name="Stop")).to_be_hidden(timeout=_RUN_TIMEOUT_MS)
    assert_readable_text(page)
    assert_accessible(page)

    state, results = _results(dashboard.work, run_id)
    assert state == "passed"
    assert results == {
        ("ORD-1", ""): "passed",
        ("ORD-2", "small"): "passed",
        ("ORD-2", "large"): "passed",
        ("INV-1", ""): "passed",
    }


def test_keyboard_alone_ticks_a_case_starts_the_run_and_stops_it(
    page: Page, dashboard: _Dashboard
) -> None:
    _open_cases(page, dashboard)

    _tab_to(page, "Waits for stock (ORD-9)")
    page.keyboard.press("Space")
    expect(page.get_by_text("1 case selected")).to_be_visible()
    _tab_to(page, "Run selected", key="Shift+Tab")
    page.keyboard.press("Enter")
    expect(page.get_by_role("heading", name="Review run")).to_be_focused()
    _tab_to(page, "Cancel")
    page.keyboard.press("Enter")
    expect(page.get_by_role("button", name="Run selected")).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.get_by_role("heading", name="Review run")).to_be_focused()
    _tab_to(page, "Start run")
    page.keyboard.press("Enter")

    expect(page).to_have_url(re.compile(r"/run/[^/]+$"), timeout=_LOAD_TIMEOUT_MS)
    run_id = _run_id_from_url(page)
    status = page.get_by_role("status")
    expect(status).to_contain_text("The run is running.", timeout=_LOAD_TIMEOUT_MS)
    expect(page.get_by_text("Wait for stock", exact=True)).to_be_visible(timeout=_RUN_TIMEOUT_MS)
    expect(page.get_by_text("Cases: 1 running")).to_be_visible()
    step_row = page.get_by_role("row").filter(has_text="Wait for stock")
    step_row.evaluate("(row) => row.dataset.original = 'true'")
    elapsed = page.get_by_text(re.compile("^Run time:"))
    first_elapsed = elapsed.inner_text()
    expect(elapsed).not_to_have_text(first_elapsed)
    expect(step_row).to_have_attribute("data-original", "true")
    assert_accessible(page)

    other = page.context.new_page()
    _open_cases(other, dashboard)
    other.get_by_role("checkbox", name="Send invoice (INV-2)").click()
    other.get_by_role("button", name="Run selected").click()
    other.get_by_role("button", name="Start run").click()
    expect(
        other.get_by_text(f"A run is already in progress in this work folder: {run_id}")
    ).to_be_visible(timeout=_LOAD_TIMEOUT_MS)
    expect(other.get_by_role("link", name=f"Open run {run_id}")).to_have_attribute(
        "href", f"/run/{run_id}"
    )
    other.close()

    page.reload()
    expect(status).to_contain_text("The run is running.", timeout=_LOAD_TIMEOUT_MS)
    _tab_to(page, "Stop")
    page.keyboard.press("Enter")

    expect(status).to_contain_text("The run was stopped.", timeout=_RUN_TIMEOUT_MS)
    expect(page.get_by_role("button", name="Stop")).to_be_hidden()
    expect(page.get_by_role("heading", name="Run", exact=True)).to_be_focused()
    assert_accessible(page)
    state, results = _results(dashboard.work, run_id)
    assert state == "stopped"
    assert results == {("ORD-9", ""): "stopped"}

    page.goto(f"{dashboard.url}/run")
    expect(page.get_by_role("status")).to_have_text(
        "No run is in progress. Go to Cases to start one."
    )
    expect(page.get_by_role("link", name="Go to Cases")).to_be_visible()


def test_a_changed_selection_closes_the_summary_so_only_what_it_shows_starts(
    page: Page, dashboard: _Dashboard
) -> None:
    _open_cases(page, dashboard)
    page.get_by_role("checkbox", name="Empty cart (ORD-3)").click()
    page.get_by_role("button", name="Run selected").click()
    expect(page.get_by_role("heading", name="Review run")).to_be_visible()

    page.get_by_role("checkbox", name="Empty cart (ORD-3)").click()

    expect(page.get_by_role("heading", name="Review run")).to_have_count(0)
    expect(page.get_by_role("status")).to_have_text(
        "Run summary closed because the selection changed."
    )
    expect(page.get_by_role("button", name="Start run")).to_have_count(0)

    page.get_by_role("checkbox", name="Send invoice (INV-2)").click()
    page.get_by_role("button", name="Run selected").click()
    page.get_by_role("button", name="Start run").click()

    expect(page).to_have_url(re.compile(r"/run/[^/]+$"), timeout=_LOAD_TIMEOUT_MS)
    run_id = _run_id_from_url(page)
    expect(page.get_by_role("status")).to_contain_text("The run passed.", timeout=_RUN_TIMEOUT_MS)
    assert _results(dashboard.work, run_id) == ("passed", {("INV-2", ""): "passed"})


def test_review_run_shows_the_browser_by_default_and_a_run_can_hide_it(
    page: Page, dashboard: _Dashboard
) -> None:
    _open_cases(page, dashboard)
    page.get_by_role("checkbox", name="Send invoice (INV-2)").click()
    page.get_by_role("button", name="Run selected").click()
    show = page.get_by_role("checkbox", name="Show the browser while cases run")
    expect(show).to_be_checked()
    expect(page.get_by_text("The browser shows while cases run.", exact=False)).to_be_visible()
    retry = page.get_by_role(
        "checkbox", name="If tests fail, run them once more to see if they fail again"
    )
    expect(retry).not_to_be_checked()
    expect(
        page.get_by_text("Tests that create orders or other records will create them again.")
    ).to_be_visible()
    assert_accessible(page)

    show.click()

    expect(show).not_to_be_checked()
    expect(
        page.get_by_text("The browser stays hidden. A sign-in that needs a person fails at once.")
    ).to_be_visible()
    assert_accessible(page)
    page.get_by_role("button", name="Start run").click()
    expect(page).to_have_url(re.compile(r"/run/[^/]+$"), timeout=_LOAD_TIMEOUT_MS)
    run_id = _run_id_from_url(page)
    expect(page.get_by_role("status")).to_contain_text("The run passed.", timeout=_RUN_TIMEOUT_MS)
    with contextlib.closing(connect_readonly(database_path(dashboard.work))) as conn:
        row = conn.execute(
            "SELECT browser_visible FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
    assert row["browser_visible"] == 0


def test_select_all_shown_replaces_the_selection_with_the_shown_cases(
    page: Page, dashboard: _Dashboard
) -> None:
    _open_cases(page, dashboard)
    page.get_by_role("checkbox", name="Empty cart (ORD-3)").click()
    expect(page.get_by_text("1 case selected")).to_be_visible()

    page.get_by_role("checkbox", name="smoke", exact=True).click()
    expect(page.get_by_role("status")).to_contain_text("4 cases shown after filtering.")
    page.get_by_role("button", name="Select all shown").click()

    expect(page.get_by_text("4 cases selected")).to_be_visible()
    page.get_by_role("checkbox", name="smoke", exact=True).click()
    expect(page.get_by_role("status")).to_contain_text("7 cases shown after filtering.")
    expect(page.get_by_role("checkbox", name="Empty cart (ORD-3)")).to_have_attribute(
        "aria-checked", "false"
    )
    expect(page.get_by_role("checkbox", name="View invoice (INV-1)")).to_have_attribute(
        "aria-checked", "true"
    )


_LOST_OUTPUT_FILES = {
    "pytest.ini": "[pytest]\n",
    # pytest's controller ends once the case has run, before it records the run's end, so the
    # dashboard's runner finalises it.
    "conftest.py": (
        "import os\nimport sys\n\n\n"
        "def pytest_runtest_logreport(report):\n"
        '    if report.when == "call" and "PYTEST_XDIST_WORKER" not in os.environ:\n'
        "        sys.stdout.flush()\n"
        "        os._exit(2)\n"
    ),
    "automation.yaml": (
        "name: Lost Output\ndefault_environment: qa\nparallel_limit: 1\nallure_report: false\n"
    ),
    "apps/shop/actions.py": "from sta_fw import App\n\n\nclass Shop(App):\n    pass\n",
    "environments/qa.yaml": "apps:\n  shop:\n    api_url: http://127.0.0.1:9\n",
    "workflows/sales/__init__.py": '"""Sales"""\n',
    "workflows/sales/orders/__init__.py": '"""Orders"""\n',
    "workflows/sales/orders/test_lost.py": (
        '"""Lost output"""\n\n'
        "import os\nimport shutil\nfrom pathlib import Path\n\n"
        "import pytest\n\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_output_folder_goes_away():\n"
        '    """Output folder goes away"""\n'
        '    output = Path(os.environ["STA_FW_OUTPUT_FOLDER"])\n'
        "    shutil.rmtree(output, ignore_errors=True)\n"
        '    output.write_text("", encoding="utf-8")\n'
    ),
}


def test_run_page_shows_a_failed_backup_once_the_run_has_ended(page: Page, tmp_path: Path) -> None:
    project = tmp_path / "project"
    for rel_path, content in _LOST_OUTPUT_FILES.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    output = tmp_path / "output"
    output.mkdir()
    with _running_dashboard(project, output, tmp_path / "work", tmp_path / "server.log") as port:
        page.goto(f"http://127.0.0.1:{port}/cases")
        expect(page.get_by_role("status")).to_have_text("1 case loaded", timeout=_LOAD_TIMEOUT_MS)
        page.get_by_role("checkbox", name="Output folder goes away (ORD-1)").click()
        page.get_by_role("button", name="Run selected").click()
        page.get_by_role("button", name="Start run").click()
        expect(page).to_have_url(re.compile(r"/run/[^/]+$"), timeout=_LOAD_TIMEOUT_MS)
        status = page.get_by_role("status")
        expect(status).to_contain_text("Backup failed: ", timeout=_RUN_TIMEOUT_MS)
        expect(status).to_contain_text("The run ended with an error. 1 of 1 case finished")
        expect(page.get_by_role("button", name="Stop")).to_be_hidden()
        assert str(Path.home()) not in status.inner_text()
        assert_accessible(page)


def _ended_run_with_failed_backup(project_name: str, output: Path, work: Path) -> tuple[str, str]:
    """A run another process recorded and finalised, whose backup the output folder blocked."""
    run_id = "20261217T090000Z_OTHER_bkup01"
    db_path = database_path(work)
    ensure_database(db_path, project_name=project_name)
    recorder = RunRecorder(db_path, run_id, run_files_dir(work, run_id), Masker([]))
    recorder.create_run(
        RunMetadata(
            run_id=run_id,
            machine="OTHER",
            user_name="tester",
            environment="qa",
            selection="1 case",
            parallel_limit=1,
            git_commit=None,
            git_dirty=None,
            browser="chromium",
            framework_version="0",
        )
    )
    recorder.finish_run(0)
    project_output = output / safe_folder_name(project_name)
    project_output.write_text("blocker", encoding="utf-8")
    note = save_run_backup(
        db_path,
        run_id,
        Folders(output, project_output, work, project_name),
        output.parent / "project",
    )
    assert note is not None
    assert note.startswith("Backup failed: ")
    project_output.unlink()
    return run_id, note


def test_run_page_shows_the_backup_note_of_a_run_this_dashboard_did_not_start(
    page: Page, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    for rel_path, content in _LOST_OUTPUT_FILES.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    output = tmp_path / "output"
    output.mkdir()
    work = tmp_path / "work"
    run_id, note = _ended_run_with_failed_backup("Lost Output", output, work)
    with _running_dashboard(project, output, work, tmp_path / "server.log") as port:
        page.goto(f"http://127.0.0.1:{port}/run/{run_id}")

        status = page.get_by_role("status")
        expect(status).to_contain_text("The run ended with an error.", timeout=_LOAD_TIMEOUT_MS)
        expect(status).to_contain_text(note)
        expect(page.get_by_role("button", name="Stop")).to_be_hidden()
        assert str(Path.home()) not in status.inner_text()
        assert str(tmp_path) not in status.inner_text()
        assert_accessible(page)


def _write_lost_output_project(project: Path) -> None:
    for rel_path, content in _LOST_OUTPUT_FILES.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _record_running_run(work: Path, run_id: str, project_name: str = "Lost Output") -> None:
    """A run another process (`sta-fw run`, another dashboard) recorded and has not ended."""
    db_path = database_path(work)
    ensure_database(db_path, project_name=project_name)
    RunRecorder(db_path, run_id, run_files_dir(work, run_id), Masker([])).create_run(
        RunMetadata(
            run_id=run_id,
            machine=current_machine(),
            user_name="tester",
            environment="qa",
            selection="1 case",
            parallel_limit=1,
            git_commit=None,
            git_dirty=None,
            browser="chromium",
            framework_version="0",
        )
    )


def test_run_page_states_without_a_run_and_a_run_another_process_started(
    page: Page, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    _write_lost_output_project(project)
    work = tmp_path / "work"
    with _running_dashboard(project, tmp_path / "output", work, tmp_path / "server.log") as port:
        for path, text in (
            ("/run", "No run is in progress. Go to Cases to start one."),
            ("/run/not-a-run-id", "This run link is invalid. Go to Cases to start a run."),
        ):
            page.goto(f"http://127.0.0.1:{port}{path}")
            expect(page.get_by_role("status")).to_have_text(text, timeout=_LOAD_TIMEOUT_MS)
            _tab_to(page, "Go to Cases")
            expect(page).to_have_title("Run - Lost Output")
            assert_accessible(page)

        # Recorded after the dashboard started, so its start-up recovery did not close it.
        run_id = "20261217T100000Z_ELSEWHERE_cli001"
        _record_running_run(work, run_id)
        page.goto(f"http://127.0.0.1:{port}/run")
        expect(page.get_by_role("status")).to_have_text(
            "No run is in progress. Go to Cases to start one.", timeout=_LOAD_TIMEOUT_MS
        )

        with RunLock(run_files_dir(work, run_id), run_id, base=work):
            page.reload()
            expect(page.get_by_role("heading", level=1, name="Lost Output")).to_be_visible()
            expect(page.get_by_role("status")).to_contain_text(
                "The run is running.", timeout=_LOAD_TIMEOUT_MS
            )
            expect(page.get_by_text(f"Run ID: {run_id}")).to_be_visible()
            expect(page.get_by_role("button", name="Stop")).to_be_hidden()
            assert_accessible(page)

        expect(page.get_by_role("status")).to_have_text(
            "This run's process has ended. "
            "It will be closed as interrupted the next time a run starts."
        )
        assert_accessible(page)


def test_run_tab_title_masks_the_run_id_from_the_first_response(page: Page, tmp_path: Path) -> None:
    project = tmp_path / "project"
    _write_lost_output_project(project)
    (project / "environments/qa.yaml").write_text(
        f"apps:\n  shop:\n    secrets: [{_MISSING_SECRET}]\n", encoding="utf-8"
    )
    marker = "synthetic-mask-probe"
    run_id = f"20261217T100000Z_{marker}_cli001"
    with _running_dashboard(
        project,
        tmp_path / "output",
        tmp_path / "work",
        tmp_path / "server.log",
        extra_env={_MISSING_SECRET: marker},
    ) as port:
        response = page.goto(f"http://127.0.0.1:{port}/run/{run_id}")
        assert response is not None
        assert response.ok
        assert "<title>Run - Lost Output</title>" in response.text()
        expect(page).to_have_title("Run 20261217T100000Z_****_cli001 - Lost Output")
        expect(page.get_by_text("Run ID: 20261217T100000Z_****_cli001")).to_be_visible()


def test_run_page_says_when_the_local_run_history_cannot_be_read(
    page: Page, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    _write_lost_output_project(project)
    work = tmp_path / "work"
    work.mkdir()
    database_path(work).write_bytes(b"this is not a SQLite database" * 64)
    with _running_dashboard(project, tmp_path / "output", work, tmp_path / "server.log") as port:
        for path in ("/run", "/run/20261217T100000Z_HOST_aaaaaa"):
            page.goto(f"http://127.0.0.1:{port}{path}")
            expect(page.get_by_role("status")).to_have_text(
                "Could not read the run history on this computer. Check Setup and try again.",
                timeout=_LOAD_TIMEOUT_MS,
            )
            expect(page.get_by_role("button", name="Stop")).to_be_hidden()
            assert_accessible(page)


_CLOSE_SIGNALS = ["CTRL_BREAK_EVENT"] if sys.platform == "win32" else ["SIGTERM", "SIGHUP"]


def _states(db_path: Path) -> dict[str, tuple[str, str]]:
    with contextlib.closing(connect_readonly(db_path)) as conn:
        rows = conn.execute("SELECT run_id, state, publish_state FROM runs").fetchall()
    return {str(row["run_id"]): (str(row["state"]), str(row["publish_state"])) for row in rows}


@pytest.mark.parametrize("signal_name", _CLOSE_SIGNALS)
def test_closing_the_dashboard_stops_its_run_publishes_it_and_backs_it_up(
    page: Page, tmp_path: Path, signal_name: str
) -> None:
    project = tmp_path / "project"
    for rel_path, content in _FILES.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    output = tmp_path / "output"
    work = tmp_path / "work"
    log_path = tmp_path / "server.log"
    elsewhere = "20261217T100000Z_ELSEWHERE_cli002"
    with _dashboard_process(project, output, work, log_path, extra_env={_MISSING_SECRET: ""}) as (
        proc,
        port,
    ):
        page.goto(f"http://127.0.0.1:{port}/cases")
        expect(page.get_by_role("status")).to_contain_text("cases loaded", timeout=_LOAD_TIMEOUT_MS)
        page.get_by_role("checkbox", name="Waits for stock (ORD-9)").click()
        page.get_by_role("button", name="Run selected").click()
        page.get_by_role("button", name="Start run").click()
        expect(page).to_have_url(re.compile(r"/run/[^/]+$"), timeout=_LOAD_TIMEOUT_MS)
        run_id = _run_id_from_url(page)
        expect(page.get_by_role("status")).to_contain_text(
            "The run is running.", timeout=_LOAD_TIMEOUT_MS
        )
        # The case is under way, waiting in its step, when the dashboard closes.
        expect(page.get_by_role("cell", name="Wait for stock")).to_be_visible(
            timeout=_RUN_TIMEOUT_MS
        )
        _record_running_run(work, elsewhere, "Cases Demo")
        page.goto("about:blank")

        os.kill(proc.pid, getattr(signal, signal_name))
        proc.wait(timeout=240)

    log = log_path.read_text(encoding="utf-8", errors="replace")
    assert f"Stopped run {run_id} because the dashboard is closing" in log, log
    assert _results(work, run_id) == ("stopped", {("ORD-9", ""): "stopped"})
    assert _states(database_path(work))[run_id] == ("stopped", "published")
    published = output / safe_folder_name("Cases Demo") / "runs" / run_month(run_id) / run_id
    assert (published / COMPLETE_FILENAME).is_file()
    backups = list((output / safe_folder_name("Cases Demo") / BACKUPS_DIRNAME).glob("*.sqlite"))
    assert len(backups) == 1
    # A backup is never opened as a database in the shared folder.
    copy = tmp_path / "backup-copy.sqlite"
    shutil.copyfile(backups[0], copy)
    in_backup = _states(copy)
    assert in_backup[run_id] == ("stopped", "published")
    # A run this dashboard did not start is left as it was.
    assert in_backup[elsewhere][0] == "running"
    assert _states(database_path(work))[elsewhere][0] == "running"


def test_review_run_browser_modes_suite_default_and_my_browser_controls(
    page: Page, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    for rel_path, content in _FILES.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    (project / "suites/profile_suite.yaml").write_text(
        "name: Profile Suite\nbrowser_mode: sign_in_profile\ninclude:\n  - case: INV-2\n",
        encoding="utf-8",
    )
    work = tmp_path / "work"
    with _running_dashboard(
        project,
        tmp_path / "output",
        work,
        tmp_path / "server.log",
        extra_env={_MISSING_SECRET: ""},
    ) as port:
        url = f"http://127.0.0.1:{port}"
        page.goto(f"{url}/cases")
        expect(page.get_by_role("status")).to_contain_text("cases loaded", timeout=_LOAD_TIMEOUT_MS)

        page.get_by_role("checkbox", name="Send invoice (INV-2)").click()
        page.get_by_role("button", name="Run selected").click()
        expect(page.get_by_role("heading", name="Review run")).to_be_visible()

        browser_select = page.get_by_label("Browser", exact=True)
        limit_input = page.get_by_label("Cases at once", exact=False)
        show_box = page.get_by_role("checkbox", name="Show the browser while cases run")

        expect(browser_select).to_have_value("clean")
        expect(limit_input).to_have_value("2")
        expect(limit_input).to_be_enabled()
        expect(show_box).to_be_checked()
        expect(show_box).to_be_enabled()

        limit_input.fill("3")
        limit_input.dispatch_event("change")
        show_box.click()
        expect(show_box).not_to_be_checked()
        expect(page.get_by_role("button", name="Start run")).to_be_enabled()

        browser_select.select_option("my_browser")

        expect(page.get_by_text(MY_BROWSER_ONE_AT_A_TIME)).to_be_visible()
        expect(
            page.get_by_text(
                "Cases run in your own Edge or Chrome. Browser recordings and screenshots of "
                "failed cases can hold your own sessions."
            )
        ).to_be_visible()
        expect(limit_input).to_have_value("1")
        expect(limit_input).to_be_disabled()
        expect(show_box).to_be_checked()
        expect(show_box).to_be_disabled()
        assert_accessible(page)

        browser_select.select_option("clean")

        expect(limit_input).to_have_value("3")
        expect(limit_input).to_be_enabled()
        expect(show_box).not_to_be_checked()
        expect(show_box).to_be_enabled()
        expect(page.get_by_text(MY_BROWSER_ONE_AT_A_TIME)).to_have_count(0)
        assert_accessible(page)

        browser_select.select_option("my_browser")
        expect(page.get_by_role("button", name="Start run")).to_be_enabled()
        page.get_by_role("button", name="Start run").click()
        expect(page).to_have_url(re.compile(r"/run/[^/]+$"), timeout=_LOAD_TIMEOUT_MS)
        run_id = _run_id_from_url(page)
        expect(page.get_by_role("status")).to_contain_text(
            "The run passed.", timeout=_RUN_TIMEOUT_MS
        )
        with contextlib.closing(connect_readonly(database_path(work))) as conn:
            row = conn.execute(
                "SELECT browser_mode, parallel_limit, browser_visible FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        assert row["browser_mode"] == "my_browser"
        assert row["parallel_limit"] == 1
        assert row["browser_visible"] == 1

        page.goto(f"{url}/cases")
        expect(page.get_by_role("status")).to_contain_text("cases loaded", timeout=_LOAD_TIMEOUT_MS)
        page.get_by_role("button", name="Run suite Profile Suite").click()
        expect(page.get_by_role("heading", name="Review run")).to_be_visible()
        expect(page.get_by_label("Browser", exact=True)).to_have_value("sign_in_profile")
        expect(
            page.get_by_text(
                "Cases start with the sessions of the sign-in profile. Open the sign-in browser "
                "to sign in once; close it before you start the run."
            )
        ).to_be_visible()
        expect(page.get_by_role("button", name="Open sign-in browser")).to_be_visible()
        assert_accessible(page)


def test_open_sign_in_browser_disables_controls_until_closed(page: Page, tmp_path: Path) -> None:
    project = tmp_path / "project"
    for rel_path, content in _FILES.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    (project / "environments/qa.yaml").write_text(
        "apps:\n  shop:\n    ui_url: http://127.0.0.1:9\n    api_url: http://127.0.0.1:9\n",
        encoding="utf-8",
    )
    done_flag = tmp_path / "sign-in-done.flag"
    recorded_launch = tmp_path / "launch.json"
    starter_script = tmp_path / "fake_sign_in_starter.py"
    starter_script.write_text(
        "import json, pathlib, subprocess, sys\n\n"
        "_CHILD = (\n"
        "    'import pathlib, sys, time\\n'\n"
        "    'flag = pathlib.Path(sys.argv[1])\\n'\n"
        "    'deadline = time.monotonic() + 15\\n'\n"
        "    'while not flag.exists() and time.monotonic() < deadline:\\n'\n"
        "    '    time.sleep(0.05)\\n'\n"
        ")\n\n"
        "def start(command, env):\n"
        f"    pathlib.Path({str(recorded_launch)!r}).write_text(\n"
        "        json.dumps({'command': list(command), 'env_keys': sorted(env)}),\n"
        "        encoding='utf-8',\n"
        "    )\n"
        f"    return subprocess.Popen([sys.executable, '-c', _CHILD, {str(done_flag)!r}])\n",
        encoding="utf-8",
    )
    work = tmp_path / "work"
    try:
        with _running_dashboard(
            project,
            tmp_path / "output",
            work,
            tmp_path / "server.log",
            extra_env={_MISSING_SECRET: ""},
            sign_in_browser_script=starter_script,
        ) as port:
            page.goto(f"http://127.0.0.1:{port}/cases")
            expect(page.get_by_role("status")).to_contain_text(
                "cases loaded", timeout=_LOAD_TIMEOUT_MS
            )
            page.get_by_role("checkbox", name="Send invoice (INV-2)").click()
            page.get_by_role("button", name="Run selected").click()
            expect(page.get_by_role("heading", name="Review run")).to_be_visible()

            page.get_by_label("Browser", exact=True).select_option("sign_in_profile")
            open_button = page.get_by_role("button", name="Open sign-in browser")
            start_button = page.get_by_role("button", name="Start run")
            expect(open_button).to_be_enabled()
            expect(start_button).to_be_enabled()

            open_button.click()

            expect(open_button).to_be_disabled()
            expect(start_button).to_be_disabled()
            expect(
                page.get_by_text("The sign-in browser is open. Sign in to each app, then close it.")
            ).to_be_visible()
            assert_accessible(page)

            done_flag.touch()

            expect(
                page.get_by_text("The sign-in browser is closed. You can start the run.")
            ).to_be_visible(timeout=_LOAD_TIMEOUT_MS)
            expect(open_button).to_be_enabled()
            expect(start_button).to_be_enabled()
            assert_accessible(page)

        launch_data = json.loads(recorded_launch.read_text(encoding="utf-8"))
        command = launch_data["command"]
        assert command[1:3] == ["-m", "sta_fw.sign_in_browser"]
        assert "--root" in command
        assert str(work.resolve()) in command
        assert "--url" in command
        assert "http://127.0.0.1:9" in command
    finally:
        done_flag.touch()


def test_a_finished_run_offers_its_report_and_opens_it_like_history(
    page: Page, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    for rel_path, content in _FILES.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    opened = tmp_path / "opened.txt"
    opener = tmp_path / "opener.py"
    opener.write_text(
        "from pathlib import Path\n"
        "def open_file(path):\n"
        f"    Path({str(opened)!r}).write_text(str(path), encoding='utf-8')\n",
        encoding="utf-8",
    )
    with _running_dashboard(
        project,
        tmp_path / "output",
        tmp_path / "work",
        tmp_path / "server.log",
        file_opener_script=opener,
    ) as port:
        page.goto(f"http://127.0.0.1:{port}/cases")
        expect(page.get_by_role("status")).to_contain_text("cases loaded", timeout=_LOAD_TIMEOUT_MS)
        page.get_by_role("checkbox", name="Send invoice (INV-2)").click()
        page.get_by_role("button", name="Run selected").click()
        page.get_by_role("button", name="Start run").click()
        expect(page).to_have_url(re.compile(r"/run/[^/]+$"), timeout=_LOAD_TIMEOUT_MS)
        run_id = _run_id_from_url(page)
        expect(page.get_by_role("status")).to_contain_text(
            "The run passed.", timeout=_RUN_TIMEOUT_MS
        )
        report_button = page.get_by_role("button", name="Open run report")
        expect(report_button).to_be_visible(timeout=_RUN_TIMEOUT_MS)
        expect(page.get_by_role("link", name="See it in History")).to_be_visible()
        expect(page.get_by_role("button", name="Open run folder")).to_have_count(0)
        assert_accessible(page)

        report_button.click()
        expect(page.get_by_role("status")).to_have_text("Asked this computer to open the file.")
        report = Path(opened.read_text(encoding="utf-8"))
        assert report.name == "report.html"
        assert run_id in report.read_text(encoding="utf-8")

        # This page has no Refresh history button, so it points to the link it does have.
        (shared_report,) = (
            path for path in (tmp_path / "output").rglob("report.html") if run_id in str(path)
        )
        shared_report.unlink()
        report_button.click()
        expect(page.get_by_role("status")).to_contain_text('Select "See it in History"')
        expect(page.get_by_role("status")).not_to_contain_text("Refresh history")

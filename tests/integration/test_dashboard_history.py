from __future__ import annotations

import re
import shutil
import sys
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from playwright.sync_api import Locator, Page, expect

from sta_fw.a11y import assert_accessible
from sta_fw.config import load_project
from sta_fw.dashboard.auto_retry import retry_label
from sta_fw.dashboard.display import format_local_time
from sta_fw.database import (
    connect_database,
    database_path,
    ensure_database,
    format_utc_timestamp,
)
from sta_fw.folders import Folders
from sta_fw.publish import STAGED_DIRNAME, publish_run
from sta_fw.runs import current_machine, run_files_dir
from tests.browser_styles import assert_readable_text
from tests.integration.test_dashboard import _running_dashboard
from tests.integration.test_dashboard_cases import _results, _run_id_from_url, _tab_to
from tests.unit.test_dashboard_history_store import OWN, RESULTS, TEAM, seed_run

pytestmark = [pytest.mark.integration, pytest.mark.browser]

_TIMEOUT = 60_000
_RECENT = "20990101T000000Z_HOST_cccccc"
_PENDING = "20261111T101500Z_HOST_dddddd"
_ARRIVED = "20261112T101500Z_HOST_gggggg"
_DAMAGED = "20261215T000000Z_TEAM_eeeeee"
_CLOSED_ARROW = "▸"
_OPEN_ARROW = "▾"
_SYNCING = "20261214T000000Z_TEAM_ffffff"
_LITERAL = "<script>History machine</script>"
_PROJECT_FILES = {
    "automation.yaml": (
        "name: History\ndefault_environment: qa\nparallel_limit: 1\nallure_report: false\n"
    ),
    "environments/qa.yaml": "apps: {}\n",
    "environments/prod.yaml": "production: true\napps: {}\n",
    "pytest.ini": "[pytest]\n",
    "workflows/sales/__init__.py": '"""Sales"""\n',
    "workflows/sales/orders/__init__.py": '"""Orders"""\n',
    "workflows/sales/orders/test_checkout.py": (
        '"""Checkout"""\n'
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        'def test_pay():\n    """Pay"""\n    assert True\n\n'
        '@pytest.mark.case_id("ORD-2")\n'
        '@pytest.mark.parametrize("size", ["small", "large"])\n'
        'def test_cart(size):\n    """Cart"""\n    assert size\n'
    ),
}


@pytest.fixture
def folders(tmp_path: Path) -> Folders:
    project = tmp_path / "project"
    for relative, content in _PROJECT_FILES.items():
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    output = tmp_path / "output"
    return Folders(output, output / "History", tmp_path / "work")


@contextmanager
def _serve(
    tmp_path: Path,
    folders: Folders,
    *,
    extra_env: Mapping[str, str] | None = None,
    file_opener_script: Path | None = None,
) -> Iterator[str]:
    with _running_dashboard(
        tmp_path / "project",
        folders.output_root,
        folders.work,
        tmp_path / "dashboard.log",
        extra_env=extra_env,
        file_opener_script=file_opener_script,
    ) as port:
        yield f"http://127.0.0.1:{port}"


def _open_history(page: Page, url: str, status: str) -> None:
    page.goto(f"{url}/history")
    expect(page.get_by_role("status")).to_contain_text(status, timeout=_TIMEOUT)
    expect(page.get_by_role("link", name="History")).to_have_attribute("aria-current", "page")


def _publish(tmp_path: Path, folders: Folders, run_id: str, *, machine: str = "Tester") -> None:
    db_path = database_path(folders.work)
    ensure_database(db_path)
    seed_run(
        db_path,
        run_id,
        started_at=format_utc_timestamp(
            datetime.strptime(run_id.split("_", 1)[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        ),
        machine=machine,
        state="passed",
        selection="Suite: Smoke",
        publish_state="not published",
    )
    assert publish_run(load_project(tmp_path / "project"), folders, run_id).state == "published"


def _check_wide_and_narrow(page: Page) -> None:
    assert_accessible(page)
    width = page.viewport_size
    assert width is not None
    page.set_viewport_size({"width": 320, "height": 900})
    assert_accessible(page)
    assert page.evaluate("document.documentElement.scrollWidth") <= 320
    page.set_viewport_size(width)


def test_empty_history_is_accessible(page: Page, tmp_path: Path, folders: Folders) -> None:
    with _serve(tmp_path, folders) as url:
        _open_history(page, url, "No past runs yet.")
        expect(page.get_by_role("heading", name="Past runs")).to_be_visible()
        expect(page).to_have_title("History - History")
        expect(
            page.get_by_text("Review past runs, open reports, or run failed cases again.")
        ).to_be_visible()
        expect(page.get_by_role("button", name="Next page")).to_be_hidden()
        _check_wide_and_narrow(page)


def test_history_shows_where_local_and_restored_runs_ran(
    page: Page, tmp_path: Path, folders: Folders
) -> None:
    project = tmp_path / "project"
    (project / "apps/shop").mkdir(parents=True)
    (project / "environments/qa.yaml").write_text(
        "apps:\n  shop:\n    secrets: [HISTORY_MASK_PROBE]\n", encoding="utf-8"
    )
    (project / "environments/prod.yaml").write_text(
        "production: true\napps:\n  shop: {}\n", encoding="utf-8"
    )
    marker = "synthetic-mask-probe"
    db_path = database_path(folders.work)
    ensure_database(db_path)
    seed_run(db_path, OWN, machine=current_machine(), publish_state="not published")
    seed_run(db_path, _RECENT, machine=f"old-{marker}", publish_state="not published")

    with _serve(tmp_path, folders, extra_env={"HISTORY_MASK_PROBE": marker}) as url:
        _open_history(page, url, "Showing runs 1 to 2 of 2")
        local = page.get_by_role("article").filter(has_text=f"Run ID: {OWN}")
        restored = page.get_by_role("article").filter(has_text=f"Run ID: {_RECENT}")
        expect(restored.get_by_text("Ran on old-****", exact=True)).to_be_visible()
        expect(local.get_by_text("Ran on this computer", exact=True)).to_be_visible()


def test_history_shows_imported_runs_and_issues_as_text_and_keeps_reports_off_http(
    page: Page, tmp_path: Path, folders: Folders
) -> None:
    colleague = Folders(folders.output_root, folders.output, tmp_path / "colleague")
    _publish(tmp_path, colleague, TEAM, machine=_LITERAL)
    opened_path = tmp_path / "opened.txt"
    opener = tmp_path / "opener.py"
    opener.write_text(
        "from pathlib import Path\n"
        "def open_file(path):\n"
        f"    Path({str(opened_path)!r}).write_text(str(path), encoding='utf-8')\n",
        encoding="utf-8",
    )
    with _serve(tmp_path, folders, file_opener_script=opener) as url:
        _open_history(page, url, "Showing runs 1 to 1 of 1")
        expect(page.get_by_text(f"Imported from {_LITERAL}")).to_be_visible()
        expect(page.get_by_text("Shared to the output folder")).to_be_visible()
        card = page.get_by_role("article")
        expect(card.get_by_role("heading", level=4)).to_contain_text("Suite: Smoke")
        expect(card.get_by_role("heading", level=4)).to_contain_text("Passed")
        expect(card.get_by_text(f"Run ID: {TEAM}")).to_be_visible()
        assert_readable_text(page)
        expect(page.locator("time[datetime]")).to_have_count(1)
        expect(page.get_by_text("Saved browser recordings")).to_have_count(0)
        assert page.request.get(f"{url}/report.html").status == 404
        _check_wide_and_narrow(page)
        page.get_by_role("button", name=f"Open run report ({TEAM})").click()
        expect(page.get_by_role("status")).to_have_text("Asked this computer to open the file.")
        private_report = Path(opened_path.read_text(encoding="utf-8"))
        shared_report = run_files_dir(folders.output, TEAM) / "report.html"
        assert not private_report.is_relative_to(folders.output_root)
        assert private_report.read_bytes() == shared_report.read_bytes()

        report = page.context.new_page()
        try:
            report.goto(private_report.as_uri())
            expect(report.get_by_role("heading", level=1)).to_have_text("History run report")
            expect(report).to_have_title(f"Run report - History - {TEAM}")
            expect(report.get_by_text(TEAM, exact=True)).to_be_visible()
            reachable = report.evaluate(
                "(address) => fetch(address).then(() => true, () => false)", f"{url}/history"
            )
            assert reachable is False
            assert report.request.get(f"{url}/history", headers={"Origin": "null"}).status == 403
            assert report.url.startswith("file:")
        finally:
            report.close()

        # The file can disappear after the list was loaded, including from a shared sync folder.
        (run_files_dir(folders.output, TEAM) / "report.html").unlink()
        page.get_by_role("button", name=f"Open run report ({TEAM})").click()
        expect(page.get_by_role("status")).to_have_text(
            "Could not find the file. Refresh history before trying again."
        )
        damaged = run_files_dir(folders.output, _DAMAGED)
        damaged.mkdir(parents=True)
        (damaged / "run.json").write_text("bad snapshot", encoding="utf-8")
        run_files_dir(folders.output, _SYNCING).mkdir(parents=True)
        page.get_by_role("button", name="Refresh history").click()
        expect(page.get_by_role("heading", name="Problems opening shared runs")).to_be_visible(
            timeout=_TIMEOUT
        )
        expect(
            page.get_by_text(f"Files could not be verified (2026-12/{_DAMAGED})", exact=False)
        ).to_be_visible()
        expect(
            page.get_by_text(f"Waiting for files (2026-12/{_SYNCING})", exact=False)
        ).to_be_visible()
        expect(page.get_by_role("button", name=f"Open run report ({TEAM})")).to_have_count(0)
        _check_wide_and_narrow(page)


def test_keyboard_rerun_starts_exact_failed_pairs(
    page: Page, tmp_path: Path, folders: Folders
) -> None:
    db_path = database_path(folders.work)
    ensure_database(db_path)
    seed_run(
        db_path,
        OWN,
        publish_state="not published",
        allure_reason="Bun unavailable",
        results=RESULTS,
    )
    staged = run_files_dir(folders.work, OWN) / STAGED_DIRNAME / "allure"
    staged.mkdir(parents=True)
    (staged / "index.html").write_text("Unlisted Allure report", encoding="utf-8")
    with _serve(tmp_path, folders) as url:
        _open_history(page, url, "Showing runs 1 to 1 of 1")
        expect(page.get_by_text("Allure report unavailable. Bun unavailable")).to_be_visible()
        expect(page.get_by_text("Not yet shared to the output folder")).to_be_visible()
        expect(page.get_by_role("button", name=f"Open Allure report ({OWN})")).to_have_count(0)
        _tab_to(page, f"Run failed cases again ({OWN})")
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name="Review run")).to_be_focused(timeout=_TIMEOUT)
        expect(page.get_by_text("Cases: 2", exact=True)).to_be_visible()
        expect(page.get_by_text("ORD-2 (version: obsolete)", exact=True)).to_be_visible()
        page.keyboard.press("Tab")
        expect(page.get_by_label("Environment")).to_be_focused()
        page.keyboard.press("Home")
        expect(page.get_by_role("button", name="Start run")).to_be_disabled()
        expect(page.get_by_text("prod is a production environment", exact=False)).to_be_visible()
        page.keyboard.press("End")
        expect(page.get_by_role("button", name="Start run")).to_be_enabled()
        _check_wide_and_narrow(page)
        _tab_to(page, "Cancel")
        page.keyboard.press("Enter")
        expect(page.get_by_role("button", name=f"Run failed cases again ({OWN})")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name="Review run")).to_be_focused(timeout=_TIMEOUT)
        _tab_to(page, "Start run")
        page.keyboard.press("Enter")
        expect(page).to_have_url(re.compile(r"/run/[^/]+$"), timeout=_TIMEOUT)
        run_id = _run_id_from_url(page)
        expect(page.get_by_role("status")).to_contain_text("The run passed.", timeout=_TIMEOUT)
        assert _results(folders.work, run_id) == (
            "passed",
            {("ORD-1", ""): "passed", ("ORD-2", "small"): "passed"},
        )


def test_cleanup_keeps_the_preview_date_and_names_its_local_cutoff(
    page: Page, tmp_path: Path, folders: Folders
) -> None:
    midnight = datetime(2026, 12, 16)
    environment: dict[str, str]
    if sys.platform == "win32":
        local_cutoff = midnight.astimezone()
        environment = {}
    else:
        local_cutoff = midnight.replace(tzinfo=timezone(timedelta(hours=5, minutes=30), "IST"))
        environment = {"TZ": "IST-5:30"}
    utc_cutoff = local_cutoff.astimezone(UTC)
    stamps = (utc_cutoff - timedelta(seconds=1), utc_cutoff, utc_cutoff + timedelta(seconds=1))
    run_ids = [f"{stamp:%Y%m%dT%H%M%SZ}_HOST_aaaaaa" for stamp in stamps]
    for run_id in run_ids:
        _publish(tmp_path, folders, run_id)
    fixed = midnight.date().isoformat()
    with _serve(tmp_path, folders, extra_env=environment) as url:
        _open_history(page, url, "Showing runs 1 to 3 of 3")
        page.get_by_role("button", name="Clean up", exact=True).click()
        date_input = page.get_by_label(re.compile("^Runs before"))
        date_input.fill(fixed)
        page.get_by_role("button", name="Preview folders", exact=True).click()
        expect(page.get_by_role("heading", name="Folders to delete")).to_be_visible()
        expect(date_input).to_have_value(fixed)
        expect(date_input).to_have_attribute("value", fixed)
        cutoff = f"from before {format_local_time(local_cutoff, tz=local_cutoff.tzinfo)}"
        confirm = page.get_by_role("checkbox", name=re.compile(re.escape(cutoff)))
        expect(confirm).to_be_visible()
        confirm.press("Space")
        expect(date_input).to_have_value(fixed)
        page.get_by_role("button", name="Delete", exact=True).click()
        expect(page.get_by_role("status")).to_contain_text(
            "Clean up complete. Deleted 1 run folder."
        )
        assert not run_files_dir(folders.work, run_ids[0]).exists()
        assert all(run_files_dir(folders.work, run_id).exists() for run_id in run_ids[1:])


@pytest.mark.parametrize("scope", ["local", "published"])
def test_keyboard_cleanup_confirms_and_deletes_only_the_preview(
    page: Page, tmp_path: Path, folders: Folders, scope: str
) -> None:
    _publish(tmp_path, folders, OWN)
    _publish(tmp_path, folders, _RECENT)
    seed_run(database_path(folders.work), _PENDING, publish_state="not published")
    local, published = folders.work, folders.output
    selected_base, other_base = (local, published) if scope == "local" else (published, local)
    pending = run_files_dir(selected_base, _PENDING)
    pending.mkdir(parents=True, exist_ok=True)
    old = run_files_dir(selected_base, OWN)
    size = sum(file.stat().st_size for file in old.rglob("*") if file.is_file())

    with _serve(tmp_path, folders) as url:
        _open_history(page, url, "Showing runs 1 to 3 of 3")
        _tab_to(page, "Clean up")
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name="Clean up", exact=True)).to_be_focused()
        _tab_to(page, "Cancel clean up")
        page.keyboard.press("Enter")
        expect(page.get_by_role("button", name="Clean up", exact=True)).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name="Clean up", exact=True)).to_be_focused()
        expect(page.get_by_label("Runs before (local date)")).to_be_visible()
        page.keyboard.press("Tab")
        expect(page.get_by_label("Folders to check")).to_be_focused()
        if scope == "published":
            page.keyboard.press("End")
        _tab_to(page, "Preview folders")
        page.keyboard.press("Enter")
        expect(
            page.get_by_text(f"Run folders to delete: 1. Total size: {size:,} bytes.")
        ).to_be_visible()
        expect(page.get_by_role("heading", name="Folders that will be kept")).to_be_visible()
        expect(page.get_by_text(f"2026-11/{_PENDING}:", exact=False)).to_be_visible()
        delete = page.get_by_role("button", name="Delete", exact=True)
        expect(delete).to_be_disabled()
        delete.dispatch_event("click")
        assert old.is_dir()
        _check_wide_and_narrow(page)
        _publish(tmp_path, folders, _ARRIVED)

        confirmation = (
            "on this computer"
            if scope == "local"
            else "for everyone who syncs the shared output folder"
        )
        checkbox = page.get_by_role("checkbox", name=re.compile(confirmation))
        _tab_to(page, checkbox.inner_text().strip())
        page.keyboard.press("Space")
        expect(delete).to_be_enabled()
        page.keyboard.press("Tab")
        expect(delete).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.get_by_role("status")).to_contain_text(
            "Clean up complete. Deleted 1 run folder."
        )
        expect(page.get_by_role("button", name="Clean up", exact=True)).to_be_focused()
        _check_wide_and_narrow(page)
        assert not old.exists()
        assert pending.is_dir()
        assert run_files_dir(selected_base, _ARRIVED).is_dir()
        assert run_files_dir(selected_base, _RECENT).is_dir()
        assert run_files_dir(other_base, OWN).is_dir()
        assert _results(folders.work, OWN) == ("passed", {})
        expect(page.get_by_text("Report files removed")).to_have_count(int(scope == "published"))


def test_cleanup_confirms_and_reports_only_empty_month_folders(
    page: Page, tmp_path: Path, folders: Folders
) -> None:
    month = folders.output / "runs" / "2020-01"
    month.mkdir(parents=True)
    with _serve(tmp_path, folders) as url:
        _open_history(page, url, "No past runs yet.")
        page.get_by_role("button", name="Clean up").click()
        page.get_by_label("Folders to check").select_option("published")
        page.get_by_role("button", name="Preview folders").click()
        page.get_by_role("checkbox", name=re.compile("1 empty month folder")).click()
        page.get_by_role("button", name="Delete", exact=True).click()
        expect(page.get_by_role("status")).to_contain_text(
            "Removed 1 of 1 month folders in the preview."
        )
        assert not month.exists()


def _arrow(summary: Locator) -> str:
    content = summary.evaluate("node => getComputedStyle(node, '::before').content")
    return str(content).split("/")[0].strip().strip('"')


def test_a_failed_case_card_names_the_reason_and_keeps_its_technical_details_closed(
    page: Page, tmp_path: Path, folders: Folders
) -> None:
    db_path = database_path(folders.work)
    ensure_database(db_path)
    seed_run(
        db_path,
        OWN,
        machine=current_machine(),
        publish_state="not published",
        results=(("ORD-2", "small", "failed"), ("ORD-1", "", "passed")),
    )
    message = (Path(__file__).parents[1] / "unit/failure_messages/wrong_text.txt").read_text(
        encoding="utf-8"
    )
    with closing(connect_database(db_path)) as conn:
        conn.execute(
            "UPDATE results SET case_title = 'The cart shows the right total',"
            " failure_phase = 'case', failure_message = ? WHERE run_id = ? AND case_id = 'ORD-2'",
            (message, OWN),
        )
        conn.execute(
            "INSERT INTO steps (run_id, case_id, variant_id, step_order, title, started_at,"
            " status, screenshots) VALUES (?, 'ORD-2', 'small', 1,"
            " 'Open the cart and check the total', '2026-11-10T10:15:00Z', 'failed', '[]')",
            (OWN,),
        )
    with _serve(tmp_path, folders) as url:
        _open_history(page, url, "Showing runs 1 to 1 of 1")
        card = page.get_by_role("article").filter(
            has=page.get_by_role("heading", name="The cart shows the right total")
        )
        expect(
            card.get_by_text('Expected "Total 12", but the page showed "Total 10".')
        ).to_be_visible()
        expect(card.get_by_text("Failed at: Open the cart and check the total")).to_be_visible()
        expect(card.get_by_text("Case ID: ORD-2, small")).to_be_hidden()
        assert_accessible(page)
        # An arrow shows that a section opens, and turns once it is open.
        why = page.locator("summary", has_text="Why cases failed")
        details = card.locator("summary", has_text="Technical details")
        assert _arrow(why) == _OPEN_ARROW
        assert _arrow(details) == _CLOSED_ARROW

        _tab_to(page, "Technical details")
        page.keyboard.press("Enter")
        assert _arrow(details) == _OPEN_ARROW
        expect(card.get_by_text("Case ID: ORD-2, small")).to_be_visible()
        expect(card.locator("pre")).to_contain_text("Actual value: Total 10")
        _check_wide_and_narrow(page)


def test_share_panel_starts_with_recordings_unticked_and_warns_when_they_are_ticked(
    page: Page, tmp_path: Path, folders: Folders
) -> None:
    _publish(tmp_path, folders, OWN, machine=current_machine())
    with closing(connect_database(database_path(folders.work))) as conn:
        conn.execute(
            "INSERT INTO result_traces VALUES (?, 'ORD-1', '', 1, 'traces/cart.zip')", (OWN,)
        )
    trace = run_files_dir(folders.work, OWN) / "traces/cart.zip"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_bytes(b"recording")
    with _serve(tmp_path, folders) as url:
        _open_history(page, url, "Showing runs 1 to 1 of 1")
        _tab_to(page, f"Share this run as a zip file ({OWN})")
        page.keyboard.press("Enter")
        panel = page.get_by_role("region", name="Share this run")
        expect(panel.get_by_role("heading", name="Share this run")).to_be_focused()
        expect(panel.get_by_text("The report is always included.")).to_be_visible()
        # This run has no screenshots, so there is nothing to choose there.
        expect(panel.get_by_role("checkbox", name="Screenshots")).to_be_hidden()
        recordings = panel.get_by_role("checkbox", name="Browser recordings")
        expect(recordings).not_to_be_checked()
        expect(panel.get_by_text("may include sensitive data")).to_be_visible()
        warning = panel.get_by_text("Recordings can include a live sign-in.")
        expect(warning).to_be_hidden()
        _check_wide_and_narrow(page)

        recordings.focus()
        page.keyboard.press("Space")
        expect(recordings).to_be_checked()
        expect(warning).to_be_visible()
        _check_wide_and_narrow(page)

        _tab_to(page, "Cancel")
        page.keyboard.press("Enter")
        expect(panel).to_be_hidden()
        expect(
            page.get_by_role("button", name=f"Share this run as a zip file ({OWN})")
        ).to_be_focused()


def test_a_case_that_passed_when_it_ran_again_says_the_problem_may_come_and_go(
    page: Page, tmp_path: Path, folders: Folders
) -> None:
    db_path = database_path(folders.work)
    ensure_database(db_path)
    seed_run(
        db_path,
        OWN,
        machine=current_machine(),
        publish_state="not published",
        results=(("ORD-1", "", "failed"),),
    )
    seed_run(
        db_path,
        _RECENT,
        started_at="2026-11-10T10:30:00Z",
        machine=current_machine(),
        state="passed",
        selection=retry_label(OWN),
        publish_state="not published",
        results=(("ORD-1", "", "passed"),),
    )
    with _serve(tmp_path, folders) as url:
        _open_history(page, url, "Showing runs 1 to 2 of 2")
        expect(
            page.get_by_text(
                "This test failed, then passed when it ran again. The problem may come and go. "
                "If it keeps happening, tell the person who maintains these tests."
            )
        ).to_be_visible()
        expect(page.get_by_text("Likely flaky", exact=False)).to_have_count(0)


def test_history_names_its_project_and_explains_other_projects_and_missing_tests(
    page: Page, tmp_path: Path, folders: Folders
) -> None:
    db_path = database_path(folders.work)
    ensure_database(db_path)
    seed_run(
        db_path,
        OWN,
        machine=current_machine(),
        publish_state="not published",
        results=(
            ("ORD-1", "", "passed"),
            ("ORD-9", "", "failed"),
            ("OLD-1", "", "passed"),
            ("OLD-2", "", "passed"),
        ),
    )
    seed_run(
        db_path,
        _PENDING,
        started_at="2026-11-11T10:15:00Z",
        machine=current_machine(),
        state="passed",
        publish_state="not published",
        results=(("ORD-1", "", "passed"),),
    )
    other_root = tmp_path / "other"
    shutil.copytree(tmp_path / "project", other_root / "project")
    yaml = other_root / "project/automation.yaml"
    yaml.write_text(
        yaml.read_text(encoding="utf-8").replace("name: History", "name: Other"), encoding="utf-8"
    )
    _publish(
        other_root,
        Folders(folders.output_root, folders.output, other_root / "work"),
        TEAM,
    )
    with _serve(tmp_path, folders) as url:
        # Opening Cases saves the project's test list, which History compares runs with.
        page.goto(f"{url}/cases")
        expect(page.get_by_role("status")).to_contain_text("cases loaded", timeout=_TIMEOUT)
        _open_history(page, url, "Showing runs 1 to 2 of 2")
        expect(page.get_by_text("Results for History", exact=True)).to_be_visible()
        missing = page.get_by_role("article").filter(has_text=f"Run ID: {OWN}")
        expect(
            missing.get_by_text(
                "3 of the 4 tests in this run are no longer in this project. You can look at the "
                "results, but those tests cannot be run again from here."
            )
        ).to_be_visible()
        present = page.get_by_role("article").filter(has_text=f"Run ID: {_PENDING}")
        expect(present.get_by_text("no longer in this project")).to_have_count(0)

        page.get_by_role("button", name="Refresh history").click()
        expect(page.get_by_role("status")).to_contain_text("Showing runs", timeout=_TIMEOUT)
        expect(
            page.get_by_text(
                "This run belongs to another project, so it is not shown here. "
                "Open that project to see it.",
                exact=False,
            )
        ).to_be_visible()
        expect(page.get_by_text("share it again", exact=False)).to_have_count(0)
        _check_wide_and_narrow(page)

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from sta_fw.a11y import assert_accessible
from sta_fw.dashboard.project_switch import SWITCH_FILE_VAR, launcher_name
from tests.integration.test_dashboard import _dashboard_process, _running_dashboard

pytestmark = [pytest.mark.integration, pytest.mark.browser]


def _project(root: Path, name: str) -> Path:
    (root / "environments").mkdir(parents=True)
    (root / "automation.yaml").write_text(f"name: {name}\nallure_report: false\n", "utf-8")
    (root / "environments" / "qa.yaml").write_text("production: false\napps: {}\n", "utf-8")
    (root / launcher_name()).write_text("", encoding="utf-8")
    return root


def test_switch_page_without_a_launcher_explains_how_to_switch(page: Page, tmp_path: Path) -> None:
    assert SWITCH_FILE_VAR not in os.environ
    project = _project(tmp_path / "current", "Shop tests")

    with _running_dashboard(
        project, tmp_path / "output", tmp_path / "work", tmp_path / "server.log"
    ) as port:
        page.goto(f"http://127.0.0.1:{port}/switch-project")
        expect(page).to_have_title("Switch project - Shop tests")
        expect(page.get_by_text("Switching needs the launcher", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Show folders")).to_have_count(0)
        assert_accessible(page)


def test_switch_page_hands_the_chosen_project_to_the_launcher(page: Page, tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    current = _project(projects / "current", "Shop tests")
    other = _project(projects / "other", "Billing tests")
    (projects / "plain" / "inner").mkdir(parents=True)
    target = tmp_path / "switch.txt"

    with _dashboard_process(
        current,
        tmp_path / "output",
        tmp_path / "work",
        tmp_path / "server.log",
        extra_env={SWITCH_FILE_VAR: str(target)},
    ) as (proc, port):
        page.goto(f"http://127.0.0.1:{port}/switch-project")
        status = page.get_by_role("status")
        expect(status).to_have_text("Showing 3 folders, 2 of them test projects.")
        folders = page.get_by_role("list", name="Folders")
        expect(folders.get_by_role("button")).to_have_text(
            ["current (test project)", "other (test project)", "plain"]
        )
        assert_accessible(page)

        page.get_by_role("button", name="plain", exact=True).focus()
        page.keyboard.press("Enter")
        expect(folders.get_by_role("button")).to_have_text(["inner"])
        expect(page.get_by_role("heading", name="Folders")).to_be_focused()
        up = page.get_by_role("button", name="Up one folder")
        up.focus()
        page.keyboard.press("Enter")
        expect(folders.get_by_role("button")).to_have_count(3)
        expect(up).to_be_focused()

        page.get_by_role("button", name="current (test project)").click()
        expect(status).to_have_text("This project is already open.")

        page.get_by_label("Folder path").fill(str(projects / "missing"))
        page.get_by_role("button", name="Show folders").click()
        expect(status).to_have_text("This folder does not exist.")
        page.get_by_label("Folder path").fill(str(projects / "plain" / ".."))
        page.get_by_role("button", name="Show folders").focus()
        page.keyboard.press("Enter")
        expect(status).to_have_text("Showing 3 folders, 2 of them test projects.")
        expect(page.get_by_label("Folder path")).to_have_value(str(projects))
        expect(page.get_by_role("button", name="Show folders")).to_be_focused()

        page.get_by_role("button", name="other (test project)").click()
        confirmation = page.get_by_role("heading", name="Open Billing tests")
        expect(confirmation).to_be_focused()
        expect(page.get_by_text(str(other), exact=True)).to_be_visible()
        expect(
            page.get_by_text("Opening a project runs its code on this computer.")
        ).to_be_visible()
        assert_accessible(page)
        page.get_by_role("button", name="Cancel").click()
        expect(confirmation).to_be_hidden()
        expect(page.get_by_label("Folder path")).to_be_focused()

        page.get_by_role("button", name="other (test project)").click()
        page.get_by_role("button", name="Open project").click()
        expect(status).to_contain_text("Opening Billing tests.")
        proc.wait(timeout=60)

    assert proc.returncode == 0
    newline = b"\r\n" if sys.platform == "win32" else b"\n"
    assert target.read_bytes() == os.fsencode(other) + newline

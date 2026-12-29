from __future__ import annotations

import io
import logging
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import IO, cast

import pytest
from nicegui import app as nicegui_app
from nicegui import ui

from sta_fw import run_claims, runner
from sta_fw.backup_files import BackupError
from sta_fw.browser_modes import MY_BROWSER_ONE_AT_A_TIME, PROFILE_STATE_FILENAME
from sta_fw.config import BrowserMode, EnvironmentConfig, Project, ProjectSettings
from sta_fw.dashboard import app as dashboard_app
from sta_fw.dashboard.app import _recover_abandoned_runs_on_start
from sta_fw.database import connect_database, database_path, ensure_database
from sta_fw.desktop import NO_DISPLAY_NOTE
from sta_fw.folders import Folders
from sta_fw.handover import WAITING_DIRNAME, WaitingRequest, new_waiting_key
from sta_fw.markers import CatalogueEntry
from sta_fw.masking import Masker
from sta_fw.processes import ProcessTree
from sta_fw.recorder import RunMetadata, RunRecorder
from sta_fw.run_request import (
    RunRequest,
    RunStartError,
    _checked_parallel_limit,
    caller_environment,
    child_run_environment,
    effective_browser_mode,
    match_selection,
    pytest_command,
    shown_browser,
)
from sta_fw.runlock import RunLock
from sta_fw.runner import RunningRun, _tail_text, start_run
from sta_fw.runs import run_files_dir
from sta_fw.selection import PathEntry, Suite

_HELD_RUN_ID = "20261217T090000Z_HOST_held01"
_ABANDONED_RUN_ID = "20261217T080000Z_HOST_aband1"
_BOUNDARY = ("--rootdir=/p", "-c", "/p/pytest.ini", "--confcutdir=/p")


def _project(root: Path) -> Project:
    return Project(
        root=root,
        settings=ProjectSettings(name="Demo"),
        environments={
            "qa": EnvironmentConfig.model_validate(
                {"apps": {"shop": {"secrets": ["QA_TOKEN", "SHARED_KEY"]}}}
            ),
            "prod": EnvironmentConfig.model_validate(
                {"apps": {"shop": {"secrets": ["PROD_TOKEN", "SHARED_KEY"]}}}
            ),
        },
        apps=("shop",),
    )


def _write_project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "automation.yaml").write_text(
        "name: Demo\ndefault_environment: qa\nparallel_limit: 2\n", encoding="utf-8"
    )
    envs = root / "environments"
    envs.mkdir(exist_ok=True)
    (envs / "qa.yaml").write_text("production: false\napps: {}\n", encoding="utf-8")
    return root


def _folder_env(tmp_path: Path, work: Path) -> dict[str, str]:
    return {"STA_FW_WORK_FOLDER": str(work), "STA_FW_OUTPUT_FOLDER": str(tmp_path / "output")}


def _entry(case_id: str, variant_id: str = "") -> CatalogueEntry:
    return CatalogueEntry(
        case_id=case_id,
        variant_id=variant_id,
        node_id=f"workflows/sales/orders/test_orders.py::test_{case_id.lower()}",
        area="sales",
        workflow="orders",
        area_title="Sales",
        workflow_title="Orders",
        scenario_title="Orders",
        case_title=f"Case {case_id}",
        tags=[],
        refs=[],
        serial_key=None,
        serial_order=None,
        apps=[],
        file="workflows/sales/orders/test_orders.py",
        line=1,
    )


@pytest.mark.parametrize(
    ("env_name", "kept", "removed"),
    [
        ("qa", {"QA_TOKEN", "SHARED_KEY"}, {"PROD_TOKEN"}),
        ("prod", {"PROD_TOKEN", "SHARED_KEY"}, {"QA_TOKEN"}),
    ],
    ids=["qa-drops-prod-names", "prod-drops-qa-names"],
)
def test_child_environment_drops_other_environments_secret_names(
    tmp_path: Path, env_name: str, kept: set[str], removed: set[str]
) -> None:
    environ = {
        "PATH": "/usr/bin",
        "STA_FW_WORK_FOLDER": "/work",
        "QA_TOKEN": "qa-value",
        "PROD_TOKEN": "prod-value",
        "SHARED_KEY": "shared-value",
        "PYTHONUTF8": "0",
    }

    env = child_run_environment(_project(tmp_path), env_name, environ, platform="linux")

    assert kept <= set(env)
    assert not removed & set(env)
    assert env["PATH"] == "/usr/bin"
    assert env["STA_FW_WORK_FOLDER"] == "/work"
    assert env["PYTHONUTF8"] == "1"


def test_child_environment_matches_names_ignoring_case_on_windows(tmp_path: Path) -> None:
    environ = {"Path": "C:\\Windows", "prod_token": "prod-value", "QA_TOKEN": "qa-value"}

    env = child_run_environment(_project(tmp_path), "qa", environ, platform="win32")

    assert "prod_token" not in env
    assert env["QA_TOKEN"] == "qa-value"
    assert env["PYTHONUTF8"] == "1"


@pytest.mark.parametrize(
    ("platform", "names"),
    [
        ("linux", ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")),
        ("win32", ("pytest_addopts", "Pytest_Plugins")),
    ],
    ids=["linux", "windows-any-case"],
)
def test_child_environment_drops_ambient_pytest_options(
    tmp_path: Path, platform: str, names: tuple[str, ...]
) -> None:
    environ = {"PATH": "/usr/bin", **dict.fromkeys(names, "-k smoke -n auto")}

    env = child_run_environment(_project(tmp_path), "qa", environ, platform=platform)

    assert not set(names) & set(env)
    assert env["PATH"] == "/usr/bin"


def test_child_environment_keeps_case_sensitive_names_elsewhere(tmp_path: Path) -> None:
    environ = {"prod_token": "not-the-secret"}

    env = child_run_environment(_project(tmp_path), "qa", environ, platform="linux")

    assert env["prod_token"] == "not-the-secret"


@pytest.mark.parametrize("platform", ["linux", "win32"], ids=["linux", "windows"])
def test_child_environment_turns_off_bytecode_writes(tmp_path: Path, platform: str) -> None:
    environ = {"PATH": "/usr/bin", "PYTHONDONTWRITEBYTECODE": ""}

    env = child_run_environment(_project(tmp_path), "qa", environ, platform=platform)

    assert env["PYTHONDONTWRITEBYTECODE"] == "1"


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("win32", {"QA_TOKEN": "qa-value", "PATH": "C:\\Windows"}),
        ("linux", {"qa_token": "qa-value", "Path": "C:\\Windows"}),
    ],
    ids=["windows-names-ignore-case", "posix-names-kept"],
)
def test_caller_environment_reads_names_as_the_child_will(
    platform: str, expected: dict[str, str]
) -> None:
    environ = {"qa_token": "qa-value", "Path": "C:\\Windows"}

    assert caller_environment(environ, platform=platform) == expected


_SECRET = "line-one-secret\nline-two-secret"


@pytest.mark.parametrize(
    ("raw", "cut_at_start", "complete", "expected"),
    [
        (b"collected 1 item\ntoken: line-one-se", False, False, "collected 1 item\ntoken: "),
        (
            b"ne-secret\nline-two-secret\nE   AssertionError",
            True,
            True,
            "\nE   AssertionError",
        ),
        (b"x" * 40, True, True, "x" * 40),
        (b"token: line-one-secret\nline-two-secret done", False, True, "token: **** done"),
        (b"\xa9 caf\xc3\xa9 ok", True, True, " caf\u00e9 ok"),
        (b"caf\xc3", False, False, "caf"),
    ],
    ids=[
        "live-secret-still-being-written",
        "window-starting-inside-a-multi-line-secret",
        "long-line-without-a-newline-is-kept",
        "complete-secret-masked",
        "window-starting-inside-a-character",
        "live-character-still-being-written",
    ],
)
def test_output_window_hides_secret_fragments_at_its_edges(
    raw: bytes, cut_at_start: bool, complete: bool, expected: str
) -> None:
    masker = Masker([_SECRET])

    text = _tail_text(raw, masker, cut_at_start=cut_at_start, complete=complete, platform="linux")

    assert text == expected


def test_output_window_masks_a_multi_line_secret_written_through_a_windows_pipe() -> None:
    masker = Masker([_SECRET, "a\r\nb-secret"])
    raw = b"token: line-one-secret\r\nline-two-secret\r\nother: a\r\r\nb-secret\r\n"

    text = _tail_text(raw, masker, cut_at_start=False, complete=True, platform="win32")

    assert text == "token: ****\nother: ****\n"


def test_pytest_command_uses_xdist_also_for_limit_one(tmp_path: Path) -> None:
    selection = tmp_path / "selection.json"

    cmd = pytest_command(
        "/venv/bin/python",
        environment="qa",
        run_id=_HELD_RUN_ID,
        selection_file=selection,
        browser="firefox",
        parallel_limit=1,
        boundary=_BOUNDARY,
    )

    assert cmd == [
        "/venv/bin/python",
        "-m",
        "pytest",
        "--env",
        "qa",
        "--run-id",
        _HELD_RUN_ID,
        f"--selection={selection}",
        "--browser",
        "firefox",
        "--browser-mode",
        "clean",
        "-p",
        "no:cacheprovider",
        *_BOUNDARY,
        "-n",
        "1",
        "--dist",
        "loadgroup",
    ]


def test_pytest_command_with_xdist_loadgroup_for_limit_four(tmp_path: Path) -> None:
    selection = tmp_path / "selection.json"

    cmd = pytest_command(
        Path("/venv/bin/python"),
        environment="qa",
        run_id=_HELD_RUN_ID,
        selection_file=selection,
        browser="chromium",
        parallel_limit=4,
        boundary=_BOUNDARY,
    )

    assert cmd[0] == str(Path("/venv/bin/python"))
    assert cmd[-4:] == ["-n", "4", "--dist", "loadgroup"]
    assert "no:cacheprovider" in cmd
    assert cmd[-8:-4] == list(_BOUNDARY)
    # The project's own addopts apply to a run; only the collector clears them.
    assert "addopts=" not in cmd


@pytest.mark.parametrize(
    ("show_browser", "headed"),
    [(True, True), (False, False)],
    ids=["shown", "hidden"],
)
def test_pytest_command_adds_headed_only_for_a_shown_browser(
    tmp_path: Path, show_browser: bool, headed: bool
) -> None:
    cmd = pytest_command(
        "/venv/bin/python",
        environment="qa",
        run_id=_HELD_RUN_ID,
        selection_file=tmp_path / "selection.json",
        browser="chromium",
        parallel_limit=2,
        boundary=_BOUNDARY,
        show_browser=show_browser,
    )

    assert ("--headed" in cmd) is headed
    if headed:
        assert cmd.index("--headed") > cmd.index("--browser")


def test_pytest_command_hides_the_browser_unless_asked(tmp_path: Path) -> None:
    cmd = pytest_command(
        "/venv/bin/python",
        environment="qa",
        run_id=_HELD_RUN_ID,
        selection_file=tmp_path / "selection.json",
        browser="chromium",
        parallel_limit=2,
        boundary=_BOUNDARY,
    )

    assert "--headed" not in cmd
    assert cmd[cmd.index("--browser-mode") + 1] == "clean"


@pytest.mark.parametrize("mode", ["clean", "sign_in_profile", "my_browser"])
def test_pytest_command_always_passes_browser_mode(tmp_path: Path, mode: BrowserMode) -> None:
    cmd = pytest_command(
        "/venv/bin/python",
        environment="qa",
        run_id=_HELD_RUN_ID,
        selection_file=tmp_path / "selection.json",
        browser="chromium",
        parallel_limit=3,
        boundary=_BOUNDARY,
        browser_mode=mode,
    )

    idx = cmd.index("--browser-mode")
    assert cmd[idx + 1] == mode


def test_pytest_command_for_my_browser_uses_one_worker_and_headed(tmp_path: Path) -> None:
    cmd = pytest_command(
        "/venv/bin/python",
        environment="qa",
        run_id=_HELD_RUN_ID,
        selection_file=tmp_path / "selection.json",
        browser="chromium",
        parallel_limit=4,
        boundary=_BOUNDARY,
        show_browser=False,
        browser_mode="my_browser",
    )

    assert cmd[cmd.index("--browser-mode") + 1] == "my_browser"
    assert "--headed" in cmd
    assert cmd[cmd.index("-n") + 1] == "1"


@pytest.mark.parametrize(
    ("project_mode", "suite_mode", "run_mode", "expected"),
    [
        ("clean", None, None, "clean"),
        ("sign_in_profile", None, None, "sign_in_profile"),
        ("clean", "sign_in_profile", None, "sign_in_profile"),
        ("sign_in_profile", "my_browser", None, "my_browser"),
        ("sign_in_profile", "my_browser", "clean", "clean"),
        ("clean", None, "my_browser", "my_browser"),
    ],
    ids=[
        "project-default",
        "project-setting",
        "suite-beats-project",
        "suite-my-browser-beats-project",
        "run-beats-suite-and-project",
        "run-beats-project",
    ],
)
def test_effective_browser_mode_follows_run_then_suite_then_project(
    tmp_path: Path,
    project_mode: BrowserMode,
    suite_mode: BrowserMode | None,
    run_mode: BrowserMode | None,
    expected: BrowserMode,
) -> None:
    project = replace(
        _project(tmp_path), settings=ProjectSettings(name="Demo", browser_mode=project_mode)
    )
    suite = (
        None
        if suite_mode is None
        else Suite(name="Smoke", include=[PathEntry(path="sales")], browser_mode=suite_mode)
    )
    request = RunRequest(tmp_path, "qa", (), "label", suite=suite, browser_mode=run_mode)

    assert effective_browser_mode(request, project) == expected


def test_effective_browser_mode_falls_back_to_project_when_suite_has_none(tmp_path: Path) -> None:
    project = replace(
        _project(tmp_path), settings=ProjectSettings(name="Demo", browser_mode="sign_in_profile")
    )
    suite = Suite(name="Smoke", include=[PathEntry(path="sales")])
    request = RunRequest(tmp_path, "qa", (), "label", suite=suite)

    assert effective_browser_mode(request, project) == "sign_in_profile"


@pytest.mark.parametrize(
    ("project_mode", "suite_mode", "run_mode", "expected"),
    [
        ("clean", None, None, 4),
        ("sign_in_profile", None, None, 4),
        ("my_browser", None, None, 1),
        ("clean", "my_browser", None, 1),
        ("clean", None, "my_browser", 1),
    ],
    ids=["clean", "sign-in-profile", "project-my-browser", "suite-my-browser", "run-my-browser"],
)
def test_parallel_limit_is_forced_to_one_for_my_browser(
    tmp_path: Path,
    project_mode: BrowserMode,
    suite_mode: BrowserMode | None,
    run_mode: BrowserMode | None,
    expected: int,
) -> None:
    project = replace(
        _project(tmp_path),
        settings=ProjectSettings(name="Demo", parallel_limit=4, browser_mode=project_mode),
    )
    suite = (
        None
        if suite_mode is None
        else Suite(name="Smoke", include=[PathEntry(path="sales")], browser_mode=suite_mode)
    )
    request = RunRequest(
        tmp_path, "qa", (), "label", parallel_limit=4, suite=suite, browser_mode=run_mode
    )

    assert _checked_parallel_limit(request, project) == expected
    assert "one case at a time" in MY_BROWSER_ONE_AT_A_TIME


def test_my_browser_is_always_shown_ignoring_hide_and_missing_display(tmp_path: Path) -> None:
    project = replace(
        _project(tmp_path),
        settings=ProjectSettings(name="Demo", show_browser=False, browser_mode="clean"),
    )
    suite = Suite(name="Smoke", include=[PathEntry(path="sales")], browser_mode="my_browser")

    for request in (
        RunRequest(tmp_path, "qa", (), "label", show_browser=False, browser_mode="my_browser"),
        RunRequest(tmp_path, "qa", (), "label", show_browser=False, suite=suite),
    ):
        assert shown_browser(request, project, {}, platform="linux") == (True, None)


def _project_showing(root: Path, show_browser: bool) -> Project:
    return replace(_project(root), settings=ProjectSettings(name="Demo", show_browser=show_browser))


@pytest.mark.parametrize("project_setting", [True, False])
def test_the_browser_follows_the_project_setting_without_a_request_choice(
    tmp_path: Path, project_setting: bool
) -> None:
    project = _project_showing(tmp_path, project_setting)
    request = RunRequest(tmp_path, "qa", (), "label")

    shown = shown_browser(request, project, {}, platform="win32")

    assert shown == (project_setting, None)


@pytest.mark.parametrize("requested", [True, False])
def test_the_request_choice_beats_the_project_setting(tmp_path: Path, requested: bool) -> None:
    project = _project_showing(tmp_path, not requested)
    request = RunRequest(tmp_path, "qa", (), "label", show_browser=requested)

    assert shown_browser(request, project, {}, platform="darwin") == (requested, None)


def test_a_shown_browser_on_linux_without_a_display_is_hidden_with_a_note(
    tmp_path: Path,
) -> None:
    project = _project_showing(tmp_path, True)

    for request in (
        RunRequest(tmp_path, "qa", (), "label"),
        RunRequest(tmp_path, "qa", (), "label", show_browser=True),
    ):
        assert shown_browser(request, project, {}, platform="linux") == (False, NO_DISPLAY_NOTE)


def test_a_hidden_browser_on_linux_without_a_display_needs_no_note(tmp_path: Path) -> None:
    request = RunRequest(tmp_path, "qa", (), "label", show_browser=False)

    assert shown_browser(request, _project_showing(tmp_path, True), {}, platform="linux") == (
        False,
        None,
    )


def test_a_shown_browser_on_linux_with_a_display_stays_shown(tmp_path: Path) -> None:
    request = RunRequest(tmp_path, "qa", (), "label")

    shown = shown_browser(
        request,
        _project_showing(tmp_path, True),
        {"WAYLAND_DISPLAY": "wayland-0"},
        platform="linux",
    )

    assert shown == (True, None)


def test_match_selection_returns_the_selected_entries_in_catalogue_order() -> None:
    catalogue = [_entry("ORD-1"), _entry("ORD-2", "card"), _entry("ORD-2", "wallet")]

    matched = match_selection(catalogue, (("ORD-2", "wallet"), ("ORD-1", "")))

    assert [(e.case_id, e.variant_id) for e in matched] == [("ORD-1", ""), ("ORD-2", "wallet")]


@pytest.mark.parametrize(
    ("catalogue", "selection", "expected"),
    [
        (
            [_entry("ORD-1")],
            (("ORD-1", ""), ("ORD-9", "")),
            "selection pairs matched no collected case: ORD-9",
        ),
        (
            [_entry("ORD-1", "card")],
            (("ORD-1", ""),),
            "selection pairs matched no collected case: ORD-1",
        ),
        (
            [_entry("ORD-1"), _entry("ORD-1")],
            (("ORD-1", ""),),
            "selection pairs matched more than one collected case: ORD-1",
        ),
        (
            [_entry("ORD-1")],
            (("ORD-1", ""), ("ORD-1", "")),
            "duplicate",
        ),
    ],
    ids=["unknown-case", "missing-variant", "ambiguous", "duplicate-pair"],
)
def test_match_selection_refuses_pairs_that_match_nothing_or_several(
    catalogue: list[CatalogueEntry],
    selection: tuple[tuple[str, str], ...],
    expected: str,
) -> None:
    with pytest.raises(RunStartError, match=expected):
        match_selection(catalogue, selection)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"environment": "staging"}, "Unknown environment; available environments: qa"),
        ({"selection": ()}, "No cases selected"),
        ({"parallel_limit": 0}, "Parallel limit must be between 1 and 32"),
        ({"parallel_limit": 33}, "Parallel limit must be between 1 and 32"),
        ({"browser": "lynx"}, "Unknown browser 'lynx'"),
        ({"browser_mode": "invalid"}, "Unknown browser mode 'invalid'"),
    ],
    ids=[
        "unknown-environment",
        "empty-selection",
        "limit-zero",
        "limit-too-high",
        "browser",
        "browser-mode",
    ],
)
def test_start_run_refuses_a_bad_request_before_writing_anything(
    tmp_path: Path, changes: dict[str, object], expected: str
) -> None:
    root = _write_project(tmp_path / "project")
    work = tmp_path / "work"
    fields: dict[str, object] = {
        "project_root": root,
        "environment": "qa",
        "selection": (("ORD-1", ""),),
        "label": "1 case",
        **changes,
    }
    request = RunRequest(**fields)  # type: ignore[arg-type]

    with pytest.raises(RunStartError, match=expected):
        start_run(request, environ=_folder_env(tmp_path, work))

    assert not database_path(work).exists()


@pytest.mark.parametrize(
    ("changes", "shown"),
    [
        ({"browser": "abcd1234"}, "Unknown browser '****'"),
        ({"browser_mode": "abcd1234"}, "Unknown browser mode '****'"),
        ({"environment": "staging"}, "available environments: ****, qa"),
    ],
    ids=["browser", "browser-mode", "environment-names"],
)
def test_start_run_masks_secret_values_in_a_refused_request(
    tmp_path: Path, changes: dict[str, object], shown: str
) -> None:
    root = _write_project(tmp_path / "project")
    for env_name in ("qa", "abcd1234"):
        (root / "environments" / f"{env_name}.yaml").write_text(
            "production: false\napps:\n  shop:\n    secrets: [QA_TOKEN]\n", encoding="utf-8"
        )
    (root / "apps" / "shop").mkdir(parents=True)
    work = tmp_path / "work"
    fields: dict[str, object] = {
        "project_root": root,
        "environment": "qa",
        "selection": (("ORD-1", ""),),
        "label": "1 case",
        **changes,
    }
    request = RunRequest(**fields)  # type: ignore[arg-type]
    environ = {**_folder_env(tmp_path, work), "QA_TOKEN": "abcd1234"}

    with pytest.raises(RunStartError) as excinfo:
        start_run(request, environ=environ)

    assert shown in str(excinfo.value)
    assert "abcd1234" not in str(excinfo.value)


def test_start_run_masks_secret_values_in_unmatched_selection_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_project(tmp_path / "project")
    (root / "apps" / "shop").mkdir(parents=True)
    (root / "environments" / "qa.yaml").write_text(
        "production: false\napps:\n  shop:\n    secrets: [QA_TOKEN]\n", encoding="utf-8"
    )
    monkeypatch.setattr(runner, "collect_catalogue", lambda *_args, **_kwargs: [_entry("ORD-1")])
    work = tmp_path / "work"
    request = RunRequest(root, "qa", (("ORD-98765432", ""),), "1 case")
    environ = {**_folder_env(tmp_path, work), "QA_TOKEN": "98765432"}

    with pytest.raises(RunStartError) as excinfo:
        start_run(request, environ=environ)

    assert "ORD-****" in str(excinfo.value)
    assert "98765432" not in str(excinfo.value)
    assert not database_path(work).exists()


def test_start_run_refuses_a_work_folder_inside_the_project(tmp_path: Path) -> None:
    root = _write_project(tmp_path / "project")
    request = RunRequest(root, "qa", (("ORD-1", ""),), "1 case")

    with pytest.raises(RunStartError, match="Work folder must not be inside the project folder"):
        start_run(request, environ=_folder_env(tmp_path, root / "work"))

    assert not (root / "work").exists()


def test_start_run_refuses_a_variant_id_holding_a_secret_before_writing_anything(
    tmp_path: Path,
) -> None:
    root = _write_project(tmp_path / "project")
    (root / "apps" / "shop").mkdir(parents=True)
    (root / "environments" / "qa.yaml").write_text(
        "production: false\napps:\n  shop:\n    secrets: [QA_TOKEN]\n", encoding="utf-8"
    )
    work = tmp_path / "work"
    request = RunRequest(
        root,
        "qa",
        (("ORD-1", "plain"), ("ORD-2", "card-abcd1234"), ("ORD-3", "x-abcd1234-y")),
        "3 cases",
    )
    environ = {**_folder_env(tmp_path, work), "QA_TOKEN": "abcd1234"}

    # A python that cannot start keeps this test from starting a collector if the check is missed.
    with pytest.raises(RunStartError) as excinfo:
        start_run(request, python=tmp_path / "no-python", environ=environ)

    message = str(excinfo.value)
    assert message.startswith("A parametrized variant id contains a secret value")
    assert message.endswith(": ORD-2, ORD-3")
    assert "abcd1234" not in message
    assert not database_path(work).exists()
    assert not (work / "runs").exists()


def test_start_run_names_the_run_holding_the_lock(tmp_path: Path) -> None:
    root = _write_project(tmp_path / "project")
    work = tmp_path / "work"
    request = RunRequest(root, "qa", (("ORD-1", ""),), "1 case")

    with RunLock(work, _HELD_RUN_ID), pytest.raises(RunStartError) as excinfo:
        start_run(request, environ=_folder_env(tmp_path, work))

    assert str(excinfo.value) == (
        f"A run is already in progress in this work folder: {_HELD_RUN_ID}"
    )
    assert excinfo.value.holder == _HELD_RUN_ID
    assert not database_path(work).exists()


def test_start_run_names_the_run_this_process_is_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_project(tmp_path / "project")
    work = tmp_path / "work"
    monkeypatch.setattr(run_claims, "_CLAIMS", {run_claims._work_key(work): _HELD_RUN_ID})
    request = RunRequest(root, "qa", (("ORD-1", ""),), "1 case")

    with pytest.raises(RunStartError) as excinfo:
        start_run(request, environ=_folder_env(tmp_path, work))

    assert excinfo.value.holder == _HELD_RUN_ID


_BLOCKED_ENVIRONMENTS = {
    "missing-secret": (
        "apps:\n  shop:\n    api_url: https://shop.example\n    secrets: [QA_TOKEN]\n",
        "Missing secrets for qa: QA_TOKEN",
    ),
    "app-without-address": (
        "apps:\n  shop: {}\n",
        "Apps with neither ui_url nor api_url in qa: shop",
    ),
    "production": (
        "production: true\napps:\n  shop:\n    api_url: https://shop.example\n",
        "qa is a production environment; cases not tagged read_only: ORD-1",
    ),
}


@pytest.mark.parametrize(
    ("environment", "problem"),
    list(_BLOCKED_ENVIRONMENTS.values()),
    ids=list(_BLOCKED_ENVIRONMENTS),
)
def test_start_run_refuses_what_the_summary_blocks_before_recording_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: str, problem: str
) -> None:
    root = _write_project(tmp_path / "project")
    (root / "apps" / "shop").mkdir(parents=True)
    (root / "environments" / "qa.yaml").write_text(environment, encoding="utf-8")
    work = tmp_path / "work"
    entry = _entry("ORD-1").model_copy(update={"apps": ["shop"]})
    monkeypatch.setattr(runner, "collect_catalogue", lambda *_args, **_kwargs: [entry])
    request = RunRequest(root, "qa", (("ORD-1", ""),), "1 case")

    with pytest.raises(RunStartError) as excinfo:
        start_run(request, python=tmp_path / "no-python", environ=_folder_env(tmp_path, work))

    assert str(excinfo.value) == problem
    assert not database_path(work).exists()
    assert not list(work.rglob("selection.json"))


def test_start_run_reports_a_broken_project_without_its_path(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    request = RunRequest(root, "qa", (("ORD-1", ""),), "1 case")

    with pytest.raises(RunStartError) as excinfo:
        start_run(request, environ=_folder_env(tmp_path, tmp_path / "work"))

    assert str(excinfo.value) == "automation.yaml: file not found"


def _seed_running_run(work: Path, run_id: str) -> None:
    db_path = database_path(work)
    ensure_database(db_path)
    RunRecorder(db_path, run_id, run_files_dir(work, run_id), Masker([])).create_run(
        RunMetadata(
            run_id=run_id,
            machine="host",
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


def _run_state(work: Path, run_id: str) -> str:
    conn = connect_database(database_path(work))
    try:
        row = conn.execute("SELECT state FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    finally:
        conn.close()
    return str(row["state"])


def test_a_refused_selection_closes_abandoned_runs_without_recording_a_new_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_project(tmp_path / "project")
    work = tmp_path / "work"
    _seed_running_run(work, _ABANDONED_RUN_ID)
    monkeypatch.setattr(runner, "collect_catalogue", lambda *_args, **_kwargs: [_entry("ORD-1")])
    request = RunRequest(root, "qa", (("ORD-2", ""),), "1 case")

    with pytest.raises(RunStartError, match="The selection does not match the cases on disk"):
        start_run(request, environ=_folder_env(tmp_path, work))

    assert _run_state(work, _ABANDONED_RUN_ID) == "interrupted"
    with closing(connect_database(database_path(work))) as conn:
        assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    assert not list(work.rglob("selection.json"))


def test_dashboard_start_up_closes_abandoned_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_project(tmp_path / "project")
    work = tmp_path / "work"
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(work))
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(tmp_path / "output"))
    _seed_running_run(work, _ABANDONED_RUN_ID)
    served: list[int] = []
    monkeypatch.setattr(nicegui_app, "on_startup", lambda _handler: None)
    monkeypatch.setattr(dashboard_app, "build_dashboard", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(ui, "run", lambda **kwargs: served.append(kwargs["port"]))

    dashboard_app.run_dashboard(root, 8765, open_browser=False)

    assert served == [8765]
    assert _run_state(work, _ABANDONED_RUN_ID) == "interrupted"


def test_dashboard_start_up_logs_a_failed_recovery_quietly(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "project"
    root.mkdir()

    with caplog.at_level(logging.WARNING, logger="sta_fw.dashboard.app"):
        assert _recover_abandoned_runs_on_start(root) == []

    assert "Closing abandoned runs failed: automation.yaml: file not found" in caplog.text
    assert str(tmp_path) not in caplog.text


class _ExitedTree:
    stdout: IO[bytes] | None = None

    def poll(self) -> int | None:
        return 1

    def kill_tree(self) -> bool:
        return True

    def kill_leftovers(self) -> bool:
        return True

    def close(self, *, close_streams: bool = True) -> None:
        del close_streams


class _UnwritableEndRecorder:
    run_id = _HELD_RUN_ID
    db_path = Path("history.sqlite")
    files_dir = Path("no-such-run-files")
    end_recorded = False

    def read_run_state(self) -> tuple[str, str | None]:
        return ("running", None)

    def finish_run(self, exit_code: int, **_kwargs: object) -> tuple[str, str | None]:
        del exit_code
        return ("error", "Failed to finalise run: OperationalError: database is locked")


@pytest.mark.parametrize("survives", [True, False], ids=["survives", "retry-stops-it"])
def test_stop_reports_a_descendant_only_if_it_survives_the_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, survives: bool
) -> None:
    controller_killed = threading.Event()
    attempts: list[bool] = []

    class Tree(_ExitedTree):
        def poll(self) -> int | None:
            return 1 if controller_killed.is_set() else None

        def kill_tree(self) -> bool:
            ended = bool(attempts) and not survives
            attempts.append(ended)
            controller_killed.set()
            return ended

        def kill_leftovers(self) -> bool:
            return self.kill_tree() if sys.platform == "win32" else True

    work = tmp_path / "work"
    _seed_running_run(work, _HELD_RUN_ID)
    recorder = RunRecorder(
        database_path(work), _HELD_RUN_ID, run_files_dir(work, _HELD_RUN_ID), Masker([])
    )
    monkeypatch.setattr(runner, "publish_run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner, "save_run_backup", lambda *_args, **_kwargs: None)
    run = RunningRun(
        _HELD_RUN_ID,
        cast(ProcessTree, Tree()),
        recorder,
        Masker([]),
        folders=Folders(tmp_path, tmp_path / "output", work),
        project=_project(tmp_path),
        environment="qa",
        environ={},
        on_finished=lambda: None,
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        stopping = pool.submit(run.stop)
        try:
            assert controller_killed.wait(5)
        finally:
            run._begin()
        assert stopping.result(timeout=5) == "stopped"

    assert attempts[:2] == [False, not survives]
    assert _run_state(work, _HELD_RUN_ID) == "stopped"
    assert run.end_note == ("Some processes of this run could not be stopped" if survives else None)


def test_a_run_end_that_could_not_be_recorded_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_publish(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("A run whose end is not recorded is not published")

    monkeypatch.setattr(runner, "publish_run", _no_publish)
    monkeypatch.setattr(runner, "save_run_backup", lambda *_args, **_kwargs: None)
    run = RunningRun(
        _HELD_RUN_ID,
        cast(ProcessTree, _ExitedTree()),
        cast(RunRecorder, _UnwritableEndRecorder()),
        Masker([]),
        folders=cast(Folders, object()),
        project=_project(tmp_path),
        environment="qa",
        environ={},
        on_finished=lambda: None,
    )

    run._begin()

    assert run.wait(timeout=30.0) == "error"
    assert run.end_note == (
        "The end of the run could not be recorded; the run history shows it as running: "
        "Failed to finalise run: OperationalError: database is locked"
    )


class _OutputTree(_ExitedTree):
    def __init__(self, output: bytes) -> None:
        self.stdout = io.BytesIO(output)


class _TailRecorder(_UnwritableEndRecorder):
    def __init__(self) -> None:
        self.output_tail: object = None

    def finish_run(self, exit_code: int, **kwargs: object) -> tuple[str, str | None]:
        del exit_code
        self.output_tail = kwargs["output_tail"]
        return ("failed", None)


def test_the_kept_output_masks_secret_values_read_at_the_start_and_at_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pytest reads .env when it starts, after the starter read it; a value changed in between
    # is masked all the same.
    monkeypatch.setattr(runner, "save_run_backup", lambda *_args, **_kwargs: None)
    root = _write_project(tmp_path / "project")
    (root / ".env").write_text("QA_TOKEN=changed-token-2\n", encoding="utf-8")
    recorder = _TailRecorder()
    run = RunningRun(
        _HELD_RUN_ID,
        cast(ProcessTree, _OutputTree(b"token start-token-1 then changed-token-2\n")),
        cast(RunRecorder, recorder),
        Masker(["start-token-1"], root),
        folders=cast(Folders, object()),
        project=_project(root),
        environment="qa",
        environ={},
        on_finished=lambda: None,
    )

    run._begin()

    assert run.wait(timeout=30.0) == "failed"
    assert recorder.output_tail == "token **** then ****"
    assert run.output_tail() == "token **** then ****\n"


def _backup_note(work: Path, run_id: str) -> str | None:
    conn = connect_database(database_path(work))
    try:
        row = conn.execute("SELECT backup_note FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    finally:
        conn.close()
    value: str | None = row["backup_note"]
    return value


@pytest.mark.parametrize("fails", [True, False], ids=["backup-fails", "backup-written"])
def test_a_run_the_starter_finalises_keeps_its_backup_note_in_the_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    work = tmp_path / "work"
    _seed_running_run(work, _HELD_RUN_ID)
    monkeypatch.setattr(runner, "publish_run", lambda *_args, **_kwargs: None)
    if fails:

        def _fail(*_args: object, **_kwargs: object) -> Path:
            raise BackupError("Disk full near synthetic-token-1")

        monkeypatch.setattr("sta_fw.backup.write_backup", _fail)
    masker = Masker(["synthetic-token-1"])
    run = RunningRun(
        _HELD_RUN_ID,
        cast(ProcessTree, _ExitedTree()),
        RunRecorder(database_path(work), _HELD_RUN_ID, run_files_dir(work, _HELD_RUN_ID), masker),
        masker,
        folders=Folders(tmp_path / "output", tmp_path / "output" / "Demo", work),
        project=_project(_write_project(tmp_path / "project")),
        environment="qa",
        environ={},
        on_finished=lambda: None,
    )

    run._begin()

    assert run.wait(timeout=30.0) == "error"
    expected = "Backup failed: Disk full near ****" if fails else None
    assert run.backup_note == expected
    assert _backup_note(work, _HELD_RUN_ID) == expected


def test_finalise_clears_the_waiting_files_a_stopped_case_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    _seed_running_run(work, _HELD_RUN_ID)
    monkeypatch.setattr(runner, "publish_run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner, "save_run_backup", lambda *_args, **_kwargs: None)
    files_dir = run_files_dir(work, _HELD_RUN_ID)
    WaitingRequest.open(
        files_dir,
        new_waiting_key(),
        case_id="ORD-1",
        variant_id="",
        case_title="Place an order",
        app="shop",
        blocker="A one-time code is needed",
        screenshot=b"png-bytes",
    )
    (files_dir / "keep.txt").write_text("keep", encoding="utf-8")
    run = RunningRun(
        _HELD_RUN_ID,
        cast(ProcessTree, _ExitedTree()),
        RunRecorder(database_path(work), _HELD_RUN_ID, files_dir, Masker([])),
        Masker([]),
        folders=Folders(tmp_path / "output", tmp_path / "output" / "Demo", work),
        project=_project(_write_project(tmp_path / "project")),
        environment="qa",
        environ={},
        on_finished=lambda: None,
    )

    run._begin()
    run.wait(timeout=30.0)

    assert list((files_dir / WAITING_DIRNAME).iterdir()) == []
    assert (files_dir / "keep.txt").is_file()


@pytest.mark.parametrize("linked", [False, True], ids=["file", "link"])
def test_finalise_removes_the_sign_in_profile_copy_but_never_through_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    # A Stop ends pytest before its own cleanup could remove the copy.
    work = tmp_path / "work"
    _seed_running_run(work, _HELD_RUN_ID)
    monkeypatch.setattr(runner, "publish_run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner, "save_run_backup", lambda *_args, **_kwargs: None)
    files_dir = run_files_dir(work, _HELD_RUN_ID)
    files_dir.mkdir(parents=True, exist_ok=True)
    copy = files_dir / PROFILE_STATE_FILENAME
    outside = tmp_path / "outside.json"
    outside.write_text('{"cookies": []}', encoding="utf-8")
    if linked:
        copy.symlink_to(outside)
    else:
        copy.write_text('{"cookies": [], "origins": []}', encoding="utf-8")
    run = RunningRun(
        _HELD_RUN_ID,
        cast(ProcessTree, _ExitedTree()),
        RunRecorder(database_path(work), _HELD_RUN_ID, files_dir, Masker([])),
        Masker([]),
        folders=Folders(tmp_path / "output", tmp_path / "output" / "Demo", work),
        project=_project(_write_project(tmp_path / "project")),
        environment="qa",
        environ={},
        on_finished=lambda: None,
    )

    run._begin()
    run.wait(timeout=30.0)

    assert copy.is_symlink() is linked
    assert copy.exists() is linked
    assert outside.read_text(encoding="utf-8") == '{"cookies": []}'


@pytest.mark.parametrize(
    "work_setting",
    ["${OneDrive}/sta-fw/work", "ONEDRIVE_PATH/sta-fw/work"],
    ids=["mixed-case-variable", "path-inside"],
)
def test_start_run_checks_folders_with_the_callers_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, work_setting: str
) -> None:
    # On Windows the secret names the child sees are upper-cased; folder settings and the
    # OneDrive check still read the caller's names, as the dashboard and the plugin do.
    monkeypatch.setattr(
        runner, "caller_environment", lambda environ: {k.upper(): v for k, v in environ.items()}
    )

    def not_reached(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the run went past the folder check")

    monkeypatch.setattr(runner, "collect_catalogue", not_reached)
    root = _write_project(tmp_path / "project")
    onedrive = tmp_path / "OneDrive"
    environ = {
        "OneDrive": str(onedrive),
        "STA_FW_WORK_FOLDER": work_setting.replace("ONEDRIVE_PATH", str(onedrive)),
        "STA_FW_OUTPUT_FOLDER": str(tmp_path / "output"),
    }

    with pytest.raises(RunStartError, match="Work folder must not be inside a OneDrive folder"):
        start_run(RunRequest(root, "qa", (("ORD-1", ""),), "1 case"), environ=environ)

    assert not onedrive.exists()


def test_start_run_refuses_a_secret_too_short_to_mask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_project(tmp_path / "project")
    (root / "apps" / "shop").mkdir(parents=True)
    (root / "environments" / "qa.yaml").write_text(
        "apps:\n  shop:\n    api_url: https://shop.example\n    secrets: [QA_PIN]\n",
        encoding="utf-8",
    )
    work = tmp_path / "work"
    entry = _entry("ORD-1").model_copy(update={"apps": ["shop"]})
    monkeypatch.setattr(runner, "collect_catalogue", lambda *_args, **_kwargs: [entry])
    environ = {**_folder_env(tmp_path, work), "QA_PIN": "q7z"}

    with pytest.raises(RunStartError) as excinfo:
        start_run(RunRequest(root, "qa", (("ORD-1", ""),), "1 case"), environ=environ)

    assert str(excinfo.value).startswith("Secrets of qa shorter than 4 characters: QA_PIN;")
    assert "q7z" not in str(excinfo.value)
    assert not database_path(work).exists()


def test_start_run_records_browser_mode_and_forces_my_browser_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_project(tmp_path / "project")
    work = tmp_path / "work"
    started_cmds: list[list[str]] = []

    def fake_start(cmd: list[str], **_kwargs: object) -> ProcessTree:
        started_cmds.append(list(cmd))
        return cast(ProcessTree, _ExitedTree())

    monkeypatch.setattr(runner, "collect_catalogue", lambda *_args, **_kwargs: [_entry("ORD-1")])
    monkeypatch.setattr(ProcessTree, "start", staticmethod(fake_start))
    monkeypatch.setattr(runner, "publish_run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner, "save_run_backup", lambda *_args, **_kwargs: None)
    request = RunRequest(
        root,
        "qa",
        (("ORD-1", ""),),
        "1 case",
        parallel_limit=4,
        show_browser=False,
        browser_mode="my_browser",
    )

    run = start_run(request, environ=_folder_env(tmp_path, work))
    run.wait(timeout=10.0)

    assert len(started_cmds) == 1
    cmd = started_cmds[0]
    assert cmd[cmd.index("--browser-mode") + 1] == "my_browser"
    assert "--headed" in cmd
    assert cmd[cmd.index("-n") + 1] == "1"
    assert run.start_note is None

    with closing(connect_database(database_path(work))) as conn:
        row = conn.execute(
            "SELECT parallel_limit, browser_visible, browser_mode FROM runs WHERE run_id = ?",
            (run.run_id,),
        ).fetchone()
    assert row is not None
    assert row["parallel_limit"] == 1
    assert row["browser_visible"] == 1
    assert row["browser_mode"] == "my_browser"

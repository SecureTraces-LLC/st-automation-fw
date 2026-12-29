from __future__ import annotations

import io
import signal
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from sta_fw import cli, setup_checks
from sta_fw.config import BrowserMode, Project
from sta_fw.folders import Folders
from sta_fw.handover import WaitingRequest, new_waiting_key
from sta_fw.masking import Masker
from sta_fw.run_progress import RunSnapshot
from sta_fw.run_request import RunRequest, RunStartError
from sta_fw.runner import RunningRun
from sta_fw.setup_checks import CheckResult, CheckStatus, InstallFix
from sta_fw.tools import TESTED_ALLURE_VERSION


@pytest.mark.parametrize("hangup", ["default", "ignored", "custom"])
def test_run_only_handles_hangup_when_it_owns_the_handler(hangup: str) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows has no SIGHUP")

    def custom(_signum: int, _frame: object) -> None:
        pass

    handlers: dict[str, signal.Handlers | Callable[[int, object], None]] = {
        "default": signal.SIG_DFL,
        "ignored": signal.SIG_IGN,
        "custom": custom,
    }
    initial = handlers[hangup]
    previous = signal.signal(signal.SIGHUP, initial)
    try:
        with cli._stop_signals_interrupt():
            expected = cli._raise_interrupt if hangup == "default" else initial
            assert signal.getsignal(signal.SIGHUP) is expected

            with cli._stopping():
                expected = cli._wait_for_the_stop if hangup == "default" else initial
                assert signal.getsignal(signal.SIGHUP) is expected

            with pytest.raises(KeyboardInterrupt):
                signal.raise_signal(signal.SIGTERM)
            assert signal.getsignal(signal.SIGHUP) is expected
        assert signal.getsignal(signal.SIGHUP) is initial
    finally:
        signal.signal(signal.SIGHUP, previous)


@pytest.mark.parametrize(("status", "code"), [("ok", 0), ("warning", 0), ("failed", 1)])
def test_check_reports_status_and_fix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: CheckStatus,
    code: int,
) -> None:
    (tmp_path / "environments").mkdir()
    (tmp_path / "automation.yaml").write_text("name: CLI Example\n", encoding="utf-8")
    (tmp_path / "environments/qa.yaml").write_text("apps: {}\n", encoding="utf-8")

    def setup(project: Project, folders: Folders) -> list[CheckResult]:
        assert project.root == tmp_path
        assert folders.work != folders.output
        return [CheckResult("Chromium", status, "Browser result", "Try this fix")]

    monkeypatch.setattr(setup_checks, "run_checks", setup)
    assert cli.main(["check", "--project", str(tmp_path)]) == code

    stdout = capsys.readouterr().out
    assert f"[{status.upper()}] Chromium: Browser result" in stdout
    assert "Try this fix" in stdout
    assert f"{code} failed" in stdout


@pytest.mark.parametrize("exit_code", [0, 2], ids=["starts", "invalid-port"])
def test_dashboard_subcommand_passes_dashboard_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    from sta_fw.dashboard import __main__ as dashboard

    calls: list[tuple[Path, int, bool]] = []

    def run_dashboard(project_root: Path, port: int, *, open_browser: bool) -> None:
        calls.append((project_root, port, open_browser))

    monkeypatch.setattr(dashboard, "run_dashboard", run_dashboard)
    args = [
        "--project",
        str(tmp_path),
        "dashboard",
        "--port",
        "12345" if exit_code == 0 else "80",
        "--no-browser",
    ]
    if exit_code == 0:
        assert cli.main(args) == 0
        assert calls == [(tmp_path, 12345, False)]
    else:
        with pytest.raises(SystemExit) as exc:
            cli.main(args)
        assert exc.value.code == exit_code
        assert not calls


def test_check_without_a_project_reports_configuration_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    assert cli.main(["check"]) == 1

    assert "[FAILED] Configuration: automation.yaml: file not found" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("tty", "answers", "installed", "check_count"),
    [
        (True, "y\ny\n", ["Bun", "Allure"], 3),
        (True, "y\nn\n", ["Bun"], 3),
        (True, "y\n", ["Bun"], 3),
        (True, "n\n", [], 2),
        (False, "y\n", [], 1),
    ],
    ids=["approve-bun-then-allure", "decline-allure", "eof-at-allure", "decline", "refuse-non-tty"],
)
def test_check_fix_requires_explicit_terminal_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tty: bool,
    answers: str,
    installed: list[str],
    check_count: int,
) -> None:
    (tmp_path / "environments").mkdir()
    (tmp_path / "automation.yaml").write_text("name: CLI Example\n", encoding="utf-8")
    (tmp_path / "environments/qa.yaml").write_text("apps: {}\n", encoding="utf-8")
    stdin = io.StringIO(answers)
    monkeypatch.setattr(stdin, "isatty", lambda: tty)
    monkeypatch.setattr(sys, "stdin", stdin)
    calls: list[InstallFix] = []
    checks = 0
    bun_command = "curl -fsSL https://bun.com/install | bash"
    bun = InstallFix("Bun", bun_command, ("/bin/sh", "-c", bun_command))
    package = f"allure@{TESTED_ALLURE_VERSION}"
    allure = InstallFix("Allure", f"bun install -g {package}", ("bun", "install", "-g", package))

    def setup(_project: Project, _folders: Folders) -> list[CheckResult]:
        nonlocal checks
        checks += 1
        if bun not in calls:
            return [CheckResult("Bun", "warning", "Missing", install=bun)]
        if allure not in calls:
            return [
                CheckResult("Bun", "ok", "Installed"),
                CheckResult("Allure", "warning", "Missing", install=allure),
            ]
        return [CheckResult("Bun", "ok", "Installed"), CheckResult("Allure", "ok", "Installed")]

    def install(fix: InstallFix, _root: Path, emit: Callable[[str], None]) -> None:
        calls.append(fix)
        emit(f"Fake {fix.tool} output\n")

    monkeypatch.setattr(setup_checks, "run_checks", setup)
    monkeypatch.setattr(cli, "run_install_fix", install)
    assert cli.main(["check", "--fix", "--project", str(tmp_path)]) == 0

    capture = capsys.readouterr()
    assert [fix.tool for fix in calls] == installed
    assert checks == check_count
    assert bun.command in capture.out
    assert ("Run this? [y/N]" in capture.out) == tty
    if "Bun" in installed:
        assert capture.out.index(bun.command) < capture.out.index("Fake Bun output")
        assert capture.out.index("Fake Bun output") < capture.out.index(allure.command)
        assert capture.out.count("Run this? [y/N]") == 2
    if "Allure" in installed:
        assert capture.out.index(allure.command) < capture.out.index("Fake Allure output")
        assert "[OK] Allure: Installed" in capture.out
    else:
        assert "Fake Allure output" not in capture.out
    if not tty:
        assert "requires a terminal" in capture.err
        assert stdin.tell() == 0


@pytest.mark.parametrize(
    ("args", "shown"),
    [
        (["new-project", "client"], Path("client")),
        (["new-project", "client", "--project", "projects"], Path("projects", "client")),
    ],
    ids=["folder", "folder-under-project"],
)
def test_new_project_names_the_folder_as_it_was_typed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    shown: Path,
) -> None:
    created: list[Path] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "create_project", lambda destination, **_: created.append(destination))

    assert cli.main(args) == 0

    assert capsys.readouterr().out == f"Created {shown}\n"
    assert created == [tmp_path / shown]


class _EndedRun:
    run_id = "20261217T090000Z_HOST_ended1"
    end_note = "The end of the run could not be recorded; the run history shows it as running"
    backup_note = "Backup failed: the output folder is not writable"
    start_note = None

    def poll(self) -> bool:
        return False

    def wait(self, timeout: float | None = None) -> str:
        del timeout
        return "error"

    def progress(self) -> None:
        return None


def test_run_end_prints_why_the_end_or_the_backup_was_not_written(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli._follow(cast(RunningRun, _EndedRun()), Masker([])) == 1

    lines = capsys.readouterr().out.splitlines()
    assert lines[-2:] == [_EndedRun.end_note, _EndedRun.backup_note]


def _ended_snapshot(backup_note: str | None) -> RunSnapshot:
    return RunSnapshot(
        run_id=_EndedRun.run_id,
        state="passed",
        reason=None,
        publish_state="published",
        publish_reason=None,
        backup_note=backup_note,
        environment="qa",
        selection="1 case",
        started_at=datetime(2026, 12, 17, 9, 0, tzinfo=UTC),
        finished_at=datetime(2026, 12, 17, 9, 1, tzinfo=UTC),
        counts=(("passed", 1),),
        cases=(),
        serial_keys=(),
    )


class _PluginBackedUpRun:
    """A run whose end and backup pytest's plugin recorded, so its starter holds no notes."""

    run_id = _EndedRun.run_id
    end_note = None
    backup_note = None
    start_note: str | None = None

    def __init__(self, snapshot: RunSnapshot) -> None:
        self.snapshot = snapshot

    def poll(self) -> bool:
        return False

    def wait(self, timeout: float | None = None) -> str:
        del timeout
        return "passed"

    def progress(self) -> RunSnapshot:
        return self.snapshot


@pytest.mark.parametrize(
    ("backup_note", "printed"),
    [
        ("Backup failed: Disk full near synthetic-token-1", ["Backup failed: Disk full near ****"]),
        (None, []),
    ],
    ids=["backup-failed", "backup-written"],
)
def test_run_end_prints_the_backup_note_from_the_history(
    capsys: pytest.CaptureFixture[str], backup_note: str | None, printed: list[str]
) -> None:
    run = _PluginBackedUpRun(_ended_snapshot(backup_note))

    assert cli._follow(cast(RunningRun, run), Masker(["synthetic-token-1"])) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"Run {_EndedRun.run_id} started"
    assert lines[1].startswith(f"Run {_EndedRun.run_id} passed (1 passed)")
    assert lines[2:] == printed


def _run_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> list[RunRequest]:
    (tmp_path / "automation.yaml").write_text("name: Demo\n", encoding="utf-8")
    (tmp_path / "environments").mkdir()
    (tmp_path / "environments" / "qa.yaml").write_text("apps: {}\n", encoding="utf-8")
    (tmp_path / "selection.json").write_text(
        '[{"case_id": "ORD-1", "variant_id": ""}]', encoding="utf-8"
    )
    requests: list[RunRequest] = []

    def start_run(request: RunRequest) -> RunningRun:
        requests.append(request)
        raise RunStartError("stop here")

    monkeypatch.setattr(cli, "start_run", start_run)
    code = cli.main(
        ["--project", str(tmp_path), "run", "--env", "qa", "--selection", "selection.json", *flags]
    )
    assert code == 2
    return requests


@pytest.mark.parametrize(
    ("flags", "expected"),
    [([], None), (["--show-browser"], True), (["--hide-browser"], False)],
    ids=["project-setting", "shown", "hidden"],
)
def test_run_passes_the_browser_choice_to_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], expected: bool | None
) -> None:
    [request] = _run_with(tmp_path, monkeypatch, flags)

    assert request.show_browser is expected


def test_run_refuses_both_browser_flags_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        _run_with(tmp_path, monkeypatch, ["--show-browser", "--hide-browser"])

    assert exit_info.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([], None),
        (["--browser-mode", "clean"], "clean"),
        (["--browser-mode", "sign_in_profile"], "sign_in_profile"),
        (["--browser-mode", "my_browser"], "my_browser"),
    ],
    ids=["default", "clean", "sign-in-profile", "my-browser"],
)
def test_run_passes_the_browser_mode_to_the_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    expected: BrowserMode | None,
) -> None:
    [request] = _run_with(tmp_path, monkeypatch, flags)

    assert request.browser_mode == expected


def test_run_refuses_an_unknown_browser_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        _run_with(tmp_path, monkeypatch, ["--browser-mode", "invalid"])

    assert exit_info.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_run_help_lists_browser_mode_next_to_show_browser(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["run", "--help"])

    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "--browser-mode {clean,sign_in_profile,my_browser}" in help_text
    assert help_text.index("--show-browser") < help_text.index("--browser-mode")


class _WaitingRun:
    run_id = "20261218T090000Z_HOST_waiter"

    def __init__(self, files_dir: Path) -> None:
        self.files_dir = files_dir


def _wait(files_dir: Path, case_id: str, variant_id: str, blocker: str) -> WaitingRequest:
    return WaitingRequest.open(
        files_dir,
        new_waiting_key(),
        case_id=case_id,
        variant_id=variant_id,
        case_title="Place an order",
        app="shop",
        blocker=blocker,
        screenshot=None,
    )


def test_a_waiting_case_is_printed_once_until_it_stops_waiting(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = cast(RunningRun, _WaitingRun(tmp_path))
    shown: set[str] = set()
    request = _wait(tmp_path, "ORD-1", "card", "A one-time code is needed")

    cli._print_waiting(run, shown, Masker([]))
    cli._print_waiting(run, shown, Masker([]))

    assert capsys.readouterr().out.splitlines() == [
        "ORD-1[card] waits for you: A one-time code is needed. "
        "Finish it in the browser window, or answer it on the dashboard"
    ]
    request.close()
    cli._print_waiting(run, shown, Masker([]))
    assert shown == set()
    _wait(tmp_path, "ORD-1", "card", "A one-time code is needed")
    cli._print_waiting(run, shown, Masker([]))
    assert "ORD-1[card] waits for you" in capsys.readouterr().out


def test_waiting_cases_without_a_variant_are_named_by_case_and_masked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = cast(RunningRun, _WaitingRun(tmp_path))
    _wait(tmp_path, "ORD-2", "", "code synthetic-token-1")

    cli._print_waiting(run, set(), Masker(["synthetic-token-1"]))

    assert capsys.readouterr().out.startswith("ORD-2 waits for you: code ****.")


def test_nothing_is_printed_when_no_case_waits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli._print_waiting(cast(RunningRun, _WaitingRun(tmp_path)), set(), Masker([]))

    assert capsys.readouterr().out == ""


class _NotedRun(_PluginBackedUpRun):
    start_note = "No display was found, so the browser stays hidden with synthetic-token-1"


def test_the_start_note_is_printed_after_the_started_line_and_masked(
    capsys: pytest.CaptureFixture[str],
) -> None:
    run = _NotedRun(_ended_snapshot(None))

    cli._follow(cast(RunningRun, run), Masker(["synthetic-token-1"]))

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"Run {_EndedRun.run_id} started"
    assert lines[1] == "No display was found, so the browser stays hidden with ****"

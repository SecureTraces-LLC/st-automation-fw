from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from pathlib import PureWindowsPath

import pytest
from playwright.sync_api import Error as PlaywrightError

from sta_fw.desktop import (
    NOTIFY_TEXT_VARIABLE,
    NOTIFY_TITLE_VARIABLE,
    WINDOW_MARK_VARIABLE,
    can_show_browser,
    flash_browser_window,
    notification_command,
    notify,
    window_flash_command,
)
from sta_fw.tools import WhichLookup


def _found(names: set[str]) -> WhichLookup:
    def which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in names else None

    return which


def _nothing(_name: str) -> str | None:
    return None


@pytest.mark.parametrize(
    ("platform", "environ", "expected"),
    [
        ("win32", {}, True),
        ("darwin", {}, True),
        ("linux", {}, False),
        ("linux", {"DISPLAY": ""}, False),
        ("linux", {"DISPLAY": ":0"}, True),
        ("linux", {"WAYLAND_DISPLAY": "wayland-0"}, True),
        ("linux", {"DISPLAY": "", "WAYLAND_DISPLAY": "wayland-0"}, True),
    ],
    ids=[
        "windows",
        "macos",
        "linux-without-display",
        "linux-empty-display",
        "linux-x11",
        "linux-wayland",
        "linux-empty-x11-with-wayland",
    ],
)
def test_browser_window_needs_a_display_server_only_on_linux(
    platform: str, environ: Mapping[str, str], expected: bool
) -> None:
    assert can_show_browser(environ, platform=platform) is expected


def test_windows_notification_runs_powershell_from_systemroot_with_text_in_the_environment() -> (
    None
):
    found = notification_command(
        "Demo: a case needs you",
        "Checkout (shop): A one-time code is needed",
        environ={"SYSTEMROOT": r"C:\Windows", "PATH": "x"},
        platform="win32",
        which=_nothing,
    )

    assert found is not None
    command, env = found
    assert command[0] == str(
        PureWindowsPath(r"C:\Windows", "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    )
    assert command[-2] == "-EncodedCommand"
    script = base64.b64decode(command[-1]).decode("utf-16-le")
    assert f"$env:{NOTIFY_TITLE_VARIABLE}" in script
    assert f"$env:{NOTIFY_TEXT_VARIABLE}" in script
    assert "Demo: a case needs you" not in script
    assert env[NOTIFY_TITLE_VARIABLE] == "Demo: a case needs you"
    assert env[NOTIFY_TEXT_VARIABLE] == "Checkout (shop): A one-time code is needed"
    assert env["PATH"] == "x"


def test_windows_notification_accepts_the_mixed_case_variable_name() -> None:
    found = notification_command(
        "t", "x", environ={"SystemRoot": r"C:\Windows"}, platform="win32", which=_nothing
    )

    assert found is not None


def test_windows_notification_without_systemroot_has_no_command() -> None:
    assert notification_command("t", "x", environ={}, platform="win32", which=_nothing) is None


def test_notification_text_is_flattened_and_cut_to_what_windows_shows() -> None:
    found = notification_command(
        "T" * 100,
        "line one\n\nline   two " + "w" * 400,
        environ={},
        platform="linux",
        which=_found({"notify-send"}),
    )

    assert found is not None
    command, env = found
    title, text = command[-2:]
    assert len(title) == 63
    assert title.endswith("...")
    assert len(text) == 255
    assert text.startswith("line one line two w")
    assert text.endswith("...")
    assert env[NOTIFY_TITLE_VARIABLE] == title
    assert env[NOTIFY_TEXT_VARIABLE] == text


def test_notification_text_that_fits_is_kept_whole() -> None:
    found = notification_command(
        "Title",
        "Body",
        environ={},
        platform="linux",
        which=_found({"notify-send"}),
    )

    assert found is not None
    assert found[0][-2:] == ["Title", "Body"]


def test_macos_notification_uses_osascript_reading_the_environment() -> None:
    found = notification_command(
        'Say "hi"',
        "body",
        environ={"HOME": "/h"},
        platform="darwin",
        which=_found({"osascript"}),
    )

    assert found is not None
    command, env = found
    assert command[:2] == ["/usr/bin/osascript", "-e"]
    assert NOTIFY_TEXT_VARIABLE in command[2]
    assert NOTIFY_TITLE_VARIABLE in command[2]
    assert 'Say "hi"' not in command[2]
    assert env[NOTIFY_TITLE_VARIABLE] == 'Say "hi"'


def test_macos_notification_without_osascript_has_no_command() -> None:
    assert notification_command("t", "x", environ={}, platform="darwin", which=_nothing) is None


def test_linux_notification_puts_title_and_text_after_the_option_separator() -> None:
    found = notification_command(
        "--title",
        "-x body",
        environ={},
        platform="linux",
        which=_found({"notify-send"}),
    )

    assert found is not None
    command, _ = found
    assert command == ["/usr/bin/notify-send", "--urgency=critical", "--", "--title", "-x body"]


def test_linux_notification_without_notify_send_has_no_command() -> None:
    assert notification_command("t", "x", environ={}, platform="linux", which=_nothing) is None


class _Spawner:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def __call__(self, args: Sequence[str], env: Mapping[str, str]) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append((list(args), dict(env)))


def test_notify_spawns_the_command_with_both_variables_and_only_the_desktop_environment() -> None:
    spawn = _Spawner()

    shown = notify(
        "Title",
        "Body",
        environ={"DISPLAY": ":0", "SHOP_TOKEN": "synthetic-token-1"},
        platform="linux",
        which=_found({"notify-send"}),
        spawn=spawn,
    )

    assert shown is True
    [(args, env)] = spawn.calls
    assert args[0] == "/usr/bin/notify-send"
    assert env[NOTIFY_TITLE_VARIABLE] == "Title"
    assert env[NOTIFY_TEXT_VARIABLE] == "Body"
    assert env["DISPLAY"] == ":0"
    assert "SHOP_TOKEN" not in env


@pytest.mark.parametrize(
    "error", [OSError("no such file"), ValueError("bad"), RuntimeError("late")]
)
def test_notify_returns_false_when_the_notifier_cannot_start(error: Exception) -> None:
    shown = notify(
        "Title",
        "Body",
        environ={},
        platform="linux",
        which=_found({"notify-send"}),
        spawn=_Spawner(error),
    )

    assert shown is False


def test_notify_without_a_notifier_does_not_spawn() -> None:
    spawn = _Spawner()

    assert notify("t", "x", environ={}, platform="linux", which=_nothing, spawn=spawn) is False
    assert spawn.calls == []


_WINDOWS = {"SYSTEMROOT": r"C:\Windows", "PATH": "x", "API_TOKEN": "synthetic-secret"}


class _TitledPage:
    """A page title that the page's scripts can change, as in a browser."""

    def __init__(self, title: str = "Sign in", *, fail_on: int | None = None) -> None:
        self.title = title
        self.titles_seen: list[str] = []
        self._calls = 0
        self._fail_on = fail_on

    def evaluate(self, expression: str, arg: object = None) -> object:
        self._calls += 1
        if self._fail_on == self._calls:
            raise PlaywrightError("Target page, context or browser has been closed")
        assert isinstance(arg, list)
        if len(arg) == 1:
            was = self.title
            self.title = f"{arg[0]} {was}"
            return was
        mark, was = arg
        if self.title.startswith(f"{mark} "):
            self.title = str(was)
        return None


def _decoded(command: Sequence[str]) -> str:
    return base64.b64decode(command[-1]).decode("utf-16-le")


def test_window_flash_runs_hidden_powershell_with_the_mark_only_in_the_environment() -> None:
    found = window_flash_command("Waiting for you abc123", environ=_WINDOWS, platform="win32")

    assert found is not None
    command, env = found
    assert command[0] == str(
        PureWindowsPath(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    )
    assert "Hidden" in command
    assert "abc123" not in " ".join(command)
    assert env[WINDOW_MARK_VARIABLE] == "Waiting for you abc123"
    assert "API_TOKEN" not in env
    script = _decoded(command)
    assert "FlashWindowEx" in script
    assert f"$env:{WINDOW_MARK_VARIABLE}" in script


@pytest.mark.parametrize(
    ("platform", "environ"), [("linux", _WINDOWS), ("darwin", _WINDOWS), ("win32", {"PATH": "x"})]
)
def test_window_flash_has_no_command_off_windows_or_without_systemroot(
    platform: str, environ: Mapping[str, str]
) -> None:
    assert window_flash_command("mark", environ=environ, platform=platform) is None


def test_flash_marks_the_title_while_it_runs_and_puts_it_back() -> None:
    page = _TitledPage("Sign in to Shop")
    runs: list[tuple[str, float]] = []

    def run(_args: Sequence[str], env: Mapping[str, str], timeout: float) -> int | None:
        runs.append((page.title, timeout))
        assert page.title == f"{env[WINDOW_MARK_VARIABLE]} Sign in to Shop"
        return 0

    assert flash_browser_window(page, environ=_WINDOWS, platform="win32", run=run) is True
    assert len(runs) == 1
    assert runs[0][0].startswith("Waiting for you ")
    assert runs[0][1] > 5
    assert page.title == "Sign in to Shop"


def test_flash_uses_a_new_mark_each_time() -> None:
    marks: list[str] = []

    def run(_args: Sequence[str], env: Mapping[str, str], _timeout: float) -> int | None:
        marks.append(env[WINDOW_MARK_VARIABLE])
        return 0

    for _ in range(2):
        flash_browser_window(_TitledPage(), environ=_WINDOWS, platform="win32", run=run)

    assert marks[0] != marks[1]


def test_flash_leaves_a_title_the_page_changed_meanwhile() -> None:
    page = _TitledPage("Sign in")

    def run(_args: Sequence[str], _env: Mapping[str, str], _timeout: float) -> int | None:
        page.title = "Verify it is you"
        return 0

    flash_browser_window(page, environ=_WINDOWS, platform="win32", run=run)

    assert page.title == "Verify it is you"


@pytest.mark.parametrize("result", [1, None])
def test_flash_reports_false_when_no_window_flashed_or_it_timed_out(result: int | None) -> None:
    page = _TitledPage("Sign in")

    def run(_args: Sequence[str], _env: Mapping[str, str], _timeout: float) -> int | None:
        return result

    assert flash_browser_window(page, environ=_WINDOWS, platform="win32", run=run) is False
    assert page.title == "Sign in"


def test_flash_reports_false_and_restores_the_title_when_powershell_cannot_start() -> None:
    page = _TitledPage("Sign in")

    def run(_args: Sequence[str], _env: Mapping[str, str], _timeout: float) -> int | None:
        raise FileNotFoundError("powershell.exe")

    assert flash_browser_window(page, environ=_WINDOWS, platform="win32", run=run) is False
    assert page.title == "Sign in"


def test_flash_never_raises_when_the_page_is_gone() -> None:
    def run(_args: Sequence[str], _env: Mapping[str, str], _timeout: float) -> int | None:
        raise AssertionError("must not run without a marked title")

    gone = _TitledPage(fail_on=1)
    assert flash_browser_window(gone, environ=_WINDOWS, platform="win32", run=run) is False

    closed_meanwhile = _TitledPage(fail_on=2)
    assert (
        flash_browser_window(closed_meanwhile, environ=_WINDOWS, platform="win32", run=lambda *_: 0)
        is True
    )


def test_flash_off_windows_does_not_touch_the_page() -> None:
    page = _TitledPage("Sign in")

    def run(_args: Sequence[str], _env: Mapping[str, str], _timeout: float) -> int | None:
        raise AssertionError("must not run off Windows")

    assert flash_browser_window(page, environ=_WINDOWS, platform="linux", run=run) is False
    assert page._calls == 0

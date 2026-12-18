from __future__ import annotations

import base64
import sys
from collections.abc import Mapping, Sequence
from pathlib import PureWindowsPath

import pytest
from playwright.sync_api import Error as PlaywrightError

from sta_fw.desktop import (
    NOTIFY_TEXT_VARIABLE,
    NOTIFY_TITLE_VARIABLE,
    can_show_browser,
    flash_browser_window,
    flash_windows_titled,
    notification_command,
    notify,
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


class _TitledPage:
    """A page title as a browser keeps it: the getter trims surrounding whitespace."""

    def __init__(self, title: str = "Sign in", *, fail_on: int | None = None) -> None:
        self._title = title
        self.waits: list[float] = []
        self.calls = 0
        self._fail_on = fail_on

    @property
    def title(self) -> str:
        return self._title.strip()

    def evaluate(self, expression: str, arg: object = None) -> object:
        self.calls += 1
        if self._fail_on == self.calls:
            raise PlaywrightError("Target page, context or browser has been closed")
        if isinstance(arg, str):
            was = self.title
            self._title = f"{arg} {was}"
            return [was, self.title]
        assert isinstance(arg, list)
        was, marked = arg
        if self.title == marked:
            self._title = str(was)
        return None

    def wait_for_timeout(self, timeout: float) -> None:
        self.waits.append(timeout)


def test_flash_marks_the_title_while_it_looks_and_puts_it_back() -> None:
    page = _TitledPage("Sign in to Shop")
    seen: list[tuple[str, str]] = []

    def flash(mark: str) -> bool:
        seen.append((mark, page.title))
        return True

    assert flash_browser_window(page, platform="win32", flash=flash) is True
    mark, title = seen[0]
    assert mark.startswith("Waiting for you ")
    assert title == f"{mark} Sign in to Shop"
    assert page.title == "Sign in to Shop"
    assert page.waits == []


def test_flash_puts_back_an_empty_title() -> None:
    page = _TitledPage("")

    assert flash_browser_window(page, platform="win32", flash=lambda _mark: True) is True
    assert page.title == ""


def test_flash_waits_through_the_page_until_the_window_title_shows_the_mark() -> None:
    page = _TitledPage()
    answers = iter([False, False, True])

    assert flash_browser_window(page, platform="win32", flash=lambda _mark: next(answers))
    assert page.waits == [100, 100]


def test_flash_gives_up_after_5_seconds_and_puts_the_title_back() -> None:
    page = _TitledPage("Sign in")

    assert flash_browser_window(page, platform="win32", flash=lambda _mark: False) is False
    assert sum(page.waits) == 5000
    assert page.title == "Sign in"


def test_flash_uses_a_new_mark_each_time() -> None:
    marks: list[str] = []

    def flash(mark: str) -> bool:
        marks.append(mark)
        return True

    for _ in range(2):
        flash_browser_window(_TitledPage(), platform="win32", flash=flash)

    assert marks[0] != marks[1]


def test_flash_leaves_a_title_the_page_changed_meanwhile() -> None:
    page = _TitledPage("Sign in")

    def flash(_mark: str) -> bool:
        page._title = "Verify it is you"
        return True

    flash_browser_window(page, platform="win32", flash=flash)

    assert page.title == "Verify it is you"


def test_flash_reports_false_and_puts_the_title_back_when_windows_refuses() -> None:
    page = _TitledPage("Sign in")

    def flash(_mark: str) -> bool:
        raise OSError("user32 refused")

    assert flash_browser_window(page, platform="win32", flash=flash) is False
    assert page.title == "Sign in"


def test_flash_never_raises_when_the_page_is_gone() -> None:
    def flash(_mark: str) -> bool:
        raise AssertionError("must not look without a marked title")

    assert flash_browser_window(_TitledPage(fail_on=1), platform="win32", flash=flash) is False
    closed_meanwhile = _TitledPage(fail_on=2)
    assert flash_browser_window(closed_meanwhile, platform="win32", flash=lambda _m: True)


def test_flash_off_windows_does_not_touch_the_page() -> None:
    page = _TitledPage("Sign in")

    def flash(_mark: str) -> bool:
        raise AssertionError("must not look off Windows")

    assert flash_browser_window(page, platform="linux", flash=flash) is False
    assert page.calls == 0


def test_flashing_windows_by_title_does_nothing_off_windows() -> None:
    if sys.platform == "win32":
        pytest.skip("calls the Windows window APIs")
    assert flash_windows_titled("Waiting for you 000000") is False

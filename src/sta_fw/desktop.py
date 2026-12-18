"""What the desktop of the machine a run is on can do: show a browser window, and notify."""

from __future__ import annotations

import base64
import contextlib
import ctypes
import os
import secrets
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import PureWindowsPath
from typing import Protocol

from playwright.sync_api import Error as PlaywrightError

from sta_fw.catalogue import child_environment
from sta_fw.tools import WhichLookup

type Spawn = Callable[[Sequence[str], Mapping[str, str]], object]

NO_DISPLAY_NOTE = (
    "No display was found (DISPLAY or WAYLAND_DISPLAY), so the browser stays hidden in this run "
    "and a sign-in that needs a person fails"
)
NOTIFY_TITLE_VARIABLE = "STA_FW_NOTIFY_TITLE"
NOTIFY_TEXT_VARIABLE = "STA_FW_NOTIFY_TEXT"
# Long enough to read; the icon is removed afterwards so none is left in the tray.
_BALLOON_SECONDS = 15
# The text arrives through the environment, never the command line, so nothing in it is code.
_WINDOWS_BALLOON = f"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$icon = New-Object System.Windows.Forms.NotifyIcon
$icon.Icon = [System.Drawing.SystemIcons]::Warning
$icon.Text = 'Automation'
$icon.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Warning
$icon.BalloonTipTitle = $env:{NOTIFY_TITLE_VARIABLE}
$icon.BalloonTipText = $env:{NOTIFY_TEXT_VARIABLE}
$icon.Visible = $true
$icon.ShowBalloonTip({_BALLOON_SECONDS * 1000})
Start-Sleep -Seconds {_BALLOON_SECONDS}
$icon.Dispose()
"""
_MACOS_NOTIFICATION = (
    f'display notification (system attribute "{NOTIFY_TEXT_VARIABLE}") '
    f'with title (system attribute "{NOTIFY_TITLE_VARIABLE}")'
)
_POWERSHELL = PureWindowsPath("System32", "WindowsPowerShell", "v1.0", "powershell.exe")
# Windows shows at most this much of a balloon's title and text.
_MAX_TITLE_CHARS = 63
_MAX_TEXT_CHARS = 255


DESKTOP_SESSION_VARS = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_RUNTIME_DIR",
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_TYPE",
)


def desktop_environment(source: Mapping[str, str]) -> dict[str, str]:
    """The child allowlist plus what a desktop program needs to reach the session's display and
    message bus; never a secret."""
    env = child_environment(source)
    env.update({name: source[name] for name in DESKTOP_SESSION_VARS if name in source})
    return env


# Where Playwright looks for Edge, Chrome and its own browsers; folder names only.
BROWSER_LOCATION_VARS = (
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "HOMEDRIVE",
    "PLAYWRIGHT_BROWSERS_PATH",
    "XDG_CONFIG_HOME",
)


def browser_environment(source: Mapping[str, str]) -> dict[str, str]:
    """`desktop_environment` plus what Playwright needs to find an installed browser."""
    env = desktop_environment(source)
    env.update({name: source[name] for name in BROWSER_LOCATION_VARS if name in source})
    return env


def can_show_browser(
    environ: Mapping[str, str] = os.environ, *, platform: str = sys.platform
) -> bool:
    """Whether a browser window can open: always on Windows and macOS, on Linux only with a
    display server to draw it on."""
    if platform in {"win32", "darwin"}:
        return True
    return bool(environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY"))


def _short(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 3].rstrip() + "..."


def notification_command(
    title: str,
    text: str,
    *,
    environ: Mapping[str, str] = os.environ,
    platform: str = sys.platform,
    which: WhichLookup = shutil.which,
) -> tuple[list[str], dict[str, str]] | None:
    """The command and environment that show a desktop notification, or None where this
    machine has no way to show one."""
    short_title = _short(title, _MAX_TITLE_CHARS)
    short_text = _short(text, _MAX_TEXT_CHARS)
    env = {
        **desktop_environment(environ),
        NOTIFY_TITLE_VARIABLE: short_title,
        NOTIFY_TEXT_VARIABLE: short_text,
    }
    if platform == "win32":
        system_root = environ.get("SYSTEMROOT") or environ.get("SystemRoot")
        if not system_root:
            return None
        script = base64.b64encode(_WINDOWS_BALLOON.encode("utf-16-le")).decode("ascii")
        command = [
            str(PureWindowsPath(system_root) / _POWERSHELL),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-EncodedCommand",
            script,
        ]
        return command, env
    if platform == "darwin":
        osascript = which("osascript")
        return None if osascript is None else ([osascript, "-e", _MACOS_NOTIFICATION], env)
    notify_send = which("notify-send")
    if notify_send is None:
        return None
    return [notify_send, "--urgency=critical", "--", short_title, short_text], env


def _spawn_detached(args: Sequence[str], env: Mapping[str, str]) -> None:
    creationflags = 0
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NO_WINDOW
    started = subprocess.Popen(  # noqa: S603
        list(args),
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=sys.platform != "win32",
        creationflags=creationflags,
    )
    # Reaped in the background, so the notifier never lingers as a zombie.
    threading.Thread(target=started.wait, daemon=True).start()


def notify(
    title: str,
    text: str,
    *,
    environ: Mapping[str, str] = os.environ,
    platform: str = sys.platform,
    which: WhichLookup = shutil.which,
    spawn: Spawn = _spawn_detached,
) -> bool:
    """Shows a desktop notification without waiting for it; False when none could be shown.

    Never raises: a missing notifier must not fail the case that asked for a person.
    """
    found = notification_command(title, text, environ=environ, platform=platform, which=which)
    if found is None:
        return False
    command, env = found
    try:
        spawn(command, env)
    except OSError, ValueError, RuntimeError:
        return False
    return True


# FLASHW_ALL | FLASHW_TIMERNOFG: caption and taskbar button, until the window comes to the front.
_FLASH_UNTIL_FRONT = 0x3 | 0xC
# The browser updates its window title a moment after the page's.
_FLASH_TRIES = 50
_FLASH_EVERY_MS = 100
# Returns the title as the page reads it back: an empty title's trailing space is dropped.
_MARK_TITLE = (
    "(mark) => { const was = document.title; document.title = `${mark} ${was}`;"
    " return [was, document.title]; }"
)
_RESTORE_TITLE = "([was, marked]) => { if (document.title === marked) document.title = was; }"


class TitledPage(Protocol):
    """The part of a Playwright page that finding its window needs."""

    def evaluate(self, expression: str, arg: object = None) -> object: ...

    def wait_for_timeout(self, timeout: float) -> None: ...


type WindowFlash = Callable[[str], bool]


class _FlashWindowInfo(ctypes.Structure):
    _fields_ = (
        ("cbSize", ctypes.c_uint32),
        ("hwnd", ctypes.c_void_p),
        ("dwFlags", ctypes.c_uint32),
        ("uCount", ctypes.c_uint32),
        ("dwTimeout", ctypes.c_uint32),
    )


def flash_windows_titled(mark: str) -> bool:
    """Flashes every visible window whose title holds `mark`; True when one did. Windows only."""
    if sys.platform == "win32":
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        enum_windows = user32.EnumWindows
        enum_windows.argtypes = [enum_proc, ctypes.c_void_p]
        enum_windows.restype = ctypes.c_int
        is_visible = user32.IsWindowVisible
        is_visible.argtypes = [ctypes.c_void_p]
        is_visible.restype = ctypes.c_int
        get_text = user32.GetWindowTextW
        get_text.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        get_text.restype = ctypes.c_int
        flash = user32.FlashWindowEx
        flash.argtypes = [ctypes.POINTER(_FlashWindowInfo)]
        flash.restype = ctypes.c_int

        found: list[int] = []
        text = ctypes.create_unicode_buffer(1024)

        def visit(hwnd: int, _param: int) -> int:
            if is_visible(hwnd) and get_text(hwnd, text, len(text)) and mark in text.value:
                found.append(hwnd)
            return 1

        enum_windows(enum_proc(visit), None)
        for hwnd in found:
            info = _FlashWindowInfo(ctypes.sizeof(_FlashWindowInfo), hwnd, _FLASH_UNTIL_FRONT, 0, 0)
            flash(ctypes.byref(info))
        return bool(found)
    return False


def flash_browser_window(
    page: TitledPage,
    *,
    platform: str = sys.platform,
    flash: WindowFlash = flash_windows_titled,
) -> bool:
    """Flashes the taskbar button of the page's browser window on Windows until the person
    switches to it; False where it could not. Never raises.

    Windows keeps a window that a background program raises behind the one in use, so raising
    it is not enough. The window is found by a random mark put in front of the page's title for
    the moment it takes; the title is then put back unless the page changed it meanwhile.
    """
    if platform != "win32":
        return False
    mark = f"Waiting for you {secrets.token_hex(3)}"
    try:
        marked = page.evaluate(_MARK_TITLE, mark)
    except PlaywrightError:
        return False
    try:
        for _ in range(_FLASH_TRIES):
            if flash(mark):
                return True
            # Through the page, so the case's own Playwright handlers keep running.
            page.wait_for_timeout(_FLASH_EVERY_MS)
        return False
    except PlaywrightError, OSError:
        return False
    finally:
        with contextlib.suppress(PlaywrightError):
            page.evaluate(_RESTORE_TITLE, marked)

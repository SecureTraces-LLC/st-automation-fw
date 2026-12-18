"""Browser modes: which browser the cases use, and where the sign-in sessions they reuse live.

- Clean browser: a fresh browser per worker and a new context per case, with saved sign-ins.
- Sign-in profile: the same, but each case context starts from a long-lived browser profile that
  a person signs into from the dashboard. The run copies the profile's sessions once at start.
- My browser: the cases run in the person's own Edge or Chrome through the Playwright Extension,
  sharing its sessions, so only one case runs at a time.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from collections.abc import Iterable, Mapping
from datetime import timedelta
from pathlib import Path
from typing import cast, get_args
from urllib.parse import quote, urlsplit

from playwright.sync_api import BrowserContext, Playwright, Route
from playwright.sync_api import Error as PlaywrightError

from sta_fw.config import BrowserMode, MyBrowserChannel, Project, SessionFolder
from sta_fw.files import (
    FileReadError,
    check_unlinked_path,
    read_unlinked_bounded,
    write_bytes_atomic,
    write_inside,
)
from sta_fw.folders import Folders, is_same_or_inside
from sta_fw.runlock import try_file_lock
from sta_fw.saved_sign_ins import SIGN_INS_DIRNAME

BROWSER_MODES: tuple[BrowserMode, ...] = get_args(BrowserMode.__value__)
MODE_LABELS: dict[BrowserMode, str] = {
    "clean": "Clean browser",
    "sign_in_profile": "Sign-in profile",
    "my_browser": "My browser",
}

# Inside the project folder. It ignores itself in git, since a project made from an older
# template has no .gitignore line for it.
PROJECT_SESSIONS_DIRNAME = ".sessions"
PROFILE_DIRNAME = "browser-profile"
# Held by whatever has the profile open: the sign-in browser, or a run copying its sessions.
# The browser's own profile lock is not enough: a headless browser does not take it.
PROFILE_LOCK_FILENAME = "browser-profile.lock"
# Written in the run's files folder at run start, removed at run end.
PROFILE_STATE_FILENAME = "sign-in-profile.json"
# Inside the profile folder, so deleting the folder signs out of this copy too. The browser drops
# session cookies (no Expires or Max-Age) when it closes; the sign-in browser keeps its cookies
# here. Local storage and IndexedDB stay in the profile itself.
PROFILE_SNAPSHOT_FILENAME = "sta-fw-cookies.json"
_MAX_STATE_BYTES = 20_000_000

MY_BROWSER_ONE_AT_A_TIME = (
    "My browser runs one case at a time: the cases share your own browser and its sign-ins"
)
# Long enough for a person to approve the connection in their browser.
MY_BROWSER_CONNECT_TIMEOUT = timedelta(minutes=5)
EXTENSION_INSTALL_URL = (
    "https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm"
)
_EXTENSION_CLIENT_NAME = "Automation"
# How long reading one app's page from the profile may take at run start.
_PROFILE_PAGE_TIMEOUT_MS = 30_000


class BrowserModeError(Exception):
    pass


def runs_one_shown_case(mode: BrowserMode) -> bool:
    """My browser runs one case at a time, since its cases share one browser context, and always
    shows, since it is the person's own open browser."""
    return mode == "my_browser"


def mode_parallel_limit(mode: BrowserMode, limit: int) -> int:
    return 1 if runs_one_shown_case(mode) else limit


def mode_shows_browser(mode: BrowserMode, wanted: bool) -> bool:
    return True if runs_one_shown_case(mode) else wanted


def session_root(project_root: Path, work: Path, session_folder: SessionFolder) -> Path:
    """The folder that holds saved sign-ins and the sign-in profile."""
    if session_folder == "project":
        return project_root / PROJECT_SESSIONS_DIRNAME
    return work


class SessionFolderError(OSError):
    """The session folder is in a place that would expose the sessions in it."""


_IGNORE_ALL = b"*\n"


def prepare_session_root(
    project_root: Path, folders: Folders, session_folder: SessionFolder
) -> Path:
    """`session_root`, checked and set up before anything is written into it.

    The folder and the profile and sign-ins folders in it must not be links, so the sessions
    cannot be sent elsewhere. A project session folder must not be inside the shared output
    folder, is readable by this user only on POSIX, and ignores itself in git."""
    root = session_root(project_root, folders.work, session_folder)
    anchor = project_root if session_folder == "project" else folders.work
    if session_folder == "project" and any(
        _inside(root, output) for output in (folders.output_root, folders.output)
    ):
        raise SessionFolderError("The session folder must not be inside the output folder")
    for inner in (PROFILE_DIRNAME, SIGN_INS_DIRNAME):
        check_unlinked_path(anchor, root / inner)
    if session_folder == "project":
        root.mkdir(mode=0o700, exist_ok=True)
        try:
            current: bytes | None = read_unlinked_bounded(
                root, Path(".gitignore"), max_bytes=len(_IGNORE_ALL)
            )
        except FileNotFoundError:
            current = None
        except FileReadError:
            current = b""
        if current != _IGNORE_ALL:
            write_inside(
                root / ".gitignore", root, lambda path: write_bytes_atomic(path, _IGNORE_ALL)
            )
    return root


def _inside(path: Path, parent: Path) -> bool:
    """By name, and by the folders' identity for a case-insensitive volume or another spelling of
    the same folder; `path` itself may not exist yet."""
    if is_same_or_inside(path, parent):
        return True
    for folder in (path, *path.parents):
        with contextlib.suppress(OSError):
            if folder.exists() and parent.exists() and folder.samefile(parent):
                return True
    return False


def checked_profile_folder(root: Path) -> Path:
    """The profile folder, refused when it is a link; created readable by this user only."""
    profile = profile_folder(root)
    check_unlinked_path(root, profile)
    profile.mkdir(mode=0o700, exist_ok=True)
    return profile


def app_ui_urls(project: Project, environment: str) -> list[str]:
    """The UI address of each app in the environment that has one."""
    return [app.ui_url for app in project.environments[environment].apps.values() if app.ui_url]


def profile_folder(root: Path) -> Path:
    return root / PROFILE_DIRNAME


def profile_lock(root: Path) -> contextlib.AbstractContextManager[bool]:
    """Non-blocking; yields False while the sign-in browser or another run has the profile."""
    return try_file_lock(root / PROFILE_LOCK_FILENAME, base=root)


def profile_channel(platform: str = sys.platform) -> str | None:
    """Edge on Windows, where it is always installed; Playwright's own Chromium elsewhere."""
    return "msedge" if platform == "win32" else None


def extension_url(channel: MyBrowserChannel, profile: str) -> str:
    return f"extension://{channel}/{quote(profile, safe='')}"


def extension_headers(run_label: str) -> dict[str, str]:
    # Tabs are not closed on disconnect: the extension would also close a tab the person picked
    # on its connect page. Each case closes the tabs it opened instead.
    return {
        "x-playwright-extension-client-name": _EXTENSION_CLIENT_NAME,
        "x-playwright-extension-tab-group-title": run_label,
    }


def _browser_name(channel: MyBrowserChannel) -> str:
    return "Edge" if channel == "msedge" else "Chrome"


def my_browser_connect_failed(channel: MyBrowserChannel, profile: str, detail: str) -> str:
    browser = _browser_name(channel)
    return (
        f"Could not connect to your {browser} (profile {profile!r}): {detail.rstrip('. ')}. "
        "Install the "
        f"Playwright Extension in that profile from {EXTENSION_INSTALL_URL}, keep {browser} "
        "open, and approve the connection when the extension asks"
    )


def my_browser_not_open(channel: MyBrowserChannel) -> str:
    browser = _browser_name(channel)
    return f"Open {browser} first: My browser uses the {browser} you already have open"


def _user_data_folder(
    channel: MyBrowserChannel, platform: str, environ: Mapping[str, str], home: Path
) -> Path:
    # The folders Playwright uses for an extension connection (utils/chromiumChannels.ts).
    if platform == "win32":
        local = environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
        parts = ("Microsoft", "Edge") if channel == "msedge" else ("Google", "Chrome")
        return Path(local, *parts, "User Data")
    if platform == "darwin":
        name = "Microsoft Edge" if channel == "msedge" else "Google/Chrome"
        return home / "Library" / "Application Support" / name
    override = environ.get("CHROME_USER_DATA_DIR")
    if override:
        return Path(override)
    config = environ.get("CHROME_CONFIG_HOME") or environ.get("XDG_CONFIG_HOME")
    base = Path(config) if config else home / ".config"
    return base / ("microsoft-edge" if channel == "msedge" else "google-chrome")


def my_browser_is_open(
    channel: MyBrowserChannel,
    *,
    platform: str = sys.platform,
    environ: Mapping[str, str] = os.environ,
    home: Path | None = None,
) -> bool:
    """Whether the person's browser is running, by its profile lock, as Playwright checks it.

    A browser that Playwright had to start would be a child of the run, and the run's end would
    end it with every tab the person opened meanwhile."""
    folder = _user_data_folder(channel, platform, environ, Path.home() if home is None else home)
    if platform == "win32":
        # The running browser holds `lockfile` open for itself alone.
        try:
            with (folder / "lockfile").open("r+b"):
                return False
        except FileNotFoundError:
            return False
        except OSError:
            return True
    try:
        target = os.readlink(folder / "SingletonLock")
        pid = int(target.rsplit("-", 1)[-1])
        os.kill(pid, 0)
    except OSError, ValueError:
        return False
    return True


def profile_in_use_message() -> str:
    return "The sign-in browser is open; close it before starting a run with the Sign-in profile"


def profile_busy_message() -> str:
    return "The sign-in profile is in use by a run or another sign-in browser"


def _origin(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}/"


def read_storage_state(base: Path, relative: Path) -> dict[str, object] | None:
    """A storage state file below `base`, never through a link, at most 20 MB; None when there
    is none that can be read."""
    try:
        loaded: object = json.loads(
            read_unlinked_bounded(base, relative, max_bytes=_MAX_STATE_BYTES)
        )
    except OSError, FileReadError, ValueError:
        return None
    return cast(dict[str, object], loaded) if isinstance(loaded, dict) else None


def _write_state(base: Path, relative: Path, data: bytes) -> None:
    write_inside(base / relative, base, lambda path: write_bytes_atomic(path, data))


def profile_snapshot(
    context: BrowserContext, root: Path, *, previous: bytes | None = None
) -> bytes:
    """Writes the open sign-in browser's cookies into the profile folder when they changed.

    Only cookies: reading local storage would open a tab for every origin without one, in front
    of the person while they sign in."""
    data = json.dumps({"cookies": context.cookies()}).encode("utf-8")
    if data != previous:
        _write_state(root, Path(PROFILE_DIRNAME, PROFILE_SNAPSHOT_FILENAME), data)
    return data


def _items(state: dict[str, object], key: str) -> list[dict[str, object]]:
    raw = state.get(key)
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def _cookie_identity(cookie: dict[str, object]) -> str:
    # A partitioned cookie is one per top-level site (and, in Chromium, per cross-site ancestor),
    # so the partition is part of its identity. As JSON, a malformed value cannot break the set.
    fields = ("name", "domain", "path", "partitionKey", "_crHasCrossSiteAncestor")
    return json.dumps([cookie.get(field) for field in fields], sort_keys=True, default=str)


def _alive(cookie: dict[str, object], moment: float) -> bool:
    expires = cookie.get("expires", -1)
    return not isinstance(expires, int | float) or expires < 0 or expires > moment


def missing_cookies(
    current: list[dict[str, object]], snapshot: dict[str, object], *, now: float | None = None
) -> list[dict[str, object]]:
    """The snapshot's cookies that have not expired and that `current` lacks."""
    moment = time.time() if now is None else now
    known = {_cookie_identity(cookie) for cookie in current}
    return [
        cookie
        for cookie in _items(snapshot, "cookies")
        if _alive(cookie, moment) and _cookie_identity(cookie) not in known
    ]


def restore_profile_cookies(context: BrowserContext, root: Path) -> None:
    """Puts back into the open profile the session cookies its browser dropped when it last
    closed, before any page loads: an app would otherwise start a signed-out session, and the
    sign-in browser's next copy would replace the snapshot that still holds the sign-in.

    One at a time, so a cookie the browser refuses does not keep the others out."""
    snapshot = read_storage_state(root, Path(PROFILE_DIRNAME, PROFILE_SNAPSHOT_FILENAME))
    if snapshot is None:
        return
    current = cast(list[dict[str, object]], context.cookies())
    for cookie in missing_cookies(current, snapshot):
        with contextlib.suppress(PlaywrightError, TypeError, ValueError):
            context.add_cookies([cookie])  # type: ignore[list-item]


def _distinct_origins(urls: Iterable[str]) -> list[str]:
    return sorted({origin for url in urls if (origin := _origin(url)) is not None})


_EMPTY_PAGE = "<!doctype html><title></title>"


def _answer_locally(route: Route) -> None:
    route.fulfill(status=200, content_type="text/html", body=_EMPTY_PAGE)


def export_profile_state(
    pw: Playwright,
    root: Path,
    urls: Iterable[str],
    *,
    channel: str | None,
    files_dir: Path,
) -> Path:
    """Copies the sign-in profile's sessions for the given apps into the run's files folder.

    Each app's origin is opened once, because a browser hands over an origin's local storage
    and IndexedDB only for origins it has a page for. Every request is answered with an empty
    page inside the browser and service workers are blocked, so nothing reaches an app before
    the run's selection is checked, and the cookies stay as the profile and its snapshot hold
    them."""
    origins = _distinct_origins(urls)
    profile = profile_folder(root)
    if not profile.is_dir():
        raise BrowserModeError(
            "No sign-in profile yet; open the sign-in browser on the dashboard and sign in first"
        )
    check_unlinked_path(root, profile)
    with profile_lock(root) as locked:
        if not locked:
            raise BrowserModeError(profile_in_use_message())
        try:
            context = pw.chromium.launch_persistent_context(
                str(profile),
                channel=channel,
                headless=True,
                java_script_enabled=False,
                service_workers="block",
            )
        except PlaywrightError as exc:
            raise BrowserModeError(
                f"The sign-in profile could not be opened: {exc.message}"
            ) from None
        try:
            context.route("**/*", _answer_locally)
            restore_profile_cookies(context, root)
            page = context.new_page()
            for origin in origins:
                with contextlib.suppress(PlaywrightError):
                    page.goto(
                        origin, wait_until="domcontentloaded", timeout=_PROFILE_PAGE_TIMEOUT_MS
                    )
            fresh = context.storage_state(indexed_db=True)
        except PlaywrightError as exc:
            raise BrowserModeError(
                f"The sign-in profile's sessions could not be read: {exc.message}"
            ) from None
        finally:
            with contextlib.suppress(PlaywrightError):
                context.close()
        state = cast(dict[str, object], fresh)
    _write_state(files_dir, Path(PROFILE_STATE_FILENAME), json.dumps(state).encode("utf-8"))
    return files_dir / PROFILE_STATE_FILENAME

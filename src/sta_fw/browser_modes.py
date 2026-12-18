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
import sys
import time
from collections.abc import Iterable
from datetime import timedelta
from pathlib import Path
from typing import cast, get_args
from urllib.parse import quote, urlsplit

from playwright.sync_api import BrowserContext, Playwright
from playwright.sync_api import Error as PlaywrightError

from sta_fw.config import BrowserMode, MyBrowserChannel, SessionFolder
from sta_fw.files import FileReadError, read_bytes_bounded, write_bytes_atomic
from sta_fw.runlock import try_file_lock

BROWSER_MODES: tuple[BrowserMode, ...] = get_args(BrowserMode.__value__)
MODE_LABELS: dict[BrowserMode, str] = {
    "clean": "Clean browser",
    "sign_in_profile": "Sign-in profile",
    "my_browser": "My browser",
}

# Inside the project folder; the template and example .gitignore list it.
PROJECT_SESSIONS_DIRNAME = ".sessions"
PROFILE_DIRNAME = "browser-profile"
# Held by whatever has the profile open: the sign-in browser, or a run copying its sessions.
# The browser's own profile lock is not enough: a headless browser does not take it.
PROFILE_LOCK_FILENAME = "browser-profile.lock"
# Written in the run's files folder at run start, removed at run end.
PROFILE_STATE_FILENAME = "sign-in-profile.json"
# Inside the profile folder, so deleting the folder signs out of this copy too. The browser drops
# session cookies (no Expires or Max-Age) when it closes; the sign-in browser keeps them here.
PROFILE_SNAPSHOT_FILENAME = "sta-fw-sessions.json"
_MAX_STATE_BYTES = 20_000_000

# Long enough for a person to approve the connection in their browser.
MY_BROWSER_CONNECT_TIMEOUT = timedelta(minutes=2)
EXTENSION_INSTALL_URL = (
    "https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm"
)
_EXTENSION_CLIENT_NAME = "Automation"
# How long reading one app's page from the profile may take at run start.
_PROFILE_PAGE_TIMEOUT_MS = 30_000


class BrowserModeError(Exception):
    pass


def session_root(project_root: Path, work: Path, session_folder: SessionFolder) -> Path:
    """The folder that holds saved sign-ins and the sign-in profile."""
    if session_folder == "project":
        return project_root / PROJECT_SESSIONS_DIRNAME
    return work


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
    return {
        "x-playwright-extension-client-name": _EXTENSION_CLIENT_NAME,
        "x-playwright-extension-tab-group-title": run_label,
        # The run's tabs close when it ends; the person's own tabs are never touched.
        "x-playwright-extension-close-tabs-on-disconnect": "true",
    }


def my_browser_connect_failed(channel: MyBrowserChannel, profile: str, detail: str) -> str:
    browser = "Edge" if channel == "msedge" else "Chrome"
    return (
        f"Could not connect to your {browser} (profile {profile!r}): {detail}. Install the "
        f"Playwright Extension in that profile from {EXTENSION_INSTALL_URL}, keep {browser} "
        "open, and approve the connection when the extension asks"
    )


def profile_in_use_message() -> str:
    return "The sign-in browser is open; close it before starting a run with the Sign-in profile"


def _origin(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}/"


def profile_snapshot(
    context: BrowserContext, root: Path, *, previous: bytes | None = None
) -> bytes:
    """Writes the open sign-in browser's sessions into the profile folder when they changed."""
    data = json.dumps(context.storage_state(indexed_db=True)).encode("utf-8")
    if data != previous:
        write_bytes_atomic(profile_folder(root) / PROFILE_SNAPSHOT_FILENAME, data)
    return data


def _read_snapshot(root: Path) -> dict[str, object]:
    try:
        loaded: object = json.loads(
            read_bytes_bounded(
                profile_folder(root) / PROFILE_SNAPSHOT_FILENAME, max_bytes=_MAX_STATE_BYTES
            )
        )
    except OSError, FileReadError, ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _items(state: dict[str, object], key: str) -> list[dict[str, object]]:
    raw = state.get(key)
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def merge_states(
    fresh: dict[str, object], snapshot: dict[str, object], *, now: float | None = None
) -> dict[str, object]:
    """The profile's current storage, plus what only the sign-in browser's snapshot still has:
    session cookies the browser dropped on close, and storage of origins with none now."""
    moment = time.time() if now is None else now
    cookies = _items(fresh, "cookies")
    known = {(c.get("name"), c.get("domain"), c.get("path")) for c in cookies}
    for cookie in _items(snapshot, "cookies"):
        expires = cookie.get("expires", -1)
        alive = not isinstance(expires, int | float) or expires < 0 or expires > moment
        if alive and (cookie.get("name"), cookie.get("domain"), cookie.get("path")) not in known:
            cookies.append(cookie)
    origins = {o.get("origin"): o for o in _items(snapshot, "origins")}
    for origin in _items(fresh, "origins"):
        if (
            origin.get("localStorage")
            or origin.get("indexedDB")
            or origin.get("origin") not in origins
        ):
            origins[origin.get("origin")] = origin
    return {"cookies": cookies, "origins": list(origins.values())}


def export_profile_state(
    pw: Playwright,
    root: Path,
    urls: Iterable[str],
    *,
    channel: str | None,
    target: Path,
) -> None:
    """Copies the sign-in profile's sessions for the given apps into `target`.

    Each app's address is opened once, because a browser hands over an origin's local storage
    and IndexedDB only for origins it has a page for."""
    origins = sorted({origin for url in urls if (origin := _origin(url)) is not None})
    profile = profile_folder(root)
    if not profile.is_dir():
        raise BrowserModeError(
            "No sign-in profile yet; open the sign-in browser on the dashboard and sign in first"
        )
    with profile_lock(root) as locked:
        if not locked:
            raise BrowserModeError(profile_in_use_message())
        try:
            context = pw.chromium.launch_persistent_context(
                str(profile), channel=channel, headless=True
            )
        except PlaywrightError as exc:
            raise BrowserModeError(
                f"The sign-in profile could not be opened: {exc.message}"
            ) from None
        try:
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
        state = merge_states(cast(dict[str, object], fresh), _read_snapshot(root))
    write_bytes_atomic(target, json.dumps(state).encode("utf-8"))

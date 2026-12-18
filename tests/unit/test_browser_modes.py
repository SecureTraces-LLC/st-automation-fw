from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from playwright.sync_api import BrowserContext, Playwright, Route
from playwright.sync_api import Error as PlaywrightError

from sta_fw import browser_modes
from sta_fw.browser_modes import (
    EXTENSION_INSTALL_URL,
    PROFILE_DIRNAME,
    PROFILE_SNAPSHOT_FILENAME,
    PROFILE_STATE_FILENAME,
    PROJECT_SESSIONS_DIRNAME,
    BrowserModeError,
    SessionFolderError,
    _inside,
    checked_profile_folder,
    export_profile_state,
    extension_headers,
    extension_url,
    missing_cookies,
    mode_parallel_limit,
    mode_shows_browser,
    my_browser_connect_failed,
    my_browser_is_open,
    my_browser_not_open,
    prepare_session_root,
    profile_channel,
    profile_folder,
    profile_in_use_message,
    profile_lock,
    profile_snapshot,
    read_storage_state,
    restore_profile_cookies,
    runs_one_shown_case,
    session_root,
)
from sta_fw.config import BrowserMode, MyBrowserChannel, SessionFolder
from sta_fw.files import PathOutsideBaseError
from sta_fw.folders import Folders
from sta_fw.saved_sign_ins import SIGN_INS_DIRNAME

_STATE: dict[str, object] = {"cookies": [{"name": "session", "value": "abc"}], "origins": []}


class _FakePage:
    def __init__(self, failing: set[str], events: list[str]) -> None:
        self._failing = failing
        self._events = events
        self.visited: list[str] = []
        self.goto_options: list[tuple[str, int]] = []
        self.on_goto: Callable[[str], None] | None = None

    def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
        self._events.append(f"goto {url}")
        self.visited.append(url)
        if self.on_goto is not None:
            self.on_goto(url)
        self.goto_options.append((wait_until, timeout))
        if url in self._failing:
            raise PlaywrightError("net::ERR_CONNECTION_REFUSED")


class _FakeContext:
    def __init__(self, *, state_error: Exception | None, failing: set[str]) -> None:
        self._state_error = state_error
        self.events: list[str] = []
        self.routes: list[tuple[str, object]] = []
        self.page = _FakePage(failing, self.events)
        self.closed = False
        self.state_calls: list[bool] = []
        self.cookie_list: list[dict[str, object]] = []
        self.live_cookies = False
        self.added: list[list[dict[str, object]]] = []

    def route(self, pattern: str, handler: object) -> None:
        self.events.append("route")
        self.routes.append((pattern, handler))

    def cookies(self) -> list[dict[str, object]]:
        return self.cookie_list

    def add_cookies(self, cookies: list[dict[str, object]]) -> None:
        self.events.append("add_cookies")
        self.added.append(cookies)
        self.cookie_list = [*self.cookie_list, *cookies]

    def new_page(self) -> _FakePage:
        self.events.append("new_page")
        return self.page

    def storage_state(self, *, indexed_db: bool) -> dict[str, object]:
        self.state_calls.append(indexed_db)
        if self._state_error is not None:
            raise self._state_error
        if self.live_cookies:
            return {"cookies": self.cookie_list, "origins": []}
        return _STATE

    def close(self) -> None:
        self.closed = True


class _FakeChromium:
    def __init__(self, context: _FakeContext, launch_error: Exception | None) -> None:
        self._context = context
        self._launch_error = launch_error
        self.launches: list[tuple[str, str | None, bool]] = []
        self.script_flags: list[bool] = []
        self.service_workers: list[str] = []

    def launch_persistent_context(
        self,
        user_data_dir: str,
        *,
        channel: str | None,
        headless: bool,
        java_script_enabled: bool,
        service_workers: str,
    ) -> _FakeContext:
        self.service_workers.append(service_workers)
        self.launches.append((user_data_dir, channel, headless))
        self.script_flags.append(java_script_enabled)
        if self._launch_error is not None:
            raise self._launch_error
        return self._context


class _FakePlaywright:
    def __init__(
        self,
        *,
        state_error: Exception | None = None,
        launch_error: Exception | None = None,
        failing: set[str] | None = None,
    ) -> None:
        self.context = _FakeContext(state_error=state_error, failing=failing or set())
        self.chromium = _FakeChromium(self.context, launch_error)


def _profile_root(tmp_path: Path) -> Path:
    profile_folder(tmp_path).mkdir()
    return tmp_path


def _export(pw: _FakePlaywright, root: Path, urls: list[str], files_dir: Path) -> Path:
    return export_profile_state(
        cast(Playwright, pw), root, urls, channel="msedge", files_dir=files_dir
    )


def _outside_file(tmp_path: Path, content: bytes = b"outside") -> Path:
    outside = tmp_path / "outside" / "keep.json"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_bytes(content)
    return outside


def test_session_root_is_the_work_folder_or_a_folder_inside_the_project(tmp_path: Path) -> None:
    project = tmp_path / "project"
    work = tmp_path / "work"

    assert session_root(project, work, "work") == work
    assert session_root(project, work, "project") == project / PROJECT_SESSIONS_DIRNAME
    assert profile_folder(work) == work / PROFILE_DIRNAME


def test_profile_channel_is_edge_on_windows_and_playwright_chromium_elsewhere() -> None:
    assert profile_channel("win32") == "msedge"
    assert profile_channel("linux") is None
    assert profile_channel("darwin") is None


def test_extension_url_quotes_the_profile_name() -> None:
    assert extension_url("msedge", "Profile 1") == "extension://msedge/Profile%201"
    assert extension_url("chrome", "Default") == "extension://chrome/Default"


def test_extension_headers_name_the_client_and_the_run_tab_group() -> None:
    assert extension_headers("Automation: Demo") == {
        "x-playwright-extension-client-name": "Automation",
        "x-playwright-extension-tab-group-title": "Automation: Demo",
    }


@pytest.mark.parametrize(("channel", "browser"), [("msedge", "Edge"), ("chrome", "Chrome")])
def test_my_browser_connect_failed_names_the_browser_and_how_to_install_the_extension(
    channel: MyBrowserChannel, browser: str
) -> None:
    message = my_browser_connect_failed(channel, "Profile 1", "Timeout 120000ms exceeded")

    assert message.startswith(f"Could not connect to your {browser} (profile 'Profile 1')")
    assert "Timeout 120000ms exceeded" in message
    assert EXTENSION_INSTALL_URL in message
    assert "approve the connection" in message


def test_export_without_a_profile_folder_asks_for_a_sign_in_first(tmp_path: Path) -> None:
    pw = _FakePlaywright()

    with pytest.raises(BrowserModeError, match="No sign-in profile yet"):
        _export(pw, tmp_path, ["https://shop.test/"], tmp_path / "run")

    assert pw.chromium.launches == []
    assert not (tmp_path / "run").exists()


def test_export_refuses_while_the_profile_lock_is_held(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    pw = _FakePlaywright()

    with profile_lock(root) as held:
        assert held is True
        with pytest.raises(BrowserModeError) as exc_info:
            _export(pw, root, ["https://shop.test/"], tmp_path / "run")

    assert str(exc_info.value) == profile_in_use_message()
    assert pw.chromium.launches == []
    assert not (tmp_path / "run").exists()


def test_export_opens_each_http_origin_once_and_writes_the_state(
    tmp_path: Path,
) -> None:
    root = _profile_root(tmp_path)
    files_dir = tmp_path / "run"
    pw = _FakePlaywright()

    target = _export(
        pw,
        root,
        [
            "https://shop.test/orders",
            "https://shop.test/home?tab=1",
            "https://shop.test",
            "http://wms.test:8080/app/",
            "ftp://files.test/",
            "about:blank",
            "not a url",
        ],
        files_dir,
    )

    assert target == files_dir / PROFILE_STATE_FILENAME
    assert pw.chromium.launches == [(str(profile_folder(root)), "msedge", True)]
    assert pw.context.page.visited == ["http://wms.test:8080/", "https://shop.test/"]
    assert {wait for wait, _ in pw.context.page.goto_options} == {"domcontentloaded"}
    assert pw.context.state_calls == [True]
    assert json.loads(target.read_text(encoding="utf-8")) == _STATE
    assert pw.context.closed is True


def test_export_goes_on_when_one_app_address_does_not_load(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    pw = _FakePlaywright(failing={"https://down.test/"})

    target = _export(pw, root, ["https://down.test/", "https://shop.test/"], tmp_path / "run")

    assert pw.context.page.visited == ["https://down.test/", "https://shop.test/"]
    assert json.loads(target.read_text(encoding="utf-8")) == _STATE


def test_export_closes_the_profile_and_releases_the_lock_when_reading_the_state_fails(
    tmp_path: Path,
) -> None:
    root = _profile_root(tmp_path)
    pw = _FakePlaywright(state_error=PlaywrightError("Target closed"))

    with pytest.raises(BrowserModeError, match="sessions could not be read: Target closed"):
        _export(pw, root, ["https://shop.test/"], tmp_path / "run")

    assert pw.context.closed is True
    assert not (tmp_path / "run").exists()
    with profile_lock(root) as held:
        assert held is True


def test_export_reports_a_profile_that_does_not_open(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    pw = _FakePlaywright(launch_error=PlaywrightError("ProcessSingleton: profile in use"))

    with pytest.raises(BrowserModeError, match="could not be opened: ProcessSingleton"):
        _export(pw, root, ["https://shop.test/"], tmp_path / "run")

    with profile_lock(root) as held:
        assert held is True


def _cookie(name: str, *, expires: float = -1, value: str = "v") -> dict[str, object]:
    return {"name": name, "value": value, "domain": "shop.test", "path": "/", "expires": expires}


class _CookieContext:
    def __init__(self, cookies: list[dict[str, object]]) -> None:
        self.cookie_list = cookies

    def cookies(self) -> list[dict[str, object]]:
        return self.cookie_list

    def storage_state(self, **_kwargs: object) -> dict[str, object]:
        pytest.fail("a snapshot reads cookies only, never local storage")


def _snapshot(context: _CookieContext, root: Path, previous: bytes | None = None) -> bytes:
    return profile_snapshot(cast(BrowserContext, context), root, previous=previous)


def _snapshot_path(root: Path) -> Path:
    return profile_folder(root) / PROFILE_SNAPSHOT_FILENAME


@pytest.mark.parametrize(
    ("mode", "limit", "shown"),
    [("clean", 4, False), ("sign_in_profile", 4, False), ("my_browser", 1, True)],
)
def test_only_my_browser_runs_one_shown_case_at_a_time(
    mode: BrowserMode, limit: int, shown: bool
) -> None:
    assert runs_one_shown_case(mode) is (mode == "my_browser")
    assert mode_parallel_limit(mode, 4) == limit
    assert mode_shows_browser(mode, False) is shown
    assert mode_shows_browser(mode, True) is True


def _symlink(link: Path, target: Path, *, folder: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=folder)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")


def _folders(tmp_path: Path) -> Folders:
    output = tmp_path / "output"
    return Folders(output, output / "Demo", tmp_path / "work")


def test_project_session_folder_ignores_itself_in_git_once(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    folders = _folders(tmp_path)

    root = prepare_session_root(project, folders, "project")
    ignore = root / ".gitignore"
    first = ignore.read_text(encoding="utf-8")
    again = prepare_session_root(project, folders, "project")

    assert root == again == project / PROJECT_SESSIONS_DIRNAME
    assert first == "*\n"
    assert ignore.read_text(encoding="utf-8") == "*\n"


@pytest.mark.parametrize("content", ["*\n!keep.txt\n", "", "*", "*\r\n", "x" * 100])
def test_a_gitignore_with_other_content_is_rewritten_to_ignore_everything(
    tmp_path: Path, content: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    root = prepare_session_root(project, _folders(tmp_path), "project")
    (root / ".gitignore").write_text(content, encoding="utf-8")

    prepare_session_root(project, _folders(tmp_path), "project")

    assert (root / ".gitignore").read_bytes() == b"*\n"


def test_an_exact_gitignore_is_not_written_again(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    root = prepare_session_root(project, _folders(tmp_path), "project")
    ignore = root / ".gitignore"
    os.utime(ignore, ns=(1_000_000_000, 1_000_000_000))

    prepare_session_root(project, _folders(tmp_path), "project")

    assert ignore.stat().st_mtime_ns == 1_000_000_000


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_a_new_project_session_folder_is_readable_by_this_user_only(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()

    root = prepare_session_root(project, _folders(tmp_path), "project")

    assert stat.S_IMODE(root.stat().st_mode) == 0o700


@pytest.mark.parametrize("inside", ["output_root", "output"])
def test_a_project_session_folder_inside_the_output_folder_is_refused(
    tmp_path: Path, inside: str
) -> None:
    folders = _folders(tmp_path)
    project = (folders.output_root if inside == "output_root" else folders.output) / "project"
    project.mkdir(parents=True)

    with pytest.raises(SessionFolderError, match="must not be inside the output folder"):
        prepare_session_root(project, folders, "project")

    assert not (project / PROJECT_SESSIONS_DIRNAME).exists()


@pytest.mark.parametrize("inner", [PROFILE_DIRNAME, SIGN_INS_DIRNAME])
@pytest.mark.parametrize("session_folder", ["project", "work"])
def test_a_linked_profile_or_sign_ins_folder_is_refused(
    tmp_path: Path, inner: str, session_folder: SessionFolder
) -> None:
    project = tmp_path / "project"
    folders = _folders(tmp_path)
    root = session_root(project, folders.work, session_folder)
    root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    _symlink(root / inner, outside, folder=True)

    with pytest.raises(PathOutsideBaseError, match="link or reparse point"):
        prepare_session_root(project, folders, session_folder)

    assert list(outside.iterdir()) == []


def test_work_session_folder_gets_no_gitignore(tmp_path: Path) -> None:
    folders = _folders(tmp_path)

    assert prepare_session_root(tmp_path / "project", folders, "work") == folders.work
    assert not folders.work.exists()


def test_project_session_folder_linked_outside_is_refused(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (project / PROJECT_SESSIONS_DIRNAME).symlink_to(outside, target_is_directory=True)

    with pytest.raises(PathOutsideBaseError, match="link or reparse point"):
        prepare_session_root(project, _folders(tmp_path), "project")

    assert list(outside.iterdir()) == []


def test_snapshot_keeps_only_cookies_and_writes_only_when_they_change(tmp_path: Path) -> None:
    context = _CookieContext([_cookie("session")])

    first = _snapshot(context, tmp_path)
    written = _snapshot_path(tmp_path)
    assert json.loads(written.read_text(encoding="utf-8")) == {"cookies": [_cookie("session")]}

    written.unlink()
    assert _snapshot(context, tmp_path, previous=first) == first
    assert not written.exists()

    context.cookie_list = [_cookie("session", value="renewed")]
    _snapshot(context, tmp_path, previous=first)
    assert json.loads(written.read_text(encoding="utf-8")) == {
        "cookies": [_cookie("session", value="renewed")]
    }


def test_snapshot_refuses_a_link_out_of_the_profile(tmp_path: Path) -> None:
    outside = _outside_file(tmp_path)
    root = tmp_path / "sessions"
    profile_folder(root).mkdir(parents=True)
    _snapshot_path(root).symlink_to(outside)

    with pytest.raises(OSError, match="leaves the allowed folder"):
        _snapshot(_CookieContext([_cookie("session")]), root)

    assert outside.read_bytes() == b"outside"


def _partitioned(name: str, key: str | None) -> dict[str, object]:
    cookie = _cookie(name)
    if key is not None:
        cookie["partitionKey"] = key
    return cookie


def test_cookies_that_differ_only_in_partition_key_are_different_cookies() -> None:
    snapshot: dict[str, object] = {
        "cookies": [
            _partitioned("id", None),
            _partitioned("id", "https://a.test"),
            _partitioned("id", "https://b.test"),
        ]
    }

    assert missing_cookies([_partitioned("id", "https://a.test")], snapshot) == [
        _partitioned("id", None),
        _partitioned("id", "https://b.test"),
    ]
    assert missing_cookies([], snapshot, now=1_000.0) == snapshot["cookies"]


def test_a_malformed_partition_key_does_not_break_the_comparison() -> None:
    odd = _cookie("id")
    odd["partitionKey"] = {"topLevelSite": "https://a.test", "hasCrossSiteAncestor": False}
    same = {**odd, "partitionKey": dict(cast(dict[str, object], odd["partitionKey"]))}
    other = {**odd, "partitionKey": {"topLevelSite": "https://b.test"}}

    assert missing_cookies([same], {"cookies": [odd, other]}) == [other]


def test_cookies_that_differ_only_in_the_cross_site_ancestor_flag_are_different() -> None:
    plain = _cookie("id")
    flagged = {**plain, "_crHasCrossSiteAncestor": True}

    assert missing_cookies([plain], {"cookies": [plain, flagged]}) == [flagged]


def test_restoring_adds_only_the_live_snapshot_cookies_the_profile_lacks(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    _snapshot(
        _CookieContext([_cookie("kept"), _cookie("session"), _cookie("old", expires=1.0)]), root
    )
    context = _FakeContext(state_error=None, failing=set())
    context.cookie_list = [_cookie("kept", value="fresh")]

    restore_profile_cookies(cast(BrowserContext, context), root)

    assert context.added == [[_cookie("session")]]
    assert context.cookie_list == [_cookie("kept", value="fresh"), _cookie("session")]


def test_restoring_adds_nothing_when_the_profile_has_every_cookie(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    _snapshot(_CookieContext([_cookie("session")]), root)
    context = _FakeContext(state_error=None, failing=set())
    context.cookie_list = [_cookie("session")]

    restore_profile_cookies(cast(BrowserContext, context), root)

    assert context.added == []


def test_restoring_without_a_snapshot_does_nothing(tmp_path: Path) -> None:
    context = _FakeContext(state_error=None, failing=set())

    restore_profile_cookies(cast(BrowserContext, context), _profile_root(tmp_path))

    assert context.events == []
    assert context.added == []


def test_one_cookie_the_browser_refuses_does_not_keep_the_others_out(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    _snapshot(_CookieContext([_cookie("a"), _cookie("bad"), _cookie("c")]), root)
    context = _FakeContext(state_error=None, failing=set())
    added: list[object] = []

    def _add(cookies: list[dict[str, object]]) -> None:
        if cookies[0]["name"] == "bad":
            raise PlaywrightError("Invalid cookie fields")
        added.extend(cookies)

    context.add_cookies = _add  # type: ignore[method-assign]

    restore_profile_cookies(cast(BrowserContext, context), root)

    assert added == [_cookie("a"), _cookie("c")]


def test_export_copies_the_state_after_the_visit_so_a_deleted_cookie_stays_deleted(
    tmp_path: Path,
) -> None:
    root = _profile_root(tmp_path)
    _snapshot(_CookieContext([_cookie("session"), _cookie("other")]), root)
    pw = _FakePlaywright()
    pw.context.live_cookies = True

    def _app_deletes_it(_url: str) -> None:
        pw.context.cookie_list = [c for c in pw.context.cookie_list if c["name"] != "session"]

    pw.context.page.on_goto = _app_deletes_it

    target = _export(pw, root, ["https://shop.test/"], tmp_path / "run")

    assert json.loads(target.read_text(encoding="utf-8"))["cookies"] == [_cookie("other")]


def test_export_opens_the_profile_without_javascript(tmp_path: Path) -> None:
    pw = _FakePlaywright()

    _export(pw, _profile_root(tmp_path), ["https://shop.test/"], tmp_path / "run")

    assert pw.chromium.script_flags == [False]


def test_export_opens_the_root_of_an_origin_once_for_two_addresses(tmp_path: Path) -> None:
    pw = _FakePlaywright()

    _export(
        pw,
        _profile_root(tmp_path),
        ["https://shop.test/b", "https://shop.test/a", "https://shop.test/a"],
        tmp_path / "run",
    )

    assert pw.context.page.visited == ["https://shop.test/"]


def test_a_folder_under_another_spelling_of_the_output_folder_is_inside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real"
    (real / "output").mkdir(parents=True)
    alias = tmp_path / "alias"
    _symlink(alias, real, folder=True)
    monkeypatch.setattr(browser_modes, "is_same_or_inside", lambda *_args: False)

    assert _inside(alias / "output" / "project" / ".sessions", real / "output") is True
    assert _inside(tmp_path / "elsewhere" / ".sessions", real / "output") is False


def test_export_restores_the_cookies_before_it_opens_any_page(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    _snapshot(_CookieContext([_cookie("session")]), root)
    pw = _FakePlaywright()

    _export(pw, root, ["https://shop.test/app"], tmp_path / "run")

    assert pw.context.events == ["route", "add_cookies", "new_page", "goto https://shop.test/"]


def test_export_answers_every_request_itself_and_keeps_service_workers_out(
    tmp_path: Path,
) -> None:
    pw = _FakePlaywright()

    _export(pw, _profile_root(tmp_path), ["https://shop.test/"], tmp_path / "run")

    assert pw.chromium.service_workers == ["block"]
    assert [pattern for pattern, _handler in pw.context.routes] == ["**/*"]
    assert pw.context.routes[0][1] is browser_modes._answer_locally


def test_the_local_answer_is_an_empty_html_page() -> None:
    fulfilled: list[dict[str, object]] = []

    class _Route:
        def fulfill(self, **kwargs: object) -> None:
            fulfilled.append(kwargs)

    browser_modes._answer_locally(cast(Route, _Route()))

    [answer] = fulfilled
    assert answer["status"] == 200
    assert answer["content_type"] == "text/html"
    assert answer["body"] == browser_modes._EMPTY_PAGE
    assert "<script" not in str(answer["body"])


def test_export_refuses_a_linked_profile_folder(tmp_path: Path) -> None:
    real = tmp_path / "real-profile"
    real.mkdir()
    root = tmp_path / "sessions"
    root.mkdir()
    _symlink(profile_folder(root), real, folder=True)
    pw = _FakePlaywright()

    with pytest.raises(PathOutsideBaseError, match="link or reparse point"):
        _export(pw, root, ["https://shop.test/"], tmp_path / "run")

    assert pw.chromium.launches == []


def test_the_checked_profile_folder_is_created_for_this_user_only(tmp_path: Path) -> None:
    profile = checked_profile_folder(tmp_path)

    assert profile == profile_folder(tmp_path)
    assert profile.is_dir()
    assert checked_profile_folder(tmp_path) == profile


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_a_new_profile_folder_is_readable_by_this_user_only(tmp_path: Path) -> None:
    assert stat.S_IMODE(checked_profile_folder(tmp_path).stat().st_mode) == 0o700


def test_a_linked_profile_folder_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real-profile"
    real.mkdir()
    root = tmp_path / "sessions"
    root.mkdir()
    _symlink(profile_folder(root), real, folder=True)

    with pytest.raises(PathOutsideBaseError, match="link or reparse point"):
        checked_profile_folder(root)


def test_export_puts_the_sign_in_browsers_session_cookies_into_the_copy(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    _snapshot(_CookieContext([_cookie("session")]), root)
    pw = _FakePlaywright()
    pw.context.live_cookies = True

    target = _export(pw, root, ["https://shop.test/"], tmp_path / "run")

    state = json.loads(target.read_text(encoding="utf-8"))
    assert state["cookies"] == [_cookie("session")]


def test_export_ignores_a_snapshot_reached_through_a_link(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    outside = _outside_file(tmp_path, json.dumps({"cookies": [_cookie("planted")]}).encode())
    _snapshot_path(root).symlink_to(outside)

    target = _export(_FakePlaywright(), root, ["https://shop.test/"], tmp_path / "run")

    assert json.loads(target.read_text(encoding="utf-8")) == _STATE


def test_export_refuses_to_write_the_run_copy_through_a_link(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    files_dir = tmp_path / "run"
    files_dir.mkdir()
    outside = _outside_file(tmp_path)
    (files_dir / PROFILE_STATE_FILENAME).symlink_to(outside)

    with pytest.raises(OSError, match="leaves the allowed folder"):
        _export(_FakePlaywright(), root, ["https://shop.test/"], files_dir)

    assert outside.read_bytes() == b"outside"


def test_read_storage_state_reads_a_state_object(tmp_path: Path) -> None:
    (tmp_path / "state.json").write_text(json.dumps(_STATE), encoding="utf-8")

    assert read_storage_state(tmp_path, Path("state.json")) == _STATE


@pytest.mark.parametrize(
    "content", [None, "[1, 2]", "not json", '"text"'], ids=["missing", "list", "invalid", "str"]
)
def test_read_storage_state_gives_none_for_a_missing_or_unusable_file(
    tmp_path: Path, content: str | None
) -> None:
    if content is not None:
        (tmp_path / "state.json").write_text(content, encoding="utf-8")

    assert read_storage_state(tmp_path, Path("state.json")) is None


def test_read_storage_state_never_follows_a_link(tmp_path: Path) -> None:
    outside = _outside_file(tmp_path, json.dumps(_STATE).encode())
    base = tmp_path / "base"
    base.mkdir()
    (base / "state.json").symlink_to(outside)
    (base / "linked").symlink_to(outside.parent, target_is_directory=True)

    assert read_storage_state(base, Path("state.json")) is None
    assert read_storage_state(base, Path("linked", "keep.json")) is None


def test_read_storage_state_refuses_a_file_over_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = json.dumps(_STATE).encode()
    (tmp_path / "state.json").write_bytes(data)
    monkeypatch.setattr(browser_modes, "_MAX_STATE_BYTES", len(data) - 1)

    assert read_storage_state(tmp_path, Path("state.json")) is None

    monkeypatch.setattr(browser_modes, "_MAX_STATE_BYTES", len(data))
    assert read_storage_state(tmp_path, Path("state.json")) == _STATE


def test_my_browser_not_open_names_the_browser() -> None:
    assert my_browser_not_open("msedge").startswith("Open Edge first")
    assert my_browser_not_open("chrome").startswith("Open Chrome first")


@pytest.mark.parametrize(
    ("channel", "parts"),
    [("msedge", ("Microsoft", "Edge")), ("chrome", ("Google", "Chrome"))],
)
def test_my_browser_on_windows_is_open_when_its_lockfile_cannot_be_opened(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    channel: MyBrowserChannel,
    parts: tuple[str, ...],
) -> None:
    folder = tmp_path.joinpath(*parts, "User Data")
    environ = {"LOCALAPPDATA": str(tmp_path)}

    def _is_open() -> bool:
        return my_browser_is_open(channel, platform="win32", environ=environ, home=tmp_path)

    assert _is_open() is False

    folder.mkdir(parents=True)
    lockfile = folder / "lockfile"
    lockfile.write_bytes(b"")
    assert _is_open() is False

    real_open = Path.open

    def _locked_open(self: Path, *args: Any, **kwargs: Any) -> object:
        if self == lockfile:
            raise PermissionError(13, "The process cannot access the file")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _locked_open)
    assert _is_open() is True


_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32", reason="os.kill(pid, 0) ends the process on Windows"
)


@_POSIX_ONLY
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_my_browser_on_posix_is_open_while_its_singleton_lock_names_a_live_process(
    tmp_path: Path, platform: str
) -> None:
    if platform == "darwin":
        folder = tmp_path / "Library" / "Application Support" / "Microsoft Edge"
        environ: dict[str, str] = {}
    else:
        folder = tmp_path / "config" / "microsoft-edge"
        environ = {"XDG_CONFIG_HOME": str(tmp_path / "config")}
    lock = folder / "SingletonLock"

    def _is_open() -> bool:
        return my_browser_is_open("msedge", platform=platform, environ=environ, home=tmp_path)

    assert _is_open() is False

    folder.mkdir(parents=True)
    lock.symlink_to(f"host-{os.getpid()}")
    assert _is_open() is True

    lock.unlink()
    lock.symlink_to("host-2147483647")
    assert _is_open() is False

    lock.unlink()
    lock.symlink_to("host-not-a-pid")
    assert _is_open() is False

    lock.unlink()
    lock.write_text(f"host-{os.getpid()}", encoding="utf-8")
    assert _is_open() is False

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Playwright

from sta_fw.browser_modes import (
    EXTENSION_INSTALL_URL,
    PROFILE_DIRNAME,
    PROJECT_SESSIONS_DIRNAME,
    BrowserModeError,
    export_profile_state,
    extension_headers,
    extension_url,
    my_browser_connect_failed,
    profile_channel,
    profile_folder,
    profile_in_use_message,
    profile_lock,
    session_root,
)
from sta_fw.config import MyBrowserChannel

_STATE: dict[str, object] = {"cookies": [{"name": "session", "value": "abc"}], "origins": []}


class _FakePage:
    def __init__(self, failing: set[str]) -> None:
        self._failing = failing
        self.visited: list[str] = []
        self.goto_options: list[tuple[str, int]] = []

    def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
        self.visited.append(url)
        self.goto_options.append((wait_until, timeout))
        if url in self._failing:
            raise PlaywrightError("net::ERR_CONNECTION_REFUSED")


class _FakeContext:
    def __init__(self, *, state_error: Exception | None, failing: set[str]) -> None:
        self._state_error = state_error
        self.page = _FakePage(failing)
        self.closed = False
        self.state_calls: list[bool] = []

    def new_page(self) -> _FakePage:
        return self.page

    def storage_state(self, *, indexed_db: bool) -> dict[str, object]:
        self.state_calls.append(indexed_db)
        if self._state_error is not None:
            raise self._state_error
        return _STATE

    def close(self) -> None:
        self.closed = True


class _FakeChromium:
    def __init__(self, context: _FakeContext, launch_error: Exception | None) -> None:
        self._context = context
        self._launch_error = launch_error
        self.launches: list[tuple[str, str | None, bool]] = []

    def launch_persistent_context(
        self, user_data_dir: str, *, channel: str | None, headless: bool
    ) -> _FakeContext:
        self.launches.append((user_data_dir, channel, headless))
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


def _export(pw: _FakePlaywright, root: Path, urls: list[str], target: Path) -> None:
    export_profile_state(cast(Playwright, pw), root, urls, channel="msedge", target=target)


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
        "x-playwright-extension-close-tabs-on-disconnect": "true",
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
        _export(pw, tmp_path, ["https://shop.test/"], tmp_path / "state.json")

    assert pw.chromium.launches == []
    assert not (tmp_path / "state.json").exists()


def test_export_refuses_while_the_profile_lock_is_held(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    pw = _FakePlaywright()

    with profile_lock(root) as held:
        assert held is True
        with pytest.raises(BrowserModeError) as exc_info:
            _export(pw, root, ["https://shop.test/"], tmp_path / "state.json")

    assert str(exc_info.value) == profile_in_use_message()
    assert pw.chromium.launches == []
    assert not (tmp_path / "state.json").exists()


def test_export_opens_each_http_origin_once_and_writes_the_state(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    target = tmp_path / "run" / "state.json"
    pw = _FakePlaywright()

    _export(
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
        target,
    )

    assert pw.chromium.launches == [(str(profile_folder(root)), "msedge", True)]
    assert pw.context.page.visited == ["http://wms.test:8080/", "https://shop.test/"]
    assert {wait for wait, _ in pw.context.page.goto_options} == {"domcontentloaded"}
    assert pw.context.state_calls == [True]
    assert json.loads(target.read_text(encoding="utf-8")) == _STATE
    assert pw.context.closed is True


def test_export_goes_on_when_one_app_address_does_not_load(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    target = tmp_path / "state.json"
    pw = _FakePlaywright(failing={"https://down.test/"})

    _export(pw, root, ["https://down.test/", "https://shop.test/"], target)

    assert pw.context.page.visited == ["https://down.test/", "https://shop.test/"]
    assert json.loads(target.read_text(encoding="utf-8")) == _STATE


def test_export_closes_the_profile_and_releases_the_lock_when_reading_the_state_fails(
    tmp_path: Path,
) -> None:
    root = _profile_root(tmp_path)
    target = tmp_path / "state.json"
    pw = _FakePlaywright(state_error=PlaywrightError("Target closed"))

    with pytest.raises(BrowserModeError, match="sessions could not be read: Target closed"):
        _export(pw, root, ["https://shop.test/"], target)

    assert pw.context.closed is True
    assert not target.exists()
    with profile_lock(root) as held:
        assert held is True


def test_export_reports_a_profile_that_does_not_open(tmp_path: Path) -> None:
    root = _profile_root(tmp_path)
    pw = _FakePlaywright(launch_error=PlaywrightError("ProcessSingleton: profile in use"))

    with pytest.raises(BrowserModeError, match="could not be opened: ProcessSingleton"):
        _export(pw, root, ["https://shop.test/"], tmp_path / "state.json")

    with profile_lock(root) as held:
        assert held is True

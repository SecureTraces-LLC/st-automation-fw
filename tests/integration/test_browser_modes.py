"""Browser modes with a real Chromium: the Sign-in profile end to end, and the App in a shared
context the way My browser uses the person's own (the extension itself cannot run here)."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from playwright.sync_api import Browser, BrowserContext, Page, Playwright

from sta_fw import App
from sta_fw.apps import _ACTIVE_APPS_KEY, MyBrowserProvider, opened_pages
from sta_fw.browser_modes import (
    MY_BROWSER_ONE_AT_A_TIME,
    PROFILE_SNAPSHOT_FILENAME,
    PROFILE_STATE_FILENAME,
    export_profile_state,
    profile_folder,
    profile_lock,
    profile_snapshot,
)
from sta_fw.config import AppEnvironment
from tests.integration.test_sign_in_browser import _make_project
from tests.sign_in_server import SignInSite, run_sign_in_site

pytestmark = [pytest.mark.integration, pytest.mark.browser]

_PROFILE_MODE = ("--browser-mode", "sign_in_profile")


def _sign_in_to_profile(browser: Browser, root: Path, site: SignInSite) -> None:
    """What a person does in the sign-in browser, done headless."""
    context = browser.browser_type.launch_persistent_context(
        str(profile_folder(root)), headless=True
    )
    try:
        page = context.new_page()
        page.goto(f"{site.base_url}/login")
        page.get_by_label("Email").fill("person@example.test")
        page.get_by_label("Password").fill("not-a-real-password")
        page.get_by_role("button", name="Sign in").click()
        page.get_by_role("button", name="Sign out").wait_for()
        # As the sign-in browser does while it is open.
        profile_snapshot(context, root)
    finally:
        context.close()


def test_sign_in_profile_run_starts_signed_in_and_removes_its_copy_of_the_sessions(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: Browser,
) -> None:
    with run_sign_in_site(cookie_max_age=3600) as site:
        work, _output = _make_project(pytester, tmp_path, monkeypatch, site)
        _sign_in_to_profile(browser, work, site)
        assert site.form_posts == 1

        result = pytester.runpytest_subprocess(*_PROFILE_MODE)

    result.assert_outcomes(passed=1)
    assert site.form_posts == 1
    assert [path.name for path in (work / "runs").iterdir()] != []
    assert list(work.rglob(PROFILE_STATE_FILENAME)) == []
    assert not (work / "sign-ins").exists()
    with profile_lock(work) as free:
        assert free is True


_STORE_SCRIPT = """async () => {
  localStorage.setItem("k", "v");
  await new Promise((resolve, reject) => {
    const request = indexedDB.open("db", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("s");
    request.onsuccess = () => { request.result.close(); resolve(true); };
    request.onerror = () => reject(request.error);
  });
}"""


def test_the_export_sends_no_request_to_the_site_and_still_copies_all_storage(
    browser: Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The export uses only the browser type of the running Playwright.
    playwright = cast(Playwright, SimpleNamespace(chromium=browser.browser_type))
    root = tmp_path / "sessions"
    profile_folder(root).mkdir(parents=True)
    with run_sign_in_site() as site:
        context = browser.browser_type.launch_persistent_context(
            str(profile_folder(root)), headless=True
        )
        try:
            page = context.new_page()
            page.goto(f"{site.base_url}/login")
            page.evaluate(_STORE_SCRIPT)
        finally:
            context.close()
        cookie = {
            "name": "session",
            "value": "kept",
            "domain": "127.0.0.1",
            "path": "/",
            "expires": -1,
            "httpOnly": True,
            "secure": False,
            "sameSite": "Lax",
        }
        (profile_folder(root) / PROFILE_SNAPSHOT_FILENAME).write_text(
            json.dumps({"cookies": [cookie]}), encoding="utf-8"
        )
        requests: list[str] = []
        real_parse = BaseHTTPRequestHandler.parse_request

        def _counting(handler: BaseHTTPRequestHandler) -> bool:
            parsed = real_parse(handler)
            requests.append(handler.path)
            return parsed

        monkeypatch.setattr(BaseHTTPRequestHandler, "parse_request", _counting)

        target = export_profile_state(
            playwright,
            root,
            [f"{site.base_url}/home", f"{site.base_url}/login"],
            channel=None,
            files_dir=tmp_path / "run",
        )

    assert requests == []
    state = json.loads(target.read_text(encoding="utf-8"))
    assert [c["name"] for c in state["cookies"]] == ["session"]
    [origin] = state["origins"]
    assert origin["origin"] == site.base_url
    assert origin["localStorage"] == [{"name": "k", "value": "v"}]
    assert [db["name"] for db in origin["indexedDB"]] == ["db"]


def test_sign_in_profile_keeps_a_session_cookie(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: Browser,
) -> None:
    with run_sign_in_site() as site:
        work, _output = _make_project(pytester, tmp_path, monkeypatch, site)
        _sign_in_to_profile(browser, work, site)

        result = pytester.runpytest_subprocess(*_PROFILE_MODE)

    result.assert_outcomes(passed=1)
    assert site.form_posts == 1


def test_sign_in_profile_run_refuses_while_the_sign_in_browser_is_open(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with run_sign_in_site() as site:
        work, _output = _make_project(pytester, tmp_path, monkeypatch, site)
        profile_folder(work).mkdir(parents=True)
        with profile_lock(work) as held:
            assert held is True
            result = pytester.runpytest_subprocess(*_PROFILE_MODE)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(
        ["*The sign-in browser is open; close it before starting a run with the Sign-in profile*"]
    )
    assert site.form_posts == 0


def test_sign_in_profile_run_stops_when_there_is_no_profile_yet(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with run_sign_in_site() as site:
        work, _output = _make_project(pytester, tmp_path, monkeypatch, site)
        result = pytester.runpytest_subprocess(*_PROFILE_MODE)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*No sign-in profile yet*"])
    assert not profile_folder(work).exists()


def test_a_project_session_folder_inside_the_output_folder_is_refused(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with run_sign_in_site() as site, tempfile.TemporaryDirectory() as work_elsewhere:
        _make_project(pytester, tmp_path, monkeypatch, site)
        # The project inside the output folder; the work folder apart from both.
        monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(pytester.path.parent))
        monkeypatch.setenv("STA_FW_WORK_FOLDER", str(work_elsewhere))
        automation = pytester.path / "automation.yaml"
        automation.write_text(
            automation.read_text(encoding="utf-8") + "session_folder: project\n",
            encoding="utf-8",
        )
        result = pytester.runpytest_subprocess()

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*The session folder must not be inside the output folder*"])
    assert not (pytester.path / ".sessions").exists()
    assert site.form_posts == 0


def test_my_browser_run_refuses_a_browser_other_than_chromium(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with run_sign_in_site() as site:
        _make_project(pytester, tmp_path, monkeypatch, site)
        result = pytester.runpytest_subprocess(
            "--browser-mode", "my_browser", "--browser", "firefox"
        )

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*My browser needs --browser chromium (Edge or Chrome)*"])


# The App in a shared context: a real Chromium stands in for the person's browser.


def test_my_browser_run_refuses_more_than_one_worker(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with run_sign_in_site() as site:
        _make_project(pytester, tmp_path, monkeypatch, site)
        result = pytester.runpytest_subprocess("--browser-mode", "my_browser", "-n", "2")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines([f"*{MY_BROWSER_ONE_AT_A_TIME}; use -n 1 or leave out -n*"])
    assert site.form_posts == 0


class _PersonsBrowser(MyBrowserProvider):
    def __init__(self, browser: Browser) -> None:
        super().__init__("msedge", "Default", "Automation: Test")
        self._persons = browser
        browser.contexts[0].on("page", self._track_page)

    def get_browser(self) -> Browser:
        return self._persons


class _Item:
    def __init__(self, apps: list[App]) -> None:
        self.stash = pytest.Stash()
        self.stash[_ACTIVE_APPS_KEY] = apps


class _ShopApp(App):
    pass


class _AdminApp(App):
    pass


@pytest.fixture
def persons_context(browser: Browser) -> Iterator[BrowserContext]:
    persons = browser.browser_type.launch(headless=True)
    try:
        persons.new_context()
        yield persons.contexts[0]
    finally:
        persons.close()


@pytest.fixture
def site() -> Iterator[SignInSite]:
    with run_sign_in_site() as running:
        yield running


def _shared_app(cls: type[App], name: str, context: BrowserContext, site: SignInSite) -> App:
    assert context.browser is not None
    return cls(name, "qa", AppEnvironment(ui_url=site.base_url), _PersonsBrowser(context.browser))


def _open_popup(page: Page) -> Page:
    with page.expect_popup() as popup:
        page.evaluate("window.open('/login')")
    return popup.value


def _opened(app: App) -> list[Page]:
    return [page for _name, page in opened_pages(cast(pytest.Item, _Item([app])))]


def test_shared_context_release_closes_only_the_cases_tabs(
    persons_context: BrowserContext, site: SignInSite
) -> None:
    persons_tab = persons_context.new_page()
    app = _shared_app(_ShopApp, "shop", persons_context, site)

    page = app.page
    page.goto(app.address("/login"))
    popup = _open_popup(page)
    persons_popup = _open_popup(persons_tab)

    assert _opened(app) == [page, popup]

    App._release(app)

    assert page.is_closed()
    assert popup.is_closed()
    assert persons_context.pages == [persons_tab, persons_popup]
    persons_context.new_page().close()


def test_shared_context_serves_two_apps_in_one_case(
    persons_context: BrowserContext, site: SignInSite
) -> None:
    assert persons_context.browser is not None
    provider = _PersonsBrowser(persons_context.browser)
    config = AppEnvironment(ui_url=site.base_url)
    shop = _ShopApp("shop", "qa", config, provider)
    admin = _AdminApp("admin", "qa", config, provider)
    try:
        _ = shop.page
        _ = admin.page
    finally:
        App._release(shop)
        App._release(admin)


def test_shared_context_release_closes_a_tab_whose_opener_the_case_closed(
    persons_context: BrowserContext, site: SignInSite
) -> None:
    app = _shared_app(_ShopApp, "shop", persons_context, site)
    page = app.page
    page.goto(app.address("/login"))
    popup = _open_popup(page)
    page.close()

    try:
        assert _opened(app) == [popup]
        App._release(app)
        assert popup.is_closed()
    finally:
        App._release(app)

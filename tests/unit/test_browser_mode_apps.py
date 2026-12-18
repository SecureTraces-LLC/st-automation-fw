"""The App and its browser providers in the Sign-in profile and My browser modes, with fakes."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest
from playwright.sync_api import Browser, Locator, Page
from playwright.sync_api import Error as PlaywrightError

from sta_fw import App, AppConfigError
from sta_fw.apps import (
    _ACTIVE_APPS_KEY,
    BrowserProvider,
    MyBrowserProvider,
    ProfileBrowserProvider,
    _xdist_workers,
    opened_pages,
)
from sta_fw.blockers import WEBAUTHN_WATCH_SCRIPT
from sta_fw.browser_modes import (
    EXTENSION_INSTALL_URL,
    PROFILE_STATE_FILENAME,
    extension_headers,
    my_browser_not_open,
)
from sta_fw.config import AppEnvironment
from sta_fw.saved_sign_ins import SavedSignIns

_URL = "http://127.0.0.1:8000"
_STATE = {"cookies": [{"name": "session", "value": "abc"}], "origins": []}
_RUN_LABEL = "Automation: Demo"


class _ShopApp(App):
    pass


class _Tracing:
    def __init__(self) -> None:
        self.started = 0
        self.stopped = 0

    def start(self, *, screenshots: bool, snapshots: bool, sources: bool) -> None:
        del screenshots, snapshots, sources
        if self.started > self.stopped:
            raise PlaywrightError("Tracing.start: Tracing has been already started")
        self.started += 1

    def stop(self, *, path: Path | None = None) -> None:
        del path
        self.stopped += 1


class _Page:
    def __init__(self, context: _Context, opener: _Page | None) -> None:
        self._context = context
        self._opener = opener
        self.closed = False
        self.visited: list[str] = []
        self.timeout: float | None = None

    @property
    def context(self) -> _Context:
        return self._context

    def opener(self) -> _Page | None:
        return None if self._opener is None or self._opener.closed else self._opener

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True
        self._context.pages.remove(self)

    def goto(self, url: str) -> None:
        self.visited.append(url)

    def set_default_timeout(self, timeout: float) -> None:
        self.timeout = timeout


class _Context:
    def __init__(self) -> None:
        self.pages: list[_Page] = []
        self.tracing = _Tracing()
        self.init_scripts: list[str] = []
        self.timeout: float | None = None
        self.closed = False
        self.state_reads = 0
        self.state_writes: list[object] = []
        self.page_handlers: list[object] = []

    def add_page(self, opener: _Page | None = None) -> _Page:
        page = _Page(self, opener)
        self.pages.append(page)
        return page

    def new_page(self) -> _Page:
        return self.add_page()

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    def on(self, event: str, handler: object) -> None:
        assert event == "page"
        self.page_handlers.append(handler)

    def set_default_timeout(self, timeout: float) -> None:
        self.timeout = timeout

    def storage_state(self, *, indexed_db: bool = False) -> dict[str, object]:
        del indexed_db
        self.state_reads += 1
        return {"cookies": [], "origins": []}

    def set_storage_state(self, state: object) -> None:
        self.state_writes.append(state)

    def close(self) -> None:
        self.closed = True


class _Browser:
    """A launched browser (Clean browser, Sign-in profile) or the person's (My browser)."""

    def __init__(self, contexts: list[_Context] | None = None) -> None:
        self.contexts = [] if contexts is None else contexts
        self.new_context_calls: list[dict[str, object]] = []
        self.closed = False

    def new_context(self, **kwargs: object) -> _Context:
        self.new_context_calls.append(kwargs)
        context = _Context()
        self.contexts.append(context)
        return context

    def close(self) -> None:
        self.closed = True


class _Chromium:
    def __init__(self, browser: _Browser, error: Exception | None) -> None:
        self._browser = browser
        self._error = error
        self.connects: list[tuple[str, dict[str, str], float]] = []

    def connect_over_cdp(
        self, endpoint_url: str, *, headers: dict[str, str], timeout: float
    ) -> _Browser:
        self.connects.append((endpoint_url, headers, timeout))
        if self._error is not None:
            raise self._error
        return self._browser


class _Playwright:
    def __init__(self, browser: _Browser, error: Exception | None) -> None:
        self.chromium = _Chromium(browser, error)
        self.starts = 0
        self.stopped = 0

    def start(self) -> _Playwright:
        self.starts += 1
        return self

    def stop(self) -> None:
        self.stopped += 1


def _my_browser(
    monkeypatch: pytest.MonkeyPatch,
    browser: _Browser,
    *,
    error: Exception | None = None,
    profile: str = "Profile 1",
    is_open: list[bool] | None = None,
) -> tuple[MyBrowserProvider, _Playwright]:
    """`is_open` holds whether the person's browser runs; a test may change it."""
    pw = _Playwright(browser, error)
    state = [True] if is_open is None else is_open

    def _is_open(channel: str) -> bool:
        assert channel == "msedge"
        return state[0]

    monkeypatch.setattr("sta_fw.apps.sync_playwright", lambda: pw)
    monkeypatch.setattr("sta_fw.apps.my_browser_is_open", _is_open)
    return MyBrowserProvider("msedge", profile, _RUN_LABEL), pw


class _CleanProvider(BrowserProvider):
    def __init__(self, browser: _Browser) -> None:
        super().__init__()
        self._fake = browser

    def get_browser(self) -> Browser:
        return cast(Browser, self._fake)


class _ProfileProvider(ProfileBrowserProvider):
    def __init__(self, browser: _Browser, files_dir: Path) -> None:
        super().__init__()
        self._fake = browser
        self.files_dir = files_dir

    def get_browser(self) -> Browser:
        return cast(Browser, self._fake)


class _Locator:
    def __init__(self, *, visible: bool) -> None:
        self._visible = visible
        self.waits: list[tuple[str, float]] = []

    def wait_for(self, *, state: str, timeout: float) -> None:
        self.waits.append((state, timeout))
        if not self._visible:
            raise PlaywrightError("Timeout 5000ms exceeded")


class _Item:
    def __init__(self, apps: list[App]) -> None:
        self.stash = pytest.Stash()
        self.stash[_ACTIVE_APPS_KEY] = apps


def _files_dir(tmp_path: Path, content: str | None = None) -> Path:
    """A run's files folder holding the copy of the profile's sessions."""
    files_dir = tmp_path / "run"
    files_dir.mkdir()
    state = json.dumps(_STATE) if content is None else content
    (files_dir / PROFILE_STATE_FILENAME).write_text(state, encoding="utf-8")
    return files_dir


def _app(provider: BrowserProvider | MyBrowserProvider, *, timeout_ms: int = 4_000) -> _ShopApp:
    return _ShopApp("shop", "qa", AppEnvironment(ui_url=_URL, timeout_ms=timeout_ms), provider)


# Sign-in profile: the copied sessions


def test_profile_start_state_needs_the_copied_sessions() -> None:
    provider = ProfileBrowserProvider()

    with pytest.raises(AppConfigError, match="sessions were not copied for this run"):
        provider.start_state()


@pytest.mark.parametrize(
    "content", [None, "[1, 2]", "not json", '"text"'], ids=["missing", "list", "invalid", "str"]
)
def test_profile_start_state_refuses_a_missing_or_unusable_file(
    tmp_path: Path, content: str | None
) -> None:
    provider = ProfileBrowserProvider()
    provider.files_dir = tmp_path if content is None else _files_dir(tmp_path, content)

    with pytest.raises(AppConfigError, match="sessions could not be read"):
        provider.start_state()


def test_profile_start_state_reads_the_file_once(tmp_path: Path) -> None:
    provider = ProfileBrowserProvider()
    provider.files_dir = _files_dir(tmp_path)

    first = provider.start_state()
    (provider.files_dir / PROFILE_STATE_FILENAME).unlink()
    second = provider.start_state()

    assert first == _STATE
    assert second is first


def test_profile_start_state_never_reads_through_a_link(tmp_path: Path) -> None:
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(_STATE), encoding="utf-8")
    files_dir = tmp_path / "run"
    files_dir.mkdir()
    (files_dir / PROFILE_STATE_FILENAME).symlink_to(outside)
    provider = ProfileBrowserProvider()
    provider.files_dir = files_dir

    with pytest.raises(AppConfigError, match="sessions could not be read"):
        provider.start_state()


def test_case_contexts_start_from_the_profile_sessions_only_in_sign_in_profile_mode(
    tmp_path: Path,
) -> None:
    clean_browser = _Browser()
    profile_browser = _Browser()
    clean = _app(_CleanProvider(clean_browser))
    profile = _app(_ProfileProvider(profile_browser, _files_dir(tmp_path)))

    _ = clean.page
    _ = profile.page

    assert clean_browser.new_context_calls == [{"base_url": _URL}]
    assert profile_browser.new_context_calls == [{"base_url": _URL, "storage_state": _STATE}]
    for browser in (clean_browser, profile_browser):
        [context] = browser.contexts
        assert context.init_scripts == [WEBAUTHN_WATCH_SCRIPT]
    App._release(clean)
    App._release(profile)
    assert clean_browser.contexts[0].closed is True
    assert profile_browser.contexts[0].closed is True


# My browser: the provider


def test_my_browser_connects_through_the_extension_once(monkeypatch: pytest.MonkeyPatch) -> None:
    context = _Context()
    browser = _Browser([context])
    provider, pw = _my_browser(monkeypatch, browser)

    first = provider.get_browser()
    second = provider.get_browser()

    assert first is cast(Browser, browser)
    assert second is first
    assert pw.chromium.connects == [
        ("extension://msedge/Profile%201", extension_headers(_RUN_LABEL), 300_000)
    ]
    assert context.init_scripts == [WEBAUTHN_WATCH_SCRIPT]
    assert provider.visible is True
    assert provider.start_state() is None


def test_my_browser_refuses_until_the_persons_browser_is_open_then_connects_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    is_open = [False]
    browser = _Browser([_Context()])
    provider, pw = _my_browser(monkeypatch, browser, is_open=is_open)

    for _ in range(2):
        with pytest.raises(AppConfigError) as refused:
            provider.get_browser()
        assert str(refused.value) == my_browser_not_open("msedge")
    assert pw.starts == 0

    is_open[0] = True
    assert provider.get_browser() is cast(Browser, browser)
    is_open[0] = False
    assert provider.get_browser() is cast(Browser, browser)
    assert len(pw.chromium.connects) == 1


def test_my_browser_failed_connect_is_reported_once_and_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, pw = _my_browser(
        monkeypatch,
        _Browser([_Context()]),
        error=PlaywrightError("Timeout 120000ms exceeded.\nCall log:\n  - connecting"),
    )

    with pytest.raises(AppConfigError) as first:
        provider.get_browser()
    with pytest.raises(AppConfigError) as second:
        provider.get_browser()

    assert "Could not connect to your Edge (profile 'Profile 1')" in str(first.value)
    assert "Timeout 120000ms exceeded." in str(first.value)
    assert "Call log" not in str(first.value)
    assert EXTENSION_INSTALL_URL in str(first.value)
    assert str(second.value) == str(first.value)
    assert len(pw.chromium.connects) == 1
    assert pw.starts == 1
    assert pw.stopped == 1


def test_my_browser_without_a_window_is_a_failed_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = _Browser()
    provider, pw = _my_browser(monkeypatch, browser)

    with pytest.raises(AppConfigError, match="the browser offered no window to use"):
        provider.get_browser()

    assert browser.closed is True
    assert pw.stopped == 1


def test_my_browser_connect_error_without_a_message_is_still_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, _pw = _my_browser(monkeypatch, _Browser([_Context()]), error=PlaywrightError(""))

    with pytest.raises(AppConfigError, match=EXTENSION_INSTALL_URL):
        provider.get_browser()


def test_my_browser_close_disconnects_without_closing_the_persons_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _Context()
    browser = _Browser([context])
    provider, pw = _my_browser(monkeypatch, browser)
    _ = provider.get_browser()

    provider.close()
    provider.close()

    assert browser.closed is True
    assert context.closed is False
    assert pw.stopped == 1


# My browser: the App in the person's context


def test_my_browser_app_opens_a_tab_in_the_persons_context_and_closes_only_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _Context()
    person_tab = context.add_page()
    browser = _Browser([context])
    provider, _pw = _my_browser(monkeypatch, browser)
    app = _app(provider, timeout_ms=4_000)

    page = cast(_Page, app.page)
    popup = context.add_page(opener=page)
    popup_of_popup = context.add_page(opener=popup)
    person_popup = context.add_page(opener=person_tab)

    assert browser.new_context_calls == []
    assert context.init_scripts == [WEBAUTHN_WATCH_SCRIPT]
    assert page.timeout == 4_000
    assert context.timeout is None
    assert context.tracing.started == 1
    assert opened_pages(cast(pytest.Item, _Item([app]))) == [
        ("shop", cast(Page, page)),
        ("shop", cast(Page, popup)),
        ("shop", cast(Page, popup_of_popup)),
    ]

    App._release(app)

    assert [page.closed, popup.closed, popup_of_popup.closed] == [True, True, True]
    assert context.pages == [person_tab, person_popup]
    assert context.closed is False
    assert context.tracing.stopped == 1
    assert opened_pages(cast(pytest.Item, _Item([app]))) == []


def _open_tab(context: _Context, opener: _Page | None = None) -> _Page:
    """A tab the browser opened by itself: the provider hears of it when it opens."""
    page = context.add_page(opener=opener)
    for handler in context.page_handlers:
        cast(Callable[[_Page], None], handler)(page)
    return page


def test_my_browser_case_owns_a_popup_of_its_tab_and_the_popups_of_those(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _Context()
    provider, _pw = _my_browser(monkeypatch, _Browser([context]))
    app = _app(provider)
    page = cast(_Page, app.page)

    popup = _open_tab(context, opener=page)
    popup_of_popup = _open_tab(context, opener=popup)

    assert provider.case_pages == [cast(Page, page), cast(Page, popup), cast(Page, popup_of_popup)]
    App._release(app)
    assert context.pages == []


def test_my_browser_case_does_not_own_a_popup_of_the_persons_tab_even_after_it_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _Context()
    provider, _pw = _my_browser(monkeypatch, _Browser([context]))
    person_tab = context.add_page()
    app = _app(provider)
    _ = app.page

    popup = _open_tab(context, opener=person_tab)
    person_tab.close()
    later_popup = _open_tab(context, opener=popup)

    assert cast(Page, popup) not in provider.case_pages
    assert cast(Page, later_popup) not in provider.case_pages
    App._release(app)
    assert context.pages == [popup, later_popup]


def test_my_browser_case_owns_a_tab_without_an_opener_only_when_its_app_created_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _Context()
    provider, _pw = _my_browser(monkeypatch, _Browser([context]))
    app = _app(provider)

    page = cast(_Page, app.page)
    stray = _open_tab(context)

    assert provider.case_pages == [cast(Page, page)]
    assert cast(Page, stray) not in provider.case_pages
    App._release(app)
    assert context.pages == [stray]


def test_my_browser_tab_whose_opener_cannot_be_read_is_not_owned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _Context()
    provider, _pw = _my_browser(monkeypatch, _Browser([context]))
    app = _app(provider)
    _ = app.page
    stray = _open_tab(context)

    def _broken() -> _Page | None:
        raise PlaywrightError("Target closed")

    stray.opener = _broken  # type: ignore[method-assign]
    provider._track_page(cast(Page, stray))

    assert cast(Page, stray) not in provider.case_pages


class _Options:
    def __init__(self, **options: object) -> None:
        self._options = options

    def getoption(self, name: str, default: object = None) -> object:
        return self._options.get(name, default)


@pytest.mark.parametrize(
    ("options", "workers"),
    [
        ({"numprocesses": 2, "dist": "load"}, 2),
        ({"numprocesses": 1, "dist": "load"}, 1),
        ({"numprocesses": 0}, 0),
        ({"tx": ["2*popen"], "dist": "load"}, 2),
        ({"tx": ["popen", "popen"], "dist": "load"}, 2),
        ({"tx": ["popen"], "dist": "load"}, 1),
        ({"tx": ["3*popen", "popen"], "dist": "load"}, 4),
        ({"tx": ["popen"], "numprocesses": 3, "dist": "load"}, 3),
        ({"tx": ["+2*popen"], "dist": "load"}, 2),
        ({"tx": ["2*popen"], "dist": "no"}, 0),
        ({"tx": ["2*popen"]}, 0),
        ({}, 0),
        ({"tx": None, "numprocesses": None}, 0),
    ],
    ids=[
        "n-2",
        "n-1",
        "n-0",
        "tx-2-times",
        "tx-twice",
        "tx-once",
        "tx-mixed",
        "tx-and-n",
        "tx-plus-sign",
        "tx-dist-no",
        "tx-dist-default",
        "none",
        "unset",
    ],
)
def test_the_xdist_workers_come_from_n_and_from_tx_specs(
    options: dict[str, object], workers: int
) -> None:
    assert _xdist_workers(cast(pytest.Config, _Options(**options))) == workers


def _saved_app(tmp_path: Path, state: bytes) -> tuple[_ShopApp, SavedSignIns, _Page]:
    app = _app(_CleanProvider(_Browser()))
    store = SavedSignIns(tmp_path / "work", "qa")
    store.save("shop", _URL, state)
    app._saved_sign_ins = store
    return app, store, cast(_Page, app.page)


@pytest.mark.parametrize(
    "state",
    [
        b'{"cookies": "broken", "origins": []}',
        b'{"cookies": [], "origins": "broken"}',
        b'{"cookies": [1], "origins": []}',
    ],
)
def test_a_saved_sign_in_of_the_wrong_shape_is_forgotten_and_never_given_to_the_browser(
    tmp_path: Path, state: bytes
) -> None:
    app, store, page = _saved_app(tmp_path, state)
    locator = _Locator(visible=True)

    assert app.use_saved_sign_in(cast(Locator, locator), url="/home") is False

    assert store.read("shop", _URL) is None
    assert page.context.state_writes == []
    assert page.visited == []
    assert locator.waits == []


def test_a_browser_error_while_loading_a_saved_sign_in_propagates_and_keeps_the_file(
    tmp_path: Path,
) -> None:
    saved = b'{"cookies": [], "origins": []}'
    app, store, page = _saved_app(tmp_path, saved)

    def _fail(_state: object) -> None:
        raise PlaywrightError("Target closed")

    page.context.set_storage_state = _fail  # type: ignore[method-assign,assignment]

    with pytest.raises(PlaywrightError, match="Target closed"):
        app.use_saved_sign_in(cast(Locator, _Locator(visible=True)))

    assert store.read("shop", _URL) == saved


def test_a_saved_sign_in_that_is_not_an_object_is_forgotten(tmp_path: Path) -> None:
    app, store, _page = _saved_app(tmp_path, b"[1, 2]")

    assert app.use_saved_sign_in(cast(Locator, _Locator(visible=True))) is False

    assert store.read("shop", _URL) is None


def test_a_saved_sign_in_that_no_longer_works_is_forgotten_unless_a_newer_one_was_saved(
    tmp_path: Path,
) -> None:
    app, store, _page = _saved_app(tmp_path, b'{"cookies": [], "origins": []}')
    newer = b'{"cookies": [{"name": "n"}], "origins": []}'

    class _Racing(_Locator):
        def wait_for(self, *, state: str, timeout: float) -> None:
            store.save("shop", _URL, newer)
            super().wait_for(state=state, timeout=timeout)

    assert app.use_saved_sign_in(cast(Locator, _Racing(visible=False))) is False

    assert store.read("shop", _URL) == newer


class _AdminApp(App):
    pass


def test_my_browser_apps_of_one_case_each_keep_their_own_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _Context()
    provider, _pw = _my_browser(monkeypatch, _Browser([context]))
    shop = _app(provider, timeout_ms=4_000)
    admin = _AdminApp("admin", "qa", AppEnvironment(ui_url=_URL, timeout_ms=9_000), provider)

    shop_page = cast(_Page, shop.page)
    admin_page = cast(_Page, admin.page)

    assert (shop_page.timeout, admin_page.timeout) == (4_000, 9_000)
    assert context.timeout is None
    assert context.tracing.started == 1
    App._release(admin)
    App._release(shop)
    assert shop_page.closed is True
    assert admin_page.closed is True
    assert context.tracing.stopped == 1
    assert context.closed is False


def test_my_browser_app_never_saves_the_persons_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    context = _Context()
    provider, _pw = _my_browser(monkeypatch, _Browser([context]))
    app = _app(provider)
    app._saved_sign_ins = SavedSignIns(tmp_path, "qa")
    _ = app.page

    app._save_sign_in()

    assert context.state_reads == 0
    assert list(tmp_path.rglob("*")) == []


# use_saved_sign_in outside the Clean browser


@pytest.mark.parametrize("mode", ["sign_in_profile", "my_browser"])
@pytest.mark.parametrize("visible", [True, False], ids=["signed-in", "signed-out"])
def test_use_saved_sign_in_only_opens_the_address_and_checks_the_locator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, visible: bool
) -> None:
    browser = _Browser([_Context()] if mode == "my_browser" else [])
    provider: BrowserProvider | MyBrowserProvider = (
        _my_browser(monkeypatch, browser)[0]
        if mode == "my_browser"
        else _ProfileProvider(browser, _files_dir(tmp_path))
    )
    app = _app(provider)
    store = SavedSignIns(tmp_path / "work", "qa")
    store.save("shop", _URL, b'{"cookies": [], "origins": []}')
    app._saved_sign_ins = store
    locator = _Locator(visible=visible)

    result = app.use_saved_sign_in(cast(Locator, locator), url="/home", within=timedelta(seconds=5))

    assert result is visible
    page = cast(_Page, app.page)
    assert page.visited == [f"{_URL}/home"]
    assert locator.waits == [("visible", 5_000)]
    assert page.context.state_writes == []
    assert page.context.state_reads == 0
    assert store.read("shop", _URL) == b'{"cookies": [], "origins": []}'
    App._release(app)

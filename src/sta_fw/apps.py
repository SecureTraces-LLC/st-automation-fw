"""App base class, dynamic app fixtures and lazy per-worker Playwright browser lifecycle."""

from __future__ import annotations

import contextlib
import importlib
import json
import sys
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, cast
from urllib.parse import urljoin

import httpx
import pytest
from playwright.sync_api import (
    Browser,
    BrowserContext,
    BrowserType,
    Expect,
    Locator,
    Page,
    Playwright,
    sync_playwright,
)
from playwright.sync_api import Error as PlaywrightError

from sta_fw.blockers import WEBAUTHN_WATCH_SCRIPT, name_blocker, read_page_facts
from sta_fw.browser_modes import (
    BROWSER_MODES,
    MY_BROWSER_CONNECT_TIMEOUT,
    MY_BROWSER_ONE_AT_A_TIME,
    PROFILE_STATE_FILENAME,
    BrowserModeError,
    app_ui_urls,
    export_profile_state,
    extension_headers,
    extension_url,
    my_browser_connect_failed,
    my_browser_is_open,
    my_browser_not_open,
    profile_channel,
    read_storage_state,
)
from sta_fw.config import (
    AppEnvironment,
    BrowserMode,
    ConfigError,
    MyBrowserChannel,
    Project,
    resolve_inside,
)
from sta_fw.desktop import NO_DISPLAY_NOTE, can_show_browser
from sta_fw.files import write_inside
from sta_fw.handover import POLL_MS, CaseLink, wait_for_person
from sta_fw.records import case_record
from sta_fw.runs import RUN_KEY
from sta_fw.saved_sign_ins import SAVED_SIGN_INS_KEY, SavedSignIns
from sta_fw.secrets import Secret, secret_name_for_message
from sta_fw.secrets import secret as read_secret
from sta_fw.steps import item_case_and_variant, trace_filename

SUPPORTED_BROWSERS: tuple[str, ...] = ("chromium", "firefox", "webkit")

APPS_USED_KEY: pytest.StashKey[list[str]] = pytest.StashKey()
BROWSER_PROVIDER_KEY: pytest.StashKey[AnyBrowserProvider] = pytest.StashKey()
BROWSER_MODE_KEY: pytest.StashKey[BrowserMode] = pytest.StashKey()
# Why the run's browser differs from what was asked, for the report header.
BROWSER_NOTE_KEY: pytest.StashKey[str] = pytest.StashKey()
_ACTIVE_APPS_KEY: pytest.StashKey[list[App]] = pytest.StashKey()

_BROWSER_PROVIDER_FIXTURE = "_sta_fw_browser_provider"
# How long a saved sign-in may take to show the signed-in page before it counts as expired.
SAVED_SIGN_IN_CHECK = timedelta(seconds=10)
# How long a sign-in may take before something on the page is taken to need a person.
SIGN_IN_WITHIN = timedelta(seconds=20)
# A blocker counts once it is still there a poll later, so a page passing through one does not.
_BLOCKER_SIGHTINGS = 2


class AppConfigError(Exception):
    pass


type StorageState = dict[str, Any]


class BrowserProviderProtocol(Protocol):
    @property
    def mode(self) -> BrowserMode: ...

    def get_browser(self) -> Browser: ...

    def start_state(self) -> StorageState | None: ...


class BrowserProvider:
    """Starts one Playwright browser per worker lazily on first page access (Clean browser)."""

    mode: BrowserMode = "clean"

    def __init__(self, browser_name: str = "chromium", *, headed: bool = False) -> None:
        if browser_name not in SUPPORTED_BROWSERS:
            supported = ", ".join(SUPPORTED_BROWSERS)
            raise AppConfigError(f"Unknown browser {browser_name!r}; choose from: {supported}")
        self._browser_name = browser_name
        self._headed = headed
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._start_count = 0

    @property
    def start_count(self) -> int:
        return self._start_count

    @property
    def visible(self) -> bool:
        """Whether the browser windows show, so a person can finish a step in them."""
        return self._headed

    def start_state(self) -> StorageState | None:
        """The browser storage every case context starts from; None for an empty one."""
        return None

    def _browser_type(self, pw: Playwright) -> BrowserType:
        if self._browser_name == "chromium":
            return pw.chromium
        if self._browser_name == "firefox":
            return pw.firefox
        return pw.webkit

    def get_browser(self) -> Browser:
        if self._browser is None:
            pw = sync_playwright().start()
            try:
                browser = self._browser_type(pw).launch(headless=not self._headed)
            except BaseException:
                with contextlib.suppress(PlaywrightError):
                    pw.stop()
                raise
            self._playwright = pw
            self._browser = browser
            self._start_count += 1
        return self._browser

    def close(self) -> None:
        browser = self._browser
        pw = self._playwright
        self._browser = None
        self._playwright = None
        try:
            if browser is not None:
                # Suppress disconnect errors so a dead browser never breaks teardown.
                with contextlib.suppress(PlaywrightError):
                    browser.close()
        finally:
            if pw is not None:
                with contextlib.suppress(PlaywrightError):
                    pw.stop()


class ProfileBrowserProvider(BrowserProvider):
    """Sign-in profile: case contexts start from the sessions the run copied from the profile."""

    mode: BrowserMode = "sign_in_profile"

    def __init__(self, browser_name: str = "chromium", *, headed: bool = False) -> None:
        super().__init__(browser_name, headed=headed)
        # The run's files folder, which holds the copy of the profile's sessions.
        self.files_dir: Path | None = None
        self._state: StorageState | None = None

    def start_state(self) -> StorageState | None:
        if self._state is None:
            if self.files_dir is None:
                raise AppConfigError("The sign-in profile's sessions were not copied for this run")
            loaded = read_storage_state(self.files_dir, Path(PROFILE_STATE_FILENAME))
            if loaded is None:
                raise AppConfigError("The sign-in profile's sessions could not be read")
            self._state = loaded
        return self._state


class MyBrowserProvider:
    """My browser: the person's own Edge or Chrome, reached through the Playwright Extension.

    Cases share its one context, and with it the person's sessions, so they run one at a time.
    The first app a case opens owns the case's trace, and its release closes every tab opened in
    the context during the case, whichever page opened it."""

    mode: BrowserMode = "my_browser"

    def __init__(self, channel: MyBrowserChannel, profile: str, run_label: str) -> None:
        self._channel: MyBrowserChannel = channel
        self._profile = profile
        self._run_label = run_label
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._failure: str | None = None
        self.case_owner: App | None = None
        # The case's own tabs: those its apps opened, and the tabs those opened.
        self.case_pages: list[Page] = []

    @property
    def visible(self) -> bool:
        return True

    def start_state(self) -> StorageState | None:
        return None

    def _track_page(self, page: Page) -> None:
        # Decided when the tab opens, while its opener is known: once the opener closes, a
        # popup from one of the person's own tabs would look like any tab without one.
        opener: Page | None = None
        with contextlib.suppress(PlaywrightError):
            opener = page.opener()
        if opener is not None and opener in self.case_pages and page not in self.case_pages:
            self.case_pages.append(page)

    def get_browser(self) -> Browser:
        if self._failure is not None:
            # One failed connect is enough; later cases do not each wait for it again.
            raise AppConfigError(self._failure)
        if self._browser is None:
            if not my_browser_is_open(self._channel):
                # Not cached: the person can open it and the next case connects.
                raise AppConfigError(my_browser_not_open(self._channel))
            pw = sync_playwright().start()
            try:
                browser = pw.chromium.connect_over_cdp(
                    extension_url(self._channel, self._profile),
                    headers=extension_headers(self._run_label),
                    timeout=MY_BROWSER_CONNECT_TIMEOUT.total_seconds() * 1000,
                )
                if not browser.contexts:
                    browser.close()
                    raise PlaywrightError("the browser offered no window to use")
                context = browser.contexts[0]
                context.add_init_script(WEBAUTHN_WATCH_SCRIPT)
                context.on("page", self._track_page)
            except PlaywrightError as exc:
                with contextlib.suppress(PlaywrightError):
                    pw.stop()
                lines = exc.message.strip().splitlines()
                self._failure = my_browser_connect_failed(
                    self._channel, self._profile, lines[0] if lines else type(exc).__name__
                )
                raise AppConfigError(self._failure) from None
            except BaseException:
                with contextlib.suppress(PlaywrightError):
                    pw.stop()
                raise
            self._playwright = pw
            self._browser = browser
        return self._browser

    def close(self) -> None:
        browser = self._browser
        pw = self._playwright
        self._browser = None
        self._playwright = None
        try:
            if browser is not None:
                # Disconnects; the person's browser and their own tabs stay open.
                with contextlib.suppress(PlaywrightError):
                    browser.close()
        finally:
            if pw is not None:
                with contextlib.suppress(PlaywrightError):
                    pw.stop()


type AnyBrowserProvider = BrowserProvider | MyBrowserProvider


class App:
    """Base class for project apps under apps/<app>/actions.py."""

    def __init__(
        self,
        name: str,
        environment: str,
        config: AppEnvironment,
        browser_provider: BrowserProviderProtocol,
    ) -> None:
        self._name = name
        self._environment = environment
        self._config = config
        self._allowed_secrets = frozenset(config.secrets)
        self._browser_provider = browser_provider
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._tracing_started = False
        self._api: httpx.Client | None = None
        self._api_lock = threading.Lock()
        self._used = False
        self._link = CaseLink()
        self._shares_context = False
        self._saved_sign_ins: SavedSignIns | None = None
        # Per-app Expect keeps each app's timeout separate from Playwright's global default.
        self._expect = Expect()
        self._expect.set_options(timeout=config.timeout_ms)

    @property
    def name(self) -> str:
        return self._name

    @property
    def config(self) -> AppEnvironment:
        return self._config

    @property
    def used(self) -> bool:
        return self._used

    @property
    def page(self) -> Page:
        if self._page is None:
            ui_url = self._config.ui_url
            if ui_url is None:
                raise AppConfigError(
                    f"{self._name} has no ui_url in environment {self._environment}"
                )
            provider = self._browser_provider
            browser = provider.get_browser()
            mine = provider if isinstance(provider, MyBrowserProvider) else None
            shared = mine is not None
            # A context traces once: in the shared context only the case's first app traces.
            traces = mine is None or mine.case_owner is None
            if mine is not None:
                # The person's own context: no base_url, and the WebAuthn watch is added once.
                context = browser.contexts[0]
                if traces:
                    mine.case_owner = self
                    mine.case_pages.clear()
            else:
                state = provider.start_state()
                context = (
                    browser.new_context(base_url=ui_url)
                    if state is None
                    else browser.new_context(base_url=ui_url, storage_state=state)  # type: ignore[arg-type]
                )
            tracing_started = False
            page: Page | None = None
            try:
                if not shared:
                    # Shared, the context's default would be the last app's for every app.
                    context.set_default_timeout(self._config.timeout_ms)
                    context.add_init_script(WEBAUTHN_WATCH_SCRIPT)
                if traces:
                    context.tracing.start(screenshots=True, snapshots=True, sources=False)
                    tracing_started = True
                page = context.new_page()
                if shared:
                    page.set_default_timeout(self._config.timeout_ms)
                    if isinstance(provider, MyBrowserProvider):
                        provider.case_pages.append(page)
            except BaseException:
                try:
                    if tracing_started:
                        with contextlib.suppress(PlaywrightError, OSError):
                            context.tracing.stop()
                finally:
                    with contextlib.suppress(PlaywrightError):
                        if not shared:
                            context.close()
                        elif page is not None:
                            page.close()
                    if mine is not None and mine.case_owner is self:
                        mine.case_owner = None
                raise
            self._shares_context = shared
            self._context = context
            self._page = page
            self._tracing_started = tracing_started
            self._used = True
        return self._page

    @property
    def api(self) -> httpx.Client:
        with self._api_lock:
            if self._api is None:
                api_url = self._config.api_url
                if api_url is None:
                    raise AppConfigError(
                        f"{self._name} has no api_url in environment {self._environment}"
                    )
                self._api = httpx.Client(
                    base_url=api_url,
                    timeout=self._config.timeout_ms / 1000,
                )
                self._used = True
            return self._api

    def secret(self, name: str) -> Secret:
        if name not in self._allowed_secrets:
            raise AppConfigError(
                f"{secret_name_for_message(name)} is not listed for {self._name} "
                f"in environment {self._environment}"
            )
        return read_secret(name)

    @property
    def expect(self) -> Expect:
        return self._expect

    def address(self, url: str) -> str:
        """`url` made absolute against the app's ui_url, as a page's base URL would."""
        return url if self._config.ui_url is None else urljoin(self._config.ui_url, url)

    def use_saved_sign_in(
        self, signed_in: Locator, *, url: str = "/", within: timedelta = SAVED_SIGN_IN_CHECK
    ) -> bool:
        """Loads this app's saved sign-in for the environment, opens `url` and returns True once
        `signed_in` shows. Returns False when there is none, or when it no longer works: it is
        then forgotten and the browser is left signed out.

        With the Sign-in profile or My browser, the browser already holds the sessions: this
        opens `url` and returns whether `signed_in` shows, without saving or forgetting anything."""
        if self._browser_provider.mode != "clean":
            return self._shows_signed_in(signed_in, url, within)
        store = self._saved_sign_ins
        raw = None if store is None else store.read(self._name, self._config.ui_url)
        if store is None or raw is None:
            return False
        try:
            state: object = json.loads(raw)
        except ValueError:
            state = None
        page = self.page
        if not _looks_like_storage_state(state):
            # Not a storage state: forgotten. A browser error below is not the file's fault
            # and leaves it in place.
            store.forget(self._name, self._config.ui_url, only=raw)
            return False
        page.context.set_storage_state(state)  # type: ignore[arg-type]
        if self._shows_signed_in(signed_in, url, within):
            return True
        # Only the one this case read: another worker may have saved a working one meanwhile.
        store.forget(self._name, self._config.ui_url, only=raw)
        page.context.set_storage_state({"cookies": [], "origins": []})
        return False

    def _shows_signed_in(self, signed_in: Locator, url: str, within: timedelta) -> bool:
        self.page.goto(self.address(url))
        try:
            signed_in.wait_for(state="visible", timeout=within.total_seconds() * 1000)
        except PlaywrightError:
            return False
        return True

    def wait_until_signed_in(
        self, signed_in: Locator, *, within: timedelta = SIGN_IN_WITHIN
    ) -> None:
        """Waits until `signed_in` shows, then saves this app's sign-in for later cases and runs.

        When the page shows a captcha, a browser check, a one-time code field or a passkey prompt,
        or `signed_in` does not show within `within`, the browser goes to a person: in a run with
        a visible browser, the case waits for them (the case time limit stands still); otherwise it
        fails at once. The case goes on once `signed_in` shows or the person presses Continue on
        the dashboard."""
        page = self.page
        ends = time.monotonic() + within.total_seconds()
        seen: str | None = None
        sightings = 0
        blocker: str | None = None
        while blocker is None:
            if signed_in.is_visible():
                self._save_sign_in()
                return
            try:
                found = name_blocker(read_page_facts(page))
            except PlaywrightError:
                # The page navigated during the read, as a sign-in usually does; look again.
                found = None
            sightings = sightings + 1 if found is not None and found == seen else 1
            seen = found
            if found is not None and sightings >= _BLOCKER_SIGHTINGS:
                blocker = found
            elif time.monotonic() >= ends:
                blocker = (
                    f"Signing in to {self._name} did not finish within "
                    f"{int(within.total_seconds())}s; something on the page may need you"
                )
            else:
                page.wait_for_timeout(POLL_MS)
        if wait_for_person(
            page, blocker, app=self._name, link=self._link, done=signed_in.is_visible
        ):
            self._save_sign_in()

    def _save_sign_in(self) -> None:
        store = self._saved_sign_ins
        # Only a context of its own: My browser's holds all of the person's sessions.
        if store is None or self._context is None or self._shares_context:
            return
        state = self._context.storage_state(indexed_db=True)
        store.save(self._name, self._config.ui_url, json.dumps(state).encode("utf-8"))

    def _release(
        self,
        *,
        trace_path: Path | None = None,
        trace_base: Path | None = None,
    ) -> bool:
        context = self._context
        own_pages = _app_open_pages(self) if self._shares_context else []
        shared = self._shares_context
        provider = self._browser_provider
        owns_case = isinstance(provider, MyBrowserProvider) and provider.case_owner is self
        tracing_started = self._tracing_started
        self._context = None
        self._page = None
        self._tracing_started = False
        self._shares_context = False
        trace_saved = False
        try:
            if context is not None:
                try:
                    if tracing_started:
                        trace_saved = _stop_tracing(context, trace_path, trace_base)
                finally:
                    if shared:
                        # Only this case's tabs; the person's context and tabs stay.
                        for page in own_pages:
                            with contextlib.suppress(PlaywrightError):
                                page.close()
                        if owns_case and isinstance(provider, MyBrowserProvider):
                            provider.case_owner = None
                            provider.case_pages.clear()
                    else:
                        with contextlib.suppress(PlaywrightError):
                            context.close()
        finally:
            with self._api_lock:
                api = self._api
                self._api = None
                if api is not None:
                    api.close()
        return trace_saved

    def __repr__(self) -> str:
        return f"{type(self).__name__}(name={self._name!r}, environment={self._environment!r})"


def add_app_options(parser: pytest.Parser) -> None:
    group = parser.getgroup("sta-fw", "st-automation-fw options")
    group.addoption(
        "--browser",
        action="store",
        default="chromium",
        choices=SUPPORTED_BROWSERS,
        help="Browser for UI apps: chromium (default), firefox or webkit",
    )
    group.addoption(
        "--headed",
        action="store_true",
        default=False,
        help="Show browser windows instead of running headless",
    )


def _ensure_root_on_sys_path(project_root: Path) -> None:
    # The project's own code imports itself as `apps.<app>...`; put it first even if present later.
    root_str = str(project_root)
    if sys.path and sys.path[0] == root_str:
        return
    sys.path[:] = [entry for entry in sys.path if entry != root_str]
    sys.path.insert(0, root_str)


def _is_shadowed_apps_package(project_root: Path) -> bool:
    apps_mod = sys.modules.get("apps")
    if apps_mod is None:
        return False
    expected_dir = (project_root / "apps").resolve()
    mod_file = getattr(apps_mod, "__file__", None)
    if isinstance(mod_file, str):
        return not Path(mod_file).resolve().is_relative_to(expected_dir)
    mod_path = getattr(apps_mod, "__path__", None)
    if mod_path is not None:
        paths = [Path(entry).resolve() for entry in mod_path]
        return not paths or expected_dir not in paths
    return True


def load_app_classes(project: Project) -> dict[str, type[App]]:
    _ensure_root_on_sys_path(project.root)
    importlib.invalidate_caches()
    loaded: dict[str, type[App]] = {}
    for app_name in project.apps:
        rel_path = f"apps/{app_name}/actions.py"
        actions_path = project.root / "apps" / app_name / "actions.py"
        if not actions_path.exists() and not actions_path.is_symlink():
            raise pytest.UsageError(f"{rel_path}: file not found")
        try:
            expected_file = resolve_inside(actions_path, project.root)
        except ConfigError as exc:
            raise pytest.UsageError(str(exc)) from None
        if not expected_file.is_file():
            raise pytest.UsageError(f"{rel_path}: file not found")
        module_name = f"apps.{app_name}.actions"
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError:
            if _is_shadowed_apps_package(project.root):
                raise pytest.UsageError(
                    f"{rel_path}: another 'apps' package on sys.path shadows this project's apps"
                ) from None
            raise pytest.UsageError(f"{rel_path}: failed to import (ModuleNotFoundError)") from None
        except Exception as exc:
            # Exception type only: messages can carry credentials from failed setup code.
            raise pytest.UsageError(
                f"{rel_path}: failed to import ({type(exc).__name__})"
            ) from None
        mod_file = getattr(module, "__file__", None)
        if not isinstance(mod_file, str) or Path(mod_file).resolve() != expected_file:
            raise pytest.UsageError(
                f"{rel_path}: another 'apps' package on sys.path shadows this project's apps"
            )
        subclasses: list[type[App]] = []
        for value in vars(module).values():
            if (
                isinstance(value, type)
                and issubclass(value, App)
                and value is not App
                and value.__module__ == module.__name__
                and value not in subclasses
            ):
                subclasses.append(value)
        if not subclasses:
            raise pytest.UsageError(f"{rel_path}: must define one App subclass (found none)")
        if len(subclasses) > 1:
            names = ", ".join(sorted(cls.__name__ for cls in subclasses))
            raise pytest.UsageError(
                f"{rel_path}: must define exactly one App subclass "
                f"(found {len(subclasses)}: {names})"
            )
        loaded[app_name] = subclasses[0]
    return loaded


def _record_used_apps(item: pytest.Item, *, clear: bool = False) -> None:
    active = item.stash.get(_ACTIVE_APPS_KEY, None)
    if active is None:
        item.stash.setdefault(APPS_USED_KEY, [])
        return
    recorded = set(item.stash.get(APPS_USED_KEY, ()))
    recorded.update(app.name for app in active if app.used)
    item.stash[APPS_USED_KEY] = sorted(recorded)
    if clear:
        del item.stash[_ACTIVE_APPS_KEY]


def _stop_tracing(
    context: BrowserContext,
    trace_path: Path | None,
    trace_base: Path | None,
) -> bool:
    stopped = False
    saved = False
    if trace_path is not None:
        base = trace_path.parent if trace_base is None else trace_base

        def _save_trace(safe_path: Path) -> None:
            nonlocal stopped, saved
            stopped = True
            context.tracing.stop(path=safe_path)
            saved = True

        # Skip save errors so teardown still stops tracing and closes the context.
        with contextlib.suppress(PlaywrightError, OSError):
            write_inside(trace_path, base, _save_trace)
    if not stopped:
        with contextlib.suppress(PlaywrightError, OSError):
            context.tracing.stop()
    return saved


def _pages_opened_by(first: Page, pages: list[Page]) -> list[Page]:
    """`first` and every page it opened, directly or through another such page."""
    mine = [first]
    found = True
    while found:
        found = False
        for page in pages:
            if page in mine:
                continue
            with contextlib.suppress(PlaywrightError):
                if page.opener() in mine:
                    mine.append(page)
                    found = True
    return [page for page in mine if not page.is_closed()]


def _app_open_pages(app: App) -> list[Page]:
    context = app._context
    if context is None:
        return []
    if app._shares_context:
        # The person's context holds their tabs too; only the case's own pages count. The app
        # that owns the case also takes the tabs no longer linked to an opener, such as a popup
        # whose opener the case closed.
        mine = [] if app._page is None else _pages_opened_by(app._page, list(context.pages))
        provider = app._browser_provider
        if isinstance(provider, MyBrowserProvider) and provider.case_owner is app:
            mine += [p for p in provider.case_pages if p not in mine and not p.is_closed()]
        return mine
    ctx_pages: object = getattr(context, "pages", None)
    if isinstance(ctx_pages, list):
        result: list[Page] = []
        for page in ctx_pages:
            is_closed = getattr(page, "is_closed", None)
            if callable(is_closed) and bool(is_closed()):
                continue
            result.append(cast(Page, page))
        return result
    return [] if app._page is None else [app._page]


def opened_pages(item: pytest.Item) -> list[tuple[str, Page]]:
    """Return sorted (app_name, page) pairs for every open page of each app the case opened."""
    active = item.stash.get(_ACTIVE_APPS_KEY, None)
    if not active:
        return []
    by_app: dict[str, list[Page]] = {}
    for app in active:
        if app._name in by_app:
            continue
        app_pages = _app_open_pages(app)
        if app_pages:
            by_app[app._name] = app_pages
    pairs: list[tuple[str, Page]] = []
    for app_name in sorted(by_app):
        for page in by_app[app_name]:
            # Apps sharing My browser's context can both reach one tab; list it once.
            if all(page is not seen for _, seen in pairs):
                pairs.append((app_name, page))
    return pairs


def _trace_target(
    item: pytest.Item,
    app_name: str,
    trace_mode: Literal["failed", "all"],
) -> tuple[Path, Path, str] | None:
    run_ctx = item.config.stash.get(RUN_KEY, None)
    if run_ctx is None:
        return None
    if trace_mode == "failed" and case_record(item).status not in {"failed", "error"}:
        return None
    case_id, variant_id = item_case_and_variant(item)
    filename = trace_filename(case_id, variant_id, app_name)
    return run_ctx.files_dir, run_ctx.files_dir / "traces" / filename, f"traces/{filename}"


def _make_app_fixture(
    app_name: str,
    app_cls: type[App],
    env_name: str,
    app_env: AppEnvironment,
    trace_mode: Literal["failed", "all"],
    project_name: str,
    flash_window: bool,
    screenshots_on_failure: bool,
) -> object:
    def _app_fixture(
        self: object,
        request: pytest.FixtureRequest,
        _sta_fw_browser_provider: AnyBrowserProvider,
    ) -> Iterator[App]:
        del self
        instance = app_cls(app_name, env_name, app_env, _sta_fw_browser_provider)
        node = request.node
        if isinstance(node, pytest.Item):
            active = node.stash.setdefault(_ACTIVE_APPS_KEY, [])
            active.append(instance)
            instance._link = CaseLink(
                item=node,
                person_present=_sta_fw_browser_provider.visible,
                project_name=project_name,
                flash_window=flash_window,
                screenshots_on_failure=screenshots_on_failure,
            )
            # Saved sign-ins belong to the Clean browser; the other modes hold their own sessions.
            if _sta_fw_browser_provider.mode == "clean":
                instance._saved_sign_ins = node.config.stash.get(SAVED_SIGN_INS_KEY, None)
        try:
            yield instance
        finally:
            trace_target: tuple[Path, Path, str] | None = None
            if isinstance(node, pytest.Item):
                trace_target = _trace_target(node, app_name, trace_mode)
            try:
                # Call through the base class so a project action named `close` or `_release`
                # cannot override framework cleanup.
                saved = App._release(
                    instance,
                    trace_path=None if trace_target is None else trace_target[1],
                    trace_base=None if trace_target is None else trace_target[0],
                )
            finally:
                if isinstance(node, pytest.Item):
                    _record_used_apps(node)
            if saved and trace_target is not None and isinstance(node, pytest.Item):
                traces = case_record(node).traces
                if trace_target[2] not in traces:
                    traces.append(trace_target[2])
                    traces.sort()

    attr_name = f"_sta_fw_app_{app_name}"
    _app_fixture.__name__ = attr_name
    _app_fixture.__qualname__ = attr_name
    return pytest.fixture(name=app_name)(_app_fixture)


class _AppsPluginBase:
    @pytest.fixture(scope="session", name=_BROWSER_PROVIDER_FIXTURE)
    @classmethod
    def _sta_fw_browser_provider(
        cls, request: pytest.FixtureRequest
    ) -> Iterator[AnyBrowserProvider]:
        provider = request.config.stash[BROWSER_PROVIDER_KEY]
        try:
            yield provider
        finally:
            provider.close()

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_setup(self, item: pytest.Item) -> Iterator[None]:
        yield
        _record_used_apps(item)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item: pytest.Item) -> Iterator[None]:
        yield
        _record_used_apps(item)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_teardown(self, item: pytest.Item) -> Iterator[None]:
        yield
        _record_used_apps(item, clear=True)


def _looks_like_storage_state(state: object) -> bool:
    if not isinstance(state, dict):
        return False
    cookies = state.get("cookies", [])
    origins = state.get("origins", [])
    return (
        isinstance(cookies, list)
        and isinstance(origins, list)
        and all(isinstance(item, dict) for item in [*cookies, *origins])
    )


def _xdist_workers(config: pytest.Config) -> int:
    """How many workers pytest-xdist starts, from `-n` and from `--tx` specs such as `2*popen`."""
    workers: object = config.getoption("numprocesses", default=None)
    count = workers if isinstance(workers, int) and not isinstance(workers, bool) else 0
    if config.getoption("dist", default="no") == "no" and not count:
        # Without -n or --dist, xdist starts no workers whatever --tx says.
        return 0
    specs: object = config.getoption("tx", default=None)
    from_specs = 0
    for spec in specs if isinstance(specs, list) else []:
        times, star, _rest = str(spec).partition("*")
        try:
            # As xdist reads it: int(), so "+2*popen" is two.
            from_specs += int(times) if star else 1
        except ValueError:
            from_specs += 1
    return max(count, from_specs)


def configure_apps(config: pytest.Config, project: Project, env_name: str) -> None:
    raw_browser = config.getoption("--browser")
    browser_name = raw_browser if isinstance(raw_browser, str) else "chromium"
    raw_mode = config.getoption("--browser-mode", default=None)
    mode: BrowserMode = raw_mode if raw_mode in BROWSER_MODES else project.settings.browser_mode
    config.stash[BROWSER_MODE_KEY] = mode
    headed = bool(config.getoption("--headed"))
    if mode == "my_browser":
        if browser_name != "chromium":
            raise pytest.UsageError("My browser needs --browser chromium (Edge or Chrome)")
        if _xdist_workers(config) > 1:
            raise pytest.UsageError(f"{MY_BROWSER_ONE_AT_A_TIME}; use -n 1 or leave out -n")
        provider: AnyBrowserProvider = MyBrowserProvider(
            project.settings.my_browser,
            project.settings.my_browser_profile,
            f"Automation: {project.settings.name}",
        )
    else:
        if headed and not can_show_browser():
            headed = False
            # pytest's terminal is not set up yet; the report header shows the note.
            config.stash[BROWSER_NOTE_KEY] = NO_DISPLAY_NOTE
        try:
            provider = (
                ProfileBrowserProvider(browser_name, headed=headed)
                if mode == "sign_in_profile"
                else BrowserProvider(browser_name, headed=headed)
            )
        except AppConfigError as exc:
            raise pytest.UsageError(str(exc)) from None

    app_classes = load_app_classes(project)

    config.stash[BROWSER_PROVIDER_KEY] = provider
    env_config = project.environments[env_name]
    fixture_attrs: dict[str, object] = {
        f"_sta_fw_app_{app_name}": _make_app_fixture(
            app_name,
            app_cls,
            env_name,
            env_config.apps[app_name],
            project.settings.traces,
            project.settings.name,
            project.settings.flash_browser_window,
            project.settings.screenshots_on_failure,
        )
        for app_name, app_cls in app_classes.items()
    }
    plugin_cls = cast(
        type[_AppsPluginBase],
        type("_StaFwAppsPlugin", (_AppsPluginBase,), fixture_attrs),
    )
    plugin = plugin_cls()
    config.pluginmanager.register(plugin, name="sta_fw_apps")


class _ProfileStateCleanup:
    def __init__(self, path: Path) -> None:
        self._path = path

    def pytest_unconfigure(self) -> None:
        with contextlib.suppress(OSError):
            self._path.unlink()


def prepare_browser_mode(
    config: pytest.Config, project: Project, env_name: str, root: Path, files_dir: Path
) -> None:
    """Sign-in profile: the run's first process copies the profile's sessions into the run's
    files folder once; every worker's case contexts start from that copy."""
    provider = config.stash.get(BROWSER_PROVIDER_KEY, None)
    if not isinstance(provider, ProfileBrowserProvider):
        return
    provider.files_dir = files_dir
    if getattr(config, "workerinput", None) is not None:
        return
    pw = sync_playwright().start()
    try:
        target = export_profile_state(
            pw,
            root,
            app_ui_urls(project, env_name),
            channel=profile_channel(),
            files_dir=files_dir,
        )
    except BrowserModeError as exc:
        raise pytest.UsageError(str(exc)) from None
    except OSError as exc:
        raise pytest.UsageError(
            "The sign-in profile's sessions could not be copied for this run "
            f"({type(exc).__name__})"
        ) from None
    finally:
        with contextlib.suppress(PlaywrightError):
            pw.stop()
    config.pluginmanager.register(_ProfileStateCleanup(target), name="sta_fw_profile_state")

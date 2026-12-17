"""App base class, dynamic app fixtures and lazy per-worker Playwright browser lifecycle."""

from __future__ import annotations

import contextlib
import importlib
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Literal, Protocol, cast

import httpx
import pytest
from playwright.sync_api import (
    Browser,
    BrowserContext,
    BrowserType,
    Expect,
    Page,
    Playwright,
    sync_playwright,
)
from playwright.sync_api import Error as PlaywrightError

from sta_fw.config import AppEnvironment, ConfigError, Project, resolve_inside
from sta_fw.files import write_inside
from sta_fw.records import case_record
from sta_fw.runs import RUN_KEY
from sta_fw.secrets import Secret, secret_name_for_message
from sta_fw.secrets import secret as read_secret
from sta_fw.steps import item_case_and_variant, trace_filename

SUPPORTED_BROWSERS: tuple[str, ...] = ("chromium", "firefox", "webkit")

APPS_USED_KEY: pytest.StashKey[list[str]] = pytest.StashKey()
BROWSER_PROVIDER_KEY: pytest.StashKey[BrowserProvider] = pytest.StashKey()
_ACTIVE_APPS_KEY: pytest.StashKey[list[App]] = pytest.StashKey()

_BROWSER_PROVIDER_FIXTURE = "_sta_fw_browser_provider"


class AppConfigError(Exception):
    pass


class BrowserProviderProtocol(Protocol):
    def get_browser(self) -> Browser: ...


class BrowserProvider:
    """Starts one Playwright browser per worker lazily on first page access."""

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
            browser = self._browser_provider.get_browser()
            context = browser.new_context(base_url=ui_url)
            tracing_started = False
            try:
                context.set_default_timeout(self._config.timeout_ms)
                context.tracing.start(screenshots=True, snapshots=True, sources=False)
                tracing_started = True
                page = context.new_page()
            except BaseException:
                try:
                    if tracing_started:
                        with contextlib.suppress(PlaywrightError, OSError):
                            context.tracing.stop()
                finally:
                    with contextlib.suppress(PlaywrightError):
                        context.close()
                raise
            self._context = context
            self._page = page
            self._tracing_started = True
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

    def _release(
        self,
        *,
        trace_path: Path | None = None,
        trace_base: Path | None = None,
    ) -> bool:
        context = self._context
        tracing_started = self._tracing_started
        self._context = None
        self._page = None
        self._tracing_started = False
        trace_saved = False
        try:
            if context is not None:
                try:
                    if tracing_started:
                        trace_saved = _stop_tracing(context, trace_path, trace_base)
                finally:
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


def _app_open_pages(app: App) -> list[Page]:
    context = app._context
    if context is None:
        return []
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
    return [(app_name, page) for app_name in sorted(by_app) for page in by_app[app_name]]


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
) -> object:
    def _app_fixture(
        self: object,
        request: pytest.FixtureRequest,
        _sta_fw_browser_provider: BrowserProvider,
    ) -> Iterator[App]:
        del self
        instance = app_cls(app_name, env_name, app_env, _sta_fw_browser_provider)
        node = request.node
        if isinstance(node, pytest.Item):
            active = node.stash.setdefault(_ACTIVE_APPS_KEY, [])
            active.append(instance)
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
    def _sta_fw_browser_provider(cls, request: pytest.FixtureRequest) -> Iterator[BrowserProvider]:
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


def configure_apps(config: pytest.Config, project: Project, env_name: str) -> None:
    raw_browser = config.getoption("--browser")
    browser_name = raw_browser if isinstance(raw_browser, str) else "chromium"
    headed = bool(config.getoption("--headed"))
    try:
        provider = BrowserProvider(browser_name, headed=headed)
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
        )
        for app_name, app_cls in app_classes.items()
    }
    plugin_cls = cast(
        type[_AppsPluginBase],
        type("_StaFwAppsPlugin", (_AppsPluginBase,), fixture_attrs),
    )
    plugin = plugin_cls()
    config.pluginmanager.register(plugin, name="sta_fw_apps")

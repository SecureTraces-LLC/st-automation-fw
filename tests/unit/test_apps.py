from __future__ import annotations

import threading
from pathlib import Path
from typing import cast

import httpx
import pytest
from playwright.sync_api import Browser, Page
from playwright.sync_api import Error as PlaywrightError

from sta_fw import App, AppConfigError, MissingSecretError, Secret
from sta_fw.apps import _ACTIVE_APPS_KEY, BrowserProvider, opened_pages
from sta_fw.config import AppEnvironment
from tests.conftest import default_playwright_browsers_path


class _FailingBrowserProvider(BrowserProvider):
    def get_browser(self) -> Browser:
        pytest.fail("Browser provider must not be called in unit tests")


class _FakeBrowser:
    def __init__(self, *, close_error: Exception | None = None) -> None:
        self._close_error = close_error
        self.closed = False

    def close(self) -> None:
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


class _FakeBrowserType:
    def __init__(
        self,
        browser: _FakeBrowser,
        *,
        launch_error: Exception | None = None,
    ) -> None:
        self._browser = browser
        self._launch_error = launch_error
        self.launch_calls: list[bool] = []

    def launch(self, *, headless: bool = True) -> _FakeBrowser:
        self.launch_calls.append(headless)
        if self._launch_error is not None:
            raise self._launch_error
        return self._browser


class _FakePlaywright:
    def __init__(
        self,
        *,
        launch_error: Exception | None = None,
        browser_close_error: Exception | None = None,
        stop_error: Exception | None = None,
    ) -> None:
        self.chromium_browser = _FakeBrowser(close_error=browser_close_error)
        self.firefox_browser = _FakeBrowser(close_error=browser_close_error)
        self.webkit_browser = _FakeBrowser(close_error=browser_close_error)
        self.chromium = _FakeBrowserType(self.chromium_browser, launch_error=launch_error)
        self.firefox = _FakeBrowserType(self.firefox_browser, launch_error=launch_error)
        self.webkit = _FakeBrowserType(self.webkit_browser, launch_error=launch_error)
        self._stop_error = stop_error
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True
        if self._stop_error is not None:
            raise self._stop_error


class _FakeSyncPlaywright:
    def __init__(self, pw: _FakePlaywright) -> None:
        self._pw = pw

    def start(self) -> _FakePlaywright:
        return self._pw


class _ShopApp(App):
    pass


def _make_app(
    *,
    name: str = "shop",
    environment: str = "qa",
    ui_url: str | None = None,
    api_url: str | None = None,
    timeout_ms: int = 5_000,
    secrets: tuple[str, ...] = (),
) -> _ShopApp:
    cfg = AppEnvironment(
        ui_url=ui_url,
        api_url=api_url,
        timeout_ms=timeout_ms,
        secrets=secrets,
    )
    return _ShopApp(name, environment, cfg, _FailingBrowserProvider())


def test_page_without_ui_url_raises_naming_app_and_environment() -> None:
    app = _make_app(name="shop", environment="qa", api_url="http://127.0.0.1:8000")

    with pytest.raises(AppConfigError, match="shop has no ui_url in environment qa"):
        _ = app.page

    assert app.used is False


def test_api_without_api_url_raises_naming_app_and_environment() -> None:
    app = _make_app(name="shop", environment="qa", ui_url="http://127.0.0.1:8000")

    with pytest.raises(AppConfigError, match="shop has no api_url in environment qa"):
        _ = app.api

    assert app.used is False


def test_secret_refuses_unlisted_name_without_leaking_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = "unlisted-top-secret-value"
    monkeypatch.setenv("SHOP_KEY", sentinel)
    app = _make_app(name="shop", environment="qa", secrets=("SHOP_USER",))

    with pytest.raises(
        AppConfigError, match="SHOP_KEY is not listed for shop in environment qa"
    ) as exc_info:
        app.secret("SHOP_KEY")

    assert sentinel not in str(exc_info.value)
    assert app.used is False


@pytest.mark.parametrize(
    "bad_arg",
    [
        "s3cr3t-p@ssword-value",
        "bearer_token_lowercase",
        "A" * 65,
        "SHOP_KEY\n",
        "",
    ],
    ids=["punctuation", "lowercase", "over-64-chars", "newline", "empty"],
)
def test_secret_refuses_value_shaped_argument_without_echoing_it(bad_arg: str) -> None:
    app = _make_app(name="shop", environment="qa", secrets=("SHOP_USER",))

    with pytest.raises(AppConfigError) as exc_info:
        app.secret(bad_arg)

    message = str(exc_info.value)
    assert "shop" in message
    assert "qa" in message
    if bad_arg:
        assert bad_arg not in message


def test_secret_returns_masked_secret_for_listed_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = "qa-shop-secret-98765"
    monkeypatch.setenv("SHOP_TOKEN", sentinel)
    app = _make_app(name="shop", environment="qa", secrets=("SHOP_TOKEN",))

    loaded = app.secret("SHOP_TOKEN")

    assert isinstance(loaded, Secret)
    assert loaded.name == "SHOP_TOKEN"
    assert loaded.reveal() == sentinel
    assert sentinel not in repr(loaded)
    assert sentinel not in str(loaded)
    assert "SHOP_TOKEN" in repr(loaded)
    assert app.used is False


def test_secret_for_listed_but_unset_variable_raises_missing_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SHOP_TOKEN", raising=False)
    app = _make_app(name="shop", environment="qa", secrets=("SHOP_TOKEN",))

    with pytest.raises(MissingSecretError, match="SHOP_TOKEN is not set"):
        app.secret("SHOP_TOKEN")


def test_app_environment_secrets_are_immutable_tuple() -> None:
    cfg = AppEnvironment.model_validate({"secrets": ["SHOP_TOKEN", "SHOP_USER"]})

    assert cfg.secrets == ("SHOP_TOKEN", "SHOP_USER")
    assert isinstance(cfg.secrets, tuple)


def test_repr_shows_class_app_and_environment_only(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = "never-in-repr-secret"
    monkeypatch.setenv("SHOP_TOKEN", sentinel)
    app = _make_app(
        name="shop",
        environment="qa",
        ui_url="http://127.0.0.1:8080",
        api_url="http://127.0.0.1:8080/api",
        secrets=("SHOP_TOKEN",),
    )
    _ = app.secret("SHOP_TOKEN")

    rendered = repr(app)

    assert rendered == "_ShopApp(name='shop', environment='qa')"
    assert sentinel not in rendered
    assert "127.0.0.1" not in rendered
    assert "SHOP_TOKEN" not in rendered


def test_api_opens_lazily_sets_used_and_release_closes_client_idempotently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_client = httpx.Client

    def _mock_client(*, base_url: str, timeout: float) -> httpx.Client:
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"status": "ok", "path": request.url.path},
            )
        )
        return real_client(base_url=base_url, timeout=timeout, transport=transport)

    monkeypatch.setattr(httpx, "Client", _mock_client)
    app = _make_app(api_url="http://shop.test", timeout_ms=2_500)
    try:
        assert app.name == "shop"
        assert app.config.timeout_ms == 2_500
        assert app.used is False

        client = app.api
        assert app.used is True
        assert app.api is client
        assert client.timeout.read == 2.5
        assert client.is_closed is False

        response = client.get("/api/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "path": "/api/health"}
    finally:
        App._release(app)

    assert client.is_closed is True
    App._release(app)
    assert client.is_closed is True
    assert app.used is True


def test_release_without_opening_anything_is_safe_twice() -> None:
    app = _make_app()

    App._release(app)
    App._release(app)

    assert app.used is False


def test_release_does_not_call_subclass_close_action(monkeypatch: pytest.MonkeyPatch) -> None:
    real_client = httpx.Client

    def _mock_client(*, base_url: str, timeout: float) -> httpx.Client:
        transport = httpx.MockTransport(lambda _: httpx.Response(200))
        return real_client(base_url=base_url, timeout=timeout, transport=transport)

    monkeypatch.setattr(httpx, "Client", _mock_client)

    class _AppWithCloseAction(App):
        close_called = False

        def close(self) -> None:
            self.close_called = True

    app = _AppWithCloseAction(
        "shop",
        "qa",
        AppEnvironment(api_url="http://shop.test"),
        _FailingBrowserProvider(),
    )
    client = app.api

    App._release(app)

    assert app.close_called is False
    assert client.is_closed is True


def test_concurrent_api_access_returns_one_shared_client(monkeypatch: pytest.MonkeyPatch) -> None:
    real_client = httpx.Client
    first_entered = threading.Event()
    second_entered = threading.Event()
    allow_finish = threading.Event()
    created = 0
    count_lock = threading.Lock()

    def _slow_client(*, base_url: str, timeout: float) -> httpx.Client:
        nonlocal created
        with count_lock:
            created += 1
            call_num = created
        if call_num == 1:
            first_entered.set()
            allow_finish.wait(timeout=2.0)
        else:
            second_entered.set()
        transport = httpx.MockTransport(lambda _: httpx.Response(200))
        return real_client(base_url=base_url, timeout=timeout, transport=transport)

    monkeypatch.setattr(httpx, "Client", _slow_client)
    app = _make_app(api_url="http://shop.test")
    results: list[httpx.Client] = []
    results_lock = threading.Lock()

    def _read_api() -> None:
        client = app.api
        with results_lock:
            results.append(client)

    t1 = threading.Thread(target=_read_api)
    t2 = threading.Thread(target=_read_api)
    try:
        t1.start()
        assert first_entered.wait(timeout=2.0)
        t2.start()
        # If the lock were missing, thread 2 would enter the constructor immediately.
        assert second_entered.wait(timeout=0.05) is False
        allow_finish.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
    finally:
        allow_finish.set()
        App._release(app)

    assert created == 1
    assert len(results) == 2
    assert results[0] is results[1]
    assert results[0].is_closed is True


def test_browser_provider_refuses_unknown_browser() -> None:
    with pytest.raises(AppConfigError, match="opera"):
        BrowserProvider("opera")


def test_browser_provider_omits_unused_config_properties() -> None:
    provider = BrowserProvider("chromium")

    assert not hasattr(provider, "browser_name")
    assert not hasattr(provider, "headed")


def test_browser_provider_stops_playwright_when_launch_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_pw = _FakePlaywright(launch_error=RuntimeError("launch boom"))
    monkeypatch.setattr("sta_fw.apps.sync_playwright", lambda: _FakeSyncPlaywright(fake_pw))

    provider = BrowserProvider("chromium")

    with pytest.raises(RuntimeError, match="launch boom"):
        provider.get_browser()

    assert fake_pw.stopped is True
    assert provider.start_count == 0


def test_app_page_closes_context_and_stays_unused_when_new_page_raises() -> None:
    class _FakeTracing:
        def __init__(self) -> None:
            self.start_calls: list[dict[str, bool]] = []
            self.stop_calls: list[Path | None] = []

        def start(
            self,
            *,
            screenshots: bool = False,
            snapshots: bool = False,
            sources: bool = False,
        ) -> None:
            self.start_calls.append(
                {
                    "screenshots": screenshots,
                    "snapshots": snapshots,
                    "sources": sources,
                }
            )

        def stop(self, *, path: Path | None = None) -> None:
            self.stop_calls.append(path)

    class _FailingContext:
        def __init__(self) -> None:
            self.closed = False
            self.timeout: int | None = None
            self.tracing = _FakeTracing()

        def add_init_script(self, script: str) -> None:

            del script

        def set_default_timeout(self, timeout: int) -> None:
            self.timeout = timeout

        def new_page(self) -> object:
            raise RuntimeError("new page boom")

        def close(self) -> None:
            self.closed = True

    context = _FailingContext()

    class _ContextBrowser:
        def new_context(self, *, base_url: str | None = None) -> _FailingContext:
            del base_url
            return context

    class _StaticProvider(BrowserProvider):
        def get_browser(self) -> Browser:
            return cast(Browser, _ContextBrowser())

    app = _ShopApp(
        "shop",
        "qa",
        AppEnvironment(ui_url="http://127.0.0.1:8000", timeout_ms=3_000),
        _StaticProvider(),
    )

    with pytest.raises(RuntimeError, match="new page boom"):
        _ = app.page

    assert context.tracing.stop_calls == [None]
    assert context.closed is True
    assert app.used is False


def test_app_page_starts_tracing_and_release_stops_or_saves_trace(tmp_path: Path) -> None:
    class _FakeTracing:
        def __init__(self, *, stop_error: Exception | None = None) -> None:
            self.start_calls: list[dict[str, bool]] = []
            self.stop_calls: list[Path | None] = []
            self._stop_error = stop_error

        def start(
            self,
            *,
            screenshots: bool = False,
            snapshots: bool = False,
            sources: bool = False,
        ) -> None:
            self.start_calls.append(
                {
                    "screenshots": screenshots,
                    "snapshots": snapshots,
                    "sources": sources,
                }
            )

        def stop(self, *, path: Path | None = None) -> None:
            self.stop_calls.append(path)
            if self._stop_error is not None:
                raise self._stop_error
            if path is not None:
                path.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    class _FakeContext:
        def __init__(self, *, stop_error: Exception | None = None) -> None:
            self.closed = False
            self.tracing = _FakeTracing(stop_error=stop_error)
            self.page = object()

        def add_init_script(self, script: str) -> None:

            del script

        def set_default_timeout(self, timeout: int) -> None:
            del timeout

        def new_page(self) -> object:
            return self.page

        def close(self) -> None:
            self.closed = True

    def _make_ui_app(context: _FakeContext) -> _ShopApp:
        class _Browser:
            def new_context(self, *, base_url: str | None = None) -> _FakeContext:
                del base_url
                return context

        class _Provider(BrowserProvider):
            def get_browser(self) -> Browser:
                return cast(Browser, _Browser())

        return _ShopApp(
            "shop",
            "qa",
            AppEnvironment(ui_url="http://127.0.0.1:8000"),
            _Provider(),
        )

    discard_ctx = _FakeContext()
    discard_app = _make_ui_app(discard_ctx)
    _ = discard_app.page
    assert discard_ctx.tracing.start_calls == [
        {"screenshots": True, "snapshots": True, "sources": False}
    ]
    assert App._release(discard_app) is False
    assert discard_ctx.tracing.stop_calls == [None]
    assert discard_ctx.closed is True

    save_ctx = _FakeContext()
    save_app = _make_ui_app(save_ctx)
    _ = save_app.page
    target = tmp_path / "traces" / "ORD-1_shop.zip"
    assert App._release(save_app, trace_path=target, trace_base=tmp_path) is True
    assert save_ctx.tracing.stop_calls == [target.resolve()]
    assert target.is_file()
    assert save_ctx.closed is True

    error_ctx = _FakeContext(stop_error=PlaywrightError("Target closed"))
    error_app = _make_ui_app(error_ctx)
    _ = error_app.page
    failed_target = tmp_path / "traces" / "ORD-2_shop.zip"
    assert App._release(error_app, trace_path=failed_target, trace_base=tmp_path) is False
    assert error_ctx.closed is True

    blocker_dir = tmp_path / "blocked_run"
    blocker_dir.mkdir()
    (blocker_dir / "traces").write_text("file blocking traces dir", encoding="utf-8")
    blocked_ctx = _FakeContext()
    blocked_app = _make_ui_app(blocked_ctx)
    _ = blocked_app.page
    blocked_target = blocker_dir / "traces" / "ORD-3_shop.zip"
    assert App._release(blocked_app, trace_path=blocked_target, trace_base=blocker_dir) is False
    assert blocked_ctx.tracing.stop_calls == [None]
    assert blocked_ctx.closed is True


def test_release_refuses_symlinked_traces_folder_and_file_and_stops_tracing(
    tmp_path: Path,
) -> None:
    class _FakeTracing:
        def __init__(self) -> None:
            self.stop_calls: list[Path | None] = []

        def start(
            self,
            *,
            screenshots: bool = False,
            snapshots: bool = False,
            sources: bool = False,
        ) -> None:
            del screenshots, snapshots, sources

        def stop(self, *, path: Path | None = None) -> None:
            self.stop_calls.append(path)
            if path is not None:
                path.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    class _FakeContext:
        def __init__(self) -> None:
            self.closed = False
            self.tracing = _FakeTracing()

        def add_init_script(self, script: str) -> None:

            del script

        def set_default_timeout(self, timeout: int) -> None:
            del timeout

        def new_page(self) -> object:
            return object()

        def close(self) -> None:
            self.closed = True

    def _make_ui_app(context: _FakeContext) -> _ShopApp:
        class _Browser:
            def new_context(self, *, base_url: str | None = None) -> _FakeContext:
                del base_url
                return context

        class _Provider(BrowserProvider):
            def get_browser(self) -> Browser:
                return cast(Browser, _Browser())

        return _ShopApp(
            "shop",
            "qa",
            AppEnvironment(ui_url="http://127.0.0.1:8000"),
            _Provider(),
        )

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "keep.zip"
    outside_file.write_bytes(b"original-zip")

    run_dir_linked_folder = tmp_path / "run_linked_folder"
    run_dir_linked_folder.mkdir()
    try:
        (run_dir_linked_folder / "traces").symlink_to(outside, target_is_directory=True)
    except OSError, NotImplementedError:
        pytest.skip("symlinks are not supported in this environment")

    folder_ctx = _FakeContext()
    folder_app = _make_ui_app(folder_ctx)
    _ = folder_app.page
    assert (
        App._release(
            folder_app,
            trace_path=run_dir_linked_folder / "traces" / "SYM-1_shop.zip",
            trace_base=run_dir_linked_folder,
        )
        is False
    )
    assert folder_ctx.tracing.stop_calls == [None]
    assert folder_ctx.closed is True
    assert not (outside / "SYM-1_shop.zip").exists()

    run_dir_linked_file = tmp_path / "run_linked_file"
    traces_dir = run_dir_linked_file / "traces"
    traces_dir.mkdir(parents=True)
    (traces_dir / "SYM-2_shop.zip").symlink_to(outside_file)

    file_ctx = _FakeContext()
    file_app = _make_ui_app(file_ctx)
    _ = file_app.page
    assert (
        App._release(
            file_app,
            trace_path=traces_dir / "SYM-2_shop.zip",
            trace_base=run_dir_linked_file,
        )
        is False
    )
    assert file_ctx.tracing.stop_calls == [None]
    assert file_ctx.closed is True
    assert outside_file.read_bytes() == b"original-zip"


def test_app_page_closes_context_when_tracing_start_raises() -> None:
    class _BrokenTracing:
        def start(
            self,
            *,
            screenshots: bool = False,
            snapshots: bool = False,
            sources: bool = False,
        ) -> None:
            del screenshots, snapshots, sources
            raise RuntimeError("tracing start boom")

    class _Context:
        def __init__(self) -> None:
            self.closed = False
            self.tracing = _BrokenTracing()

        def add_init_script(self, script: str) -> None:

            del script

        def set_default_timeout(self, timeout: int) -> None:
            del timeout

        def new_page(self) -> object:
            return object()

        def close(self) -> None:
            self.closed = True

    context = _Context()

    class _Browser:
        def new_context(self, *, base_url: str | None = None) -> _Context:
            del base_url
            return context

    class _Provider(BrowserProvider):
        def get_browser(self) -> Browser:
            return cast(Browser, _Browser())

    app = _ShopApp(
        "shop",
        "qa",
        AppEnvironment(ui_url="http://127.0.0.1:8000"),
        _Provider(),
    )

    with pytest.raises(RuntimeError, match="tracing start boom"):
        _ = app.page

    assert context.closed is True
    assert app.used is False


def test_release_on_api_only_app_does_not_create_trace_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_client = httpx.Client

    def _mock_client(*, base_url: str, timeout: float) -> httpx.Client:
        transport = httpx.MockTransport(lambda _: httpx.Response(200))
        return real_client(base_url=base_url, timeout=timeout, transport=transport)

    monkeypatch.setattr(httpx, "Client", _mock_client)
    app = _make_app(api_url="http://shop.test")
    _ = app.api
    target = tmp_path / "traces" / "API-1_shop.zip"

    saved = App._release(app, trace_path=target)

    assert saved is False
    assert not target.parent.exists()


def test_opened_pages_returns_only_apps_with_opened_pages_sorted() -> None:
    class _FakeTracing:
        def start(
            self,
            *,
            screenshots: bool = False,
            snapshots: bool = False,
            sources: bool = False,
        ) -> None:
            del screenshots, snapshots, sources

        def stop(self, *, path: Path | None = None) -> None:
            del path

    class _FakeContext:
        def __init__(self, page: object) -> None:
            self._page = page
            self.tracing = _FakeTracing()

        def add_init_script(self, script: str) -> None:

            del script

        def set_default_timeout(self, timeout: int) -> None:
            del timeout

        def new_page(self) -> object:
            return self._page

        def close(self) -> None:
            pass

    def _make_ui_app(name: str, page: object) -> _ShopApp:
        ctx = _FakeContext(page)

        class _Browser:
            def new_context(self, *, base_url: str | None = None) -> _FakeContext:
                del base_url
                return ctx

        class _Provider(BrowserProvider):
            def get_browser(self) -> Browser:
                return cast(Browser, _Browser())

        return _ShopApp(
            name,
            "qa",
            AppEnvironment(ui_url="http://127.0.0.1:8000"),
            _Provider(),
        )

    shop_page = cast(Page, object())
    admin_page = cast(Page, object())
    shop = _make_ui_app("shop", shop_page)
    admin = _make_ui_app("admin", admin_page)
    unused = _make_app(name="wms", ui_url="http://127.0.0.1:8000")
    _ = shop.page
    _ = admin.page

    class _ItemStub:
        def __init__(self) -> None:
            self.stash = pytest.Stash()

    item_stub = _ItemStub()
    active: list[App] = [shop, unused, admin]
    item_stub.stash[_ACTIVE_APPS_KEY] = active
    item = cast(pytest.Item, item_stub)

    try:
        assert opened_pages(item) == [("admin", admin_page), ("shop", shop_page)]
    finally:
        App._release(shop)
        App._release(admin)
        App._release(unused)


def test_opened_pages_includes_popup_pages_in_order_and_skips_closed_pages() -> None:
    class _FakeTracing:
        def start(
            self,
            *,
            screenshots: bool = False,
            snapshots: bool = False,
            sources: bool = False,
        ) -> None:
            del screenshots, snapshots, sources

        def stop(self, *, path: Path | None = None) -> None:
            del path

    class _FakePage:
        def __init__(self, *, closed: bool = False) -> None:
            self._closed = closed

        def is_closed(self) -> bool:
            return self._closed

    class _MultiPageContext:
        def __init__(self, pages: list[_FakePage]) -> None:
            self.pages = pages
            self.tracing = _FakeTracing()

        def add_init_script(self, script: str) -> None:

            del script

        def set_default_timeout(self, timeout: int) -> None:
            del timeout

        def new_page(self) -> _FakePage:
            return self.pages[0]

        def close(self) -> None:
            pass

    first = _FakePage()
    closed_popup = _FakePage(closed=True)
    second = _FakePage()
    ctx = _MultiPageContext([first, closed_popup, second])

    class _Browser:
        def new_context(self, *, base_url: str | None = None) -> _MultiPageContext:
            del base_url
            return ctx

    class _Provider(BrowserProvider):
        def get_browser(self) -> Browser:
            return cast(Browser, _Browser())

    shop = _ShopApp(
        "shop",
        "qa",
        AppEnvironment(ui_url="http://127.0.0.1:8000"),
        _Provider(),
    )
    _ = shop.page

    class _ItemStub:
        def __init__(self) -> None:
            self.stash = pytest.Stash()

    item_stub = _ItemStub()
    active: list[App] = [shop]
    item_stub.stash[_ACTIVE_APPS_KEY] = active
    item = cast(pytest.Item, item_stub)

    try:
        assert opened_pages(item) == [
            ("shop", cast(Page, first)),
            ("shop", cast(Page, second)),
        ]
    finally:
        App._release(shop)


@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
@pytest.mark.parametrize("headed", [False, True], ids=["headless", "headed"])
def test_browser_provider_selects_browser_and_headed_flag(
    monkeypatch: pytest.MonkeyPatch,
    browser_name: str,
    headed: bool,
) -> None:
    fake_pw = _FakePlaywright()
    monkeypatch.setattr("sta_fw.apps.sync_playwright", lambda: _FakeSyncPlaywright(fake_pw))

    provider = BrowserProvider(browser_name, headed=headed)
    first = provider.get_browser()
    second = provider.get_browser()

    expected_type = cast(_FakeBrowserType, getattr(fake_pw, browser_name))
    expected_browser = cast(_FakeBrowser, getattr(fake_pw, f"{browser_name}_browser"))
    assert first is cast(Browser, expected_browser)
    assert second is first
    assert provider.start_count == 1
    assert expected_type.launch_calls == [not headed]
    for other in ("chromium", "firefox", "webkit"):
        if other != browser_name:
            other_type = cast(_FakeBrowserType, getattr(fake_pw, other))
            assert other_type.launch_calls == []

    provider.close()
    assert expected_browser.closed is True
    assert fake_pw.stopped is True


def test_browser_provider_close_suppresses_disconnected_browser_and_driver_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_pw = _FakePlaywright(
        browser_close_error=PlaywrightError("Target page, context or browser has been closed"),
        stop_error=PlaywrightError("Driver already stopped"),
    )
    monkeypatch.setattr("sta_fw.apps.sync_playwright", lambda: _FakeSyncPlaywright(fake_pw))

    provider = BrowserProvider("chromium")
    _ = provider.get_browser()

    provider.close()

    assert fake_pw.chromium_browser.closed is True
    assert fake_pw.stopped is True


@pytest.mark.parametrize(
    ("platform", "environ", "expected"),
    [
        ("linux", {"XDG_CACHE_HOME": "/srv/cache"}, "/srv/cache/ms-playwright"),
        ("linux", {"XDG_CACHE_HOME": ""}, "/home/tester/.cache/ms-playwright"),
        ("linux", {}, "/home/tester/.cache/ms-playwright"),
        (
            "linux",
            {"PLAYWRIGHT_BROWSERS_PATH": "", "XDG_CACHE_HOME": "/srv/cache"},
            "/srv/cache/ms-playwright",
        ),
        ("linux", {"PLAYWRIGHT_BROWSERS_PATH": "/custom/pw"}, None),
        ("darwin", {}, "/home/tester/Library/Caches/ms-playwright"),
        ("darwin", {"PLAYWRIGHT_BROWSERS_PATH": ""}, "/home/tester/Library/Caches/ms-playwright"),
        ("win32", {}, None),
    ],
    ids=[
        "linux-xdg-cache-home",
        "linux-empty-xdg-cache-home",
        "linux-default-cache",
        "linux-empty-browsers-path-treated-unset",
        "linux-explicit-browsers-path-kept",
        "darwin-default",
        "darwin-empty-browsers-path",
        "windows-untouched",
    ],
)
def test_default_playwright_browsers_path(
    platform: str,
    environ: dict[str, str],
    expected: str | None,
) -> None:
    result = default_playwright_browsers_path(
        platform=platform,
        environ=environ,
        home=Path("/home/tester"),
    )

    assert result == (None if expected is None else str(Path(expected)))

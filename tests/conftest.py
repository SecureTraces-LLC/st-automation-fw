from __future__ import annotations

import os
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, sync_playwright

pytest_plugins = ["pytester"]


def default_playwright_browsers_path(
    platform: str = sys.platform,
    environ: Mapping[str, str] = os.environ,
    home: Path | None = None,
) -> str | None:
    if platform == "win32" or environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return None
    resolved_home = Path.home() if home is None else home
    if platform == "darwin":
        return str(resolved_home / "Library" / "Caches" / "ms-playwright")
    xdg_cache = environ.get("XDG_CACHE_HOME", "")
    cache_root = Path(xdg_cache) if xdg_cache else resolved_home / ".cache"
    return str(cache_root / "ms-playwright")


# Pytester points HOME at a temporary folder, where Playwright would look for its browsers on Linux
# and macOS; pin the real location before any pytester run starts.
_pinned_browsers = default_playwright_browsers_path()
if _pinned_browsers is not None:
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = _pinned_browsers


@pytest.fixture(autouse=True)
def _run_folders_outside_projects(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    # Pytester points HOME into its project folder, so the default work folder would land inside the
    # project, which runs refuse. A test that sets its own folders overrides these.
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(tmp_path_factory.mktemp("work")))
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(tmp_path_factory.mktemp("output")))


@pytest.fixture(scope="session")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        launched = playwright.chromium.launch(headless=True)
        try:
            yield launched
        finally:
            launched.close()


@pytest.fixture
def page(browser: Browser) -> Iterator[Page]:
    # A fresh context per test, so cookies, storage and routes never leak between tests.
    context = browser.new_context()
    try:
        yield context.new_page()
    finally:
        context.close()


@pytest.fixture
def installer_project_root(tmp_path: Path) -> Path:
    (tmp_path / "apps/shop").mkdir(parents=True)
    (tmp_path / "environments").mkdir()
    (tmp_path / "automation.yaml").write_text("name: Installer test\n", encoding="utf-8")
    (tmp_path / "environments/qa.yaml").write_text(
        "apps:\n  shop:\n    secrets: [SHOP_PASSWORD]\n", encoding="utf-8"
    )
    return tmp_path

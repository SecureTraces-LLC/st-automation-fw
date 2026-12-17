from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.local_server import run_local_server

pytestmark = [pytest.mark.integration, pytest.mark.browser]


def _write_file(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _make_browser_project(
    pytester: pytest.Pytester,
    *,
    base_url: str,
    shop_timeout_ms: int = 5_000,
    admin_timeout_ms: int = 5_000,
) -> None:
    pytester.makeini("[pytest]\n")
    _write_file(
        pytester.path,
        "automation.yaml",
        "name: Browser Demo\ndefault_environment: qa\n",
    )
    _write_file(
        pytester.path,
        "environments/qa.yaml",
        "production: false\n"
        "apps:\n"
        "  shop:\n"
        f"    ui_url: {base_url}\n"
        f"    timeout_ms: {shop_timeout_ms}\n"
        "  admin:\n"
        f"    ui_url: {base_url}\n"
        f"    timeout_ms: {admin_timeout_ms}\n",
    )
    _write_file(
        pytester.path,
        "apps/shop/pages/home.py",
        "from playwright.sync_api import Locator\n"
        "from sta_fw.base_page import BasePage\n\n"
        "class ShopHomePage(BasePage):\n"
        '    path = "/"\n\n'
        "    def heading(self) -> Locator:\n"
        '        return self.page.get_by_role("heading", name="Shop Home")\n\n'
        "    def missing_heading(self) -> Locator:\n"
        '        return self.page.get_by_role("heading", name="Does Not Exist")\n',
    )
    _write_file(
        pytester.path,
        "apps/shop/actions.py",
        "from sta_fw import App\n"
        "from apps.shop.pages.home import ShopHomePage\n\n"
        "class Shop(App):\n"
        "    def open_home(self) -> ShopHomePage:\n"
        '        """Open the shop home page."""\n'
        "        return ShopHomePage(self).open()\n\n"
        "    def set_session_cookie(self) -> None:\n"
        '        """Load the endpoint that sets a shop session cookie."""\n'
        '        self.page.goto("/set-cookie")\n',
    )
    _write_file(
        pytester.path,
        "apps/admin/pages/console.py",
        "from playwright.sync_api import Locator\n"
        "from sta_fw.base_page import BasePage\n\n"
        "class AdminConsolePage(BasePage):\n"
        '    path = "/admin"\n\n'
        "    def heading(self) -> Locator:\n"
        '        return self.page.get_by_role("heading", name="Admin Console")\n\n'
        "    def missing_heading(self) -> Locator:\n"
        '        return self.page.get_by_role("heading", name="Does Not Exist")\n',
    )
    _write_file(
        pytester.path,
        "apps/admin/actions.py",
        "from sta_fw import App\n"
        "from apps.admin.pages.console import AdminConsolePage\n\n"
        "class Admin(App):\n"
        "    def open_console(self) -> AdminConsolePage:\n"
        '        """Open the admin console page."""\n'
        "        return AdminConsolePage(self).open()\n",
    )


def test_base_url_page_objects_and_accessibility(pytester: pytest.Pytester) -> None:
    with run_local_server() as server:
        _make_browser_project(pytester, base_url=server.base_url)
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_pages.py",
            "import pytest\n"
            "from apps.shop.pages.home import ShopHomePage\n"
            "from sta_fw.a11y import assert_accessible\n\n"
            '@pytest.mark.case_id("UI-1")\n'
            "def test_shop_and_admin_pages_open_on_base_url_and_pass_axe(shop, admin):\n"
            '    shop.page.goto("/")\n'
            "    home = ShopHomePage(shop)\n"
            "    shop.expect(home.heading()).to_be_visible()\n"
            "    assert_accessible(shop.page)\n\n"
            "    console = admin.open_console()\n"
            "    admin.expect(console.heading()).to_be_visible()\n"
            "    assert_accessible(admin.page)\n",
        )

        # Subprocess avoids conflicting with any outer Playwright sync loop.
        result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=1)


def test_separate_browser_contexts_isolate_cookies(pytester: pytest.Pytester) -> None:
    with run_local_server() as server:
        _make_browser_project(pytester, base_url=server.base_url)
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_cookies.py",
            "import pytest\n"
            "from sta_fw.a11y import assert_accessible\n\n"
            '@pytest.mark.case_id("UI-2")\n'
            "def test_shop_cookie_not_visible_to_admin(shop, admin):\n"
            "    shop.set_session_cookie()\n"
            '    assert "shop_session=shop-only" in shop.page.evaluate("document.cookie")\n'
            "    assert_accessible(shop.page)\n\n"
            "    console = admin.open_console()\n"
            "    admin.expect(console.heading()).to_be_visible()\n"
            '    assert "shop_session" not in admin.page.evaluate("document.cookie")\n'
            "    assert admin.page.context.cookies() == []\n"
            "    assert_accessible(admin.page)\n",
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=1)


def test_app_expect_uses_app_timeout_without_changing_global_expect(
    pytester: pytest.Pytester,
) -> None:
    with run_local_server() as server:
        _make_browser_project(
            pytester,
            base_url=server.base_url,
            shop_timeout_ms=400,
            admin_timeout_ms=1_500,
        )
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_timeouts.py",
            "import re\n"
            "import pytest\n"
            "from playwright.sync_api import TimeoutError as PlaywrightTimeoutError\n"
            "from playwright.sync_api import expect as global_expect\n"
            "from sta_fw.a11y import assert_accessible\n\n"
            '@pytest.mark.case_id("UI-3")\n'
            "def test_expect_timeouts_are_isolated_per_app(shop, admin):\n"
            "    home = shop.open_home()\n"
            "    assert_accessible(shop.page)\n"
            '    with pytest.raises(PlaywrightTimeoutError, match=r"\\bTimeout 400ms\\b"):\n'
            "        home.missing_heading().wait_for()\n"
            "    with pytest.raises(AssertionError) as shop_err:\n"
            "        shop.expect(home.missing_heading()).to_be_visible()\n"
            '    assert re.search(r"\\btimeout 400ms\\b", str(shop_err.value), re.I)\n\n'
            "    console = admin.open_console()\n"
            "    assert_accessible(admin.page)\n"
            "    with pytest.raises(AssertionError) as admin_err:\n"
            "        admin.expect(console.missing_heading()).to_be_visible()\n"
            '    assert re.search(r"\\btimeout 1500ms\\b", str(admin_err.value), re.I)\n\n'
            "    with pytest.raises(AssertionError) as global_err:\n"
            "        global_expect(home.missing_heading()).to_be_visible()\n"
            '    assert re.search(r"\\btimeout 5000ms\\b", str(global_err.value), re.I)\n',
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=1)


def test_browser_started_once_per_worker_across_apps_and_cases(
    pytester: pytest.Pytester,
) -> None:
    report_file = pytester.path / "browser_stats.json"
    with run_local_server() as server:
        _make_browser_project(pytester, base_url=server.base_url)
        pytester.makeconftest(
            "import json\n"
            "from pathlib import Path\n"
            "from sta_fw.apps import APPS_USED_KEY, BROWSER_PROVIDER_KEY\n\n"
            "def pytest_sessionfinish(session):\n"
            "    provider = session.config.stash[BROWSER_PROVIDER_KEY]\n"
            "    used = {\n"
            '        next(item.iter_markers(name="case_id")).args[0]: item.stash[APPS_USED_KEY]\n'
            "        for item in session.items\n"
            "    }\n"
            f"    Path({str(report_file)!r}).write_text(\n"
            '        json.dumps({"start_count": provider.start_count, "used": used}),\n'
            '        encoding="utf-8",\n'
            "    )\n"
        )
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_reuse.py",
            "import pytest\n"
            "from sta_fw.a11y import assert_accessible\n\n"
            '@pytest.mark.case_id("UI-4")\n'
            "def test_first_case(shop, admin):\n"
            "    home = shop.open_home()\n"
            "    shop.expect(home.heading()).to_be_visible()\n"
            "    assert_accessible(shop.page)\n"
            "    console = admin.open_console()\n"
            "    admin.expect(console.heading()).to_be_visible()\n"
            "    assert_accessible(admin.page)\n\n"
            '@pytest.mark.case_id("UI-5")\n'
            "def test_second_case(shop):\n"
            "    home = shop.open_home()\n"
            "    shop.expect(home.heading()).to_be_visible()\n"
            "    assert_accessible(shop.page)\n",
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=2)
    stats = json.loads(report_file.read_text(encoding="utf-8"))
    assert stats == {
        "start_count": 1,
        "used": {
            "UI-4": ["admin", "shop"],
            "UI-5": ["shop"],
        },
    }


def test_failing_case_closes_browser_context_and_records_used_app(
    pytester: pytest.Pytester,
) -> None:
    report_file = pytester.path / "failed_browser.json"
    with run_local_server() as server:
        _make_browser_project(pytester, base_url=server.base_url)
        pytester.makeconftest(
            "import json\n"
            "from pathlib import Path\n"
            "import pytest\n"
            "from sta_fw.apps import APPS_USED_KEY, _ACTIVE_APPS_KEY\n\n"
            "OPENED_PAGES = []\n\n"
            "@pytest.fixture\n"
            "def record_page():\n"
            "    return OPENED_PAGES.append\n\n"
            "def pytest_sessionfinish(session):\n"
            "    item = session.items[0]\n"
            "    all_closed = bool(OPENED_PAGES) and all(p.is_closed() for p in OPENED_PAGES)\n"
            f"    Path({str(report_file)!r}).write_text(\n"
            "        json.dumps({\n"
            '            "used": item.stash[APPS_USED_KEY],\n'
            '            "active_left": _ACTIVE_APPS_KEY in item.stash,\n'
            '            "all_closed": all_closed,\n'
            "        }),\n"
            '        encoding="utf-8",\n'
            "    )\n"
        )
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_fail_ui.py",
            "import pytest\n"
            "from sta_fw.a11y import assert_accessible\n\n"
            '@pytest.mark.case_id("UI-6")\n'
            "def test_fails_after_opening_page(shop, record_page):\n"
            "    home = shop.open_home()\n"
            "    shop.expect(home.heading()).to_be_visible()\n"
            "    assert_accessible(shop.page)\n"
            "    record_page(shop.page)\n"
            "    assert False\n",
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(failed=1)
    stats = json.loads(report_file.read_text(encoding="utf-8"))
    assert stats == {"used": ["shop"], "active_left": False, "all_closed": True}


def test_xdist_two_workers_each_start_browser_once(pytester: pytest.Pytester) -> None:
    workers_dir = pytester.path / "worker_counts"
    with run_local_server() as server:
        _make_browser_project(pytester, base_url=server.base_url)
        pytester.makeconftest(
            "import json\n"
            "from pathlib import Path\n"
            "from sta_fw.apps import BROWSER_PROVIDER_KEY\n\n"
            "_ran = []\n\n"
            "def pytest_runtest_logreport(report):\n"
            '    if report.when == "call":\n'
            "        _ran.append(report.nodeid)\n\n"
            "def pytest_sessionfinish(session):\n"
            # The outer test run may itself be an xdist worker whose PYTEST_XDIST_WORKER this run
            # inherits, so ask xdist's own worker input instead.
            '    workerinput = getattr(session.config, "workerinput", None)\n'
            "    if workerinput is None:\n"
            "        return\n"
            '    worker = workerinput["workerid"]\n'
            "    provider = session.config.stash[BROWSER_PROVIDER_KEY]\n"
            f"    out_dir = Path({str(workers_dir)!r})\n"
            "    out_dir.mkdir(parents=True, exist_ok=True)\n"
            '    (out_dir / f"{worker}.json").write_text(\n'
            '        json.dumps({"worker": worker, "start_count": provider.start_count,\n'
            '                    "cases": len(_ran)}),\n'
            '        encoding="utf-8",\n'
            "    )\n"
        )
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_parallel_shop.py",
            "import pytest\n"
            "from sta_fw.a11y import assert_accessible\n\n"
            '@pytest.mark.case_id("PAR-1")\n'
            "def test_case_one(shop):\n"
            "    home = shop.open_home()\n"
            "    shop.expect(home.heading()).to_be_visible()\n"
            "    assert_accessible(shop.page)\n\n"
            '@pytest.mark.case_id("PAR-2")\n'
            "def test_case_two(shop):\n"
            "    home = shop.open_home()\n"
            "    shop.expect(home.heading()).to_be_visible()\n"
            "    assert_accessible(shop.page)\n",
        )
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_parallel_admin.py",
            "import pytest\n"
            "from sta_fw.a11y import assert_accessible\n\n"
            '@pytest.mark.case_id("PAR-3")\n'
            "def test_case_three(admin):\n"
            "    console = admin.open_console()\n"
            "    admin.expect(console.heading()).to_be_visible()\n"
            "    assert_accessible(admin.page)\n\n"
            '@pytest.mark.case_id("PAR-4")\n'
            "def test_case_four(admin):\n"
            "    console = admin.open_console()\n"
            "    admin.expect(console.heading()).to_be_visible()\n"
            "    assert_accessible(admin.page)\n",
        )

        result = pytester.runpytest_subprocess("-n", "2", "--dist", "loadgroup")

    result.assert_outcomes(passed=4)
    worker_files = sorted(workers_dir.glob("gw*.json"))
    assert len(worker_files) == 2
    workers = [json.loads(path.read_text(encoding="utf-8")) for path in worker_files]
    # xdist decides which worker takes which file, so a worker may run none; each one that ran
    # cases started its browser exactly once, however many cases it ran.
    assert sum(w["cases"] for w in workers) == 4
    for w in workers:
        assert w["start_count"] == (1 if w["cases"] else 0), w

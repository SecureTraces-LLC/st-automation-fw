from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.local_server import run_local_server

pytestmark = pytest.mark.integration


def _write_file(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _make_project(
    pytester: pytest.Pytester,
    *,
    api_url: str = "http://127.0.0.1:9999",
    apps: dict[str, str | None] | None = None,
) -> None:
    pytester.makeini("[pytest]\n")
    _write_file(
        pytester.path,
        "automation.yaml",
        "name: Demo\ndefault_environment: qa\n",
    )
    app_sources: dict[str, str | None] = (
        {
            "shop": (
                "from sta_fw import App\n\n"
                "class Shop(App):\n"
                "    def health(self) -> str:\n"
                '        """Return health status from the shop API."""\n'
                '        return str(self.api.get("/api/health").json()["status"])\n'
            ),
            "admin": "from sta_fw import App\n\nclass Admin(App):\n    pass\n",
        }
        if apps is None
        else apps
    )
    app_yaml_lines: list[str] = []
    for app_name, source in app_sources.items():
        app_dir = pytester.path / "apps" / app_name
        app_dir.mkdir(parents=True, exist_ok=True)
        if source is not None:
            (app_dir / "actions.py").write_text(source, encoding="utf-8")
        app_yaml_lines.append(f"  {app_name}:\n    api_url: {api_url}\n")
    _write_file(
        pytester.path,
        "environments/qa.yaml",
        "production: false\napps:\n" + "".join(app_yaml_lines),
    )


def test_invalid_browser_option_is_a_usage_error(pytester: pytest.Pytester) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_one.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_ok():\n    assert True\n',
    )

    result = pytester.runpytest("--browser", "opera")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "opera" in stderr
    assert "chromium" in stderr


def test_app_fixtures_by_folder_name_and_shared_through_project_fixture(
    pytester: pytest.Pytester,
) -> None:
    with run_local_server() as server:
        _make_project(pytester, api_url=server.base_url)
        pytester.makeconftest(
            "import pytest\n\n@pytest.fixture\ndef shop_helper(shop):\n    return shop\n"
        )
        _write_file(
            pytester.path,
            "workflows/sales/orders/test_fixtures.py",
            "import pytest\n"
            "from apps.shop.actions import Shop\n\n"
            "SEEN_IDS: list[int] = []\n\n"
            '@pytest.mark.case_id("APP-1")\n'
            "def test_shared_within_case(shop, shop_helper):\n"
            "    assert isinstance(shop, Shop)\n"
            "    assert shop is shop_helper\n"
            '    assert shop.name == "shop"\n'
            '    assert shop.health() == "ok"\n'
            "    SEEN_IDS.append(id(shop))\n\n"
            '@pytest.mark.case_id("APP-2")\n'
            "def test_fresh_instance_per_case(shop):\n"
            "    assert id(shop) not in SEEN_IDS\n"
            '    assert shop.health() == "ok"\n',
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=2)


def test_app_fixture_setup_passes_with_warnings_as_errors(pytester: pytest.Pytester) -> None:
    _make_project(pytester)
    pytester.makeini("[pytest]\nfilterwarnings = error\n")
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_strict_warnings.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("APP-1")\n'
        "def test_gets_project_app(shop):\n"
        '    assert shop.name == "shop"\n',
    )

    result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=1)


def test_api_only_case_never_starts_a_browser(pytester: pytest.Pytester) -> None:
    report_file = pytester.path / "browser_starts.json"
    with run_local_server() as server:
        _make_project(pytester, api_url=server.base_url)
        pytester.makeconftest(
            "import json\n"
            "from pathlib import Path\n"
            "from sta_fw.apps import BROWSER_PROVIDER_KEY\n\n"
            "def pytest_sessionfinish(session):\n"
            "    provider = session.config.stash[BROWSER_PROVIDER_KEY]\n"
            f"    Path({str(report_file)!r}).write_text(\n"
            '        json.dumps({"start_count": provider.start_count}), encoding="utf-8"\n'
            "    )\n"
        )
        _write_file(
            pytester.path,
            "workflows/sales/orders/test_api_only.py",
            "import pytest\n\n"
            '@pytest.mark.case_id("API-1")\n'
            "def test_api_health(shop):\n"
            '    assert shop.health() == "ok"\n',
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=1)
    recorded = json.loads(report_file.read_text(encoding="utf-8"))
    assert recorded == {"start_count": 0}


def test_declared_vs_used_apps_recorded_per_case_and_instances_dropped(
    pytester: pytest.Pytester,
) -> None:
    report_file = pytester.path / "apps_usage.json"
    with run_local_server() as server:
        _make_project(pytester, api_url=server.base_url)
        pytester.makeconftest(
            "import json\n"
            "from pathlib import Path\n"
            "import pytest\n"
            "from sta_fw.apps import APPS_USED_KEY, _ACTIVE_APPS_KEY\n"
            "from sta_fw.plugin import CATALOGUE_KEY\n\n"
            "@pytest.fixture\n"
            "def admin_helper(admin):\n"
            "    return admin\n\n"
            "def pytest_sessionfinish(session):\n"
            "    catalogue = {\n"
            "        e.case_id: e.apps for e in session.config.stash[CATALOGUE_KEY]\n"
            "    }\n"
            "    used = {\n"
            '        next(item.iter_markers(name="case_id")).args[0]: item.stash[APPS_USED_KEY]\n'
            "        for item in session.items\n"
            "    }\n"
            "    active_left = {\n"
            '        next(item.iter_markers(name="case_id")).args[0]: '
            "(_ACTIVE_APPS_KEY in item.stash)\n"
            "        for item in session.items\n"
            "    }\n"
            f"    Path({str(report_file)!r}).write_text(\n"
            '        json.dumps({"declared": catalogue, "used": used, "active": active_left}),\n'
            '        encoding="utf-8",\n'
            "    )\n"
        )
        _write_file(
            pytester.path,
            "workflows/sales/orders/test_usage.py",
            "import pytest\n\n"
            '@pytest.mark.case_id("USE-1")\n'
            "def test_only_shop_used(shop, admin):\n"
            "    del admin\n"
            '    assert shop.health() == "ok"\n\n'
            '@pytest.mark.case_id("USE-2")\n'
            "def test_neither_used(admin_helper):\n"
            '    assert admin_helper.name == "admin"\n\n'
            '@pytest.mark.case_id("USE-3")\n'
            "def test_no_app_fixtures():\n"
            "    assert True\n",
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=3)
    recorded = json.loads(report_file.read_text(encoding="utf-8"))
    assert recorded["declared"] == {
        "USE-1": ["admin", "shop"],
        "USE-2": ["admin"],
        "USE-3": [],
    }
    assert recorded["used"] == {
        "USE-1": ["shop"],
        "USE-2": [],
        "USE-3": [],
    }
    assert recorded["active"] == {
        "USE-1": False,
        "USE-2": False,
        "USE-3": False,
    }


def test_failing_case_closes_api_client_and_records_used_apps(pytester: pytest.Pytester) -> None:
    report_file = pytester.path / "failed_case.json"
    with run_local_server() as server:
        _make_project(pytester, api_url=server.base_url)
        pytester.makeconftest(
            "import json\n"
            "from pathlib import Path\n"
            "import pytest\n"
            "from sta_fw.apps import APPS_USED_KEY, _ACTIVE_APPS_KEY\n\n"
            "OPENED_CLIENTS = []\n\n"
            "@pytest.fixture\n"
            "def record_client():\n"
            "    return OPENED_CLIENTS.append\n\n"
            "def pytest_sessionfinish(session):\n"
            "    item = session.items[0]\n"
            "    all_closed = bool(OPENED_CLIENTS) and all(c.is_closed for c in OPENED_CLIENTS)\n"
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
            "workflows/sales/orders/test_fail.py",
            "import pytest\n\n"
            '@pytest.mark.case_id("FAIL-1")\n'
            "def test_fails_after_opening_api(shop, record_client):\n"
            "    record_client(shop.api)\n"
            '    assert shop.health() == "ok"\n'
            "    assert False\n",
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(failed=1)
    recorded = json.loads(report_file.read_text(encoding="utf-8"))
    assert recorded == {"used": ["shop"], "active_left": False, "all_closed": True}


def test_failing_or_skipping_setup_fixture_records_used_app_and_closes(
    pytester: pytest.Pytester,
) -> None:
    report_file = pytester.path / "setup_usage.json"
    with run_local_server() as server:
        _make_project(pytester, api_url=server.base_url)
        pytester.makeconftest(
            "import json\n"
            "from pathlib import Path\n"
            "import pytest\n"
            "from sta_fw.apps import APPS_USED_KEY, _ACTIVE_APPS_KEY\n\n"
            "OPENED_CLIENTS = []\n"
            "AFTER_SETUP = {}\n\n"
            "@pytest.fixture\n"
            "def failing_setup(shop):\n"
            "    OPENED_CLIENTS.append(shop.api)\n"
            '    assert shop.health() == "ok"\n'
            '    raise RuntimeError("setup boom")\n\n'
            "@pytest.fixture\n"
            "def skipping_setup(shop):\n"
            "    OPENED_CLIENTS.append(shop.api)\n"
            '    assert shop.health() == "ok"\n'
            '    pytest.skip("skip after using shop")\n\n'
            "@pytest.hookimpl(hookwrapper=True)\n"
            "def pytest_runtest_makereport(item, call):\n"
            "    yield\n"
            '    if call.when == "setup":\n'
            '        cid = next(item.iter_markers(name="case_id")).args[0]\n'
            "        AFTER_SETUP[cid] = list(item.stash[APPS_USED_KEY])\n\n"
            "def pytest_sessionfinish(session):\n"
            "    final_used = {\n"
            '        next(item.iter_markers(name="case_id")).args[0]: item.stash[APPS_USED_KEY]\n'
            "        for item in session.items\n"
            "    }\n"
            "    active_left = any(_ACTIVE_APPS_KEY in item.stash for item in session.items)\n"
            f"    Path({str(report_file)!r}).write_text(\n"
            "        json.dumps({\n"
            '            "after_setup": AFTER_SETUP,\n'
            '            "final_used": final_used,\n'
            '            "active_left": active_left,\n'
            '            "all_closed": len(OPENED_CLIENTS) == 2 '
            "and all(c.is_closed for c in OPENED_CLIENTS),\n"
            "        }),\n"
            '        encoding="utf-8",\n'
            "    )\n"
        )
        _write_file(
            pytester.path,
            "workflows/sales/orders/test_setup.py",
            "import pytest\n\n"
            '@pytest.mark.case_id("SET-1")\n'
            "def test_setup_error(failing_setup):\n"
            "    assert failing_setup\n\n"
            '@pytest.mark.case_id("SET-2")\n'
            "def test_setup_skip(skipping_setup):\n"
            "    assert skipping_setup\n",
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(errors=1, skipped=1)
    recorded = json.loads(report_file.read_text(encoding="utf-8"))
    assert recorded == {
        "after_setup": {"SET-1": ["shop"], "SET-2": ["shop"]},
        "final_used": {"SET-1": ["shop"], "SET-2": ["shop"]},
        "active_left": False,
        "all_closed": True,
    }


def test_subclass_close_action_is_not_called_at_teardown(pytester: pytest.Pytester) -> None:
    report_file = pytester.path / "close_action.json"
    close_flag = pytester.path / "close_ran.txt"
    with run_local_server() as server:
        _make_project(
            pytester,
            api_url=server.base_url,
            apps={
                "shop": (
                    "from pathlib import Path\n"
                    "from sta_fw import App\n\n"
                    "class Shop(App):\n"
                    "    def health(self) -> str:\n"
                    '        return str(self.api.get("/api/health").json()["status"])\n\n'
                    "    def close(self) -> None:\n"
                    '        """Project action named close (e.g. close an order)."""\n'
                    f"        Path({str(close_flag)!r}).write_text(\n"
                    '            "ran", encoding="utf-8"\n'
                    "        )\n"
                )
            },
        )
        pytester.makeconftest(
            "import json\n"
            "from pathlib import Path\n"
            "import pytest\n\n"
            "OPENED = []\n\n"
            "@pytest.fixture\n"
            "def record_client():\n"
            "    return OPENED.append\n\n"
            "def pytest_sessionfinish(session):\n"
            "    del session\n"
            f"    Path({str(report_file)!r}).write_text(\n"
            '        json.dumps({"closed": bool(OPENED) and OPENED[0].is_closed}),\n'
            '        encoding="utf-8",\n'
            "    )\n"
        )
        _write_file(
            pytester.path,
            "workflows/sales/orders/test_close_action.py",
            "import pytest\n\n"
            '@pytest.mark.case_id("CLS-1")\n'
            "def test_teardown_does_not_call_action_close(shop, record_client):\n"
            "    record_client(shop.api)\n"
            '    assert shop.health() == "ok"\n',
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=1)
    assert not close_flag.exists()
    assert json.loads(report_file.read_text(encoding="utf-8")) == {"closed": True}


def test_app_named_with_pytest_prefix_does_not_collide_with_hooks(
    pytester: pytest.Pytester,
) -> None:
    _make_project(
        pytester,
        apps={
            "pytest_billing": (
                "from sta_fw import App\n\n"
                "class Billing(App):\n"
                "    def label(self) -> str:\n"
                '        return "billing-ok"\n'
            )
        },
    )
    _write_file(
        pytester.path,
        "workflows/finance/billing/test_billing.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("BIL-1")\n'
        "def test_pytest_prefixed_app_fixture(pytest_billing):\n"
        '    assert pytest_billing.name == "pytest_billing"\n'
        '    assert pytest_billing.label() == "billing-ok"\n',
    )

    result = pytester.runpytest()

    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("actions_source", "expected_fragments", "forbidden_fragments"),
    [
        (None, ("apps/shop/actions.py", "not found"), ()),
        (
            'raise RuntimeError("SENTINEL_IMPORT_CREDENTIAL_999")\n',
            ("apps/shop/actions.py", "RuntimeError"),
            ("SENTINEL_IMPORT_CREDENTIAL_999", "Traceback (most recent call last)"),
        ),
        (
            "class NotAnApp:\n    pass\n",
            ("apps/shop/actions.py", "App subclass"),
            (),
        ),
        (
            "from sta_fw import App\n\n"
            "class ShopOne(App):\n    pass\n\n"
            "class ShopTwo(App):\n    pass\n",
            ("apps/shop/actions.py", "ShopOne", "ShopTwo"),
            (),
        ),
    ],
    ids=["missing-actions", "import-error", "no-app-subclass", "two-app-subclasses"],
)
def test_invalid_actions_module_fails_at_start_with_usage_error(
    pytester: pytest.Pytester,
    actions_source: str | None,
    expected_fragments: tuple[str, ...],
    forbidden_fragments: tuple[str, ...],
) -> None:
    _make_project(pytester, apps={"shop": actions_source})
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_one.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_ok(shop):\n    assert shop\n',
    )

    result = pytester.runpytest()

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    combined = stderr + result.stdout.str()
    for fragment in expected_fragments:
        assert fragment in stderr
    for forbidden in forbidden_fragments:
        assert forbidden not in combined


def test_shadowing_apps_package_on_sys_path_fails_with_usage_error(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shadow = tmp_path / "shadow"
    _write_file(shadow, "apps/__init__.py", "")
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_one.py",
        'import pytest\n\n@pytest.mark.case_id("SHD-1")\ndef test_ok(shop):\n    assert shop\n',
    )
    monkeypatch.setenv("PYTHONPATH", str(shadow))

    result = pytester.runpytest_subprocess()

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    # Apps are imported in name order, so the first app (admin) reports the shadowing package.
    assert "apps/admin/actions.py" in stderr
    assert "shadow" in stderr.lower()


def test_project_root_moved_ahead_of_earlier_sys_path_entry(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shadow = tmp_path / "shadow"
    _write_file(shadow, "apps/__init__.py", "")
    _write_file(
        shadow,
        "apps/shop/actions.py",
        "from sta_fw import App\n\nclass ShadowShop(App):\n    origin = 'shadow'\n",
    )
    _make_project(
        pytester,
        apps={
            "shop": "from sta_fw import App\n\nclass ProjectShop(App):\n    origin = 'project'\n"
        },
    )
    _write_file(pytester.path, "apps/__init__.py", "")
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_order.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_loads_project_app(shop):\n"
        '    assert shop.origin == "project"\n',
    )
    monkeypatch.setenv("PYTHONPATH", f"{shadow}{os.pathsep}{pytester.path}")

    result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=1)


def test_imported_base_app_subclass_is_not_counted_as_second_app(
    pytester: pytest.Pytester,
) -> None:
    with run_local_server() as server:
        _make_project(
            pytester,
            api_url=server.base_url,
            apps={
                "shop": ("from apps.shop.base import BaseShop\n\nclass Shop(BaseShop):\n    pass\n")
            },
        )
        _write_file(
            pytester.path,
            "apps/shop/base.py",
            "from sta_fw import App\n\nclass BaseShop(App):\n    pass\n",
        )
        _write_file(
            pytester.path,
            "workflows/sales/orders/test_inherited.py",
            "import pytest\n"
            "from apps.shop.actions import Shop\n\n"
            '@pytest.mark.case_id("INH-1")\n'
            "def test_uses_single_defined_subclass(shop):\n"
            "    assert isinstance(shop, Shop)\n",
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=1)


def test_symlinked_actions_py_leaving_project_is_refused_before_import(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    imported_flag = tmp_path / "outside_imported.txt"
    outside_actions = tmp_path / "outside_actions.py"
    outside_actions.write_text(
        "from pathlib import Path\n"
        "from sta_fw import App\n\n"
        f"Path({str(imported_flag)!r}).write_text('imported', encoding='utf-8')\n\n"
        "class OutsideShop(App):\n"
        "    pass\n",
        encoding="utf-8",
    )
    _make_project(pytester, apps={"shop": None})
    link = pytester.path / "apps" / "shop" / "actions.py"
    try:
        link.symlink_to(outside_actions)
    except OSError, NotImplementedError:
        pytest.skip("symlinks are not supported in this environment")
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_one.py",
        'import pytest\n\n@pytest.mark.case_id("SYM-1")\ndef test_ok(shop):\n    assert shop\n',
    )

    result = pytester.runpytest_subprocess()

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "apps/shop/actions.py" in result.stderr.str()
    assert not imported_flag.exists()


def test_secret_reads_only_the_names_the_chosen_environment_declares(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "environments/qa.yaml",
        "production: false\napps:\n"
        "  shop:\n    api_url: http://127.0.0.1:9999\n    secrets: [SHOP_TOKEN]\n"
        "  admin:\n    api_url: http://127.0.0.1:9999\n",
    )
    monkeypatch.setenv("SHOP_TOKEN", "declared-value-1")
    monkeypatch.setenv("OTHER_TOKEN", "undeclared-value-2")
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_secrets.py",
        "import pytest\n"
        "from sta_fw import secret\n"
        "from sta_fw.secrets import UndeclaredSecretError\n\n"
        '@pytest.mark.case_id("SEC-1")\n'
        "def test_declared():\n"
        '    assert secret("SHOP_TOKEN").reveal() == "declared-value-1"\n\n'
        '@pytest.mark.case_id("SEC-2")\n'
        "def test_undeclared():\n"
        "    with pytest.raises(UndeclaredSecretError) as info:\n"
        '        secret("OTHER_TOKEN")\n'
        "    assert str(info.value) == (\n"
        '        "OTHER_TOKEN is not declared under secrets: in environments/qa.yaml"\n'
        "    )\n",
    )

    result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=2)
    assert "undeclared-value-2" not in result.stdout.str()


def test_a_secret_too_short_to_mask_is_a_usage_error_naming_only_the_variable(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "environments/qa.yaml",
        "production: false\napps:\n"
        "  shop:\n    api_url: http://127.0.0.1:9999\n    secrets: [SHOP_PIN]\n"
        "  admin:\n    api_url: http://127.0.0.1:9999\n",
    )
    monkeypatch.setenv("SHOP_PIN", "q7z")
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_one.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_ok():\n    assert True\n',
    )

    result = pytester.runpytest_subprocess()

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "Secrets of qa shorter than 4 characters: SHOP_PIN" in result.stderr.str()
    assert "q7z" not in result.stdout.str() + result.stderr.str()

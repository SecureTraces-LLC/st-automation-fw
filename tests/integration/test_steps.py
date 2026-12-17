from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.local_server import run_local_server

pytestmark = pytest.mark.integration

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _write_file(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _hook_conftest(log_path: Path) -> str:
    return (
        "import json\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "from sta_fw.runs import RUN_KEY\n\n"
        "EVENTS = []\n"
        "CASES = []\n\n"
        "def _case_key(item):\n"
        '    mark = item.get_closest_marker("case_id")\n'
        "    cid = mark.args[0] if mark and mark.args else item.name\n"
        '    callspec = getattr(item, "callspec", None)\n'
        '    var = callspec.id if callspec is not None else ""\n'
        '    return f"{cid}[{var}]" if var else cid\n\n'
        "def _step_dict(step):\n"
        "    return {\n"
        '        "order": step.order,\n'
        '        "title": step.title,\n'
        '        "start": step.start.isoformat(),\n'
        '        "end": None if step.end is None else step.end.isoformat(),\n'
        '        "status": step.status,\n'
        '        "eventually_attempts": step.eventually_attempts,\n'
        '        "error": step.error,\n'
        '        "screenshots": list(step.screenshots),\n'
        "    }\n\n"
        '@pytest.hookimpl(specname="sta_fw_step_started")\n'
        "def pytest_sta_fw_step_started(item, step):\n"
        '    EVENTS.append({"hook": "started", "case": _case_key(item), '
        '"step": _step_dict(step)})\n\n'
        '@pytest.hookimpl(specname="sta_fw_step_finished")\n'
        "def pytest_sta_fw_step_finished(item, step):\n"
        '    EVENTS.append({"hook": "finished", "case": _case_key(item), '
        '"step": _step_dict(step)})\n\n'
        '@pytest.hookimpl(specname="sta_fw_case_finished")\n'
        "def pytest_sta_fw_case_finished(item, record):\n"
        "    CASES.append({\n"
        '        "case": _case_key(item),\n'
        '        "status": record.status,\n'
        '        "steps": [_step_dict(s) for s in record.steps],\n'
        '        "failures": [{"phase": f.phase, "message": f.message} for f in record.failures],\n'
        '        "traces": list(record.traces),\n'
        "    })\n\n"
        "def pytest_sessionfinish(session):\n"
        "    run_ctx = session.config.stash.get(RUN_KEY, None)\n"
        "    payload = {\n"
        '        "files_dir": None if run_ctx is None else run_ctx.files_dir.as_posix(),\n'
        '        "events": EVENTS,\n'
        '        "cases": CASES,\n'
        "    }\n"
        f"    Path({str(log_path)!r}).write_text(\n"
        '        json.dumps(payload), encoding="utf-8"\n'
        "    )\n"
    )


def _make_project(
    pytester: pytest.Pytester,
    *,
    base_url: str | None = None,
    screenshots_on_failure: bool = True,
    secrets: tuple[str, ...] = (),
    timeout_ms: int = 400,
) -> Path:
    pytester.makeini("[pytest]\n")
    # The work folder comes from STA_FW_WORK_FOLDER, set for every test in tests/conftest.py.
    work = Path(os.environ["STA_FW_WORK_FOLDER"])
    _write_file(
        pytester.path,
        "automation.yaml",
        "name: Steps Demo\n"
        "default_environment: qa\n"
        f"screenshots_on_failure: {'true' if screenshots_on_failure else 'false'}\n",
    )
    secrets_yaml = f"    secrets: [{', '.join(secrets)}]\n" if secrets else ""
    if base_url is not None:
        env_yaml = (
            "production: false\n"
            "apps:\n"
            "  shop:\n"
            f"    ui_url: {base_url}\n"
            f"    timeout_ms: {timeout_ms}\n"
            f"{secrets_yaml}"
            "  admin:\n"
            f"    ui_url: {base_url}\n"
            f"    timeout_ms: {timeout_ms}\n"
        )
        _write_file(
            pytester.path,
            "apps/shop/actions.py",
            "from sta_fw import App\n\n"
            "class Shop(App):\n"
            "    def open_home(self) -> None:\n"
            '        """Open shop home page."""\n'
            '        self.page.goto("/")\n',
        )
        _write_file(
            pytester.path,
            "apps/admin/actions.py",
            "from sta_fw import App\n\n"
            "class Admin(App):\n"
            "    def open_console(self) -> None:\n"
            '        """Open admin console page."""\n'
            '        self.page.goto("/admin")\n',
        )
    else:
        env_yaml = (
            f"production: false\napps:\n  shop:\n    api_url: http://127.0.0.1:9999\n{secrets_yaml}"
        )
        _write_file(
            pytester.path,
            "apps/shop/actions.py",
            "from sta_fw import App\n\nclass Shop(App):\n    pass\n",
        )
    _write_file(pytester.path, "environments/qa.yaml", env_yaml)
    return work


def test_steps_hooks_masking_and_nested_step_in_project_run(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_val = "LiveStepSecret77"
    monkeypatch.setenv("SHOP_TOKEN", secret_val)
    log_path = tmp_path / "records.json"
    _make_project(pytester, secrets=("SHOP_TOKEN",))
    pytester.makeconftest(_hook_conftest(log_path))
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_steps_flow.py",
        "import pytest\n"
        "from sta_fw import eventually, step\n\n"
        '@pytest.mark.case_id("STP-1")\n'
        "def test_passed_steps():\n"
        '    with step("Wait for sync"):\n'
        "        attempts = 0\n"
        "        now = [0.0]\n"
        "        def _check():\n"
        "            nonlocal attempts\n"
        "            attempts += 1\n"
        "            return attempts == 2\n"
        "        eventually(\n"
        "            _check,\n"
        '            within="5s",\n'
        '            every="1s",\n'
        "            clock=lambda: now[0],\n"
        "            sleep=lambda s: now.__setitem__(0, now[0] + s),\n"
        "        )\n"
        '    with step("Check order"):\n'
        "        assert True\n\n"
        '@pytest.mark.case_id("STP-2")\n'
        "def test_failed_step_masks_secret(shop):\n"
        '    token = shop.secret("SHOP_TOKEN").reveal()\n'
        '    with step(f"Submit with {token}"):\n'
        "        now = [0.0]\n"
        "        def _boom():\n"
        '            raise ValueError(f"rejected {token}")\n'
        "        eventually(\n"
        "            _boom,\n"
        '            within="1s",\n'
        '            every="1s",\n'
        "            clock=lambda: now[0],\n"
        "            sleep=lambda s: now.__setitem__(0, now[0] + s),\n"
        "        )\n\n"
        '@pytest.mark.case_id("STP-3")\n'
        "def test_error_step():\n"
        '    with step("Call backend"):\n'
        '        raise RuntimeError("backend down")\n\n'
        '@pytest.mark.case_id("STP-4")\n'
        "def test_nested_step_fails_case():\n"
        '    with step("Outer"):\n'
        '        with step("Inner"):\n'
        "            pass\n",
    )

    result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=1, failed=3)
    data: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
    cases_by_id = {c["case"]: c for c in data["cases"]}
    assert [c["case"] for c in data["cases"]] == ["STP-1", "STP-2", "STP-3", "STP-4"]

    stp1 = cases_by_id["STP-1"]
    stp1_summary = [
        (s["order"], s["title"], s["status"], s["eventually_attempts"]) for s in stp1["steps"]
    ]
    assert stp1_summary == [
        (1, "Wait for sync", "passed", 2),
        (2, "Check order", "passed", None),
    ]
    assert stp1["failures"] == []

    stp2 = cases_by_id["STP-2"]
    assert len(stp2["steps"]) == 1
    assert stp2["steps"][0]["title"] == "Submit with ****"
    assert stp2["steps"][0]["status"] == "failed"
    assert stp2["steps"][0]["eventually_attempts"] == 2
    assert secret_val not in stp2["steps"][0]["error"]
    assert "****" in stp2["steps"][0]["error"]
    assert len(stp2["failures"]) == 1
    assert stp2["failures"][0]["phase"] == "case"
    assert secret_val not in stp2["failures"][0]["message"]

    stp3 = cases_by_id["STP-3"]
    assert stp3["steps"][0]["status"] == "error"
    assert "RuntimeError: backend down" in stp3["steps"][0]["error"]
    assert [f["phase"] for f in stp3["failures"]] == ["case"]

    stp4 = cases_by_id["STP-4"]
    assert len(stp4["steps"]) == 1
    assert stp4["steps"][0]["title"] == "Outer"
    assert stp4["steps"][0]["status"] == "error"
    assert "nested" in stp4["steps"][0]["error"].lower()
    assert [f["phase"] for f in stp4["failures"]] == ["case"]

    stp1_events = [
        (e["hook"], e["step"]["order"], e["step"]["status"])
        for e in data["events"]
        if e["case"] == "STP-1"
    ]
    assert stp1_events == [
        ("started", 1, "running"),
        ("finished", 1, "passed"),
        ("started", 2, "running"),
        ("finished", 2, "passed"),
    ]


def test_failures_in_setup_case_and_teardown_recorded_with_phase(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_val = "PhaseSecretValue88"
    monkeypatch.setenv("SHOP_TOKEN", secret_val)
    log_path = tmp_path / "phases.json"
    _make_project(pytester, secrets=("SHOP_TOKEN",))
    extra_fixtures = (
        "\nimport os\nimport pytest\n\n"
        "@pytest.fixture\n"
        "def bad_setup():\n"
        "    raise RuntimeError(f\"setup failed with {os.environ['SHOP_TOKEN']}\")\n\n"
        "@pytest.fixture\n"
        "def bad_teardown():\n"
        "    yield\n"
        "    raise RuntimeError(f\"teardown failed with {os.environ['SHOP_TOKEN']}\")\n"
    )
    pytester.makeconftest(_hook_conftest(log_path) + extra_fixtures)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_phases.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("PHS-1")\n'
        "def test_setup_fails(bad_setup):\n"
        "    assert bad_setup\n\n"
        '@pytest.mark.case_id("PHS-2")\n'
        "def test_case_fails_outside_step():\n"
        '    raise AssertionError("plain failure outside step")\n\n'
        '@pytest.mark.case_id("PHS-3")\n'
        "def test_teardown_fails(bad_teardown):\n"
        "    del bad_teardown\n"
        "    assert True\n",
    )

    result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=1, failed=1, errors=2)
    data: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
    cases_by_id = {c["case"]: c for c in data["cases"]}
    assert [c["case"] for c in data["cases"]] == ["PHS-1", "PHS-2", "PHS-3"]

    phs1 = cases_by_id["PHS-1"]
    assert [f["phase"] for f in phs1["failures"]] == ["setup"]
    assert secret_val not in phs1["failures"][0]["message"]
    assert "****" in phs1["failures"][0]["message"]
    assert str(pytester.path) not in phs1["failures"][0]["message"]

    phs2 = cases_by_id["PHS-2"]
    assert [f["phase"] for f in phs2["failures"]] == ["case"]
    assert "plain failure outside step" in phs2["failures"][0]["message"]

    phs3 = cases_by_id["PHS-3"]
    assert [f["phase"] for f in phs3["failures"]] == ["teardown"]
    assert secret_val not in phs3["failures"][0]["message"]
    assert "****" in phs3["failures"][0]["message"]


def test_collect_only_records_nothing(pytester: pytest.Pytester, tmp_path: Path) -> None:
    log_path = tmp_path / "collect.json"
    work = _make_project(pytester)
    pytester.makeconftest(_hook_conftest(log_path))
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_collect.py",
        "import pytest\n"
        "from sta_fw import step\n\n"
        '@pytest.mark.case_id("COL-1")\n'
        "def test_collected():\n"
        '    with step("Never runs"):\n'
        "        assert True\n",
    )

    result = pytester.runpytest_subprocess("--collect-only")

    assert result.ret == pytest.ExitCode.OK
    data: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
    assert data == {"files_dir": None, "events": [], "cases": []}
    assert not (work / "runs").exists()


@pytest.mark.browser
def test_browser_screenshots_on_failed_step_and_no_screenshots_tag(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    log_path = tmp_path / "shots.json"
    with run_local_server() as server:
        _make_project(pytester, base_url=server.base_url, screenshots_on_failure=True)
        pytester.makeconftest(_hook_conftest(log_path))
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_shots.py",
            "import pytest\n"
            "from sta_fw import step\n\n"
            '@pytest.mark.case_id("UI-1")\n'
            "def test_screenshots_for_both_opened_pages(shop, admin):\n"
            '    with step("Open both apps"):\n'
            "        shop.open_home()\n"
            "        admin.open_console()\n"
            '    with step("Check missing heading"):\n'
            '        missing = shop.page.get_by_role("heading", name="Missing")\n'
            "        shop.expect(missing).to_be_visible()\n\n"
            '@pytest.mark.case_id("UI-2")\n'
            "@pytest.mark.no_screenshots\n"
            "def test_no_screenshots_tag_skips_capture(shop):\n"
            '    with step("Fail with tag"):\n'
            "        shop.open_home()\n"
            '        raise AssertionError("sensitive page failure")\n',
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(failed=2)
    data: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
    files_dir = Path(data["files_dir"])
    cases_by_id = {c["case"]: c for c in data["cases"]}

    ui1_steps = cases_by_id["UI-1"]["steps"]
    assert ui1_steps[0]["status"] == "passed"
    assert ui1_steps[0]["screenshots"] == []
    assert ui1_steps[1]["status"] == "failed"
    assert ui1_steps[1]["screenshots"] == [
        "artifacts/UI-1_s2_admin.png",
        "artifacts/UI-1_s2_shop.png",
    ]
    for rel in ui1_steps[1]["screenshots"]:
        shot_path = files_dir / rel
        assert shot_path.is_file()
        assert shot_path.read_bytes().startswith(_PNG_MAGIC)

    ui2_steps = cases_by_id["UI-2"]["steps"]
    assert ui2_steps[0]["status"] == "failed"
    assert ui2_steps[0]["screenshots"] == []
    assert not list((files_dir / "artifacts").glob("UI-2*"))


@pytest.mark.browser
def test_screenshots_on_failure_false_skips_all_screenshots(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    log_path = tmp_path / "shots_off.json"
    with run_local_server() as server:
        _make_project(pytester, base_url=server.base_url, screenshots_on_failure=False)
        pytester.makeconftest(_hook_conftest(log_path))
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_shots_off.py",
            "import pytest\n"
            "from sta_fw import step\n\n"
            '@pytest.mark.case_id("UI-3")\n'
            "def test_no_screenshot_when_disabled(shop):\n"
            '    with step("Fail with screenshots off"):\n'
            "        shop.open_home()\n"
            '        raise AssertionError("boom")\n',
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(failed=1)
    data: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
    files_dir = Path(data["files_dir"])
    assert data["cases"][0]["steps"][0]["screenshots"] == []
    assert not (files_dir / "artifacts").exists()


def test_case_outcomes_for_xfail_strict_xpass_setup_skip_teardown_and_step_outcomes(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    log_path = tmp_path / "outcomes.json"
    _make_project(pytester)
    extra_fixtures = (
        "\n@pytest.fixture\n"
        "def skip_in_setup():\n"
        '    pytest.skip("setup not ready")\n\n'
        "@pytest.fixture\n"
        "def fail_in_teardown():\n"
        "    yield\n"
        '    raise RuntimeError("teardown exploded")\n'
    )
    pytester.makeconftest(_hook_conftest(log_path) + extra_fixtures)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_outcomes.py",
        "import pytest\n"
        "from sta_fw import step\n\n"
        '@pytest.mark.case_id("OUT-1")\n'
        '@pytest.mark.xfail(reason="known defect")\n'
        "def test_xfail_that_fails():\n"
        '    raise AssertionError("expected failure")\n\n'
        '@pytest.mark.case_id("OUT-2")\n'
        '@pytest.mark.xfail(reason="must fail", strict=True)\n'
        "def test_strict_xfail_that_passes():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("OUT-3")\n'
        "def test_skip_in_setup(skip_in_setup):\n"
        "    assert skip_in_setup\n\n"
        '@pytest.mark.case_id("OUT-4")\n'
        "def test_failing_body_and_failing_teardown(fail_in_teardown):\n"
        "    del fail_in_teardown\n"
        '    raise AssertionError("body exploded")\n\n'
        '@pytest.mark.case_id("OUT-5")\n'
        "def test_pytest_fail_in_step():\n"
        '    with step("Fail explicitly"):\n'
        '        pytest.fail("explicit fail")\n\n'
        '@pytest.mark.case_id("OUT-6")\n'
        "def test_pytest_skip_in_step():\n"
        '    with step("Skip explicitly"):\n'
        '        pytest.skip("explicit skip")\n\n'
        '@pytest.mark.case_id("OUT-7")\n'
        "def test_pytest_xfail_in_step():\n"
        '    with step("Xfail explicitly"):\n'
        '        pytest.xfail("explicit xfail")\n',
    )

    result = pytester.runpytest_subprocess()

    result.assert_outcomes(failed=3, errors=1, skipped=2, xfailed=2)
    data: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
    cases_by_id = {c["case"]: c for c in data["cases"]}

    assert cases_by_id["OUT-1"]["status"] == "skipped"
    assert cases_by_id["OUT-1"]["failures"] == []

    assert cases_by_id["OUT-2"]["status"] == "failed"
    assert [f["phase"] for f in cases_by_id["OUT-2"]["failures"]] == ["case"]

    assert cases_by_id["OUT-3"]["status"] == "skipped"
    assert cases_by_id["OUT-3"]["failures"] == []

    assert cases_by_id["OUT-4"]["status"] == "error"
    assert [f["phase"] for f in cases_by_id["OUT-4"]["failures"]] == ["case", "teardown"]
    assert "body exploded" in cases_by_id["OUT-4"]["failures"][0]["message"]
    assert "teardown exploded" in cases_by_id["OUT-4"]["failures"][1]["message"]

    assert cases_by_id["OUT-5"]["status"] == "failed"
    assert cases_by_id["OUT-5"]["steps"][0]["status"] == "failed"

    assert cases_by_id["OUT-6"]["status"] == "skipped"
    assert cases_by_id["OUT-6"]["steps"][0]["status"] == "skipped"
    assert cases_by_id["OUT-6"]["failures"] == []

    assert cases_by_id["OUT-7"]["status"] == "skipped"
    assert cases_by_id["OUT-7"]["steps"][0]["status"] == "skipped"
    assert cases_by_id["OUT-7"]["failures"] == []


def test_item_hooks_are_scoped_to_sibling_workflow_conftests(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    alpha_log = tmp_path / "alpha.json"
    beta_log = tmp_path / "beta.json"
    _make_project(pytester)
    _write_file(pytester.path, "workflows/sales/alpha/conftest.py", _hook_conftest(alpha_log))
    _write_file(pytester.path, "workflows/sales/beta/conftest.py", _hook_conftest(beta_log))
    _write_file(
        pytester.path,
        "workflows/sales/alpha/test_alpha.py",
        "import pytest\n"
        "from sta_fw import step\n\n"
        '@pytest.mark.case_id("ALP-1")\n'
        "def test_alpha_case():\n"
        '    with step("Alpha step"):\n'
        "        assert True\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/beta/test_beta.py",
        "import pytest\n"
        "from sta_fw import step\n\n"
        '@pytest.mark.case_id("BET-1")\n'
        "def test_beta_case():\n"
        '    with step("Beta step"):\n'
        "        assert True\n",
    )

    result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=2)
    alpha_data: dict[str, Any] = json.loads(alpha_log.read_text(encoding="utf-8"))
    beta_data: dict[str, Any] = json.loads(beta_log.read_text(encoding="utf-8"))

    assert [c["case"] for c in alpha_data["cases"]] == ["ALP-1"]
    assert [(e["hook"], e["case"]) for e in alpha_data["events"]] == [
        ("started", "ALP-1"),
        ("finished", "ALP-1"),
    ]
    assert [c["case"] for c in beta_data["cases"]] == ["BET-1"]
    assert [(e["hook"], e["case"]) for e in beta_data["events"]] == [
        ("started", "BET-1"),
        ("finished", "BET-1"),
    ]


@pytest.mark.browser
def test_browser_screenshots_capture_opened_popup_tab(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    log_path = tmp_path / "popup_shots.json"
    with run_local_server() as server:
        _make_project(
            pytester,
            base_url=server.base_url,
            screenshots_on_failure=True,
            timeout_ms=2000,
        )
        pytester.makeconftest(_hook_conftest(log_path))
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_popup.py",
            "import pytest\n"
            "from sta_fw import step\n\n"
            '@pytest.mark.case_id("POP-1")\n'
            "def test_popup_tab_is_captured_on_failure(shop):\n"
            '    with step("Open popup and fail"):\n'
            "        shop.open_home()\n"
            "        shop.page.evaluate(\n"
            '            "() => { const a = document.createElement(`a`); "\n'
            '            "a.href = `/admin`; a.target = `_blank`; "\n'
            '            "a.textContent = `Open tab`; document.body.appendChild(a); }"\n'
            "        )\n"
            "        with shop.page.expect_popup() as popup_info:\n"
            '            shop.page.get_by_role("link", name="Open tab").click()\n'
            '        popup_info.value.wait_for_load_state("domcontentloaded")\n'
            '        raise AssertionError("popup failure")\n',
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(failed=1)
    data: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
    files_dir = Path(data["files_dir"])
    shots = data["cases"][0]["steps"][0]["screenshots"]
    assert shots == [
        "artifacts/POP-1_s1_shop-p1.png",
        "artifacts/POP-1_s1_shop-p2.png",
    ]
    for rel in shots:
        shot_path = files_dir / rel
        assert shot_path.is_file()
        assert shot_path.read_bytes().startswith(_PNG_MAGIC)

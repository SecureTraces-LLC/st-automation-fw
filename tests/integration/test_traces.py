from __future__ import annotations

import hashlib
import json
import os
import zipfile
from pathlib import Path
from typing import Any

import pytest

from sta_fw.database import connect_database, database_path
from sta_fw.runs import run_files_dir
from tests.local_server import run_local_server

pytestmark = [pytest.mark.integration, pytest.mark.browser]


def _write_file(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _trace_conftest(log_path: Path, extra: str = "") -> str:
    body = (
        "import json\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "from sta_fw.runs import RUN_KEY\n\n"
        "CASES = []\n\n"
        "def _case_key(item):\n"
        '    mark = item.get_closest_marker("case_id")\n'
        "    cid = mark.args[0] if mark and mark.args else item.name\n"
        '    callspec = getattr(item, "callspec", None)\n'
        '    var = callspec.id if callspec is not None else ""\n'
        '    return f"{cid}[{var}]" if var else cid\n\n'
        '@pytest.hookimpl(specname="sta_fw_case_finished")\n'
        "def pytest_sta_fw_case_finished(item, record):\n"
        "    CASES.append({\n"
        '        "case": _case_key(item),\n'
        '        "status": record.status,\n'
        '        "traces": list(record.traces),\n'
        '        "failures": [f.phase for f in record.failures],\n'
        "    })\n\n"
        "def pytest_sessionfinish(session):\n"
        "    run_ctx = session.config.stash.get(RUN_KEY, None)\n"
        "    payload = {\n"
        '        "files_dir": None if run_ctx is None else run_ctx.files_dir.as_posix(),\n'
        '        "cases": CASES,\n'
        "    }\n"
        f"    Path({str(log_path)!r}).write_text(\n"
        '        json.dumps(payload), encoding="utf-8"\n'
        "    )\n"
    )
    return body + extra


def _make_trace_project(
    pytester: pytest.Pytester,
    *,
    base_url: str,
    traces_mode: str,
) -> Path:
    pytester.makeini("[pytest]\n")
    # The work folder comes from STA_FW_WORK_FOLDER, set for every test in tests/conftest.py.
    work = Path(os.environ["STA_FW_WORK_FOLDER"])
    _write_file(
        pytester.path,
        "automation.yaml",
        f"name: Traces Demo\ndefault_environment: qa\ntraces: {traces_mode}\n",
    )
    _write_file(
        pytester.path,
        "environments/qa.yaml",
        "production: false\n"
        "apps:\n"
        "  shop:\n"
        f"    ui_url: {base_url}\n"
        f"    api_url: {base_url}\n"
        "    timeout_ms: 2000\n"
        "  admin:\n"
        f"    ui_url: {base_url}\n"
        "    timeout_ms: 2000\n",
    )
    _write_file(
        pytester.path,
        "apps/shop/actions.py",
        "from sta_fw import App\n\n"
        "class Shop(App):\n"
        "    def open_home(self) -> None:\n"
        '        """Open shop home page."""\n'
        '        self.page.goto("/")\n\n'
        "    def health(self) -> str:\n"
        '        """Check shop API health."""\n'
        '        return str(self.api.get("/api/health").json()["status"])\n',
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
    return work


def test_traces_failed_keeps_only_failed_ui_cases_and_not_passed_or_api_only(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    log_path = tmp_path / "traces_failed.json"
    with run_local_server() as server:
        _make_trace_project(pytester, base_url=server.base_url, traces_mode="failed")
        pytester.makeconftest(
            _trace_conftest(
                log_path,
                extra=(
                    "\n@pytest.fixture\n"
                    "def failing_ui_setup(shop):\n"
                    "    shop.open_home()\n"
                    '    raise RuntimeError("setup boom after opening page")\n'
                ),
            )
        )
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_traces_failed.py",
            "import pytest\n\n"
            '@pytest.mark.case_id("TRC-1")\n'
            "def test_passed_ui_has_no_trace(shop):\n"
            "    shop.open_home()\n\n"
            '@pytest.mark.case_id("TRC-2")\n'
            "def test_failed_ui_saves_trace_for_each_opened_app(shop, admin):\n"
            "    shop.open_home()\n"
            "    admin.open_console()\n"
            '    raise AssertionError("call failure")\n\n'
            '@pytest.mark.case_id("TRC-3")\n'
            "def test_setup_failure_saves_trace(failing_ui_setup):\n"
            "    assert failing_ui_setup\n\n"
            '@pytest.mark.case_id("TRC-4")\n'
            "def test_failed_api_only_has_no_trace(shop):\n"
            '    assert shop.health() == "ok"\n'
            '    raise AssertionError("api failure")\n',
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=1, failed=2, errors=1)
    data: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
    files_dir = Path(data["files_dir"])
    cases_by_id = {c["case"]: c for c in data["cases"]}

    assert cases_by_id["TRC-1"]["traces"] == []
    assert cases_by_id["TRC-2"]["traces"] == [
        "traces/TRC-2_admin.zip",
        "traces/TRC-2_shop.zip",
    ]
    assert cases_by_id["TRC-3"]["traces"] == ["traces/TRC-3_shop.zip"]
    assert cases_by_id["TRC-4"]["traces"] == []

    saved_files = sorted(p.name for p in (files_dir / "traces").glob("*.zip"))
    assert saved_files == ["TRC-2_admin.zip", "TRC-2_shop.zip", "TRC-3_shop.zip"]
    for name in saved_files:
        assert zipfile.is_zipfile(files_dir / "traces" / name)
    assert list(pytester.path.rglob("*.zip")) == []


def test_traces_all_keeps_passed_and_failed_ui_cases_but_not_api_only(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    log_path = tmp_path / "traces_all.json"
    with run_local_server() as server:
        _make_trace_project(pytester, base_url=server.base_url, traces_mode="all")
        pytester.makeconftest(_trace_conftest(log_path))
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_traces_all.py",
            "import pytest\n\n"
            '@pytest.mark.case_id("ALL-1")\n'
            '@pytest.mark.parametrize("payment", ["card"])\n'
            "def test_passed_ui_variant_saves_trace(shop, payment):\n"
            "    del payment\n"
            "    shop.open_home()\n\n"
            '@pytest.mark.case_id("ALL-2")\n'
            "def test_failed_ui_saves_trace(shop):\n"
            "    shop.open_home()\n"
            '    raise AssertionError("failed ui")\n\n'
            '@pytest.mark.case_id("ALL-3")\n'
            "def test_passed_api_only_has_no_trace(shop):\n"
            '    assert shop.health() == "ok"\n',
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(passed=2, failed=1)
    data: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
    files_dir = Path(data["files_dir"])
    cases_by_id = {c["case"]: c for c in data["cases"]}

    card_hash = hashlib.sha256(b"card").hexdigest()[:8]
    expected_variant_trace = f"ALL-1_card_{card_hash}_shop.zip"
    assert cases_by_id["ALL-1[card]"]["traces"] == [f"traces/{expected_variant_trace}"]
    assert cases_by_id["ALL-2"]["traces"] == ["traces/ALL-2_shop.zip"]
    assert cases_by_id["ALL-3"]["traces"] == []

    saved_files = sorted(p.name for p in (files_dir / "traces").glob("*.zip"))
    assert saved_files == [expected_variant_trace, "ALL-2_shop.zip"]
    for name in saved_files:
        assert zipfile.is_zipfile(files_dir / "traces" / name)
    assert list(pytester.path.rglob("*.zip")) == []


def test_recorded_run_stores_the_trace_and_screenshot_paths_it_saved(
    pytester: pytest.Pytester,
) -> None:
    with run_local_server() as server:
        work = _make_trace_project(pytester, base_url=server.base_url, traces_mode="failed")
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_recorded.py",
            "import pytest\n"
            "from sta_fw import step\n\n"
            '@pytest.mark.case_id("REC-1")\n'
            "def test_failed_step_with_page(shop):\n"
            '    with step("Open home and fail"):\n'
            "        shop.open_home()\n"
            '        raise AssertionError("checkout broken")\n',
        )

        result = pytester.runpytest_subprocess("--record")

    result.assert_outcomes(failed=1)
    conn = connect_database(database_path(work))
    try:
        run_id = str(conn.execute("SELECT run_id FROM runs").fetchone()["run_id"])
        traces = [
            str(row["path"])
            for row in conn.execute(
                "SELECT path FROM result_traces WHERE run_id = ? AND case_id = 'REC-1' "
                "ORDER BY trace_order",
                (run_id,),
            ).fetchall()
        ]
        step_row = conn.execute(
            "SELECT status, screenshots FROM steps WHERE run_id = ? AND case_id = 'REC-1'",
            (run_id,),
        ).fetchone()
    finally:
        conn.close()

    files_dir = run_files_dir(work, run_id)
    assert traces == ["traces/REC-1_shop.zip"]
    assert zipfile.is_zipfile(files_dir / traces[0])
    assert step_row["status"] == "failed"
    screenshots = json.loads(step_row["screenshots"])
    assert screenshots == ["artifacts/REC-1_s1_shop.png"]
    assert (files_dir / screenshots[0]).read_bytes().startswith(b"\x89PNG")


def test_traces_failed_drops_xfail_trace_and_keeps_strict_xpass_trace(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    log_path = tmp_path / "traces_xfail.json"
    with run_local_server() as server:
        _make_trace_project(pytester, base_url=server.base_url, traces_mode="failed")
        pytester.makeconftest(_trace_conftest(log_path))
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_traces_xfail.py",
            "import pytest\n\n"
            '@pytest.mark.case_id("XFL-1")\n'
            '@pytest.mark.xfail(reason="expected ui failure")\n'
            "def test_xfail_ui_does_not_keep_trace(shop):\n"
            "    shop.open_home()\n"
            '    raise AssertionError("expected")\n\n'
            '@pytest.mark.case_id("XFL-2")\n'
            '@pytest.mark.xfail(reason="must fail", strict=True)\n'
            "def test_strict_xpass_ui_keeps_trace(shop):\n"
            "    shop.open_home()\n",
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(xfailed=1, failed=1)
    data: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
    files_dir = Path(data["files_dir"])
    cases_by_id = {c["case"]: c for c in data["cases"]}

    assert cases_by_id["XFL-1"]["status"] == "skipped"
    assert cases_by_id["XFL-1"]["failures"] == []
    assert cases_by_id["XFL-1"]["traces"] == []

    assert cases_by_id["XFL-2"]["status"] == "failed"
    assert cases_by_id["XFL-2"]["failures"] == ["case"]
    assert cases_by_id["XFL-2"]["traces"] == ["traces/XFL-2_shop.zip"]

    saved_files = sorted(p.name for p in (files_dir / "traces").glob("*.zip"))
    assert saved_files == ["XFL-2_shop.zip"]
    assert zipfile.is_zipfile(files_dir / "traces" / "XFL-2_shop.zip")


def test_symlinked_traces_folder_is_refused_without_hiding_case_failure(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    outside = tmp_path / "outside_traces"
    outside.mkdir()
    probe = tmp_path / "symlink_probe"
    try:
        probe.symlink_to(outside, target_is_directory=True)
    except OSError, NotImplementedError:
        pytest.skip("symlinks are not supported in this environment")
    probe.unlink()

    log_path = tmp_path / "traces_symlink.json"
    with run_local_server() as server:
        _make_trace_project(pytester, base_url=server.base_url, traces_mode="failed")
        extra = (
            "\n@pytest.fixture\n"
            "def link_traces_outside(request):\n"
            "    run_ctx = request.config.stash[RUN_KEY]\n"
            "    run_ctx.files_dir.mkdir(parents=True, exist_ok=True)\n"
            "    (run_ctx.files_dir / 'traces').symlink_to(\n"
            f"        Path({str(outside)!r}), target_is_directory=True\n"
            "    )\n"
        )
        pytester.makeconftest(_trace_conftest(log_path, extra=extra))
        _write_file(
            pytester.path,
            "workflows/sales/storefront/test_traces_symlink.py",
            "import pytest\n\n"
            '@pytest.mark.case_id("SYM-1")\n'
            "def test_refused_trace_preserves_case_failure(link_traces_outside, shop):\n"
            "    del link_traces_outside\n"
            "    shop.open_home()\n"
            '    raise AssertionError("real ui failure")\n',
        )

        result = pytester.runpytest_subprocess()

    result.assert_outcomes(failed=1)
    data: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
    cases_by_id = {c["case"]: c for c in data["cases"]}

    assert cases_by_id["SYM-1"]["status"] == "failed"
    assert cases_by_id["SYM-1"]["failures"] == ["case"]
    assert cases_by_id["SYM-1"]["traces"] == []
    assert list(outside.iterdir()) == []

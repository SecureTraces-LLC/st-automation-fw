from __future__ import annotations

from pathlib import Path

import pytest

from sta_fw.database import connect_database, database_path

pytestmark = pytest.mark.integration

_AUTOMATION_YAML = "name: Demo\ndefault_environment: qa\ncase_timeout: 1s\n"
# These cases loop forever unless the time limit ends them: past this, a regression fails the
# test instead of hanging the suite.
_DEADLINE_S = 120


def _write_file(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _make_project(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    automation_yaml: str = _AUTOMATION_YAML,
) -> Path:
    work = tmp_path / "work"
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(tmp_path / "output"))
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(work))

    # Faker's plugin builds its session Faker in the first case's setup, which can take longer
    # than these cases' 1 s limit on Windows; the tests are about the case body.
    pytester.makeini("[pytest]\naddopts = -p no:faker\n")
    (pytester.path / "automation.yaml").write_text(automation_yaml, encoding="utf-8")
    _write_file(pytester.path, "environments/qa.yaml", "production: false\napps: {}\n")
    return work


def _write_serial_loop_scenario(pytester: pytest.Pytester) -> None:
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_timeout.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("TIM-1")\n'
        '@pytest.mark.serial("checkout", order=1)\n'
        "def test_infinite_loop():\n"
        "    counter = 0\n"
        "    while True:\n"
        "        counter += 1\n\n"
        '@pytest.mark.case_id("TIM-2")\n'
        '@pytest.mark.serial("checkout", order=2)\n'
        "def test_next_case_in_serial_key():\n"
        "    assert True\n",
    )


def test_case_timeout_fails_looping_case_and_runs_next_in_serial_key(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_serial_loop_scenario(pytester)

    result = pytester.runpytest_subprocess("--record", timeout=_DEADLINE_S)

    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.assert_outcomes(passed=1, failed=1)
    assert "Case timed out after 1s" in result.stdout.str()

    conn = connect_database(database_path(work))
    try:
        query = "SELECT case_id, status, failure_phase, failure_message FROM results"
        rows = {str(r["case_id"]): r for r in conn.execute(query).fetchall()}
        assert rows["TIM-1"]["status"] == "failed"
        assert rows["TIM-1"]["failure_phase"] == "case"
        assert "Case timed out after 1s" in str(rows["TIM-1"]["failure_message"])
        assert rows["TIM-2"]["status"] == "passed"
    finally:
        conn.close()


def test_case_timeout_is_not_swallowed_by_a_broad_exception_handler(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_swallow.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("TIM-5")\n'
        "def test_retries_everything():\n"
        "    while True:\n"
        "        try:\n"
        "            sum(range(1000))\n"
        "        except Exception:\n"
        "            pass\n",
    )

    result = pytester.runpytest_subprocess(timeout=_DEADLINE_S)

    result.assert_outcomes(failed=1)
    assert "Case timed out after 1s" in result.stdout.str()


def test_case_timeout_under_xdist_runs_next_case_and_records_failure(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_serial_loop_scenario(pytester)

    result = pytester.runpytest_subprocess("-n", "2", "--record", timeout=_DEADLINE_S)

    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.assert_outcomes(passed=1, failed=1)
    assert "Case timed out after 1s" in result.stdout.str()

    conn = connect_database(database_path(work))
    try:
        query = "SELECT case_id, status, failure_phase, failure_message FROM results"
        rows = {str(r["case_id"]): r for r in conn.execute(query).fetchall()}
        assert rows["TIM-1"]["status"] == "failed"
        assert rows["TIM-1"]["failure_phase"] == "case"
        assert "Case timed out after 1s" in str(rows["TIM-1"]["failure_message"])
        assert rows["TIM-2"]["status"] == "passed"
    finally:
        conn.close()


def test_case_timeout_in_setup_fixture_ends_as_error(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_setup_timeout.py",
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def looping_setup():\n"
        "    counter = 0\n"
        "    while True:\n"
        "        counter += 1\n\n"
        '@pytest.mark.case_id("TIM-3")\n'
        "def test_stuck_in_setup(looping_setup):\n"
        "    assert looping_setup is not None\n",
    )

    result = pytester.runpytest_subprocess("--record", timeout=_DEADLINE_S)

    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.assert_outcomes(errors=1)
    assert "Case timed out after 1s" in result.stdout.str()

    conn = connect_database(database_path(work))
    try:
        row = conn.execute(
            "SELECT status, failure_phase, failure_message FROM results WHERE case_id = 'TIM-3'"
        ).fetchone()
        assert row is not None
        assert row["status"] == "error"
        assert row["failure_phase"] == "setup"
        assert "Case timed out after 1s" in str(row["failure_message"])
    finally:
        conn.close()


def test_case_timeout_in_a_session_fixture_is_its_outcome_for_every_case_using_it(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_session_timeout.py",
        "import pytest\n\n"
        '@pytest.fixture(scope="session")\n'
        "def slow_login():\n"
        "    while True:\n"
        "        pass\n\n"
        '@pytest.mark.case_id("TIM-8")\n'
        "def test_first(slow_login):\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("TIM-9")\n'
        "def test_second(slow_login):\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("TIM-10")\n'
        "def test_without_the_fixture():\n"
        "    assert True\n",
    )

    result = pytester.runpytest_subprocess("--record", timeout=_DEADLINE_S)

    result.assert_outcomes(passed=1, errors=2)
    assert "AssertionError" not in result.stdout.str()
    conn = connect_database(database_path(work))
    try:
        query = "SELECT case_id, status, failure_phase, failure_message FROM results"
        rows = {str(r["case_id"]): r for r in conn.execute(query).fetchall()}
    finally:
        conn.close()
    for case_id in ("TIM-8", "TIM-9"):
        assert rows[case_id]["status"] == "error"
        assert rows[case_id]["failure_phase"] == "setup"
        assert "Case timed out after 1s" in str(rows[case_id]["failure_message"])
    assert rows["TIM-10"]["status"] == "passed"


def test_slow_report_hook_past_the_limit_is_no_internal_error_and_later_cases_run(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "conftest.py",
        "import time\n\n"
        "def pytest_runtest_logreport(report):\n"
        "    if report.when == 'call' and report.nodeid.endswith('test_first'):\n"
        "        end = time.monotonic() + 1.5\n"
        "        while time.monotonic() < end:\n"
        "            pass\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_reports.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("TIM-6")\n'
        "def test_first():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("TIM-7")\n'
        "def test_second():\n"
        "    assert True\n",
    )

    result = pytester.runpytest_subprocess(timeout=_DEADLINE_S)
    combined = result.stdout.str() + result.stderr.str()

    assert "INTERNALERROR" not in combined
    assert result.ret == pytest.ExitCode.OK, combined
    result.assert_outcomes(passed=2)


def test_timeout_marker_shorter_than_the_project_limit_stops_the_case_earlier(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_project(
        pytester,
        tmp_path,
        monkeypatch,
        automation_yaml="name: Demo\ndefault_environment: qa\ncase_timeout: 10m\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_own_limit.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("TIM-8")\n'
        "@pytest.mark.timeout(1)\n"
        "def test_loops():\n"
        "    while True:\n"
        "        pass\n\n"
        '@pytest.mark.case_id("TIM-9")\n'
        "def test_next():\n"
        "    assert True\n",
    )

    result = pytester.runpytest_subprocess(timeout=_DEADLINE_S)

    result.assert_outcomes(passed=1, failed=1)
    assert "Case timed out after 1s" in result.stdout.str()
    assert "Case timed out after 10m" not in result.stdout.str()


def test_timeout_marker_longer_than_the_project_limit_lets_the_case_finish(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_long_case.py",
        "import time\n"
        "import pytest\n\n"
        "def _busy(seconds):\n"
        "    end = time.monotonic() + seconds\n"
        "    while time.monotonic() < end:\n"
        "        pass\n\n"
        '@pytest.mark.case_id("TIM-10")\n'
        "@pytest.mark.timeout(30)\n"
        "def test_takes_longer_than_project_limit():\n"
        "    _busy(1.5)\n\n"
        '@pytest.mark.case_id("TIM-11")\n'
        "def test_same_work_without_marker():\n"
        "    _busy(1.5)\n",
    )

    result = pytester.runpytest_subprocess("-v", timeout=_DEADLINE_S)

    result.assert_outcomes(passed=1, failed=1)
    stdout = result.stdout.str()
    assert "::test_takes_longer_than_project_limit PASSED" in stdout
    assert "::test_same_work_without_marker FAILED" in stdout
    assert "Case timed out after 1s" in stdout
    assert "Case timed out after 30s" not in stdout

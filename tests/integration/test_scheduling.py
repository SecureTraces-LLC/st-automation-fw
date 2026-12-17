from __future__ import annotations

from itertools import pairwise
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

_AUTOMATION_YAML = "name: Demo\ndefault_environment: qa\n"


def _write_file(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _make_project(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    work = tmp_path / "work"
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(tmp_path / "output"))
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(work))

    pytester.makeini("[pytest]\n")
    (pytester.path / "automation.yaml").write_text(_AUTOMATION_YAML, encoding="utf-8")
    _write_file(pytester.path, "environments/qa.yaml", "production: false\napps: {}\n")
    return work


def test_serial_keys_do_not_overlap_and_non_serial_overlaps_serial_under_xdist(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_project(pytester, tmp_path, monkeypatch)
    # One file per case: appends from several worker processes can overwrite each other on Windows.
    timings = tmp_path / "timings"
    timings.mkdir()
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_parallel_schedule.py",
        "import threading\n"
        "import time\n"
        "from pathlib import Path\n"
        "import pytest\n\n"
        f"_TIMINGS = Path({str(timings)!r})\n\n"
        "def _record(group: str, case_id: str, hold_s: float) -> None:\n"
        "    start = time.monotonic()\n"
        "    threading.Event().wait(hold_s)\n"
        "    end = time.monotonic()\n"
        "    (_TIMINGS / case_id).write_text(\n"
        '        f"{group} {case_id} {start:.6f} {end:.6f}", encoding="utf-8"\n'
        "    )\n\n"
        '@pytest.mark.case_id("ALP-1")\n'
        '@pytest.mark.serial("alpha", order=1)\n'
        "def test_alpha_1():\n"
        '    _record("alpha", "ALP-1", 0.25)\n\n'
        '@pytest.mark.case_id("ALP-2")\n'
        '@pytest.mark.serial("alpha", order=2)\n'
        "def test_alpha_2():\n"
        '    _record("alpha", "ALP-2", 0.25)\n\n'
        '@pytest.mark.case_id("ALP-3")\n'
        '@pytest.mark.serial("alpha", order=3)\n'
        "def test_alpha_3():\n"
        '    _record("alpha", "ALP-3", 0.25)\n\n'
        '@pytest.mark.case_id("BET-1")\n'
        '@pytest.mark.serial("beta", order=1)\n'
        "def test_beta_1():\n"
        '    _record("beta", "BET-1", 0.25)\n\n'
        '@pytest.mark.case_id("BET-2")\n'
        '@pytest.mark.serial("beta", order=2)\n'
        "def test_beta_2():\n"
        '    _record("beta", "BET-2", 0.25)\n\n'
        '@pytest.mark.case_id("BET-3")\n'
        '@pytest.mark.serial("beta", order=3)\n'
        "def test_beta_3():\n"
        '    _record("beta", "BET-3", 0.25)\n\n'
        '@pytest.mark.case_id("PAR-1")\n'
        "def test_par_1():\n"
        '    _record("free", "PAR-1", 0.25)\n\n'
        '@pytest.mark.case_id("PAR-2")\n'
        "def test_par_2():\n"
        '    _record("free", "PAR-2", 0.25)\n\n'
        '@pytest.mark.case_id("PAR-3")\n'
        "def test_par_3():\n"
        '    _record("free", "PAR-3", 0.25)\n\n'
        '@pytest.mark.case_id("PAR-4")\n'
        "def test_par_4():\n"
        '    _record("free", "PAR-4", 0.25)\n',
    )

    result = pytester.runpytest_subprocess("-n", "4")
    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()
    result.assert_outcomes(passed=10)

    by_group: dict[str, list[tuple[str, float, float]]] = {}
    for timing in timings.iterdir():
        group, case_id, raw_start, raw_end = timing.read_text(encoding="utf-8").split()
        by_group.setdefault(group, []).append((case_id, float(raw_start), float(raw_end)))

    for key, expected_ids in (
        ("alpha", ["ALP-1", "ALP-2", "ALP-3"]),
        ("beta", ["BET-1", "BET-2", "BET-3"]),
    ):
        intervals = sorted(by_group[key], key=lambda row: row[1])
        assert [cid for cid, _, _ in intervals] == expected_ids
        for (_, _, prev_end), (_, next_start, _) in pairwise(intervals):
            assert prev_end <= next_start, f"Cases of serial key {key!r} overlapped: {intervals}"

    serial_intervals = by_group["alpha"] + by_group["beta"]
    free_intervals = by_group["free"]
    assert len(free_intervals) == 4
    overlapped = any(
        free_start < serial_end and serial_start < free_end
        for _, free_start, free_end in free_intervals
        for _, serial_start, serial_end in serial_intervals
    )
    assert overlapped, (
        "Expected at least one non-serial case to overlap a serial case; "
        f"serial={serial_intervals}, free={free_intervals}"
    )


def test_serial_key_across_two_files_runs_in_order_with_and_without_xdist(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_project(pytester, tmp_path, monkeypatch)
    order_log = tmp_path / "order.log"
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_a_later_orders.py",
        "from pathlib import Path\n"
        "import pytest\n\n"
        f"_LOG = Path({str(order_log)!r})\n\n"
        '@pytest.mark.case_id("FLW-2")\n'
        '@pytest.mark.serial("flow", order=2)\n'
        "def test_second():\n"
        '    with _LOG.open("a", encoding="utf-8") as fh:\n'
        '        fh.write("FLW-2\\n")\n\n'
        '@pytest.mark.case_id("FLW-4")\n'
        '@pytest.mark.serial("flow", order=4)\n'
        "def test_fourth():\n"
        '    with _LOG.open("a", encoding="utf-8") as fh:\n'
        '        fh.write("FLW-4\\n")\n',
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_b_earlier_orders.py",
        "from pathlib import Path\n"
        "import pytest\n\n"
        f"_LOG = Path({str(order_log)!r})\n\n"
        '@pytest.mark.case_id("FLW-1")\n'
        '@pytest.mark.serial("flow", order=1)\n'
        "def test_first():\n"
        '    with _LOG.open("a", encoding="utf-8") as fh:\n'
        '        fh.write("FLW-1\\n")\n\n'
        '@pytest.mark.case_id("FLW-3")\n'
        '@pytest.mark.serial("flow", order=3)\n'
        "def test_third():\n"
        '    with _LOG.open("a", encoding="utf-8") as fh:\n'
        '        fh.write("FLW-3\\n")\n',
    )

    single = pytester.runpytest_subprocess()
    assert single.ret == pytest.ExitCode.OK, single.stdout.str() + single.stderr.str()
    single.assert_outcomes(passed=4)
    assert order_log.read_text(encoding="utf-8").splitlines() == [
        "FLW-1",
        "FLW-2",
        "FLW-3",
        "FLW-4",
    ]

    order_log.unlink()
    parallel = pytester.runpytest_subprocess("-n", "4")
    assert parallel.ret == pytest.ExitCode.OK, parallel.stdout.str() + parallel.stderr.str()
    parallel.assert_outcomes(passed=4)
    assert order_log.read_text(encoding="utf-8").splitlines() == [
        "FLW-1",
        "FLW-2",
        "FLW-3",
        "FLW-4",
    ]


def test_serial_key_keeps_order_and_one_worker_when_collection_errors_are_continued(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_project(pytester, tmp_path, monkeypatch)
    timing_log = tmp_path / "timings.log"
    record = (
        "import threading\n"
        "import time\n"
        "from pathlib import Path\n"
        "import pytest\n\n"
        f"_LOG = Path({str(timing_log)!r})\n\n"
        "def _record(case_id: str) -> None:\n"
        "    start = time.monotonic()\n"
        "    threading.Event().wait(0.5)\n"
        "    end = time.monotonic()\n"
        '    with _LOG.open("a", encoding="utf-8") as fh:\n'
        '        fh.write(f"{case_id} {start:.6f} {end:.6f}\\n")\n\n'
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_a_later_step.py",
        record + '@pytest.mark.case_id("FLW-2")\n'
        '@pytest.mark.serial("flow", order=2)\n'
        "def test_second_step():\n"
        '    _record("FLW-2")\n',
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_b_first_step.py",
        record + '@pytest.mark.case_id("FLW-1")\n'
        '@pytest.mark.serial("flow", order=1)\n'
        "def test_first_step():\n"
        '    _record("FLW-1")\n',
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_c_broken.py",
        "import pytest\n\ndef test_broken(:\n    pass\n",
    )

    result = pytester.runpytest_subprocess("-n", "2", "--continue-on-collection-errors")
    combined = result.stdout.str() + result.stderr.str()
    assert result.ret == pytest.ExitCode.TESTS_FAILED, combined
    result.assert_outcomes(passed=2, errors=1)

    rows = [line.split() for line in timing_log.read_text(encoding="utf-8").splitlines()]
    intervals = sorted(
        ((cid, float(start), float(end)) for cid, start, end in rows), key=lambda r: r[1]
    )
    assert [cid for cid, _, _ in intervals] == ["FLW-1", "FLW-2"]
    (_, _, first_end), (_, second_start, _) = intervals
    assert first_end <= second_start, f"Cases of serial key 'flow' overlapped: {intervals}"


@pytest.mark.parametrize(
    "dist_mode",
    ["loadfile", "loadscope", "worksteal", "each"],
    ids=["loadfile", "loadscope", "worksteal", "each"],
)
def test_non_loadgroup_xdist_modes_are_refused(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dist_mode: str,
) -> None:
    _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_simple.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_ok():\n    assert True\n',
    )

    result = pytester.runpytest_subprocess("-n", "2", "--dist", dist_mode)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert (
        "sta-fw runs need --dist loadgroup, so the cases of a serial key stay on one worker"
        in result.stderr.str()
    )


def test_explicit_loadgroup_and_n_zero_are_allowed(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_simple.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_ok():\n    assert True\n',
    )

    with_loadgroup = pytester.runpytest_subprocess("-n", "2", "--dist", "loadgroup")
    assert with_loadgroup.ret == pytest.ExitCode.OK, (
        with_loadgroup.stdout.str() + with_loadgroup.stderr.str()
    )
    with_loadgroup.assert_outcomes(passed=1)

    with_n0 = pytester.runpytest_subprocess("-n", "0", "--dist", "loadfile")
    assert with_n0.ret == pytest.ExitCode.OK, with_n0.stdout.str() + with_n0.stderr.str()
    with_n0.assert_outcomes(passed=1)


def test_case_with_own_xdist_group_mark_is_refused(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_bad_group.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        '@pytest.mark.xdist_group(name="manual")\n'
        "def test_manual_group():\n"
        "    assert True\n",
    )

    result = pytester.runpytest_subprocess()

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "test_manual_group" in stderr
    assert "use serial(key) instead of xdist_group" in stderr

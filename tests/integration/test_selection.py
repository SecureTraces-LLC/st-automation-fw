from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from sta_fw.catalogue import read_catalogue_file
from sta_fw.config import load_project
from sta_fw.selection import load_suites, resolve_suite, write_selection

pytestmark = pytest.mark.integration

_AUTOMATION_YAML = (
    "name: Demo\n"
    "default_environment: qa\n"
    "tags:\n"
    "  smoke: Quick check\n"
    "  p1: Priority 1\n"
    "references:\n"
    "  jira: Jira ticket\n"
)


def _write_file(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _make_sample_project(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(tmp_path / "output"))
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(tmp_path / "work"))

    pytester.makeini("[pytest]\n")
    (pytester.path / "automation.yaml").write_text(_AUTOMATION_YAML, encoding="utf-8")
    (pytester.path / "apps" / "shop").mkdir(parents=True, exist_ok=True)
    (pytester.path / "apps" / "shop" / "actions.py").write_text(
        "from sta_fw import App\n\nclass Shop(App):\n    pass\n", encoding="utf-8"
    )
    envs = pytester.path / "environments"
    envs.mkdir(parents=True, exist_ok=True)
    (envs / "qa.yaml").write_text(
        "production: false\napps:\n  shop:\n    ui_url: https://qa.shop.example.com\n",
        encoding="utf-8",
    )

    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        '@pytest.mark.serial("checkout", order=2)\n'
        '@pytest.mark.parametrize("payment", ["card", "wallet"])\n'
        "def test_paid_order(payment):\n"
        "    assert payment in {'card', 'wallet'}\n\n"
        '@pytest.mark.case_id("ORD-3")\n'
        "def test_cancelled_order():\n"
        "    assert True\n",
    )
    _write_file(
        pytester.path,
        "workflows/finance/refunds/test_refunds.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("FIN-1")\n'
        "def test_refund_basic():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        '@pytest.mark.serial("checkout", order=1)\n'
        "def test_first_step():\n"
        "    assert True\n",
    )

    report_file = tmp_path / "hook_report.json"
    pytester.makeconftest(
        "import json\n"
        "from pathlib import Path\n"
        "from sta_fw.plugin import CATALOGUE_KEY\n\n"
        f"_REPORT = Path({json.dumps(str(report_file))})\n"
        "_STATE = {'collected': [], 'deselected': [], 'ran': [], 'catalogue': []}\n\n"
        "def _flush():\n"
        "    _REPORT.write_text(json.dumps(_STATE), encoding='utf-8')\n\n"
        "def pytest_deselected(items):\n"
        "    _STATE['deselected'].extend(item.nodeid for item in items)\n"
        "    _flush()\n\n"
        "def pytest_collection_finish(session):\n"
        "    _STATE['collected'] = [item.nodeid for item in session.items]\n"
        "    entries = session.config.stash.get(CATALOGUE_KEY, [])\n"
        "    _STATE['catalogue'] = [(e.case_id, e.variant_id) for e in entries]\n"
        "    _flush()\n\n"
        "def pytest_runtest_call(item):\n"
        "    _STATE['ran'].append(item.nodeid)\n"
        "    _flush()\n"
    )
    return report_file


def test_selection_runs_only_selected_pairs_in_sorted_order_and_reports_deselected(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report_file = _make_sample_project(pytester, tmp_path, monkeypatch)
    selection_file = tmp_path / "selection.json"
    write_selection(selection_file, [("FIN-1", ""), ("ORD-2", "wallet")])

    result = pytester.runpytest(f"--selection={selection_file}")

    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()
    result.assert_outcomes(passed=2, deselected=3)

    report = json.loads(report_file.read_text(encoding="utf-8"))
    expected_kept = [
        "workflows/sales/orders/test_orders.py::test_paid_order[wallet]",
        "workflows/finance/refunds/test_refunds.py::test_refund_basic",
    ]
    assert report["collected"] == expected_kept
    assert report["ran"] == expected_kept
    assert set(report["deselected"]) == {
        "workflows/finance/refunds/test_refunds.py::test_first_step",
        "workflows/sales/orders/test_orders.py::test_paid_order[card]",
        "workflows/sales/orders/test_orders.py::test_cancelled_order",
    }
    assert report["catalogue"] == [
        ["ORD-1", ""],
        ["ORD-2", "card"],
        ["ORD-2", "wallet"],
        ["FIN-1", ""],
        ["ORD-3", ""],
    ]


def test_selection_still_matches_after_moving_case_file_to_another_workflow(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report_file = _make_sample_project(pytester, tmp_path, monkeypatch)
    selection_file = tmp_path / "selection.json"
    write_selection(selection_file, [("ORD-2", "wallet"), ("FIN-1", "")])

    old_file = pytester.path / "workflows/sales/orders/test_orders.py"
    moved_file = pytester.path / "workflows/warehouse/dispatch/test_moved_orders.py"
    moved_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(old_file), str(moved_file))

    result = pytester.runpytest(f"--selection={selection_file}")

    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()
    result.assert_outcomes(passed=2, deselected=3)

    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert report["ran"] == [
        "workflows/warehouse/dispatch/test_moved_orders.py::test_paid_order[wallet]",
        "workflows/finance/refunds/test_refunds.py::test_refund_basic",
    ]


def test_selection_with_unmatched_pair_refuses_run_naming_pair(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_sample_project(pytester, tmp_path, monkeypatch)
    selection_file = tmp_path / "selection.json"
    write_selection(
        selection_file,
        [("ORD-2", "wallet"), ("ORD-999", ""), ("ORD-2", "crypto")],
    )

    result = pytester.runpytest(f"--selection={selection_file}")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "ORD-999" in stderr
    assert "ORD-2[crypto]" in stderr


def test_selection_with_missing_file_is_usage_error(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_sample_project(pytester, tmp_path, monkeypatch)

    result = pytester.runpytest(f"--selection={tmp_path / 'missing.json'}")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "not found" in result.stderr.str()


def test_selection_applies_with_collect_only_and_keeps_full_catalogue(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report_file = _make_sample_project(pytester, tmp_path, monkeypatch)
    selection_file = tmp_path / "selection.json"
    catalogue_file = tmp_path / "catalogue.json"
    write_selection(selection_file, [("ORD-3", ""), ("ORD-2", "card")])

    result = pytester.runpytest(
        "--collect-only",
        f"--selection={selection_file}",
        f"--sta-fw-catalogue={catalogue_file}",
    )

    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()
    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert report["collected"] == [
        "workflows/sales/orders/test_orders.py::test_paid_order[card]",
        "workflows/sales/orders/test_orders.py::test_cancelled_order",
    ]
    assert len(report["deselected"]) == 3
    assert report["ran"] == []

    full_catalogue = read_catalogue_file(catalogue_file, max_result_bytes=5_000_000)
    assert [(e.case_id, e.variant_id) for e in full_catalogue] == [
        ("ORD-1", ""),
        ("ORD-2", "card"),
        ("ORD-2", "wallet"),
        ("FIN-1", ""),
        ("ORD-3", ""),
    ]


def test_selection_option_without_automation_yaml_is_usage_error(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    pytester.makeini("[pytest]\n")
    pytester.makepyfile("def test_plain():\n    assert True\n")

    result = pytester.runpytest(f"--selection={tmp_path / 'missing.json'}")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "--selection needs a project folder with automation.yaml" in result.stderr.str()


def test_selection_refuses_run_after_collection_error_and_runs_no_test_body(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report_file = _make_sample_project(pytester, tmp_path, monkeypatch)
    executed_marker = tmp_path / "body_executed.txt"
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_side_effect.py",
        "from pathlib import Path\n"
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-9")\n'
        "def test_unselected_body():\n"
        f"    Path({json.dumps(str(executed_marker))}).write_text('ran', encoding='utf-8')\n"
        "    assert True\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_broken.py",
        "def broken(:\n    pass\n",
    )
    selection_file = tmp_path / "selection.json"
    write_selection(selection_file, [("FIN-1", "")])

    result = pytester.runpytest(
        "--continue-on-collection-errors",
        f"--selection={selection_file}",
    )

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "the selection cannot be applied: collection had errors" in result.stderr.str()
    assert not executed_marker.exists()
    if report_file.exists():
        assert json.loads(report_file.read_text(encoding="utf-8"))["ran"] == []


@pytest.mark.parametrize(
    "payload",
    [
        "9" * 5000,
        "[" * 200_000 + "]" * 200_000,
    ],
    ids=["5000-digit-integer", "deeply-nested-brackets"],
)
def test_selection_pathological_json_gives_usage_error(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: str,
) -> None:
    _make_sample_project(pytester, tmp_path, monkeypatch)
    selection_file = tmp_path / "bad.json"
    selection_file.write_text(payload, encoding="utf-8")

    result = pytester.runpytest(f"--selection={selection_file}")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "Selection file is not valid JSON" in result.stderr.str()


def test_unselected_case_breaking_marker_rule_still_fails_collection(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report_file = _make_sample_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_missing_id.py",
        "def test_unselected_no_id():\n    assert True\n",
    )
    selection_file = tmp_path / "selection.json"
    write_selection(selection_file, [("FIN-1", "")])

    result = pytester.runpytest(f"--selection={selection_file}")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "test_unselected_no_id" in stderr
    assert "missing required case_id" in stderr
    if report_file.exists():
        assert json.loads(report_file.read_text(encoding="utf-8"))["ran"] == []


def test_selection_combines_with_k_filter(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report_file = _make_sample_project(pytester, tmp_path, monkeypatch)
    selection_file = tmp_path / "selection.json"
    write_selection(selection_file, [("ORD-2", "wallet"), ("FIN-1", "")])

    result = pytester.runpytest(f"--selection={selection_file}", "-k", "test_refund_basic")

    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()
    result.assert_outcomes(passed=1, deselected=4)
    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert report["ran"] == ["workflows/finance/refunds/test_refunds.py::test_refund_basic"]


def test_suite_yaml_end_to_end_through_selection_runs_expected_node_ids(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report_file = _make_sample_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_3ds.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-4")\n'
        "@pytest.mark.smoke\n"
        '@pytest.mark.ref(jira="PROJ-42")\n'
        "def test_3ds_challenge():\n"
        "    assert True\n",
    )
    _write_file(
        pytester.path,
        "suites/signoff.yaml",
        "name: Client sign-off\n"
        "include:\n"
        "  - sales/orders/3ds\n"
        "  - case: ORD-2\n"
        "  - ref: {jira: PROJ-42}\n"
        "  - finance/refunds\n"
        "exclude:\n"
        "  - case: ORD-1\n",
    )

    catalogue_file = tmp_path / "catalogue.json"
    collect_result = pytester.runpytest("--collect-only", f"--sta-fw-catalogue={catalogue_file}")
    assert collect_result.ret == pytest.ExitCode.OK, (
        collect_result.stdout.str() + collect_result.stderr.str()
    )

    project = load_project(pytester.path)
    suites = load_suites(project)
    catalogue = read_catalogue_file(catalogue_file, max_result_bytes=5_000_000)
    pairs = resolve_suite(suites["signoff"], catalogue)

    selection_file = tmp_path / "signoff_selection.json"
    write_selection(selection_file, pairs)

    run_result = pytester.runpytest(f"--selection={selection_file}")

    assert run_result.ret == pytest.ExitCode.OK, run_result.stdout.str() + run_result.stderr.str()
    run_result.assert_outcomes(passed=4, deselected=2)
    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert report["ran"] == [
        "workflows/sales/orders/test_orders.py::test_paid_order[card]",
        "workflows/sales/orders/test_orders.py::test_paid_order[wallet]",
        "workflows/finance/refunds/test_refunds.py::test_refund_basic",
        "workflows/sales/orders/test_3ds.py::test_3ds_challenge",
    ]


def test_selection_under_xdist_runs_only_selected_pairs(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_sample_project(pytester, tmp_path, monkeypatch)
    ran_dir = tmp_path / "worker_ran"
    pytester.makeconftest(
        "import json\n"
        "from pathlib import Path\n\n"
        "_RAN = []\n\n"
        "def pytest_runtest_call(item):\n"
        "    _RAN.append(item.nodeid)\n\n"
        "def pytest_sessionfinish(session):\n"
        '    workerinput = getattr(session.config, "workerinput", None)\n'
        "    if workerinput is None:\n"
        "        return\n"
        f"    out_dir = Path({json.dumps(str(ran_dir))})\n"
        "    out_dir.mkdir(parents=True, exist_ok=True)\n"
        '    worker = workerinput["workerid"]\n'
        '    (out_dir / f"{worker}.json").write_text(json.dumps(_RAN), encoding="utf-8")\n'
    )
    selection_file = tmp_path / "selection.json"
    write_selection(selection_file, [("FIN-1", ""), ("ORD-2", "wallet")])

    result = pytester.runpytest("-n", "2", f"--selection={selection_file}")

    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()
    result.assert_outcomes(passed=2)
    worker_files = sorted(ran_dir.glob("gw*.json"))
    assert len(worker_files) == 2
    ran_all = [
        nodeid for path in worker_files for nodeid in json.loads(path.read_text(encoding="utf-8"))
    ]
    assert sorted(ran_all) == [
        "workflows/finance/refunds/test_refunds.py::test_refund_basic",
        "workflows/sales/orders/test_orders.py::test_paid_order[wallet]",
    ]


def test_selection_with_space_is_refused_and_equals_form_still_works(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_sample_project(pytester, tmp_path, monkeypatch)
    selection_file = tmp_path / "selection.json"
    write_selection(selection_file, [("FIN-1", "")])

    space_form = pytester.runpytest_subprocess("--selection", str(selection_file))

    assert space_form.ret == pytest.ExitCode.USAGE_ERROR
    assert "Write the selection option as --selection=FILE" in space_form.stderr.str()

    equals_form = pytester.runpytest_subprocess(f"--selection={selection_file}")

    assert equals_form.ret == pytest.ExitCode.OK, (
        equals_form.stdout.str() + equals_form.stderr.str()
    )
    equals_form.assert_outcomes(passed=1, deselected=4)

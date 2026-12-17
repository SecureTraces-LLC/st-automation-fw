from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

# A hung child run fails its test after this long instead of blocking the gate.
_SUBPROCESS_TIMEOUT_SECONDS = 120

_RECORD_RUN_ID = (
    "from pathlib import Path\nimport pytest\nfrom sta_fw.runs import RUN_KEY\n\n{cases}"
)


def _make_project(pytester: pytest.Pytester, out_dir: Path, case_count: int) -> None:
    pytester.makeini("[pytest]\n")
    (pytester.path / "automation.yaml").write_text(
        "name: Demo\ndefault_environment: qa\n", encoding="utf-8"
    )
    (pytester.path / "environments").mkdir()
    (pytester.path / "environments" / "qa.yaml").write_text(
        "production: false\napps: {}\n", encoding="utf-8"
    )
    cases = "".join(
        f'@pytest.mark.case_id("RUN-{i}")\n'
        f"def test_{i}(request):\n"
        f"    run = request.config.stash[RUN_KEY]\n"
        f'    Path({str(out_dir)!r}, "{i}.txt").write_text(\n'
        f'        run.run_id + "\\n" + run.files_dir.as_posix(), encoding="utf-8"\n'
        f"    )\n\n"
        for i in range(1, case_count + 1)
    )
    case_dir = pytester.path / "workflows" / "ops" / "runs"
    case_dir.mkdir(parents=True)
    (case_dir / "test_ids.py").write_text(_RECORD_RUN_ID.format(cases=cases), encoding="utf-8")


def test_every_xdist_worker_shares_one_run_id(pytester: pytest.Pytester, tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    _make_project(pytester, out_dir, case_count=4)

    result = pytester.runpytest_subprocess("-n", "2", timeout=_SUBPROCESS_TIMEOUT_SECONDS)

    result.assert_outcomes(passed=4)
    lines = {path.read_text(encoding="utf-8") for path in out_dir.glob("*.txt")}
    assert len(lines) == 1
    run_id, files_dir = next(iter(lines)).split("\n")
    assert files_dir.endswith(f"/runs/{run_id[:4]}-{run_id[4:6]}/{run_id}")


def test_run_id_option_is_validated(pytester: pytest.Pytester, tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    _make_project(pytester, out_dir, case_count=1)

    bad = pytester.runpytest_subprocess(
        "--run-id", "../escape", timeout=_SUBPROCESS_TIMEOUT_SECONDS
    )
    assert bad.ret == pytest.ExitCode.USAGE_ERROR
    bad.stderr.fnmatch_lines(["*--run-id must look like*"])


def test_work_folder_inside_the_project_is_refused_before_anything_is_written(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    _make_project(pytester, out_dir, case_count=1)
    inside = pytester.path / "work"
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(inside))

    result = pytester.runpytest_subprocess(timeout=_SUBPROCESS_TIMEOUT_SECONDS)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*The work folder cannot be used:*inside the project folder*"])
    assert not inside.exists()
    assert list(out_dir.iterdir()) == []


def test_variant_id_holding_a_secret_value_is_refused(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(pytester, tmp_path, case_count=0)
    (pytester.path / "environments" / "qa.yaml").write_text(
        "production: false\napps:\n  shop:\n    api_url: http://127.0.0.1:9\n"
        "    secrets: [SHOP_TOKEN]\n",
        encoding="utf-8",
    )
    (pytester.path / "apps" / "shop").mkdir(parents=True)
    (pytester.path / "apps" / "shop" / "actions.py").write_text(
        "from sta_fw import App\n\nclass Shop(App):\n    pass\n", encoding="utf-8"
    )
    monkeypatch.setenv("SHOP_TOKEN", "tok-9f8e7d")
    (pytester.path / "workflows" / "ops" / "runs" / "test_ids.py").write_text(
        "import pytest\n\n"
        '@pytest.mark.case_id("RUN-9")\n'
        '@pytest.mark.parametrize("token", ["tok-9f8e7d", "plain"])\n'
        "def test_variant(token):\n"
        "    assert token\n",
        encoding="utf-8",
    )

    result = pytester.runpytest_subprocess(timeout=_SUBPROCESS_TIMEOUT_SECONDS)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*variant id contains a secret value*: RUN-9"])
    assert "tok-9f8e7d" not in result.stderr.str()


def test_secret_variant_id_is_refused_even_when_collection_errors_are_tolerated(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    _make_project(pytester, out_dir, case_count=0)
    monkeypatch.setenv("SHOP_TOKEN", "tok-9f8e7d")
    (pytester.path / "environments" / "qa.yaml").write_text(
        "production: false\napps:\n  shop:\n    api_url: http://127.0.0.1:9\n"
        "    secrets: [SHOP_TOKEN]\n",
        encoding="utf-8",
    )
    (pytester.path / "apps" / "shop").mkdir(parents=True)
    (pytester.path / "apps" / "shop" / "actions.py").write_text(
        "from sta_fw import App\n\nclass Shop(App):\n    pass\n", encoding="utf-8"
    )
    case_dir = pytester.path / "workflows" / "ops" / "runs"
    (case_dir / "test_broken.py").write_text(
        "raise ImportError('broken module')\n", encoding="utf-8"
    )
    (case_dir / "test_ids.py").write_text(
        "from pathlib import Path\nimport pytest\n\n"
        '@pytest.mark.case_id("RUN-9")\n'
        '@pytest.mark.parametrize("token", ["tok-9f8e7d"])\n'
        "def test_variant(token):\n"
        f"    Path({str(out_dir)!r}, 'ran.txt').write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )

    result = pytester.runpytest_subprocess(
        "--continue-on-collection-errors", timeout=_SUBPROCESS_TIMEOUT_SECONDS
    )

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*variant id contains a secret value*: RUN-9"])
    assert not (out_dir / "ran.txt").exists()

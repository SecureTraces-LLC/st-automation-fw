from __future__ import annotations

import os
from pathlib import Path

import pytest

from sta_fw.selection import write_selection

pytestmark = pytest.mark.integration


def _make_project(
    pytester: pytest.Pytester,
    *,
    automation_yaml: str = "name: Demo\ndefault_environment: qa\n",
    dotenv_text: str | None = None,
) -> None:
    pytester.makeini("[pytest]\n")
    (pytester.path / "automation.yaml").write_text(automation_yaml, encoding="utf-8")
    shop_dir = pytester.path / "apps" / "shop"
    shop_dir.mkdir(parents=True, exist_ok=True)
    (shop_dir / "actions.py").write_text(
        "from sta_fw import App\n\nclass Shop(App):\n    pass\n",
        encoding="utf-8",
    )
    envs = pytester.path / "environments"
    envs.mkdir(parents=True, exist_ok=True)
    (envs / "qa.yaml").write_text(
        "production: false\n"
        "apps:\n"
        "  shop:\n"
        "    ui_url: https://qa.shop.example.com\n"
        "    secrets: [SHOP_QA_SECRET]\n",
        encoding="utf-8",
    )
    (envs / "prod.yaml").write_text(
        "production: true\n"
        "apps:\n"
        "  shop:\n"
        "    ui_url: https://shop.example.com\n"
        "    secrets: [SHOP_PROD_SECRET]\n",
        encoding="utf-8",
    )
    if dotenv_text is not None:
        (pytester.path / ".env").write_text(dotenv_text, encoding="utf-8")


def _write_case(pytester: pytest.Pytester, body: str) -> None:
    case_dir = pytester.path / "workflows" / "sales" / "checkout"
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "test_sample.py").write_text(body, encoding="utf-8")


def test_header_shows_default_environment_and_env_flag_switches_it(
    pytester: pytest.Pytester,
) -> None:
    _make_project(pytester)
    _write_case(
        pytester,
        "import pytest\n\n"
        "@pytest.mark.case_id('CHK-1')\n"
        "@pytest.mark.read_only\n"
        "def test_ok():\n"
        "    assert True\n",
    )

    default_run = pytester.runpytest()
    default_run.assert_outcomes(passed=1)
    assert "environment: qa" in default_run.stdout.str()

    prod_run = pytester.runpytest("--env", "prod")
    prod_run.assert_outcomes(passed=1)
    assert "environment: prod" in prod_run.stdout.str()


def test_unknown_env_flag_fails_with_usage_error_listing_environments(
    pytester: pytest.Pytester,
) -> None:
    _make_project(pytester)
    pytester.makepyfile("def test_ok():\n    assert True\n")

    result = pytester.runpytest("--env", "nope")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "nope" in stderr
    assert "prod" in stderr
    assert "qa" in stderr


def test_broken_automation_yaml_fails_with_config_error_message(
    pytester: pytest.Pytester,
) -> None:
    _make_project(pytester, automation_yaml="name: Demo\nparallel_limit: 99\n")
    pytester.makepyfile("def test_ok():\n    assert True\n")

    result = pytester.runpytest()

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "automation.yaml" in stderr
    assert "parallel_limit" in stderr


def test_loads_only_declared_dotenv_secrets_and_cleans_up(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SHOP_QA_SECRET", raising=False)
    monkeypatch.delenv("SHOP_PROD_SECRET", raising=False)
    monkeypatch.delenv("UNDECLARED_SECRET", raising=False)
    _make_project(
        pytester,
        dotenv_text=(
            "SHOP_QA_SECRET=qa-value\nSHOP_PROD_SECRET=prod-value\nUNDECLARED_SECRET=never-loaded\n"
        ),
    )
    _write_case(
        pytester,
        "import os\n"
        "import pytest\n"
        "assert 'SHOP_QA_SECRET' not in os.environ\n"
        "@pytest.mark.case_id('CHK-1')\n"
        "def test_sees_declared_only():\n"
        "    assert os.environ.get('SHOP_QA_SECRET') == 'qa-value'\n"
        "    assert 'SHOP_PROD_SECRET' not in os.environ\n"
        "    assert 'UNDECLARED_SECRET' not in os.environ\n",
    )

    result = pytester.runpytest()

    result.assert_outcomes(passed=1)
    assert "SHOP_QA_SECRET" not in os.environ


def test_collect_only_never_loads_dotenv_secrets(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SHOP_QA_SECRET", raising=False)
    _make_project(pytester, dotenv_text="SHOP_QA_SECRET=qa-value\n")
    pytester.makeconftest(
        "import os\n"
        "def pytest_sessionfinish(session):\n"
        "    assert 'SHOP_QA_SECRET' not in os.environ, 'secret leaked into collect-only'\n"
    )
    _write_case(
        pytester,
        "import os\n"
        "import pytest\n"
        "assert 'SHOP_QA_SECRET' not in os.environ\n"
        "@pytest.mark.case_id('CHK-1')\n"
        "def test_ok():\n"
        "    assert True\n",
    )

    result = pytester.runpytest("--collect-only")

    assert result.ret == pytest.ExitCode.OK
    assert "SHOP_QA_SECRET" not in os.environ


def test_existing_environment_variable_is_not_overridden_or_removed(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHOP_QA_SECRET", "from-process-env")
    _make_project(pytester, dotenv_text="SHOP_QA_SECRET=from-dotenv\n")
    _write_case(
        pytester,
        "import os\n"
        "import pytest\n"
        "@pytest.mark.case_id('CHK-1')\n"
        "def test_keeps_process_env():\n"
        "    assert os.environ.get('SHOP_QA_SECRET') == 'from-process-env'\n",
    )

    result = pytester.runpytest()

    result.assert_outcomes(passed=1)
    assert os.environ.get("SHOP_QA_SECRET") == "from-process-env"


def test_no_automation_yaml_has_no_environment_header_and_no_error(
    pytester: pytest.Pytester,
) -> None:
    pytester.makeini("[pytest]\n")
    pytester.makepyfile("def test_ok():\n    assert True\n")

    result = pytester.runpytest()

    result.assert_outcomes(passed=1)
    assert "environment:" not in result.stdout.str()


def test_unset_variable_in_output_folder_fails_at_start(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("STA_FW_TEST_UNSET_ROOT", raising=False)
    monkeypatch.delenv("STA_FW_OUTPUT_FOLDER")
    _make_project(
        pytester,
        automation_yaml=(
            "name: Demo\ndefault_environment: qa\noutput_folder: ${STA_FW_TEST_UNSET_ROOT}/runs\n"
        ),
    )
    pytester.makepyfile("def test_ok():\n    assert True\n")

    result = pytester.runpytest()

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*STA_FW_TEST_UNSET_ROOT is not set*"])


def test_secrets_arrive_after_collection_hooks_and_before_fixtures(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SHOP_QA_SECRET", raising=False)
    _make_project(pytester, dotenv_text="SHOP_QA_SECRET=qa-value\n")
    pytester.makeconftest(
        "import os\n"
        "import pytest\n"
        "@pytest.hookimpl(trylast=True)\n"
        "def pytest_collection_finish(session):\n"
        "    assert 'SHOP_QA_SECRET' not in os.environ, 'secret visible to a collection hook'\n"
        "@pytest.fixture\n"
        "def shop_secret():\n"
        "    return os.environ.get('SHOP_QA_SECRET')\n"
    )
    _write_case(
        pytester,
        "import pytest\n"
        "@pytest.mark.case_id('CHK-1')\n"
        "def test_fixture_sees_it(shop_secret):\n"
        "    assert shop_secret == 'qa-value'\n",
    )

    result = pytester.runpytest()

    result.assert_outcomes(passed=1)


def test_env_flag_loads_that_environments_secrets(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SHOP_QA_SECRET", raising=False)
    monkeypatch.delenv("SHOP_PROD_SECRET", raising=False)
    _make_project(pytester, dotenv_text="SHOP_QA_SECRET=qa-value\nSHOP_PROD_SECRET=prod-value\n")
    _write_case(
        pytester,
        "import os\n"
        "import pytest\n"
        "@pytest.mark.case_id('CHK-1')\n"
        "@pytest.mark.read_only\n"
        "def test_prod_only():\n"
        "    assert os.environ.get('SHOP_PROD_SECRET') == 'prod-value'\n"
        "    assert 'SHOP_QA_SECRET' not in os.environ\n",
    )

    result = pytester.runpytest("--env", "prod")

    result.assert_outcomes(passed=1)


def test_collect_only_ignores_folder_variables_the_catalogue_does_not_have(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("STA_FW_TEST_UNSET_ROOT", raising=False)
    _make_project(
        pytester,
        automation_yaml=(
            "name: Demo\ndefault_environment: qa\noutput_folder: ${STA_FW_TEST_UNSET_ROOT}/runs\n"
        ),
    )
    _write_case(
        pytester,
        "import pytest\n@pytest.mark.case_id('CHK-1')\ndef test_ok():\n    assert True\n",
    )

    result = pytester.runpytest("--collect-only")

    assert result.ret == pytest.ExitCode.OK


def test_dotenv_that_is_not_utf8_is_a_usage_error(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SHOP_QA_SECRET", raising=False)
    _make_project(pytester)
    (pytester.path / ".env").write_bytes("SHOP_QA_SECRET=qa-value\n".encode("utf-16"))
    pytester.makepyfile("def test_ok():\n    assert True\n")

    result = pytester.runpytest()

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*.env: not UTF-8 text*"])
    assert "qa-value" not in result.stderr.str()


def test_production_allows_all_read_only_cases_even_with_custom_tags(
    pytester: pytest.Pytester,
) -> None:
    _make_project(
        pytester,
        automation_yaml="name: Demo\ndefault_environment: qa\ntags:\n  smoke: Quick check\n",
    )
    _write_case(
        pytester,
        "import pytest\n\n"
        "@pytest.mark.case_id('PRD-1')\n"
        "@pytest.mark.read_only\n"
        "@pytest.mark.no_screenshots\n"
        "def test_safe_one():\n"
        "    assert True\n\n"
        "@pytest.mark.case_id('PRD-2')\n"
        "@pytest.mark.read_only\n"
        "@pytest.mark.smoke\n"
        "def test_safe_two():\n"
        "    assert True\n",
    )

    result = pytester.runpytest("--env", "prod")

    result.assert_outcomes(passed=2)


def test_production_refuses_untagged_case_before_fixtures_or_body_run(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester)
    fixture_marker = tmp_path / "fixture_ran.txt"
    body_marker = tmp_path / "body_ran.txt"
    pytester.makeconftest(
        "from pathlib import Path\n"
        "import pytest\n\n"
        "@pytest.fixture(scope='session', autouse=True)\n"
        "def session_setup():\n"
        f"    Path({str(fixture_marker)!r}).write_text('ran', encoding='utf-8')\n"
    )
    _write_case(
        pytester,
        "from pathlib import Path\n"
        "import pytest\n\n"
        "@pytest.mark.case_id('PRD-1')\n"
        "@pytest.mark.read_only\n"
        "def test_safe():\n"
        f"    Path({str(body_marker)!r}).write_text('safe', encoding='utf-8')\n"
        "    assert True\n\n"
        "@pytest.mark.case_id('PRD-2')\n"
        "def test_mutating():\n"
        f"    Path({str(body_marker)!r}).write_text('mutating', encoding='utf-8')\n"
        "    assert True\n",
    )

    result = pytester.runpytest("--env", "prod")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "PRD-2" in stderr
    assert "PRD-1" not in stderr
    assert not fixture_marker.exists()
    assert not body_marker.exists()


def test_production_passes_when_k_leaves_only_read_only_cases(
    pytester: pytest.Pytester,
) -> None:
    _make_project(pytester)
    _write_case(
        pytester,
        "import pytest\n\n"
        "@pytest.mark.case_id('PRD-1')\n"
        "@pytest.mark.read_only\n"
        "def test_safe():\n"
        "    assert True\n\n"
        "@pytest.mark.case_id('PRD-2')\n"
        "def test_mutating():\n"
        "    assert True\n",
    )

    result = pytester.runpytest("--env", "prod", "-k", "test_safe")

    result.assert_outcomes(passed=1, deselected=1)


def test_production_passes_when_selection_leaves_only_read_only_cases(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester)
    _write_case(
        pytester,
        "import pytest\n\n"
        "@pytest.mark.case_id('PRD-1')\n"
        "@pytest.mark.read_only\n"
        "def test_safe():\n"
        "    assert True\n\n"
        "@pytest.mark.case_id('PRD-2')\n"
        "def test_mutating():\n"
        "    assert True\n",
    )
    selection_file = tmp_path / "selection.json"
    write_selection(selection_file, [("PRD-1", "")])

    result = pytester.runpytest("--env", "prod", f"--selection={selection_file}")

    result.assert_outcomes(passed=1, deselected=1)


def test_production_collect_only_is_not_refused_for_untagged_cases(
    pytester: pytest.Pytester,
) -> None:
    _make_project(pytester)
    _write_case(
        pytester,
        "import pytest\n\n@pytest.mark.case_id('PRD-2')\ndef test_mutating():\n    assert True\n",
    )

    result = pytester.runpytest("--collect-only", "--env", "prod")

    assert result.ret == pytest.ExitCode.OK


def test_production_guard_refuses_untagged_case_under_xdist(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester)
    body_marker = tmp_path / "xdist_body_ran.txt"
    _write_case(
        pytester,
        "from pathlib import Path\n"
        "import pytest\n\n"
        "@pytest.mark.case_id('PRD-1')\n"
        "@pytest.mark.read_only\n"
        "def test_safe():\n"
        f"    Path({str(body_marker)!r}).write_text('safe', encoding='utf-8')\n"
        "    assert True\n\n"
        "@pytest.mark.case_id('PRD-2')\n"
        "def test_mutating():\n"
        f"    Path({str(body_marker)!r}).write_text('mutating', encoding='utf-8')\n"
        "    assert True\n",
    )

    result = pytester.runpytest("-n", "2", "--env", "prod")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "PRD-2" in result.stderr.str()
    assert not body_marker.exists()


def test_dotenv_secrets_under_xdist_absent_in_collection_present_in_cases(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SHOP_QA_SECRET", raising=False)
    monkeypatch.delenv("SHOP_PROD_SECRET", raising=False)
    monkeypatch.delenv("UNDECLARED_SECRET", raising=False)
    _make_project(
        pytester,
        dotenv_text=(
            "SHOP_QA_SECRET=qa-value\nSHOP_PROD_SECRET=prod-value\nUNDECLARED_SECRET=never-loaded\n"
        ),
    )
    pytester.makeconftest(
        "import os\n"
        "import pytest\n\n"
        "@pytest.hookimpl(trylast=True)\n"
        "def pytest_collection_finish(session):\n"
        "    del session\n"
        "    assert 'SHOP_QA_SECRET' not in os.environ\n"
        "    assert 'SHOP_PROD_SECRET' not in os.environ\n"
        "    assert 'UNDECLARED_SECRET' not in os.environ\n"
    )
    case_dir = pytester.path / "workflows" / "sales" / "checkout"
    case_dir.mkdir(parents=True, exist_ok=True)
    for index in (1, 2):
        (case_dir / f"test_worker_{index}.py").write_text(
            "import os\n"
            "import pytest\n\n"
            "assert 'SHOP_QA_SECRET' not in os.environ\n"
            "assert 'SHOP_PROD_SECRET' not in os.environ\n"
            "assert 'UNDECLARED_SECRET' not in os.environ\n\n"
            f"@pytest.mark.case_id('XDS-{index}')\n"
            f"def test_worker_secret_{index}():\n"
            "    assert os.environ.get('SHOP_QA_SECRET') == 'qa-value'\n"
            "    assert 'SHOP_PROD_SECRET' not in os.environ\n"
            "    assert 'UNDECLARED_SECRET' not in os.environ\n",
            encoding="utf-8",
        )

    result = pytester.runpytest("-n", "2")

    result.assert_outcomes(passed=2)
    assert "SHOP_QA_SECRET" not in os.environ

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from sta_fw.waiting import get_defaults

pytestmark = pytest.mark.integration


def _make_project(
    pytester: pytest.Pytester,
    *,
    automation_yaml: str = "name: Demo\ndefault_environment: qa\n",
) -> None:
    pytester.makeini("[pytest]\n")
    (pytester.path / "automation.yaml").write_text(automation_yaml, encoding="utf-8")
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
    (envs / "prod.yaml").write_text(
        "production: false\napps:\n  shop:\n    ui_url: https://shop.example.com\n",
        encoding="utf-8",
    )

    qa_data = pytester.path / "data" / "qa"
    qa_data.mkdir(parents=True, exist_ok=True)
    (qa_data / "customers.yaml").write_text("primary:\n  name: QA Customer\n", encoding="utf-8")

    prod_data = pytester.path / "data" / "prod"
    prod_data.mkdir(parents=True, exist_ok=True)
    (prod_data / "customers.yaml").write_text(
        "primary:\n  name: Prod Customer\n",
        encoding="utf-8",
    )


def _write_case(pytester: pytest.Pytester, name: str, content: str) -> None:
    target = pytester.path / "workflows" / "sales" / "data" / f"test_{name}.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_data_reads_chosen_environment_file(pytester: pytest.Pytester, tmp_path: Path) -> None:
    _make_project(pytester)
    out_file = tmp_path / "customer.txt"
    _write_case(
        pytester,
        "customer",
        "import pytest\n"
        "from pathlib import Path\n"
        "@pytest.mark.case_id('TD-1')\n"
        "def test_customer(data):\n"
        "    customers = data('customers')\n"
        f"    Path({str(out_file)!r}).write_text(customers['primary']['name'], encoding='utf-8')\n",
    )

    qa_result = pytester.runpytest()
    qa_result.assert_outcomes(passed=1)
    assert out_file.read_text(encoding="utf-8") == "QA Customer"

    prod_result = pytester.runpytest("--env", "prod")
    prod_result.assert_outcomes(passed=1)
    assert out_file.read_text(encoding="utf-8") == "Prod Customer"


def test_data_without_project_fails_with_clear_message(pytester: pytest.Pytester) -> None:
    pytester.makeini("[pytest]\n")
    pytester.makepyfile("def test_needs_project(data):\n    data('customers')\n")

    result = pytester.runpytest()

    result.assert_outcomes(failed=1)
    assert "data() needs a project folder with automation.yaml" in result.stdout.str()


def test_fake_assigns_different_seeds_per_case_and_skips_cases_without_fake(
    pytester: pytest.Pytester,
) -> None:
    _make_project(pytester)
    pytester.makeconftest(
        "import json\n"
        "from pathlib import Path\n"
        "_PROPS: dict[str, dict[str, object]] = {}\n"
        "def pytest_runtest_logreport(report):\n"
        "    if report.when == 'call':\n"
        "        name = report.nodeid.split('::')[-1]\n"
        "        _PROPS[name] = dict(report.user_properties)\n"
        "def pytest_sessionfinish(session):\n"
        "    (Path(session.config.rootpath) / 'props.json').write_text(\n"
        "        json.dumps(_PROPS), encoding='utf-8'\n"
        "    )\n"
    )
    _write_case(
        pytester,
        "seeds",
        "import pytest\n"
        "@pytest.mark.case_id('TD-2')\n"
        "def test_first(fake):\n"
        "    assert '@' in fake.email()\n"
        "\n"
        "@pytest.mark.case_id('TD-3')\n"
        "def test_second(fake):\n"
        "    assert '@' in fake.email()\n"
        "\n"
        "@pytest.mark.case_id('TD-4')\n"
        "def test_no_fake():\n"
        "    assert True\n",
    )

    result = pytester.runpytest()

    result.assert_outcomes(passed=3)
    props = json.loads((pytester.path / "props.json").read_text(encoding="utf-8"))
    first_seed = props["test_first"]["seed"]
    second_seed = props["test_second"]["seed"]
    assert isinstance(first_seed, int)
    assert isinstance(second_seed, int)
    assert 0 <= first_seed < 2**32
    assert 0 <= second_seed < 2**32
    assert first_seed != second_seed
    assert "seed" not in props["test_no_fake"]


def test_seed_flag_reproduces_same_fake_email_across_runs(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester)
    out_file = tmp_path / "email.txt"
    _write_case(
        pytester,
        "email",
        "import pytest\n"
        "from pathlib import Path\n"
        "@pytest.mark.case_id('TD-5')\n"
        "def test_email(fake):\n"
        f"    Path({str(out_file)!r}).write_text(fake.email(), encoding='utf-8')\n",
    )

    first_run = pytester.runpytest("--seed", "42")
    first_run.assert_outcomes(passed=1)
    first_email = out_file.read_text(encoding="utf-8")

    second_run = pytester.runpytest("--seed", "42")
    second_run.assert_outcomes(passed=1)
    second_email = out_file.read_text(encoding="utf-8")

    assert "@" in first_email
    assert first_email == second_email


def test_failing_case_with_fake_reports_seed_and_without_fake_does_not(
    pytester: pytest.Pytester,
) -> None:
    _make_project(pytester)
    _write_case(
        pytester,
        "with_fake",
        "import pytest\n"
        "@pytest.mark.case_id('TD-6')\n"
        "def test_boom_with_fake(fake):\n    _ = fake.email()\n    assert False\n",
    )
    _write_case(
        pytester,
        "without_fake",
        "import pytest\n"
        "@pytest.mark.case_id('TD-7')\n"
        "def test_boom_without_fake():\n    assert False\n",
    )

    result = pytester.runpytest("workflows/sales/data/test_with_fake.py")

    result.assert_outcomes(failed=1)
    stdout = result.stdout.str()
    match = re.search(r"fake seed: (\d+) \(replay with --seed (\d+)\)", stdout)
    assert match is not None
    assert match.group(1) == match.group(2)

    plain_result = pytester.runpytest("workflows/sales/data/test_without_fake.py")
    plain_result.assert_outcomes(failed=1)
    assert "fake seed:" not in plain_result.stdout.str()


@pytest.mark.parametrize(
    "bad_seed",
    ["-1", "abc", "4294967296"],
    ids=["negative", "non-numeric", "above-max"],
)
def test_invalid_seed_flag_is_usage_error(pytester: pytest.Pytester, bad_seed: str) -> None:
    _make_project(pytester)
    _write_case(
        pytester,
        "ok",
        "import pytest\n@pytest.mark.case_id('TD-8')\ndef test_ok():\n    assert True\n",
    )

    result = pytester.runpytest("--seed", bad_seed)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "--seed" in result.stderr.str()


def test_failing_case_seed_replays_same_fake_email_and_seed(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester)
    out_file = tmp_path / "email.txt"
    _write_case(
        pytester,
        "boom",
        "import pytest\n"
        "from pathlib import Path\n"
        "@pytest.mark.case_id('TD-9')\n"
        "def test_boom(fake):\n"
        f"    Path({str(out_file)!r}).write_text(fake.email(), encoding='utf-8')\n"
        "    assert False\n",
    )

    first_run = pytester.runpytest()
    first_run.assert_outcomes(failed=1)
    first_email = out_file.read_text(encoding="utf-8")
    first_stdout = first_run.stdout.str()
    first_match = re.search(r"fake seed: (\d+) \(replay with --seed (\d+)\)", first_stdout)
    assert first_match is not None
    seed = first_match.group(1)
    assert first_match.group(2) == seed

    replay_run = pytester.runpytest("--seed", seed)
    replay_run.assert_outcomes(failed=1)
    replay_email = out_file.read_text(encoding="utf-8")
    assert replay_email == first_email
    assert f"fake seed: {seed} (replay with --seed {seed})" in replay_run.stdout.str()


def test_parallel_xdist_cases_report_fake_seeds_in_junit_xml(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester)
    junit_xml = tmp_path / "junit.xml"
    _write_case(
        pytester,
        "parallel",
        "import pytest\n"
        "@pytest.mark.case_id('TD-10')\n"
        "def test_first(fake):\n"
        "    assert '@' in fake.email()\n"
        "\n"
        "@pytest.mark.case_id('TD-11')\n"
        "def test_second(fake):\n"
        "    assert '@' in fake.email()\n",
    )

    result = pytester.runpytest("-n", "2", f"--junitxml={junit_xml}")

    result.assert_outcomes(passed=2)
    xml_text = junit_xml.read_text(encoding="utf-8")
    testcases = re.findall(r"<testcase\b[^>]*>.*?</testcase>", xml_text, flags=re.DOTALL)
    seeds_by_name: dict[str, int] = {}
    for block in testcases:
        name_match = re.search(r'\bname="([^"]+)"', block)
        prop_match = re.search(r'<property\b[^>]*\bname="seed"[^>]*\bvalue="(\d+)"', block)
        if name_match is not None and prop_match is not None:
            seeds_by_name[name_match.group(1)] = int(prop_match.group(1))
    assert set(seeds_by_name) == {"test_first", "test_second"}
    assert 0 <= seeds_by_name["test_first"] < 2**32
    assert 0 <= seeds_by_name["test_second"] < 2**32
    assert seeds_by_name["test_first"] != seeds_by_name["test_second"]


def test_eventually_uses_project_defaults(pytester: pytest.Pytester) -> None:
    before = get_defaults()
    _make_project(
        pytester,
        automation_yaml=(
            "name: Demo\ndefault_environment: qa\neventually_within: 1s\neventually_every: 1s\n"
        ),
    )
    _write_case(
        pytester,
        "times_out",
        "import pytest\n"
        "from sta_fw import eventually\n"
        "@pytest.mark.case_id('TD-12')\n"
        "def test_times_out():\n    eventually(lambda: False)\n",
    )

    result = pytester.runpytest()

    result.assert_outcomes(failed=1)
    assert "within 1s" in result.stdout.str()
    assert get_defaults() == before


def test_eventually_and_fake_work_without_automation_yaml(pytester: pytest.Pytester) -> None:
    pytester.makeini("[pytest]\n")
    pytester.makepyfile(
        "from sta_fw import eventually\n"
        "def test_standalone(fake):\n"
        "    assert '@' in fake.email()\n"
        "    assert eventually(lambda: 'ok') == 'ok'\n"
    )

    result = pytester.runpytest("--seed", "7")

    result.assert_outcomes(passed=1)

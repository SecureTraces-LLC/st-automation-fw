from __future__ import annotations

import re
from pathlib import Path

import pytest

from sta_fw.catalogue import read_catalogue_file
from sta_fw.config import RESERVED_APP_NAMES
from sta_fw.markers import CatalogueEntry

pytestmark = pytest.mark.integration

_DEFAULT_AUTOMATION_YAML = (
    "name: Demo\n"
    "default_environment: qa\n"
    "tags:\n"
    "  smoke: Quick check\n"
    "  regression: Full regression\n"
    "  p1: Priority 1\n"
    "references:\n"
    "  jira: Jira ticket\n"
    "  requirement: Requirement id\n"
)


def _make_project(
    pytester: pytest.Pytester,
    *,
    automation_yaml: str = _DEFAULT_AUTOMATION_YAML,
    apps: tuple[str, ...] = ("shop", "admin", "wms"),
    ini_extra: str = "",
) -> None:
    pytester.makeini(f"[pytest]\n{ini_extra}")
    (pytester.path / "automation.yaml").write_text(automation_yaml, encoding="utf-8")
    for app in apps:
        app_dir = pytester.path / "apps" / app
        app_dir.mkdir(parents=True, exist_ok=True)
        cls_name = "".join(part.capitalize() for part in app.split("_"))
        (app_dir / "actions.py").write_text(
            f"from sta_fw import App\n\nclass {cls_name}(App):\n    pass\n",
            encoding="utf-8",
        )
    envs = pytester.path / "environments"
    envs.mkdir(parents=True, exist_ok=True)
    app_lines = "".join(f"  {app}:\n    ui_url: https://qa.{app}.example.com\n" for app in apps)
    (envs / "qa.yaml").write_text(
        f"production: false\napps:\n{app_lines}",
        encoding="utf-8",
    )


def _write_file(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _collect_entries(pytester: pytest.Pytester, tmp_path: Path) -> list[CatalogueEntry]:
    out_file = tmp_path / "catalogue.json"
    result = pytester.runpytest("--collect-only", f"--sta-fw-catalogue={out_file}")
    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()
    return read_catalogue_file(out_file, max_result_bytes=5_000_000)


def test_collects_positive_metadata_titles_variants_and_declared_apps(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(
        pytester,
        ini_extra="markers =\n    plugin_extra: Registered by another plugin\n",
    )
    pytester.makeconftest(
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def shop():\n"
        "    return 'shop'\n\n"
        "@pytest.fixture\n"
        "def admin():\n"
        "    return 'admin'\n\n"
        "@pytest.fixture\n"
        "def wms():\n"
        "    return 'wms'\n\n"
        "@pytest.fixture\n"
        "def warehouse_helper(wms):\n"
        "    return wms\n"
    )
    _write_file(
        pytester.path,
        "workflows/sales/__init__.py",
        '"""Sales operations.\n\nSecond line ignored.\n"""\n',
    )
    _write_file(
        pytester.path,
        "workflows/sales/order_to_delivery/__init__.py",
        '"""Order to delivery flow."""\n',
    )
    _write_file(
        pytester.path,
        "workflows/sales/order_to_delivery/test_order_status.py",
        '"""Order status reaches admin and warehouse."""\n\n'
        "import pytest\n\n"
        "pytestmark = [\n"
        "    pytest.mark.regression,\n"
        "    pytest.mark.ref(requirement='REQ-12', jira='PROJ-100'),\n"
        "]\n\n"
        '@pytest.mark.case_id("ORD-001")\n'
        '@pytest.mark.ref(jira=["PROJ-200", "PROJ-100"])\n'
        "@pytest.mark.smoke\n"
        "@pytest.mark.read_only\n"
        "@pytest.mark.plugin_extra\n"
        '@pytest.mark.serial("checkout", order=1)\n'
        '@pytest.mark.parametrize("payment", ["card", "wallet"])\n'
        "def test_paid_order(shop, warehouse_helper, payment):\n"
        '    """Paid order shows in admin.\n\n    Extra detail."""\n'
        "    assert shop and warehouse_helper and payment\n\n"
        '@pytest.mark.case_id("ORD-002")\n'
        "@pytest.mark.no_screenshots\n"
        '@pytest.mark.serial("checkout")\n'
        "def test_cancelled_order(admin):\n"
        "    assert admin\n",
    )
    _write_file(
        pytester.path,
        "workflows/finance/refund_flow/test_refund_reaches_ledger.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("FIN-1")\n'
        "def test_basic_refund():\n"
        "    assert True\n",
    )

    entries = _collect_entries(pytester, tmp_path)
    by_key = {(e.case_id, e.variant_id): e for e in entries}

    assert set(by_key) == {
        ("ORD-001", "card"),
        ("ORD-001", "wallet"),
        ("ORD-002", ""),
        ("FIN-1", ""),
    }

    card = by_key[("ORD-001", "card")]
    assert card.area == "sales"
    assert card.workflow == "order_to_delivery"
    assert (card.area_title, card.workflow_title, card.scenario_title) == (
        "Sales operations",
        "Order to delivery flow",
        "Order status reaches admin and warehouse",
    )
    assert card.case_title == "Paid order shows in admin."
    assert card.tags == ["read_only", "regression", "smoke"]
    assert card.refs == [
        ("jira", "PROJ-100"),
        ("jira", "PROJ-200"),
        ("requirement", "REQ-12"),
    ]
    assert card.serial_key == "checkout"
    assert card.serial_order == 1
    assert card.apps == ["shop", "wms"]
    assert card.file == "workflows/sales/order_to_delivery/test_order_status.py"
    assert card.line == 10

    wallet = by_key[("ORD-001", "wallet")]
    assert wallet.case_id == "ORD-001"
    assert wallet.variant_id == "wallet"
    assert wallet.node_id.endswith("::test_paid_order[wallet]")

    cancelled = by_key[("ORD-002", "")]
    assert cancelled.case_title == "Cancelled order"
    assert cancelled.tags == ["no_screenshots", "regression"]
    assert cancelled.refs == [("jira", "PROJ-100"), ("requirement", "REQ-12")]
    assert cancelled.serial_key == "checkout"
    assert cancelled.serial_order is None
    assert cancelled.apps == ["admin"]

    refund = by_key[("FIN-1", "")]
    assert refund.area_title == "Finance"
    assert refund.workflow_title == "Refund flow"
    assert refund.scenario_title == "Refund reaches ledger"
    assert refund.case_title == "Basic refund"
    assert refund.tags == []
    assert refund.refs == []
    assert refund.apps == []


@pytest.mark.parametrize(
    ("case_source", "expected_line", "expected_fragment"),
    [
        (
            "def test_bad():\n    assert True\n",
            3,
            "missing required case_id",
        ),
        (
            '@pytest.mark.case_id("ord-1")\ndef test_bad():\n    assert True\n',
            3,
            "case_id",
        ),
        (
            '@pytest.mark.case_id("ORD1")\ndef test_bad():\n    assert True\n',
            3,
            "case_id",
        ),
        (
            f'@pytest.mark.case_id("{"A" * 21}-{"1" * 11}")\ndef test_bad():\n    assert True\n',
            3,
            "case_id",
        ),
        (
            '@pytest.mark.case_id("ORD-1")\n'
            '@pytest.mark.case_id("ORD-2")\n'
            "def test_bad():\n    assert True\n",
            3,
            "exactly one case_id",
        ),
        (
            'pytestmark = pytest.mark.case_id("ORD-1")\n'
            '@pytest.mark.case_id("ORD-2")\n'
            "def test_bad():\n    assert True\n",
            4,
            "exactly one case_id",
        ),
        (
            '@pytest.mark.case_id("ORD-1")\n'
            "@pytest.mark.not_a_tag\n"
            "def test_bad():\n    assert True\n",
            3,
            "unknown tag 'not_a_tag'",
        ),
        (
            '@pytest.mark.case_id("ORD-1")\n'
            '@pytest.mark.smoke("arg")\n'
            "def test_bad():\n    assert True\n",
            3,
            "must not take arguments",
        ),
        (
            '@pytest.mark.case_id("ORD-1")\n'
            '@pytest.mark.read_only(reason="extra")\n'
            "def test_bad():\n    assert True\n",
            3,
            "must not take arguments",
        ),
        (
            '@pytest.mark.case_id("ORD-1")\n'
            '@pytest.mark.ref(ticket="T-1")\n'
            "def test_bad():\n    assert True\n",
            3,
            "unknown reference key 'ticket'",
        ),
        (
            '@pytest.mark.case_id("ORD-1")\n'
            f'@pytest.mark.ref(jira="{"X" * 101}")\n'
            "def test_bad():\n    assert True\n",
            3,
            "1 to 100 characters",
        ),
        (
            '@pytest.mark.case_id("ORD-1")\n'
            "@pytest.mark.ref(jira=123)\n"
            "def test_bad():\n    assert True\n",
            3,
            "ref 'jira'",
        ),
        (
            '@pytest.mark.case_id("ORD-1")\n'
            '@pytest.mark.ref("PROJ-1")\n'
            "def test_bad():\n    assert True\n",
            3,
            "keyword arguments only",
        ),
        (
            '@pytest.mark.case_id("ORD-1")\n'
            '@pytest.mark.serial("a")\n'
            '@pytest.mark.serial("b")\n'
            "def test_bad():\n    assert True\n",
            3,
            "at most one serial",
        ),
        (
            'pytestmark = pytest.mark.serial("a")\n'
            '@pytest.mark.case_id("ORD-1")\n'
            '@pytest.mark.serial("b")\n'
            "def test_bad():\n    assert True\n",
            4,
            "at most one serial",
        ),
        (
            '@pytest.mark.case_id("ORD-1")\n'
            '@pytest.mark.serial("checkout", order=0)\n'
            "def test_bad():\n    assert True\n",
            3,
            "positive integer",
        ),
        (
            '@pytest.mark.case_id("ORD-1")\n'
            '@pytest.mark.serial("checkout", order=-1)\n'
            "def test_bad():\n    assert True\n",
            3,
            "positive integer",
        ),
        (
            '@pytest.mark.case_id("ORD-1")\n'
            '@pytest.mark.serial("checkout", order=True)\n'
            "def test_bad():\n    assert True\n",
            3,
            "positive integer",
        ),
        *(
            (
                f'@pytest.mark.case_id("ORD-1")\n@pytest.mark.timeout({args})\n'
                "def test_bad():\n    assert True\n",
                3,
                "timeout marker takes exactly one positional number of seconds greater than zero",
            )
            for args in (
                "0",
                "-1",
                "True",
                '"5"',
                "",
                "1, 2",
                "seconds=5",
                'float("inf")',
            )
        ),
        (
            "pytestmark = pytest.mark.timeout(5)\n"
            '@pytest.mark.case_id("ORD-1")\n'
            "@pytest.mark.timeout(2)\n"
            "def test_bad():\n    assert True\n",
            4,
            "at most one timeout marker",
        ),
    ],
    ids=[
        "missing-case-id",
        "case-id-lowercase",
        "case-id-no-hyphen",
        "case-id-33-chars",
        "two-case-ids-on-func",
        "two-case-ids-module-and-func",
        "unknown-tag",
        "tag-with-positional-arg",
        "reserved-tag-with-kwarg",
        "unknown-ref-key",
        "ref-value-101-chars",
        "ref-value-number",
        "ref-positional-arg",
        "two-serial-keys-on-func",
        "two-serial-keys-module-and-func",
        "serial-order-zero",
        "serial-order-negative",
        "serial-order-bool",
        "timeout-zero",
        "timeout-negative",
        "timeout-bool",
        "timeout-string",
        "timeout-no-argument",
        "timeout-two-arguments",
        "timeout-keyword",
        "timeout-infinite",
        "two-timeouts-module-and-func",
    ],
)
def test_invalid_markers_fail_collection_naming_case(
    pytester: pytest.Pytester,
    case_source: str,
    expected_line: int,
    expected_fragment: str,
) -> None:
    _make_project(
        pytester,
        ini_extra="filterwarnings =\n    ignore::pytest.PytestUnknownMarkWarning\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_invalid.py",
        f"import pytest\n\n{case_source}",
    )

    result = pytester.runpytest("--collect-only")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert f"workflows/sales/orders/test_invalid.py:{expected_line} test_bad:" in stderr
    assert expected_fragment in stderr
    assert "X" * 101 not in stderr


def test_duplicate_case_id_across_two_files_names_both(pytester: pytest.Pytester) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_first.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_one():\n    assert True\n',
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_second.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_two():\n    assert True\n',
    )

    result = pytester.runpytest("--collect-only")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "workflows/sales/orders/test_first.py:3 test_one" in stderr
    assert "workflows/sales/orders/test_second.py:3 test_two" in stderr
    assert "ORD-1" in stderr


def test_duplicate_serial_order_in_one_key_names_both(pytester: pytest.Pytester) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_first.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        '@pytest.mark.serial("checkout", order=2)\n'
        "def test_one():\n"
        "    assert True\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_second.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        '@pytest.mark.serial("checkout", order=2)\n'
        "def test_two():\n"
        "    assert True\n",
    )

    result = pytester.runpytest("--collect-only")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "workflows/sales/orders/test_first.py:3 test_one" in stderr
    assert "workflows/sales/orders/test_second.py:3 test_two" in stderr
    assert "checkout" in stderr


@pytest.mark.parametrize(
    "rel_path",
    [
        "test_root.py",
        "workflows/sales/test_shallow.py",
        "workflows/sales/orders/extra/test_deep.py",
        "workflows/Sales/orders/test_bad_area.py",
        "workflows/sales/Orders/test_bad_workflow.py",
        "workflows/sales/orders/test_a-b.py",
        "other/sales/orders/test_wrong_top.py",
    ],
    ids=[
        "root-level",
        "missing-workflow",
        "extra-nested",
        "bad-area-name",
        "bad-workflow-name",
        "bad-scenario-name",
        "not-under-workflows",
    ],
)
def test_file_outside_expected_layout_fails_collection(
    pytester: pytest.Pytester, rel_path: str
) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        rel_path,
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_outside():\n    assert True\n',
    )

    result = pytester.runpytest("--collect-only")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert f"{rel_path}:3 test_outside:" in stderr
    assert "workflows/<area>/<workflow>/test_<scenario>.py" in stderr


def test_multiple_problems_in_one_run_are_all_reported_sorted(
    pytester: pytest.Pytester,
) -> None:
    _make_project(
        pytester,
        ini_extra="filterwarnings =\n    ignore::pytest.PytestUnknownMarkWarning\n",
    )
    _write_file(
        pytester.path,
        "test_top.py",
        "def test_z_outside():\n    assert True\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_many.py",
        "import pytest\n\n"
        "@pytest.mark.unknown_one\n"
        '@pytest.mark.serial("k", order=0)\n'
        "def test_a_broken():\n"
        "    assert True\n",
    )

    result = pytester.runpytest("--collect-only")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    expected_lines = [
        "test_top.py:1 test_z_outside: case file must match "
        "workflows/<area>/<workflow>/test_<scenario>.py with plain area and workflow names",
        "test_top.py:1 test_z_outside: missing required case_id marker",
        "workflows/sales/orders/test_many.py:3 test_a_broken: missing required case_id marker",
        "workflows/sales/orders/test_many.py:3 test_a_broken: "
        "serial order must be a positive integer",
        "workflows/sales/orders/test_many.py:3 test_a_broken: unknown tag 'unknown_one'",
    ]
    positions = [stderr.index(line) for line in expected_lines]
    assert positions == sorted(positions)


def test_sort_orders_serial_across_files_then_unordered_deterministically(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester)
    pytester.makeconftest(
        "from sta_fw.plugin import CATALOGUE_KEY\n\n"
        "def pytest_collection_finish(session):\n"
        "    stashed = [e.node_id for e in session.config.stash[CATALOGUE_KEY]]\n"
        "    actual = [item.nodeid for item in session.items]\n"
        "    assert stashed == actual\n"
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_a.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-3")\n'
        "def test_a_first_unordered():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        '@pytest.mark.serial("checkout", order=2)\n'
        "def test_a_second_in_key():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ORD-4")\n'
        "def test_a_second_unordered():\n"
        "    assert True\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_b.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-5")\n'
        '@pytest.mark.serial("checkout")\n'
        "def test_b_serial_without_order():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        '@pytest.mark.serial("checkout", order=1)\n'
        "def test_b_first_in_key():\n"
        "    assert True\n",
    )

    first = _collect_entries(pytester, tmp_path / "run1")
    second = _collect_entries(pytester, tmp_path / "run2")

    assert [e.case_id for e in first] == ["ORD-1", "ORD-2", "ORD-3", "ORD-4", "ORD-5"]
    assert [e.node_id for e in first] == [e.node_id for e in second]


def test_duplicate_case_id_in_nested_classes_with_same_inner_name(
    pytester: pytest.Pytester,
) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_nested.py",
        "import pytest\n\n"
        "class TestA:\n"
        "    class TestSub:\n"
        '        @pytest.mark.case_id("ORD-1")\n'
        "        def test_x(self):\n"
        "            assert True\n\n"
        "class TestB:\n"
        "    class TestSub:\n"
        '        @pytest.mark.case_id("ORD-1")\n'
        "        def test_x(self):\n"
        "            assert True\n",
    )

    result = pytester.runpytest("--collect-only")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "workflows/sales/orders/test_nested.py:5 TestA::TestSub::test_x" in stderr
    assert "workflows/sales/orders/test_nested.py:11 TestB::TestSub::test_x" in stderr
    assert "duplicate case_id 'ORD-1'" in stderr


def test_variants_of_one_function_with_different_case_ids_fail_collection(
    pytester: pytest.Pytester,
) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_split.py",
        "import pytest\n\n"
        "@pytest.mark.parametrize(\n"
        '    "payment",\n'
        "    [\n"
        '        pytest.param("card", marks=pytest.mark.case_id("ORD-1")),\n'
        '        pytest.param("wallet", marks=pytest.mark.case_id("ORD-2")),\n'
        "    ],\n"
        ")\n"
        "def test_split_ids(payment):\n"
        "    assert payment\n",
    )

    result = pytester.runpytest("--collect-only")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "workflows/sales/orders/test_split.py:3 test_split_ids:" in stderr
    assert "ORD-1" in stderr
    assert "ORD-2" in stderr


def test_duplicate_case_id_variant_pair_fails_collection_naming_node_ids(
    pytester: pytest.Pytester,
) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_collide.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        '@pytest.mark.parametrize("a", ["a", "a-a"])\n'
        '@pytest.mark.parametrize("b", ["a-a", "a"])\n'
        "def test_collide(a, b):\n"
        "    assert a and b\n",
    )

    result = pytester.runpytest("--collect-only")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "workflows/sales/orders/test_collide.py:3 test_collide:" in stderr
    assert "workflows/sales/orders/test_collide.py::test_collide[a-a-a]" in stderr


def test_existing_catalogue_file_unchanged_after_marker_error(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_missing.py",
        "def test_no_id():\n    assert True\n",
    )
    out_file = tmp_path / "catalogue.json"
    sentinel = b'[{"existing": "catalogue"}]\n'
    out_file.write_bytes(sentinel)

    result = pytester.runpytest("--collect-only", f"--sta-fw-catalogue={out_file}")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert out_file.read_bytes() == sentinel


def test_existing_catalogue_file_unchanged_after_syntax_error(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_broken.py",
        "def broken(:\n    pass\n",
    )
    out_file = tmp_path / "catalogue.json"
    sentinel = b'[{"existing": "catalogue"}]\n'
    out_file.write_bytes(sentinel)

    result = pytester.runpytest("--collect-only", f"--sta-fw-catalogue={out_file}")

    assert result.ret != pytest.ExitCode.OK
    assert out_file.read_bytes() == sentinel


def test_syntax_error_is_not_hidden_by_marker_error_in_another_file(
    pytester: pytest.Pytester,
) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_broken.py",
        "def broken(:\n    pass\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_missing.py",
        "def test_no_id():\n    assert True\n",
    )

    result = pytester.runpytest("--collect-only")

    assert result.ret != pytest.ExitCode.OK
    assert "test_broken.py" in result.stdout.str()
    assert "missing required case_id" not in result.stderr.str()


def test_module_scoped_parametrized_fixture_respects_serial_order(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester)
    log_file = tmp_path / "order.txt"
    pytester.makeconftest(
        "from pathlib import Path\n\n"
        f"LOG = Path({str(log_file)!r})\n\n"
        "def pytest_runtest_call(item):\n"
        '    with LOG.open("a", encoding="utf-8") as handle:\n'
        '        handle.write(f"{item.nodeid}\\n")\n'
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_ordered.py",
        "import pytest\n\n"
        '@pytest.fixture(scope="module", params=["p1", "p2"])\n'
        "def mod_param(request):\n"
        "    return request.param\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        '@pytest.mark.serial("checkout", order=2)\n'
        "def test_second(mod_param):\n"
        "    assert mod_param\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        '@pytest.mark.serial("checkout", order=1)\n'
        "def test_first(mod_param):\n"
        "    assert mod_param\n",
    )

    result = pytester.runpytest()

    result.assert_outcomes(passed=4)
    recorded = log_file.read_text(encoding="utf-8").splitlines()
    assert recorded == [
        "workflows/sales/orders/test_ordered.py::test_first[p1]",
        "workflows/sales/orders/test_ordered.py::test_first[p2]",
        "workflows/sales/orders/test_ordered.py::test_second[p1]",
        "workflows/sales/orders/test_ordered.py::test_second[p2]",
    ]


def test_reverse_node_ids_still_run_in_file_order(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester)
    log_file = tmp_path / "order.txt"
    pytester.makeconftest(
        "from pathlib import Path\n\n"
        f"LOG = Path({str(log_file)!r})\n\n"
        "def pytest_runtest_call(item):\n"
        '    with LOG.open("a", encoding="utf-8") as handle:\n'
        '        handle.write(f"{item.nodeid}\\n")\n'
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_file_order.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_first():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "def test_second():\n"
        "    assert True\n",
    )

    result = pytester.runpytest(
        "workflows/sales/orders/test_file_order.py::test_second",
        "workflows/sales/orders/test_file_order.py::test_first",
    )

    result.assert_outcomes(passed=2)
    recorded = log_file.read_text(encoding="utf-8").splitlines()
    assert recorded == [
        "workflows/sales/orders/test_file_order.py::test_first",
        "workflows/sales/orders/test_file_order.py::test_second",
    ]


@pytest.mark.parametrize(
    "selector",
    [("-k", "test_valid"), ("-m", "smoke")],
    ids=["k-filter", "m-filter"],
)
def test_k_and_m_deselecting_invalid_case_still_fail_collection(
    pytester: pytest.Pytester, selector: tuple[str, str]
) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_mixed.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "@pytest.mark.smoke\n"
        "def test_valid():\n"
        "    assert True\n\n"
        "def test_invalid():\n"
        "    assert True\n",
    )

    result = pytester.runpytest("--collect-only", *selector)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "workflows/sales/orders/test_mixed.py:8 test_invalid:" in result.stderr.str()


def test_collect_only_with_m_filter_writes_full_catalogue(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_filtered.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "@pytest.mark.smoke\n"
        "def test_smoke_case():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "def test_other_case():\n"
        "    assert True\n",
    )
    out_file = tmp_path / "catalogue.json"

    result = pytester.runpytest("--collect-only", "-m", "smoke", f"--sta-fw-catalogue={out_file}")

    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()
    entries = read_catalogue_file(out_file, max_result_bytes=5_000_000)
    assert [e.case_id for e in entries] == ["ORD-1", "ORD-2"]


def test_two_serial_keys_may_both_use_order_one(pytester: pytest.Pytester, tmp_path: Path) -> None:
    _make_project(pytester)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_keys.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        '@pytest.mark.serial("alpha", order=1)\n'
        "def test_alpha_first():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        '@pytest.mark.serial("beta", order=1)\n'
        "def test_beta_first():\n"
        "    assert True\n",
    )

    entries = _collect_entries(pytester, tmp_path)

    assert [(e.case_id, e.serial_key, e.serial_order) for e in entries] == [
        ("ORD-1", "alpha", 1),
        ("ORD-2", "beta", 1),
    ]


def test_every_installed_pytest_fixture_is_in_reserved_app_names(
    pytester: pytest.Pytester,
) -> None:
    pytester.makeini("[pytest]\n")

    result = pytester.runpytest("--fixtures", "-p", "no:sta_fw")

    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()
    fixture_re = re.compile(r"^([a-z][a-z0-9_]*)(?: \[[^\]]+ scope\])?(?: -- .+)?$")
    found = {
        match.group(1)
        for line in result.stdout.lines
        if (match := fixture_re.match(line)) is not None
    }
    assert "tmp_path" in found
    assert "monkeypatch" in found
    assert found <= RESERVED_APP_NAMES

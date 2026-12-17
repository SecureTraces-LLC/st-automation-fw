from __future__ import annotations

import io
from pathlib import Path

import pytest

from sta_fw.catalogue import (
    CatalogueError,
    child_environment,
    find_project_pytest_config,
    project_boundary_args,
    read_catalogue_file,
    read_tail,
    write_catalogue,
)
from sta_fw.config import CHILD_ENV_ALLOWLIST
from sta_fw.markers import CatalogueEntry


def _sample_entry() -> CatalogueEntry:
    return CatalogueEntry(
        case_id="ORD-001",
        variant_id="",
        node_id="workflows/sales/orders/test_flow.py::test_paid",
        area="sales",
        workflow="orders",
        area_title="Sales",
        workflow_title="Orders",
        scenario_title="Flow",
        case_title="Paid",
        tags=["smoke"],
        refs=[("jira", "PROJ-1")],
        serial_key=None,
        serial_order=None,
        apps=["shop"],
        file="workflows/sales/orders/test_flow.py",
        line=5,
    )


def test_child_environment_keeps_only_allowlist_and_forces_pythonutf8() -> None:
    parent = {
        "PATH": "/usr/bin",
        "HOME": "/home/tester",
        "LANG": "C.UTF-8",
        "PYTHONPATH": "/untrusted/path",
        "SHOP_SECRET": "top-secret-value",
        "STA_FW_WORK_FOLDER": "/srv/sta/work",
        "STA_FW_OUTPUT_FOLDER": "/srv/sta/out",
        "PYTHONUTF8": "0",
        "RANDOM_VAR": "ignored",
    }

    result = child_environment(parent)

    assert result == {
        "PATH": "/usr/bin",
        "HOME": "/home/tester",
        "LANG": "C.UTF-8",
        "PYTHONUTF8": "1",
    }


def test_child_environment_allows_every_documented_variable() -> None:
    expected = (
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "LANG",
        "LC_ALL",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
    )
    assert set(CHILD_ENV_ALLOWLIST) == set(expected)

    parent = {name: f"val-{name}" for name in expected}
    result = child_environment(parent)

    assert result == {**parent, "PYTHONUTF8": "1"}


def test_child_environment_with_empty_parent_sets_only_pythonutf8() -> None:
    assert child_environment({}) == {"PYTHONUTF8": "1"}


@pytest.mark.parametrize(
    ("payload", "limit", "expected"),
    [
        (b"hello", 10, b"hello"),
        (b"hello", 5, b"hello"),
        (b"0123456789", 4, b"6789"),
        (b"A" * 10_000 + b"TAIL", 20, b"A" * 16 + b"TAIL"),
        (b"ignored data", 0, b""),
        (b"", 16, b""),
    ],
    ids=[
        "under-limit",
        "exact-limit",
        "over-limit-small",
        "over-limit-multi-chunk",
        "zero-limit",
        "empty-stream",
    ],
)
def test_read_tail_keeps_last_bytes(payload: bytes, limit: int, expected: bytes) -> None:
    assert read_tail(io.BytesIO(payload), limit) == expected


def test_write_and_read_catalogue_file_round_trip(tmp_path: Path) -> None:
    target = tmp_path / "catalogue.json"
    entries = [_sample_entry()]

    write_catalogue(target, entries)

    assert read_catalogue_file(target, max_result_bytes=10_000) == entries
    assert [p.name for p in tmp_path.iterdir()] == ["catalogue.json"]


def test_read_catalogue_file_missing_raises_fixed_error(tmp_path: Path) -> None:
    with pytest.raises(CatalogueError, match="did not produce a catalogue file"):
        read_catalogue_file(tmp_path / "missing.json", max_result_bytes=10_000)


def test_read_catalogue_file_over_size_limit_raises_without_leaking_content(
    tmp_path: Path,
) -> None:
    target = tmp_path / "catalogue.json"
    sentinel = "SENTINEL_CATALOGUE_CONTENT_XYZ"
    target.write_text(sentinel * 20, encoding="utf-8")

    with pytest.raises(CatalogueError) as exc_info:
        read_catalogue_file(target, max_result_bytes=50)

    message = str(exc_info.value)
    assert "size limit" in message
    assert sentinel not in message


@pytest.mark.parametrize(
    "bad_content",
    [
        "not json SENTINEL_BAD_JSON",
        '{"not": "a list", "secret": "SENTINEL_BAD_JSON"}',
        '[{"case_id": "ORD-1", "extra": "SENTINEL_BAD_JSON"}]',
    ],
    ids=["invalid-json", "not-a-list", "invalid-entry-schema"],
)
def test_read_catalogue_file_invalid_content_raises_fixed_error(
    tmp_path: Path, bad_content: str
) -> None:
    target = tmp_path / "catalogue.json"
    target.write_text(bad_content, encoding="utf-8")

    with pytest.raises(CatalogueError) as exc_info:
        read_catalogue_file(target, max_result_bytes=10_000)

    message = str(exc_info.value)
    assert "invalid catalogue file" in message
    assert "SENTINEL_BAD_JSON" not in message


def test_find_project_pytest_config_follows_pytest_9_2_order(tmp_path: Path) -> None:
    assert find_project_pytest_config(tmp_path) is None

    (tmp_path / "setup.cfg").write_text("[metadata]\nname = demo\n", encoding="utf-8")
    (tmp_path / "tox.ini").write_text("[tox]\nenvlist = py315\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    assert find_project_pytest_config(tmp_path) is None

    (tmp_path / "setup.cfg").write_text("[tool:pytest]\naddopts = -q\n", encoding="utf-8")
    assert find_project_pytest_config(tmp_path) == tmp_path / "setup.cfg"

    (tmp_path / "tox.ini").write_text("[pytest]\naddopts = -q\n", encoding="utf-8")
    assert find_project_pytest_config(tmp_path) == tmp_path / "tox.ini"

    (tmp_path / "pyproject.toml").write_text("[tool.pytest]\n", encoding="utf-8")
    assert find_project_pytest_config(tmp_path) == tmp_path / "tox.ini"

    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["workflows"]\n',
        encoding="utf-8",
    )
    assert find_project_pytest_config(tmp_path) == tmp_path / "pyproject.toml"

    (tmp_path / ".pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert find_project_pytest_config(tmp_path) == tmp_path / ".pytest.ini"

    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert find_project_pytest_config(tmp_path) == tmp_path / "pytest.ini"

    (tmp_path / ".pytest.toml").write_text("[pytest]\n", encoding="utf-8")
    assert find_project_pytest_config(tmp_path) == tmp_path / ".pytest.toml"

    (tmp_path / "pytest.toml").write_text("[pytest]\n", encoding="utf-8")
    assert find_project_pytest_config(tmp_path) == tmp_path / "pytest.toml"


def test_find_project_pytest_config_recognises_native_tool_pytest_table(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest]\ntestpaths = ["workflows"]\n',
        encoding="utf-8",
    )

    assert find_project_pytest_config(tmp_path) == tmp_path / "pyproject.toml"


def test_project_boundary_args_use_the_projects_own_config(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pytest.ini").write_text("[pytest]\naddopts = -rA\n", encoding="utf-8")
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    args = project_boundary_args(root, scratch)

    assert args == [
        f"--rootdir={root}",
        "-c",
        str(root / "pytest.ini"),
        f"--confcutdir={root}",
    ]
    assert list(scratch.iterdir()) == []


def test_project_boundary_args_without_a_config_use_an_empty_ini(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -k nothing\n", encoding="utf-8")
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    args = project_boundary_args(root, scratch)

    assert args[0] == f"--rootdir={root}"
    assert args[1] == "-c"
    empty_ini = Path(args[2])
    assert empty_ini.parent == scratch
    assert empty_ini.read_text(encoding="utf-8") == "[pytest]\n"
    assert args[3:] == [f"--confcutdir={root}"]

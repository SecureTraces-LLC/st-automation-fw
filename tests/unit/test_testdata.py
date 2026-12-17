from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from sta_fw import testdata, testdata_plugin
from sta_fw.config import ConfigError
from sta_fw.testdata import load_data, make_data_loader, parse_seed


def test_loads_mapping_from_environment_folder(tmp_path: Path) -> None:
    data_dir = tmp_path / "data" / "qa"
    data_dir.mkdir(parents=True)
    (data_dir / "customers.yaml").write_text(
        "alice:\n  tier: gold\n  active: true\n",
        encoding="utf-8",
    )

    loaded = load_data(tmp_path, "qa", "customers")

    assert loaded == {"alice": {"tier": "gold", "active": True}}


def test_loads_list_from_environment_folder(tmp_path: Path) -> None:
    data_dir = tmp_path / "data" / "qa"
    data_dir.mkdir(parents=True)
    (data_dir / "orders.yaml").write_text(
        "- id: 1\n  total: 25\n- id: 2\n  total: 50\n",
        encoding="utf-8",
    )

    loaded = load_data(tmp_path, "qa", "orders")

    assert loaded == [{"id": 1, "total": 25}, {"id": 2, "total": 50}]


def test_missing_file_raises_config_error_naming_relative_path(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc_info:
        load_data(tmp_path, "qa", "customers")

    assert "data/qa/customers.yaml" in str(exc_info.value)


def test_empty_file_raises_config_error_naming_file(tmp_path: Path) -> None:
    data_dir = tmp_path / "data" / "qa"
    data_dir.mkdir(parents=True)
    (data_dir / "empty.yaml").write_text("   \n# comment only\n", encoding="utf-8")

    with pytest.raises(ConfigError) as exc_info:
        load_data(tmp_path, "qa", "empty")

    message = str(exc_info.value)
    assert "data/qa/empty.yaml" in message
    assert "empty" in message


@pytest.mark.parametrize(
    "content",
    ["just a string\n", "42\n", "true\n"],
    ids=["string", "int", "bool"],
)
def test_scalar_top_level_raises_config_error_naming_file(tmp_path: Path, content: str) -> None:
    data_dir = tmp_path / "data" / "qa"
    data_dir.mkdir(parents=True)
    (data_dir / "scalar.yaml").write_text(content, encoding="utf-8")

    with pytest.raises(ConfigError) as exc_info:
        load_data(tmp_path, "qa", "scalar")

    assert "data/qa/scalar.yaml" in str(exc_info.value)


def test_invalid_yaml_names_file_without_leaking_content(tmp_path: Path) -> None:
    sentinel = "DATA_YAML_SECRET_SENTINEL"
    data_dir = tmp_path / "data" / "qa"
    data_dir.mkdir(parents=True)
    (data_dir / "broken.yaml").write_text(f"items: [unclosed {sentinel}\n", encoding="utf-8")

    with pytest.raises(ConfigError) as exc_info:
        load_data(tmp_path, "qa", "broken")

    message = str(exc_info.value)
    assert "data/qa/broken.yaml" in message
    assert "line " in message
    assert sentinel not in message


@pytest.mark.parametrize(
    "bad_name",
    ["../x", "a/b", "Customers", ""],
    ids=["parent-traversal", "slash", "uppercase", "empty"],
)
def test_bad_names_refused_without_touching_disk(tmp_path: Path, bad_name: str) -> None:
    missing_root = tmp_path / "folder_that_does_not_exist"

    with pytest.raises(ValueError, match="data name") as exc_info:
        load_data(missing_root, "qa", bad_name)

    assert not missing_root.exists()
    if bad_name:
        assert bad_name not in str(exc_info.value)


def _make_symlink(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError, NotImplementedError:
        pytest.skip("symlinks cannot be created in this environment")


def test_symlinked_data_file_pointing_outside_is_refused(tmp_path: Path) -> None:
    project = tmp_path / "project"
    data_dir = project / "data" / "qa"
    data_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.yaml"
    outside_file.write_text("secret: OUTSIDE_SECRET_VALUE\n", encoding="utf-8")
    _make_symlink(data_dir / "customers.yaml", outside_file)

    with pytest.raises(ConfigError) as exc_info:
        load_data(project, "qa", "customers")

    message = str(exc_info.value)
    assert "data/qa/customers.yaml" in message
    assert "outside" not in message
    assert "secret.yaml" not in message
    assert "OUTSIDE_SECRET_VALUE" not in message


def test_symlinked_env_folder_pointing_outside_is_refused(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "data").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "customers.yaml").write_text("secret: OUTSIDE_SECRET_VALUE\n", encoding="utf-8")
    _make_symlink(project / "data" / "qa", outside, target_is_directory=True)

    with pytest.raises(ConfigError) as exc_info:
        load_data(project, "qa", "customers")

    message = str(exc_info.value)
    assert "data/qa/customers.yaml" in message
    assert "outside" not in message
    assert "OUTSIDE_SECRET_VALUE" not in message


def test_symlinked_data_folder_pointing_outside_is_refused(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside_data"
    (outside / "qa").mkdir(parents=True)
    (outside / "qa" / "customers.yaml").write_text(
        "secret: OUTSIDE_SECRET_VALUE\n", encoding="utf-8"
    )
    _make_symlink(project / "data", outside, target_is_directory=True)

    with pytest.raises(ConfigError) as exc_info:
        load_data(project, "qa", "customers")

    message = str(exc_info.value)
    assert "data" in message
    assert "outside" not in message
    assert "OUTSIDE_SECRET_VALUE" not in message


def test_testdata_module_is_pytest_free_and_plugin_owns_keys() -> None:
    tree = ast.parse(inspect.getsource(testdata))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module.split(".", 1)[0])

    assert "pytest" not in imported
    assert not hasattr(testdata, "SEED_KEY")
    assert not hasattr(testdata, "ITEM_SEED_KEY")
    assert not hasattr(testdata, "attach_seed_section")
    assert isinstance(testdata_plugin.SEED_KEY, pytest.StashKey)
    assert isinstance(testdata_plugin.ITEM_SEED_KEY, pytest.StashKey)
    assert callable(testdata_plugin.attach_seed_section)


def test_data_loader_without_project_fails_with_clear_message() -> None:
    loader = make_data_loader(None, None)

    with pytest.raises(
        ConfigError,
        match=r"data\(\) needs a project folder with automation\.yaml",
    ):
        loader("customers")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("0", 0), ("42", 42), ("4294967295", 2**32 - 1)],
    ids=["zero", "small", "max-uint32"],
)
def test_parse_seed_accepts_valid_values(raw: str, expected: int) -> None:
    assert parse_seed(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["-1", "abc", "", "4294967296", "1.5", "+1"],
    ids=["negative", "letters", "empty", "overflow", "float", "plus-sign"],
)
def test_parse_seed_rejects_invalid_values(raw: str) -> None:
    with pytest.raises(ValueError, match="--seed") as exc_info:
        parse_seed(raw)

    if raw:
        assert raw not in str(exc_info.value)

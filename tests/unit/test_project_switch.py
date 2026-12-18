from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from sta_fw.dashboard import project_switch
from sta_fw.dashboard.project_switch import (
    SWITCH_FILE_VAR,
    ProjectChoice,
    SwitchError,
    absolute_folder,
    inspect_project,
    launcher_name,
    list_folders,
    request_switch,
    switch_file,
)


def _project(root: Path, *, name: str = "Shop tests", launcher: str = "start.sh") -> Path:
    root.mkdir(parents=True)
    (root / "automation.yaml").write_text(f"name: {name}\n", encoding="utf-8")
    (root / launcher).write_text("", encoding="utf-8")
    return root


def test_launcher_name_follows_the_platform() -> None:
    assert launcher_name("win32") == "start.cmd"
    assert launcher_name("linux") == "start.sh"
    assert launcher_name("darwin") == "start.sh"


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, None),
        ({SWITCH_FILE_VAR: ""}, None),
        ({SWITCH_FILE_VAR: "relative/switch.txt"}, None),
    ],
    ids=["unset", "empty", "relative"],
)
def test_switch_file_needs_an_absolute_path_from_the_launcher(
    environ: dict[str, str], expected: Path | None
) -> None:
    assert switch_file(environ) == expected


def test_switch_file_returns_the_launcher_file(tmp_path: Path) -> None:
    target = tmp_path / "switch.txt"
    assert switch_file({SWITCH_FILE_VAR: str(target)}) == target


def test_absolute_folder_refuses_empty_text() -> None:
    with pytest.raises(SwitchError, match="Enter a folder path"):
        absolute_folder("   ")


def test_absolute_folder_expands_home_and_normalises(tmp_path: Path) -> None:
    assert absolute_folder("~") == Path.home()
    assert absolute_folder(f"  {tmp_path / 'a' / '..' / 'b'}  ") == tmp_path / "b"


def test_list_folders_shows_projects_first_then_folders_by_name(tmp_path: Path) -> None:
    _project(tmp_path / "zeta project")
    _project(tmp_path / "Alpha project")
    (tmp_path / "beta").mkdir()
    (tmp_path / "Gamma").mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "notes.txt").write_text("", encoding="utf-8")

    listing = list_folders(tmp_path)

    assert listing.folder == tmp_path
    assert listing.parent == tmp_path.parent
    assert [(entry.path.name, entry.is_project) for entry in listing.entries] == [
        ("Alpha project", True),
        ("zeta project", True),
        ("beta", False),
        ("Gamma", False),
    ]
    assert not listing.truncated


def test_list_folders_caps_the_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(project_switch, "MAX_LISTED_FOLDERS", 2)
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()

    listing = list_folders(tmp_path)

    assert [entry.path.name for entry in listing.entries] == ["a", "b"]
    assert listing.truncated


def test_list_folders_at_the_top_has_no_parent() -> None:
    top = Path(Path.cwd().anchor)
    assert list_folders(top).parent is None


def test_list_folders_refuses_a_missing_folder(tmp_path: Path) -> None:
    with pytest.raises(SwitchError, match="does not exist"):
        list_folders(tmp_path / "missing")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX folder permissions")
def test_list_folders_reports_a_folder_it_may_not_read(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("this user can read any folder")
        with pytest.raises(SwitchError, match="permission"):
            list_folders(locked)
    finally:
        locked.chmod(0o755)


def test_inspect_project_returns_the_configured_name(tmp_path: Path) -> None:
    current = _project(tmp_path / "current")
    other = _project(tmp_path / "other", name="Billing tests")

    assert inspect_project(other, current=current, platform="linux") == ProjectChoice(
        root=other, name="Billing tests"
    )


def test_inspect_project_needs_the_launcher_for_this_platform(tmp_path: Path) -> None:
    current = _project(tmp_path / "current")
    other = _project(tmp_path / "other", launcher="start.sh")

    with pytest.raises(SwitchError, match=r"no start\.cmd"):
        inspect_project(other, current=current, platform="win32")


def test_inspect_project_refuses_the_open_project(tmp_path: Path) -> None:
    current = _project(tmp_path / "current")

    with pytest.raises(SwitchError, match="already open"):
        inspect_project(current, current=current, platform="linux")


def test_inspect_project_refuses_a_folder_without_settings(tmp_path: Path) -> None:
    current = _project(tmp_path / "current")
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "start.sh").write_text("", encoding="utf-8")

    with pytest.raises(SwitchError, match=r"no automation\.yaml"):
        inspect_project(plain, current=current, platform="linux")


def test_inspect_project_refuses_a_missing_folder(tmp_path: Path) -> None:
    current = _project(tmp_path / "current")

    with pytest.raises(SwitchError, match="does not exist"):
        inspect_project(tmp_path / "missing", current=current, platform="linux")


def test_inspect_project_names_the_settings_problem(tmp_path: Path) -> None:
    current = _project(tmp_path / "current")
    broken = _project(tmp_path / "broken")
    (broken / "automation.yaml").write_text("name: Broken\nunknown: true\n", encoding="utf-8")

    with pytest.raises(SwitchError, match=r"automation\.yaml: unknown.*start\.sh"):
        inspect_project(broken, current=current, platform="linux")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows folder names cannot hold a line break")
def test_inspect_project_refuses_a_path_with_a_line_break(tmp_path: Path) -> None:
    current = _project(tmp_path / "current")
    other = _project(tmp_path / "line\nbreak")

    with pytest.raises(SwitchError, match="line break"):
        inspect_project(other, current=current, platform="linux")


def test_request_switch_writes_the_folder_for_a_posix_launcher(tmp_path: Path) -> None:
    target = tmp_path / "switch"
    target.write_bytes(b"left over text that is longer")
    root = tmp_path / "proj é & !x"

    request_switch(ProjectChoice(root=root, name="Shop"), target, platform="linux")

    assert target.read_bytes() == os.fsencode(root) + b"\n"


def test_request_switch_writes_utf8_with_crlf_for_the_windows_launcher(tmp_path: Path) -> None:
    target = tmp_path / "switch.txt"
    root = Path("C:/Users/tester/proj é 中 %x%")

    request_switch(ProjectChoice(root=root, name="Shop"), target, platform="win32")

    assert target.read_bytes() == f"{root}\r\n".encode()


def test_inspect_project_refuses_a_windows_network_path(tmp_path: Path) -> None:
    current = _project(tmp_path / "current")

    with pytest.raises(SwitchError, match="network share"):
        inspect_project(Path(r"\\server\share\shop"), current=current, platform="win32")


def test_inspect_project_refuses_a_launcher_that_is_a_folder(tmp_path: Path) -> None:
    current = _project(tmp_path / "current")
    other = tmp_path / "other"
    other.mkdir()
    (other / "automation.yaml").write_text("name: Other\n", encoding="utf-8")
    (other / "start.sh").mkdir()

    with pytest.raises(SwitchError, match=r"no start\.sh"):
        inspect_project(other, current=current, platform="linux")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows names are always valid UTF-16")
def test_list_folders_skips_names_the_page_cannot_show(tmp_path: Path) -> None:
    os.mkdir(os.fsencode(tmp_path) + b"/latin\xff")
    (tmp_path / "plain").mkdir()

    assert [entry.path.name for entry in list_folders(tmp_path).entries] == ["plain"]

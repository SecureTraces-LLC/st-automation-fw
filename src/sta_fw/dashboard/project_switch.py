"""Finding another project folder and handing it to the launcher that started this dashboard.

The launcher sets `STA_FW_SWITCH_FILE` to a file it reads after the dashboard closes. When the
file names a project folder, the launcher starts that project's own launcher, so the project runs
with the framework version locked in its own `uv.lock`.
"""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from sta_fw.config import ConfigError, load_project_settings

SWITCH_FILE_VAR = "STA_FW_SWITCH_FILE"
MAX_LISTED_FOLDERS = 500
_SKIPPED_ATTRIBUTES = stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM


class SwitchError(Exception):
    """A reason, fit to show on the page, why a folder cannot be listed or opened."""


@dataclass(frozen=True)
class FolderEntry:
    path: Path
    is_project: bool


@dataclass(frozen=True)
class FolderListing:
    folder: Path
    parent: Path | None
    entries: tuple[FolderEntry, ...]
    truncated: bool


@dataclass(frozen=True)
class ProjectChoice:
    root: Path
    name: str


def launcher_name(platform: str = sys.platform) -> str:
    return "start.cmd" if platform == "win32" else "start.sh"


def switch_file(environ: Mapping[str, str]) -> Path | None:
    """The file the launcher reads after the dashboard closes, or None without a launcher."""
    raw = environ.get(SWITCH_FILE_VAR, "")
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_absolute() else None


def absolute_folder(raw: str) -> Path:
    text = raw.strip()
    if not text:
        raise SwitchError("Enter a folder path.")
    return Path(os.path.abspath(Path(text).expanduser()))


def _is_project(folder: Path) -> bool:
    try:
        return (folder / "automation.yaml").is_file()
    except OSError:
        return False


def _shown_name(name: str) -> bool:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        # Bytes that are not UTF-8 decode to lone surrogates, which the page cannot send.
        return False
    return True


def _listed(entry: os.DirEntry[str]) -> bool:
    if entry.name.startswith(".") or not _shown_name(entry.name):
        return False
    try:
        if not entry.is_dir():
            return False
        return not getattr(entry.stat(), "st_file_attributes", 0) & _SKIPPED_ATTRIBUTES
    except OSError:
        return False


def list_folders(folder: Path) -> FolderListing:
    """The folders inside `folder`, test projects first, each group in name order."""
    if not folder.is_dir():
        raise SwitchError("This folder does not exist.")
    try:
        with os.scandir(folder) as scan:
            paths = [Path(entry.path) for entry in scan if _listed(entry)]
    except PermissionError:
        raise SwitchError("You do not have permission to open this folder.") from None
    except OSError:
        raise SwitchError("This folder cannot be read.") from None
    entries = sorted(
        (FolderEntry(path, _is_project(path)) for path in paths),
        key=lambda entry: (not entry.is_project, entry.path.name.casefold(), entry.path.name),
    )
    parent = folder.parent if folder.parent != folder else None
    return FolderListing(
        folder=folder,
        parent=parent,
        entries=tuple(entries[:MAX_LISTED_FOLDERS]),
        truncated=len(entries) > MAX_LISTED_FOLDERS,
    )


def _same_folder(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def inspect_project(folder: Path, *, current: Path, platform: str = sys.platform) -> ProjectChoice:
    """`folder` as a project this dashboard can hand over to, with its name from automation.yaml."""
    if platform == "win32" and str(folder).startswith("\\\\"):
        raise SwitchError(
            "The launcher cannot start from a path that begins with \\\\, such as a network share."
            " Use a drive-letter path instead, mapping the share to a drive letter if needed."
        )
    if not folder.is_dir():
        raise SwitchError("This folder does not exist.")
    if _same_folder(folder, current):
        raise SwitchError("This project is already open.")
    if not _is_project(folder):
        raise SwitchError("This folder is not a test project. It has no automation.yaml.")
    launcher = launcher_name(platform)
    if not (folder / launcher).is_file():
        raise SwitchError(f"This project has no {launcher}, so it cannot be opened from here.")
    if platform != "win32" and "\n" in str(folder):
        raise SwitchError("The launcher cannot open a folder whose path has a line break.")
    try:
        settings = load_project_settings(folder)
    except ConfigError as exc:
        raise SwitchError(
            f"The project settings cannot be read ({exc}). Start this project with its {launcher}"
            " to see the problem on Setup."
        ) from None
    return ProjectChoice(root=folder, name=settings.name)


def request_switch(choice: ProjectChoice, target: Path, *, platform: str = sys.platform) -> None:
    """Writes the project folder for the launcher to open once this dashboard has closed."""
    try:
        if platform == "win32":
            # The launcher reads the file under code page 65001, so UTF-8 keeps any name intact.
            data = f"{choice.root}\r\n".encode()
        else:
            data = os.fsencode(choice.root) + b"\n"
    except UnicodeEncodeError:
        raise SwitchError("The launcher cannot open a folder with this name.") from None
    with target.open("wb") as handle:
        handle.write(data)

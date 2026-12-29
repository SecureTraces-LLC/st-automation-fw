"""Scaffold a project from the files shipped with the framework."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections.abc import Callable
from contextlib import ExitStack, suppress
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path

from sta_fw import __version__
from sta_fw.config import ProjectSettings
from sta_fw.files import is_link_or_reparse


class TemplateError(Exception):
    """The project files could not be created."""


class _Directory:
    def __init__(self, path: Path, fd: int | None, close_handle: Callable[[], object]) -> None:
        self.path = path
        self.fd = fd
        self._close_handle: Callable[[], object] | None = close_handle

    def close(self) -> None:
        if self._close_handle is not None:
            self._close_handle()
            self._close_handle = None

    def child(self, name: str) -> str | Path:
        return name if self.fd is not None else self.path / name


def _refuse_link(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if is_link_or_reparse(info):
        raise TemplateError("The destination path contains a link or Windows junction")


def _refuse_links(path: Path) -> None:
    for component in (*reversed(path.parents), path):
        _refuse_link(component)


def _hold_windows_directory(path: Path) -> Callable[[], object]:
    if sys.platform != "win32":
        raise RuntimeError("Windows directory handles are only available on Windows")
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    close_handle = kernel.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL

    file_share_read = 1
    open_existing = 3
    open_reparse_point = 0x00200000
    backup_semantics = 0x02000000
    # Keeping the handle open without delete sharing pins each ancestor during the copy.
    handle = create_file(
        str(path),
        0,
        file_share_read,
        None,
        open_existing,
        open_reparse_point | backup_semantics,
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())

    try:
        _refuse_link(path)
        if not path.is_dir():
            raise NotADirectoryError(path)
    except BaseException:
        close_handle(handle)
        raise
    return lambda: close_handle(handle)


def _hold_directory(path: Path, parent: _Directory | None, handles: ExitStack) -> _Directory:
    if sys.platform == "win32":
        directory = _Directory(path, None, _hold_windows_directory(path))
    else:
        try:
            fd = os.open(
                path if parent is None else path.name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=None if parent is None else parent.fd,
            )
        except OSError:
            _refuse_links(path)
            raise
        directory = _Directory(path, fd, lambda: os.close(fd))
    handles.callback(directory.close)
    return directory


_RELEASE_REPOSITORY = "https://github.com/SecureTraces-LLC/st-automation-fw"


def framework_source(destination: Path, framework_path: Path | None) -> str:
    """The project's uv source for the framework: the release tag, or a local checkout.

    A local checkout is named relative to the project where it can be, so the two folders can
    move together or sit at the same place on another machine.
    """
    if framework_path is None:
        return f'{{ git = "{_RELEASE_REPOSITORY}", tag = "v{__version__}" }}'
    checkout = Path(os.path.abspath(framework_path))
    if not (checkout / "pyproject.toml").is_file() or not (checkout / "src" / "sta_fw").is_dir():
        raise TemplateError("The framework path is not a framework checkout")
    try:
        target = Path(os.path.relpath(checkout, destination)).as_posix()
    except ValueError:
        # Another drive on Windows has no relative path.
        target = checkout.as_posix()
    return f"{{ path = {json.dumps(target)}, editable = true }}"


def create_project(destination: Path, *, framework_path: Path | None = None) -> None:
    _refuse_links(destination.absolute())
    destination = Path(os.path.abspath(destination))
    try:
        ProjectSettings(name=destination.name)
    except ValueError:
        raise TemplateError("The folder name is not a valid project name") from None

    name = destination.name
    normalized = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    substitutions = {
        "automation.yaml": {"@PROJECT_NAME@": json.dumps(name, ensure_ascii=False)},
        "pyproject.toml": {
            "@PACKAGE_NAME@": f"{normalized or 'automation'}-cases",
            "@VERSION@": __version__,
            "@FRAMEWORK_SOURCE@": framework_source(destination, framework_path),
        },
    }
    template = files("sta_fw").joinpath("template")
    with ExitStack() as handles, ExitStack() as rollback:
        try:
            directory = _hold_directory(Path(destination.anchor), None, handles)
            for part in destination.parts[1:]:
                directory = _make_directory(directory, part, handles, rollback, exist_ok=True)
        except NotADirectoryError:
            raise TemplateError("The destination exists and is not a folder") from None

        _refuse_links(destination)
        if os.listdir(directory.path if directory.fd is None else directory.fd):
            raise TemplateError("The destination folder is not empty")

        # The first exclusive file creation prevents concurrent scaffolds from mixing files.
        config = template.joinpath("automation.yaml")
        _copy(config, directory, substitutions, handles, rollback)
        for entry in template.iterdir():
            if entry.name != config.name:
                _copy(entry, directory, substitutions, handles, rollback)
        rollback.pop_all()


def _copy(
    source: Traversable,
    directory: _Directory,
    substitutions: dict[str, dict[str, str]],
    handles: ExitStack,
    rollback: ExitStack,
) -> None:
    name = source.name.removesuffix(".tmpl")
    target = directory.child(name)
    if source.is_dir():
        child = _make_directory(directory, name, handles, rollback)
        for entry in source.iterdir():
            _copy(entry, child, substitutions, handles, rollback)
        return

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(target, flags, 0o666, dir_fd=directory.fd)
    with os.fdopen(fd, "wb") as output:
        rollback.callback(_remove_file, target, directory)
        if replacements := substitutions.get(name):
            contents = source.read_text(encoding="utf-8")
            for placeholder, value in replacements.items():
                contents = contents.replace(placeholder, value)
            output.write(contents.encode("utf-8"))
        else:
            with source.open("rb") as template_file:
                shutil.copyfileobj(template_file, output)
        if name == "start.sh" and directory.fd is not None:
            os.fchmod(fd, 0o755)


def _make_directory(
    parent: _Directory,
    name: str,
    handles: ExitStack,
    rollback: ExitStack,
    *,
    exist_ok: bool = False,
) -> _Directory:
    """Creates and holds `name` in `parent`; a failed scaffold removes it again only if it was
    created here."""
    target = parent.child(name)
    try:
        os.mkdir(target, dir_fd=parent.fd)
    except FileExistsError:
        if not exist_ok:
            raise
        return _hold_directory(parent.path / name, parent, handles)
    rollback.callback(_remove_directory, target, parent)
    child = _hold_directory(parent.path / name, parent, handles)
    # Closed before the removal: a held handle blocks removing the folder on Windows.
    rollback.callback(child.close)
    return child


def _remove_directory(target: str | Path, parent: _Directory) -> None:
    with suppress(OSError):
        os.rmdir(target, dir_fd=parent.fd)


def _remove_file(target: str | Path, parent: _Directory) -> None:
    with suppress(OSError):
        os.unlink(target, dir_fd=parent.fd)

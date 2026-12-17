"""Bounded child-process collection of a project's case catalogue."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import IO

from _pytest.config.findpaths import CONFIG_LOADERS_BY_NAME
from pydantic import TypeAdapter, ValidationError

from sta_fw.config import CHILD_ENV_ALLOWLIST
from sta_fw.files import (
    DEFAULT_MAX_FILE_BYTES,
    FileReadError,
    read_bytes_bounded,
    write_bytes_atomic,
)
from sta_fw.markers import CatalogueEntry
from sta_fw.processes import ProcessTree

_CATALOGUE_ADAPTER: TypeAdapter[list[CatalogueEntry]] = TypeAdapter(list[CatalogueEntry])
_READ_CHUNK_SIZE = 4096


class CatalogueError(Exception):
    def __init__(
        self,
        message: str,
        *,
        exit_code: int | None = None,
        output_tail: str = "",
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.output_tail = output_tail


def child_environment(environ: Mapping[str, str] = os.environ) -> dict[str, str]:
    env = {name: environ[name] for name in CHILD_ENV_ALLOWLIST if name in environ}
    env["PYTHONUTF8"] = "1"
    return env


class OutputTail:
    """The last `max_bytes` bytes read so far, readable while another thread is still reading."""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max(max_bytes, 0)
        self._buffer = bytearray()
        self._lock = threading.Lock()

    def feed(self, chunk: bytes) -> None:
        with self._lock:
            self._buffer += chunk
            excess = len(self._buffer) - self._max_bytes
            if excess > 0:
                del self._buffer[:excess]

    def value(self) -> bytes:
        with self._lock:
            return bytes(self._buffer)


def read_tail(stream: IO[bytes], max_bytes: int, tail: OutputTail | None = None) -> bytes:
    kept = OutputTail(max_bytes) if tail is None else tail
    while chunk := stream.read(_READ_CHUNK_SIZE):
        kept.feed(chunk)
    return kept.value()


def write_catalogue(path: Path, entries: Sequence[CatalogueEntry]) -> None:
    write_bytes_atomic(path, _CATALOGUE_ADAPTER.dump_json(list(entries)))


def read_catalogue_file(
    result_file: Path, *, max_result_bytes: int = DEFAULT_MAX_FILE_BYTES
) -> list[CatalogueEntry]:
    try:
        raw = read_bytes_bounded(result_file, max_bytes=max_result_bytes)
    except FileReadError as exc:
        if exc.reason in {"missing", "not_a_file"}:
            raise CatalogueError("Collection did not produce a catalogue file") from None
        if exc.reason == "too_large":
            raise CatalogueError(
                f"Collection catalogue exceeds the {max_result_bytes}-byte size limit"
            ) from None
        raise CatalogueError("Collection catalogue file could not be read") from None
    try:
        return _CATALOGUE_ADAPTER.validate_json(raw)
    except ValidationError, ValueError:
        raise CatalogueError("Collection produced an invalid catalogue file") from None


def find_project_pytest_config(project_root: Path) -> Path | None:
    # pytest's own loaders, in pytest's order, applied to this one folder only, so an ancestor's
    # config never applies and the choice matches what plain pytest does in the project.
    for name, loader in CONFIG_LOADERS_BY_NAME.items():
        candidate = project_root / name
        if not candidate.is_file():
            continue
        try:
            if loader(candidate) is not None:
                return candidate
        except Exception:
            # A broken config file is pytest's to report in the child.
            return candidate
    return None


def project_boundary_args(project_root: Path, scratch_dir: Path) -> list[str]:
    """pytest arguments that keep a child pytest inside `project_root` and its own config.

    `project_root` must be resolved. Without a project config, an empty ini is written in
    `scratch_dir`, which must exist and lie outside every repo.
    """
    project_config = find_project_pytest_config(project_root)
    if project_config is not None:
        config_file = project_config
    else:
        # Explicit empty ini stops pytest walking up to an ancestor folder's config.
        config_file = scratch_dir / "empty.ini"
        config_file.write_text("[pytest]\n", encoding="utf-8")
    return [
        f"--rootdir={project_root}",
        "-c",
        str(config_file),
        # Stops pytest's upward walk at the project even when the scratch folder's short (8.3)
        # name on Windows does not match the project's long path; also keeps parent conftests out.
        f"--confcutdir={project_root}",
    ]


def collect_catalogue(
    project_root: Path,
    *,
    python: str | Path = sys.executable,
    timeout_s: float = 60.0,
    max_result_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_output_bytes: int = 65_536,
    environ: Mapping[str, str] = os.environ,
) -> list[CatalogueEntry]:
    resolved_root = project_root.resolve()
    with tempfile.TemporaryDirectory(prefix="sta-fw-catalogue-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        result_file = tmp_path / "catalogue.json"
        cmd = [
            str(python),
            "-B",
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-s",
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            *project_boundary_args(resolved_root, tmp_path),
            f"--sta-fw-catalogue={result_file}",
        ]

        exit_code, output_tail = _run_collection(
            cmd,
            resolved_root,
            label="Collection",
            timeout_s=timeout_s,
            max_output_bytes=max_output_bytes,
            environ=environ,
        )
        # Exit code 5 is pytest's "no tests collected": a project with no cases yet.
        if exit_code not in (0, 5):
            detail = output_tail.strip()
            message = (
                f"Collection failed with exit code {exit_code}:\n{detail}"
                if detail
                else f"Collection failed with exit code {exit_code}"
            )
            raise CatalogueError(message, exit_code=exit_code, output_tail=output_tail)

        return read_catalogue_file(result_file, max_result_bytes=max_result_bytes)


def _run_collection(
    command: Sequence[str],
    project_root: Path,
    *,
    label: str,
    timeout_s: float,
    max_output_bytes: int,
    environ: Mapping[str, str],
) -> tuple[int, str]:
    try:
        tree = ProcessTree.start(
            command,
            cwd=project_root,
            env=child_environment(environ),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except OSError as exc:
        detail = exc.strerror or "unknown error"
        raise CatalogueError(f"Failed to start {label.lower()}: {detail}") from None

    timed_out = False
    exit_code = -1
    tail = OutputTail(max_output_bytes)
    reader: threading.Thread | None = None
    try:
        stdout = tree.stdout
        if stdout is None:
            tree.kill_tree()
            raise CatalogueError(f"Failed to capture {label.lower()} output")

        # Read incrementally, so the tail is there even if a process the child started keeps
        # the pipe open after the child is killed.
        def _consume(pipe: IO[bytes]) -> None:
            try:
                read_tail(pipe, max_output_bytes, tail)
            finally:
                pipe.close()

        reader = threading.Thread(target=_consume, args=(stdout,), daemon=True)
        reader.start()

        try:
            exit_code = tree.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            tree.kill_tree()
        else:
            tree.kill_leftovers()
    finally:
        if tree.poll() is None:
            tree.kill_tree()
        reader_done = True
        if reader is not None:
            reader.join(timeout=5.0)
            reader_done = not reader.is_alive()
        # A detached process the collection started may still hold the pipe; the daemon
        # reader keeps and closes it once that process ends.
        tree.close(close_streams=reader_done)

    output_tail = tail.value().decode("utf-8", errors="replace")
    if timed_out:
        raise CatalogueError(
            f"{label} timed out after {timeout_s:g}s",
            output_tail=output_tail,
        )
    return exit_code, output_tail


def collect_actions(
    project_root: Path,
    *,
    timeout_s: float = 60.0,
    max_result_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_output_bytes: int = 65_536,
    environ: Mapping[str, str] = os.environ,
) -> str:
    """Read app and action docstrings using the case collector's process and output limits."""
    with tempfile.TemporaryDirectory(prefix="sta-fw-actions-") as tmp_dir:
        result_file = Path(tmp_dir) / "actions.txt"
        command = [
            sys.executable,
            "-I",
            "-B",
            "-c",
            "from sta_fw.catalogue import _print_actions; raise SystemExit(_print_actions())",
            str(project_root.resolve()),
            str(result_file),
            str(max_result_bytes),
        ]
        code, tail = _run_collection(
            command,
            project_root.resolve(),
            label="Action catalogue",
            timeout_s=timeout_s,
            max_output_bytes=max_output_bytes,
            environ=environ,
        )
        if code != 0:
            raise CatalogueError(tail.strip() or "Could not read the action catalogue")
        try:
            return read_bytes_bounded(result_file, max_bytes=max_result_bytes).decode("utf-8")
        except FileReadError as exc:
            if exc.reason == "too_large":
                raise CatalogueError(_action_size_error(max_result_bytes)) from None
            raise CatalogueError("Could not read the action catalogue") from None


def _action_size_error(limit: int) -> str:
    return f"Action catalogue exceeds the {limit}-byte size limit"


def _print_actions() -> int:
    from contextlib import redirect_stdout
    from inspect import cleandoc, getdoc, getmembers_static, isfunction

    import pytest

    from sta_fw.apps import App, load_app_classes
    from sta_fw.config import ConfigError, load_project

    try:
        with redirect_stdout(sys.stderr):
            apps = load_app_classes(load_project(Path(sys.argv[1])))
    except (ConfigError, pytest.UsageError) as exc:
        print(exc)
        return 2
    limit = int(sys.argv[3])
    try:
        with Path(sys.argv[2]).open("xb") as output:

            def write_line(line: str) -> None:
                raw = f"{line}\n".encode()
                if output.tell() + len(raw) > limit:
                    raise CatalogueError(_action_size_error(limit))
                output.write(raw)

            for name, app in apps.items():
                write_line(name)
                if app.__doc__:
                    write_line(f"  {cleandoc(app.__doc__)}")
                for action, method in getmembers_static(app):
                    if action.startswith("_") or hasattr(App, action):
                        continue
                    function = (
                        method.__func__
                        if isinstance(method, staticmethod | classmethod)
                        else method
                    )
                    if isfunction(function):
                        write_line(f"  {action}()")
                        if doc := getdoc(function):
                            write_line(f"    {doc}")
    except CatalogueError as exc:
        print(exc)
        return 2
    return 0

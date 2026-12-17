"""Run confirmed Setup installs and stream bounded, masked text."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from queue import SimpleQueue
from typing import IO
from urllib.parse import unquote, urlsplit

from sta_fw.config import ConfigError, load_project
from sta_fw.masking import MAX_STORED_CHARS, Masker
from sta_fw.processes import ProcessTree
from sta_fw.runlock import try_file_lock
from sta_fw.secrets import secret_values
from sta_fw.setup_checks import (
    CheckResult,
    InstallFix,
    _setup_child_environment,
    check_allure_tools,
)
from sta_fw.tools import bun_install_home

INSTALL_TIMEOUT_SECONDS = 600.0
INSTALL_OUTPUT_CHARS = 16_384
_TRUNCATED = "[Installer output truncated]\n"
_PROXY_KEYS = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")
_INSTALL_KEYS = (*_PROXY_KEYS, "NO_PROXY", "no_proxy", "BUN_INSTALL")
_INSTALL_LOCK_FILENAME = ".sta-fw-install.lock"
_OUTPUT_DRAIN_SECONDS = 0.5
_INSTALL_LOCK = threading.Lock()
_install_revision = 0


def install_in_progress() -> bool:
    return _INSTALL_LOCK.locked()


def install_revision() -> int:
    return _install_revision


def install_outcome(fix: InstallFix, error: str | None, results: Sequence[CheckResult]) -> str:
    if error is not None:
        return error
    if any(check.name == fix.tool and check.status == "ok" for check in results):
        return f"{fix.tool} installation completed"
    return f"Setup could not verify {fix.tool} after installation. See installer output."


def _proxy_secrets(env: Mapping[str, str]) -> set[str]:
    values: set[str] = set()
    for key in _PROXY_KEYS:
        value = env.get(key, "")
        if not value:
            continue
        values.add(value)
        try:
            parts = urlsplit(value if "://" in value else f"//{value}")
        except ValueError:
            continue
        for part in (parts.username, parts.password):
            if part:
                values.update((part, unquote(part)))
    return values


def _read_install_output(
    pipe: IO[bytes],
    masker: Masker,
    output: SimpleQueue[str | OSError | None],
    stop: threading.Event,
) -> None:
    truncated = False
    remaining = INSTALL_OUTPUT_CHARS - len(_TRUNCATED)
    discard_line = False
    try:
        with pipe:
            while not stop.is_set() and (chunk := pipe.readline(MAX_STORED_CHARS + 1)):
                if discard_line or len(chunk) > MAX_STORED_CHARS:
                    # A partial line could end in the middle of a secret.
                    discard_line = not chunk.endswith(b"\n")
                    line = None
                else:
                    decoded = chunk.decode("utf-8", errors="replace")
                    plain = "".join(c for c in decoded if c.isprintable() or c in "\n\t")
                    line = masker.mask_whole(plain)
                if line is not None and len(line) <= remaining:
                    if line:
                        output.put(line)
                        remaining -= len(line)
                elif not truncated:
                    output.put(_TRUNCATED)
                    truncated = True
    except OSError as exc:
        output.put(exc)
    finally:
        output.put(None)


def _stream_install(
    tree: ProcessTree, masker: Masker, emit: Callable[[str], None], timeout: float
) -> int:
    pipe = tree.stdout
    if pipe is None:
        tree.kill_tree()
        tree.close()
        raise OSError("Could not capture installer output")
    output: SimpleQueue[str | OSError | None] = SimpleQueue()
    stop = threading.Event()
    errors: list[Exception] = []

    def deliver() -> None:
        try:
            while not stop.is_set():
                message = output.get()
                if message is None or stop.is_set():
                    return
                if isinstance(message, OSError):
                    raise message
                emit(message)
        except Exception as exc:
            errors.append(exc)

    reader = threading.Thread(
        target=_read_install_output, args=(pipe, masker, output, stop), daemon=True
    )
    sink = threading.Thread(target=deliver, daemon=True)
    try:
        sink.start()
        reader.start()
        code = tree.wait(timeout=timeout)
    except BaseException:
        tree.kill_tree()
        raise
    else:
        tree.kill_leftovers()
    finally:
        drain_deadline = time.monotonic() + _OUTPUT_DRAIN_SECONDS
        for worker in (reader, sink):
            if worker.ident is not None:
                worker.join(timeout=max(0.0, drain_deadline - time.monotonic()))
        stop.set()
        output.put(None)
        # A detached process could still hold stdout. The reader owns the pipe until EOF.
        tree.close(close_streams=not reader.is_alive())
    if errors:
        raise errors[0]
    return code


def run_install_fix(
    fix: InstallFix,
    project_root: Path,
    emit: Callable[[str], None],
    *,
    timeout: float = INSTALL_TIMEOUT_SECONDS,
    environ: Mapping[str, str] = os.environ,
) -> str | None:
    """Install one tool at a time and return the reason if the command failed."""
    global _install_revision
    if not _INSTALL_LOCK.acquire(blocking=False):
        return "Another installer is already running"
    attempted = False
    try:
        home = bun_install_home(environ, sys.platform)
        with try_file_lock(home.parent / _INSTALL_LOCK_FILENAME) as acquired:
            if not acquired:
                return "Another installer is already running"
            project = load_project(project_root)
            checks = check_allure_tools(project.settings.allure_report, environ=environ)
            if not any(check.install == fix for check in checks):
                return f"This {fix.tool} fix is no longer needed. Run Setup checks again."
            names = {
                name for config in project.environments.values() for name in config.declared_secrets
            }
            secret_names = {name.upper() for name in names}
            env = _setup_child_environment(environ=environ)
            env.update(
                {
                    key: environ[key]
                    for key in _INSTALL_KEYS
                    if key in environ and key.upper() not in secret_names
                }
            )
            if env.get("BUN_INSTALL"):
                env["BUN_INSTALL"] = str(home)
            known = set(secret_values(names, project.root, environ=environ).values())
            known.update(_proxy_secrets(env))
            # Mask each part of a multiline secret before streaming lines independently.
            known.update(part for value in tuple(known) for part in value.splitlines())
            masker = Masker(known, project.root, min_secret_chars=1)
            attempted = True
            with tempfile.TemporaryDirectory(prefix="sta-fw-install-") as directory:
                tree = ProcessTree.start(fix.argv, cwd=Path(directory), env=env)
                code = _stream_install(tree, masker, emit, timeout)
            if code:
                return f"{fix.tool} installation failed with exit code {code}"
            return None
    except ConfigError:
        return f"Could not start {fix.tool} installer because the project configuration changed"
    except subprocess.TimeoutExpired:
        return f"{fix.tool} installation timed out after {timeout:g} seconds"
    except FileNotFoundError:
        return f"Could not start {fix.tool} installer because its executable was not found"
    except PermissionError:
        return f"Could not run {fix.tool} installer because permission was denied"
    except BrokenPipeError:
        raise
    except OSError:
        return f"Could not run {fix.tool} installer because of an operating system error"
    finally:
        if attempted:
            _install_revision += 1
        _INSTALL_LOCK.release()

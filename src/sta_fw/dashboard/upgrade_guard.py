"""Keep an update of the framework from leaving a dashboard half old and half new.

The framework is installed editable, so pulling an update changes its files under a dashboard that
is already open: modules it has loaded stay old while anything it loads later, and every run it
starts, is new. The dashboard notices the change, says so on every page and starts no new run
until it is started again. A second start for the same project opens the dashboard that is already
running instead of a second one on the same work folder.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

import httpx

import sta_fw
from sta_fw.config import ConfigError
from sta_fw.files import write_bytes_atomic
from sta_fw.folders import local_app_data_folder

INSTANCE_PATH = "/sta-fw/instance"
UPDATED_MESSAGE = (
    "The test framework was updated while the dashboard was open. Let any run finish, then close "
    "this dashboard and start it again (start.cmd) to use the update."
)
_WATCHED_SUFFIXES = frozenset({".py", ".sql", ".css", ".js", ".html", ".jinja"})
_CHECK_EVERY_S = 5.0
_PROBE_TIMEOUT_S = 2.0


def code_fingerprint(package_dir: Path, extra_files: tuple[Path, ...] = ()) -> str:
    """A digest of the names, sizes and change times of the framework's files and the lock file."""
    digest = hashlib.sha256()
    files = sorted(
        path for path in package_dir.rglob("*") if path.suffix in _WATCHED_SUFFIXES
    ) + list(extra_files)
    for path in files:
        try:
            info = path.stat()
        except OSError:
            digest.update(f"{path}:missing\n".encode())
            continue
        digest.update(f"{path}:{info.st_size}:{info.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def _project_fingerprint(project_root: Path) -> str:
    return code_fingerprint(Path(sta_fw.__file__).parent, (project_root / "uv.lock",))


class UpdateWatch:
    """Whether the framework's files changed since this dashboard started."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._project_root: Path | None = None
        self._started = ""
        self._checked_at = 0.0
        self._changed = False

    def start(self, project_root: Path) -> str:
        with self._lock:
            self._project_root = project_root
            self._started = _project_fingerprint(project_root)
            self._checked_at = time.monotonic()
            self._changed = False
            return self._started

    @property
    def fingerprint(self) -> str:
        return self._started

    def changed(self) -> bool:
        with self._lock:
            if self._project_root is None or self._changed:
                return self._changed
            now = time.monotonic()
            if now - self._checked_at >= _CHECK_EVERY_S:
                self._checked_at = now
                self._changed = _project_fingerprint(self._project_root) != self._started
            return self._changed


UPDATE_WATCH = UpdateWatch()


@dataclass(frozen=True)
class RunningDashboard:
    port: int
    fingerprint: str

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"


def instance_file(project_root: Path) -> Path:
    key = hashlib.sha256(str(project_root.resolve()).encode("utf-8")).hexdigest()[:16]
    return local_app_data_folder() / "sta-fw" / "dashboards" / f"{key}.json"


def record_instance(project_root: Path, port: int, fingerprint: str) -> str:
    """Note this dashboard for later starts; returns the token its instance route answers."""
    token = secrets.token_urlsafe(24)
    data = {"pid": os.getpid(), "port": port, "fingerprint": fingerprint, "token": token}
    with contextlib.suppress(OSError, ConfigError):
        write_bytes_atomic(instance_file(project_root), json.dumps(data).encode("utf-8"))
    return token


def forget_instance(project_root: Path, token: str) -> None:
    with contextlib.suppress(OSError, ConfigError, ValueError):
        path = instance_file(project_root)
        if json.loads(path.read_text(encoding="utf-8")).get("token") == token:
            path.unlink()


def find_running(project_root: Path) -> RunningDashboard | None:
    """The dashboard already open for this project, confirmed by its own answer, or None."""
    try:
        data = json.loads(instance_file(project_root).read_text(encoding="utf-8"))
        port, token, fingerprint = int(data["port"]), str(data["token"]), str(data["fingerprint"])
    except OSError, ConfigError, ValueError, KeyError, TypeError:
        return None
    try:
        answer = httpx.get(
            f"http://127.0.0.1:{port}{INSTANCE_PATH}",
            timeout=_PROBE_TIMEOUT_S,
            headers={"Sec-Fetch-Site": "none"},
        )
    except httpx.HTTPError:
        return None
    if answer.status_code != 200 or answer.text != token:
        return None
    return RunningDashboard(port, fingerprint)


def start_problem(project_root: Path) -> tuple[RunningDashboard | None, str | None]:
    """A dashboard to open instead of starting one, or why this start must stop."""
    running = find_running(project_root)
    if running is None:
        return None, None
    if running.fingerprint != _project_fingerprint(project_root):
        return running, (
            f"An older dashboard for this project is still open at {running.url}. The framework "
            "was updated since it started. Close that dashboard (its window, or Ctrl+C), then "
            "start again."
        )
    return running, None

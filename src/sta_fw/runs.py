"""Run ids and the work-folder folder that holds a run's files while it runs."""

from __future__ import annotations

import getpass
import platform
import random
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

_NAME_DISALLOWED_RE = re.compile(r"[^A-Za-z0-9-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")
_MAX_NAME_LEN = 30
_RUN_STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
_SUFFIX_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
_SUFFIX_LEN = 6
_RUN_MONTH_RE = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])")
RUN_ID_RE = re.compile(
    r"^(?P<year>[0-9]{4})(?P<month>[0-9]{2})[0-9]{2}T[0-9]{6}Z_[A-Za-z0-9-]{1,30}_[a-z0-9]{6}$"
)
SERIAL_KEYS_FILENAME = "serial-keys.json"
_WORKER_INPUT_KEY = "sta_fw_run_id"
_RNG = random.SystemRandom()


@dataclass(frozen=True)
class RunContext:
    run_id: str
    files_dir: Path


RUN_KEY: pytest.StashKey[RunContext] = pytest.StashKey()


def current_machine() -> str:
    return platform.node() or "unknown"


def current_os_user() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        return "unknown"
    return user or "unknown"


def safe_name_part(name: str, *, fallback: str) -> str:
    """A user or machine name as letters, digits and single dashes, at most 30 characters."""
    cleaned = _MULTI_DASH_RE.sub("-", _NAME_DISALLOWED_RE.sub("-", name)).strip("-")
    cleaned = cleaned[:_MAX_NAME_LEN].strip("-")
    return cleaned or fallback


def safe_machine_name(name: str) -> str:
    return safe_name_part(name, fallback="machine")


def make_run_id(now: datetime, machine: str, rng: random.Random = _RNG) -> str:
    stamp = now.astimezone(UTC).strftime(_RUN_STAMP_FORMAT)
    suffix = "".join(rng.choice(_SUFFIX_ALPHABET) for _ in range(_SUFFIX_LEN))
    return f"{stamp}_{safe_machine_name(machine)}_{suffix}"


def is_run_id(value: str) -> bool:
    if RUN_ID_RE.fullmatch(value) is None:
        return False
    try:
        datetime.fromisoformat(value[:16])
    except ValueError:
        return False
    return True


def is_run_month(value: str) -> bool:
    return _RUN_MONTH_RE.fullmatch(value) is not None


def run_month(run_id: str) -> str:
    if not is_run_id(run_id):
        raise ValueError("not a run id")
    return f"{run_id[:4]}-{run_id[4:6]}"


def is_run_in_month(run_id: str, month: str) -> bool:
    return is_run_id(run_id) and run_month(run_id) == month


def run_started_at(run_id: str) -> datetime:
    """The UTC start time a run id carries; ValueError for anything that is not a run id."""
    if not is_run_id(run_id):
        raise ValueError("not a run id")
    stamp, _, _ = run_id.partition("_")
    return datetime.strptime(stamp, _RUN_STAMP_FORMAT).replace(tzinfo=UTC)


def run_files_dir(work_folder: Path, run_id: str) -> Path:
    return work_folder / "runs" / run_month(run_id) / run_id


def add_run_options(parser: pytest.Parser) -> None:
    group = parser.getgroup("sta-fw", "st-automation-fw options")
    group.addoption(
        "--run-id",
        action="store",
        default=None,
        metavar="ID",
        help="Run id given by the dashboard (default: a new one for this run)",
    )


class _RunIdToWorkers:
    def __init__(self, run_id: str) -> None:
        self._run_id = run_id

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node: object) -> None:
        workerinput: dict[str, object] = getattr(node, "workerinput")  # noqa: B009
        workerinput[_WORKER_INPUT_KEY] = self._run_id


def configure_run(
    config: pytest.Config, work_folder: Path, machine: str, now: datetime | None = None
) -> RunContext:
    raw: object = config.getoption("--run-id", default=None)
    workerinput: dict[str, object] | None = getattr(config, "workerinput", None)
    inherited = None if workerinput is None else workerinput.get(_WORKER_INPUT_KEY)
    if isinstance(inherited, str):
        run_id = inherited
    elif raw is not None:
        if not isinstance(raw, str) or not is_run_id(raw):
            raise pytest.UsageError("--run-id must look like 20261216T101500Z_MACHINE_k3f9qa")
        run_id = raw
    else:
        # One id per run: the controller makes it and hands it to every xdist worker.
        run_id = make_run_id(datetime.now(UTC) if now is None else now, machine)
    if workerinput is None and not config.pluginmanager.has_plugin("sta_fw_run_id"):
        config.pluginmanager.register(_RunIdToWorkers(run_id), name="sta_fw_run_id")
    context = RunContext(run_id=run_id, files_dir=run_files_dir(work_folder, run_id))
    config.stash[RUN_KEY] = context
    return context

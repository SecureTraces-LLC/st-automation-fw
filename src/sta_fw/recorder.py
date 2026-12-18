"""Local SQLite recording of runs, results, steps and per-worker fallback files."""

from __future__ import annotations

import contextlib
import json
import logging
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from sta_fw.catalogue import child_environment
from sta_fw.database import (
    DEFAULT_BUSY_TIMEOUT_MS,
    ConnectionFactory,
    connect_database,
    connect_readonly,
    format_utc_timestamp,
    has_table,
    write_transaction,
)
from sta_fw.files import write_bytes_atomic, write_inside
from sta_fw.markers import CatalogueEntry, scenario_from_file
from sta_fw.masking import Masker
from sta_fw.records import (
    CaseRecord,
    FailurePhase,
    FailureRecord,
    ResultStatus,
    RunState,
    StepRecord,
)
from sta_fw.runlock import run_lock_is_free
from sta_fw.runs import SERIAL_KEYS_FILENAME, is_run_id, run_files_dir

type Clock = Callable[[], datetime]
type WhichLookup = Callable[[str], str | None]
type GitCommandRunner = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]

_EXIT_OK = 0
_EXIT_TESTS_FAILED = 1
_EXIT_INTERRUPTED = 2
_EXIT_USAGE_ERROR = 4
_EXIT_NO_TESTS_COLLECTED = 5
_GIT_TIMEOUT_SECONDS = 5.0
_FALLBACK_PREFIX = "fallback_"
_FALLBACK_SUFFIX = ".jsonl"
_SAFE_WORKER_RE = re.compile(r"[^A-Za-z0-9_-]+")
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunMetadata:
    run_id: str
    machine: str
    user_name: str
    environment: str
    selection: str
    parallel_limit: int
    git_commit: str | None
    git_dirty: bool | None
    browser: str
    framework_version: str
    # None when unknown, as for a run whose browser never started.
    browser_visible: bool | None = None
    browser_mode: str | None = None


@dataclass(frozen=True)
class RunCounts:
    total: int = 0
    passed: int = 0
    failed: int = 0
    error: int = 0
    skipped: int = 0
    stopped: int = 0
    not_run: int = 0


def _default_clock() -> datetime:
    return datetime.now(UTC)


def _safe_worker_id(worker_id: str) -> str:
    cleaned = _SAFE_WORKER_RE.sub("_", worker_id).strip("_")
    return cleaned or "worker"


def _default_git_runner(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        list(args),
        cwd=cwd,
        env=child_environment(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
    )


def read_git_revision(
    project_root: Path,
    *,
    which: WhichLookup = shutil.which,
    run_command: GitCommandRunner = _default_git_runner,
) -> tuple[str | None, bool | None]:
    git_bin = which("git")
    if git_bin is None:
        return None, None
    try:
        head = run_command([git_bin, "rev-parse", "--verify", "HEAD"], project_root)
    except OSError, subprocess.TimeoutExpired:
        return None, None
    commit = head.stdout.strip()
    if head.returncode != 0 or not commit:
        return None, None
    try:
        status = run_command(
            [git_bin, "--no-optional-locks", "status", "--porcelain"],
            project_root,
        )
    except OSError, subprocess.TimeoutExpired:
        return commit, None
    if status.returncode != 0:
        return commit, None
    return commit, bool(status.stdout.strip())


def compute_run_outcome(
    counts: RunCounts,
    exit_code: int,
    *,
    masker: Masker,
    output_tail: str | None = None,
    stopped: bool = False,
    interrupted: bool | None = None,
    collection_failed: bool = False,
) -> tuple[RunState, str | None]:
    if stopped:
        return "stopped", None
    if interrupted is True:
        return "interrupted", None
    if exit_code == _EXIT_USAGE_ERROR:
        # A run refused before it could record its end (lock taken, bad selection) says why only
        # in pytest's output, which the runner passes here.
        if output_tail and output_tail.strip():
            return "error", masker.mask_error(output_tail.strip())
        return "error", "Usage error (exit code 4)"
    if collection_failed:
        return "error", "Collection failed"
    if interrupted is None and exit_code == _EXIT_INTERRUPTED:
        return "interrupted", None
    if exit_code == _EXIT_NO_TESTS_COLLECTED:
        return "error", "No cases were collected"
    # xdist ends a run stopped by -x or --maxfail with exit code 2 and no message; it is judged by
    # its cases. Ctrl-C sets interrupted, and pytest.exit() leaves its message in output_tail.
    stopped_by_maxfail = exit_code == _EXIT_INTERRUPTED and interrupted is False and not output_tail
    if exit_code not in (_EXIT_OK, _EXIT_TESTS_FAILED) and not stopped_by_maxfail:
        reason = (
            masker.mask_error(output_tail.strip())
            if output_tail and output_tail.strip()
            else f"pytest exited with code {exit_code}"
        )
        return "error", reason

    if counts.failed > 0 or counts.error > 0:
        return "failed", None
    if counts.stopped > 0:
        return "failed", "One or more cases stopped before finishing"
    if counts.total == 0 or (counts.passed == 0 and counts.skipped == 0):
        return "error", "No cases ran"
    if counts.passed == 0 and counts.skipped > 0:
        return "error", "Every case was skipped"
    return "passed", None


def _as_str(mapping: Mapping[str, object], key: str) -> str:
    value = mapping[key]
    if not isinstance(value, str):
        raise ValueError(f"Expected string for {key}")
    return value


def _as_opt_str(mapping: Mapping[str, object], key: str) -> str | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Expected string or null for {key}")
    return value


def _as_int(mapping: Mapping[str, object], key: str) -> int:
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Expected integer for {key}")
    return value


def _as_opt_int(mapping: Mapping[str, object], key: str) -> int | None:
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Expected integer or null for {key}")
    return value


def _as_str_list(mapping: Mapping[str, object], key: str) -> list[str]:
    value = mapping.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"Expected list of strings for {key}")
    return list(value)


def _as_pair_list(mapping: Mapping[str, object], key: str) -> list[tuple[str, str]]:
    value = mapping.get(key, [])
    if not isinstance(value, list):
        raise ValueError(f"Expected list of pairs for {key}")
    pairs: list[tuple[str, str]] = []
    for item in value:
        if (
            not isinstance(item, list)
            or len(item) != 2
            or not isinstance(item[0], str)
            or not isinstance(item[1], str)
        ):
            raise ValueError(f"Expected [key, value] string pair in {key}")
        pairs.append((item[0], item[1]))
    return pairs


def _as_step_dicts(mapping: Mapping[str, object], key: str) -> list[dict[str, object]]:
    value = mapping.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"Expected list of step objects for {key}")
    return list(value)


def _matching_failure(record: CaseRecord) -> FailureRecord | None:
    if record.status == "error":
        phases: tuple[FailurePhase, ...] = ("setup", "teardown")
    elif record.status == "failed":
        phases = ("case",)
    else:
        return None
    for failure in record.failures:
        if failure.phase in phases:
            return failure
    return None


def storable_text[T](value: T) -> T:
    """Text with every character UTF-8 cannot hold (a lone surrogate) written as an escape.

    A failure message or file name decoded with surrogateescape holds such characters, and
    sqlite3 and the UTF-8 fallback file both refuse them. Dicts and lists are converted inside.
    """
    if isinstance(value, str):
        return cast(T, value.encode("utf-8", "backslashreplace").decode("utf-8"))
    if isinstance(value, dict):
        return cast(T, {key: storable_text(item) for key, item in value.items()})
    if isinstance(value, list):
        return cast(T, [storable_text(item) for item in value])
    return value


def _parse_fallback_line(raw_line: bytes) -> dict[str, object] | None:
    try:
        parsed: object = json.loads(raw_line.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_fallback_events(raw_bytes: bytes) -> tuple[list[dict[str, object]], int]:
    """The events of a fallback file and the number of lines that are not one."""
    # Split strictly on LF bytes: str.splitlines() also splits on U+2028/U+2029 inside JSON text.
    lines = raw_bytes.split(b"\n")
    events: list[dict[str, object]] = []
    bad_lines = 0
    for raw_line in lines[:-1]:
        stripped = raw_line.strip(b" \t\r")
        if not stripped:
            continue
        event = _parse_fallback_line(stripped)
        if event is None:
            bad_lines += 1
        else:
            events.append(event)
    trailing = lines[-1].strip(b" \t\r")
    # Bytes after the last LF come from a torn write; they count only if already complete JSON.
    if trailing and (tail_event := _parse_fallback_line(trailing)) is not None:
        events.append(tail_event)
    return events, bad_lines


class RunRecorder:
    """Writes one run's catalogue snapshot, live steps, results and final summary to SQLite."""

    def __init__(
        self,
        db_path: Path,
        run_id: str,
        files_dir: Path,
        masker: Masker,
        *,
        worker_id: str = "main",
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        clock: Clock | None = None,
        connection_factory: ConnectionFactory | None = None,
    ) -> None:
        self._db_path = db_path
        self._run_id = run_id
        self._files_dir = files_dir
        self._masker = masker
        self._worker_id = _safe_worker_id(worker_id)
        self._busy_timeout_ms = busy_timeout_ms
        self._clock: Clock = _default_clock if clock is None else clock
        self._connection_factory = connection_factory
        self._end_recorded = False

    @property
    def end_recorded(self) -> bool:
        return self._end_recorded

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def files_dir(self) -> Path:
        return self._files_dir

    @property
    def fallback_path(self) -> Path:
        return self._files_dir / f"{_FALLBACK_PREFIX}{self._worker_id}{_FALLBACK_SUFFIX}"

    def now(self) -> datetime:
        return self._clock()

    def _connect(self) -> sqlite3.Connection:
        if self._connection_factory is not None:
            return self._connection_factory(self._db_path)
        return connect_database(self._db_path, busy_timeout_ms=self._busy_timeout_ms)

    def _connect_readonly(self) -> sqlite3.Connection:
        if self._connection_factory is not None:
            return self._connection_factory(self._db_path)
        return connect_readonly(self._db_path, busy_timeout_ms=self._busy_timeout_ms)

    def _mask(self, text: str) -> str:
        return storable_text(self._masker.mask(text))

    def _mask_error(self, text: str) -> str:
        return storable_text(self._masker.mask_error(text))

    def _masked_refs(self, refs: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
        return list(dict.fromkeys((ref_key, self._mask(ref_val)) for ref_key, ref_val in refs))

    def read_run_state(self) -> tuple[str, str | None] | None:
        if not self._db_path.exists():
            return None
        with contextlib.closing(self._connect_readonly()) as conn:
            if not has_table(conn, "runs"):
                return None
            row = conn.execute(
                "SELECT state, finished_at FROM runs WHERE run_id = ?",
                (self._run_id,),
            ).fetchone()
            if row is None:
                return None
            finished_at = None if row["finished_at"] is None else str(row["finished_at"])
            return str(row["state"]), finished_at

    def run_exists(self) -> bool:
        return self.read_run_state() is not None

    def create_run(self, metadata: RunMetadata) -> None:
        started_at = format_utc_timestamp(self._clock())
        git_dirty = None if metadata.git_dirty is None else int(metadata.git_dirty)
        with contextlib.closing(self._connect()) as conn, write_transaction(conn):
            conn.execute(
                "INSERT INTO runs ("
                "run_id, machine, user_name, environment, selection, parallel_limit, "
                "git_commit, git_dirty, browser, browser_visible, browser_mode, "
                "framework_version, started_at, state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    metadata.run_id,
                    self._mask(metadata.machine),
                    self._mask(metadata.user_name),
                    self._mask(metadata.environment),
                    self._mask(metadata.selection),
                    metadata.parallel_limit,
                    metadata.git_commit,
                    git_dirty,
                    self._mask(metadata.browser),
                    None if metadata.browser_visible is None else int(metadata.browser_visible),
                    metadata.browser_mode,
                    self._mask(metadata.framework_version),
                    started_at,
                    "running",
                ),
            )

    def upsert_catalogue(
        self,
        entries: Sequence[CatalogueEntry],
        *,
        mark_missing_removed: bool = False,
    ) -> None:
        current_keys: set[tuple[str, str]] = set()
        with contextlib.closing(self._connect()) as conn, write_transaction(conn):
            for entry in entries:
                key = (entry.case_id, entry.variant_id)
                current_keys.add(key)
                scenario = scenario_from_file(entry.file) or ""
                conn.execute(
                    "INSERT INTO cases ("
                    "case_id, variant_id, node_id, area, workflow, scenario, "
                    "area_title, workflow_title, scenario_title, case_title, "
                    "serial_key, serial_order, file, line, removed"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0) "
                    "ON CONFLICT(case_id, variant_id) DO UPDATE SET "
                    "node_id = excluded.node_id, "
                    "area = excluded.area, "
                    "workflow = excluded.workflow, "
                    "scenario = excluded.scenario, "
                    "area_title = excluded.area_title, "
                    "workflow_title = excluded.workflow_title, "
                    "scenario_title = excluded.scenario_title, "
                    "case_title = excluded.case_title, "
                    "serial_key = excluded.serial_key, "
                    "serial_order = excluded.serial_order, "
                    "file = excluded.file, "
                    "line = excluded.line, "
                    "removed = 0",
                    (
                        entry.case_id,
                        entry.variant_id,
                        entry.node_id,
                        entry.area,
                        entry.workflow,
                        scenario,
                        self._mask(entry.area_title),
                        self._mask(entry.workflow_title),
                        self._mask(entry.scenario_title),
                        self._mask(entry.case_title),
                        entry.serial_key,
                        entry.serial_order,
                        entry.file,
                        entry.line,
                    ),
                )
                conn.execute(
                    "DELETE FROM case_tags WHERE case_id = ? AND variant_id = ?",
                    key,
                )
                if entry.tags:
                    conn.executemany(
                        "INSERT INTO case_tags (case_id, variant_id, tag) VALUES (?, ?, ?)",
                        [(entry.case_id, entry.variant_id, tag) for tag in entry.tags],
                    )
                conn.execute(
                    "DELETE FROM case_refs WHERE case_id = ? AND variant_id = ?",
                    key,
                )
                masked_refs = self._masked_refs(entry.refs)
                if masked_refs:
                    conn.executemany(
                        "INSERT INTO case_refs (case_id, variant_id, key, value) "
                        "VALUES (?, ?, ?, ?)",
                        [
                            (entry.case_id, entry.variant_id, ref_key, ref_val)
                            for ref_key, ref_val in masked_refs
                        ],
                    )
                conn.execute(
                    "DELETE FROM case_apps WHERE case_id = ? AND variant_id = ?",
                    key,
                )
                if entry.apps:
                    conn.executemany(
                        "INSERT INTO case_apps (case_id, variant_id, app) VALUES (?, ?, ?)",
                        [(entry.case_id, entry.variant_id, app) for app in entry.apps],
                    )

            if mark_missing_removed:
                existing_rows = conn.execute(
                    "SELECT case_id, variant_id FROM cases WHERE removed = 0"
                ).fetchall()
                existing_keys = {
                    (str(row["case_id"]), str(row["variant_id"])) for row in existing_rows
                }
                removed_keys = existing_keys - current_keys
                if removed_keys:
                    conn.executemany(
                        "UPDATE cases SET removed = 1 WHERE case_id = ? AND variant_id = ?",
                        sorted(removed_keys),
                    )

    def seed_not_run_results(self, entries: Sequence[CatalogueEntry]) -> None:
        if not entries:
            return
        serial_file = self._files_dir / SERIAL_KEYS_FILENAME
        serial = [
            (entry.case_id, entry.variant_id, self._mask(entry.serial_key))
            for entry in entries
            if entry.serial_key is not None
        ]
        if serial or serial_file.exists():
            data = json.dumps(serial).encode("utf-8")
            write_inside(
                serial_file, self._db_path.parent, lambda path: write_bytes_atomic(path, data)
            )
        with contextlib.closing(self._connect()) as conn, write_transaction(conn):
            for entry in entries:
                scenario = scenario_from_file(entry.file) or ""
                conn.execute(
                    "INSERT INTO results ("
                    "run_id, case_id, variant_id, status, "
                    "area, workflow, scenario, "
                    "area_title, workflow_title, scenario_title, case_title"
                    ") VALUES (?, ?, ?, 'not run', ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(run_id, case_id, variant_id) DO UPDATE SET "
                    "area = CASE WHEN results.area = '' THEN excluded.area ELSE results.area END, "
                    "workflow = CASE WHEN results.workflow = '' THEN excluded.workflow "
                    "ELSE results.workflow END, "
                    "scenario = CASE WHEN results.scenario = '' THEN excluded.scenario "
                    "ELSE results.scenario END, "
                    "area_title = CASE WHEN results.area_title = '' THEN excluded.area_title "
                    "ELSE results.area_title END, "
                    "workflow_title = CASE WHEN results.workflow_title = '' "
                    "THEN excluded.workflow_title ELSE results.workflow_title END, "
                    "scenario_title = CASE WHEN results.scenario_title = '' "
                    "THEN excluded.scenario_title ELSE results.scenario_title END, "
                    "case_title = CASE WHEN results.case_title = '' THEN excluded.case_title "
                    "ELSE results.case_title END",
                    (
                        self._run_id,
                        entry.case_id,
                        entry.variant_id,
                        entry.area,
                        entry.workflow,
                        scenario,
                        self._mask(entry.area_title),
                        self._mask(entry.workflow_title),
                        self._mask(entry.scenario_title),
                        self._mask(entry.case_title),
                    ),
                )
                if entry.tags:
                    conn.executemany(
                        "INSERT OR IGNORE INTO result_tags (run_id, case_id, variant_id, tag) "
                        "VALUES (?, ?, ?, ?)",
                        [
                            (self._run_id, entry.case_id, entry.variant_id, tag)
                            for tag in entry.tags
                        ],
                    )
                masked_refs = self._masked_refs(entry.refs)
                if masked_refs:
                    conn.executemany(
                        "INSERT OR IGNORE INTO result_refs "
                        "(run_id, case_id, variant_id, key, value) VALUES (?, ?, ?, ?, ?)",
                        [
                            (self._run_id, entry.case_id, entry.variant_id, ref_key, ref_val)
                            for ref_key, ref_val in masked_refs
                        ],
                    )

    def _serialize_step(self, step: StepRecord, *, finished: bool) -> dict[str, object]:
        end_ts: str | None = None
        if step.end is not None:
            end_ts = format_utc_timestamp(step.end)
        elif finished:
            end_ts = format_utc_timestamp(self._clock())
        return {
            "step_order": step.order,
            "title": self._mask(step.title),
            "started_at": format_utc_timestamp(step.start),
            "finished_at": end_ts,
            "status": step.status,
            "eventually_attempts": step.eventually_attempts,
            "error_message": None if step.error is None else self._mask_error(step.error),
            "screenshots": list(step.screenshots),
        }

    def record_case_started(
        self,
        case_id: str,
        variant_id: str,
        started_at: datetime | None = None,
        *,
        entry: CatalogueEntry | None = None,
    ) -> None:
        ts = format_utc_timestamp(self._clock() if started_at is None else started_at)
        event: dict[str, object] = {
            "op": "case_started",
            "case_id": case_id,
            "variant_id": variant_id,
            "started_at": ts,
        }
        if entry is not None:
            event["area"] = entry.area
            event["workflow"] = entry.workflow
            event["scenario"] = scenario_from_file(entry.file) or ""
            event["area_title"] = self._mask(entry.area_title)
            event["workflow_title"] = self._mask(entry.workflow_title)
            event["scenario_title"] = self._mask(entry.scenario_title)
            event["case_title"] = self._mask(entry.case_title)
            event["tags"] = list(entry.tags)
            event["declared_apps"] = list(entry.apps)
            event["refs"] = [[k, v] for k, v in self._masked_refs(entry.refs)]
        self._write_or_fallback(event)

    def record_step_started(self, case_id: str, variant_id: str, step: StepRecord) -> None:
        payload = self._serialize_step(step, finished=False)
        payload["op"] = "step_started"
        payload["case_id"] = case_id
        payload["variant_id"] = variant_id
        self._write_or_fallback(payload)

    def record_step_finished(self, case_id: str, variant_id: str, step: StepRecord) -> None:
        payload = self._serialize_step(step, finished=True)
        payload["op"] = "step_finished"
        payload["case_id"] = case_id
        payload["variant_id"] = variant_id
        self._write_or_fallback(payload)

    def record_case_finished(
        self,
        entry: CatalogueEntry,
        record: CaseRecord,
        *,
        used_apps: Sequence[str] = (),
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        seed: int | None = None,
    ) -> None:
        status: ResultStatus = record.status
        matched = _matching_failure(record)
        failure_phase: FailurePhase | None = None if matched is None else matched.phase
        failure_message: str | None = None if matched is None else self._mask_error(matched.message)

        end_ts = format_utc_timestamp(self._clock() if finished_at is None else finished_at)
        start_ts = None if started_at is None else format_utc_timestamp(started_at)
        scenario = scenario_from_file(entry.file) or ""

        event: dict[str, object] = {
            "op": "case_finished",
            "case_id": entry.case_id,
            "variant_id": entry.variant_id,
            "status": status,
            "started_at": start_ts,
            "finished_at": end_ts,
            "failure_phase": failure_phase,
            "failure_message": failure_message,
            "area": entry.area,
            "workflow": entry.workflow,
            "scenario": scenario,
            "area_title": self._mask(entry.area_title),
            "workflow_title": self._mask(entry.workflow_title),
            "scenario_title": self._mask(entry.scenario_title),
            "case_title": self._mask(entry.case_title),
            "seed": seed,
            "traces": list(record.traces),
            "tags": list(entry.tags),
            "refs": [[k, v] for k, v in self._masked_refs(entry.refs)],
            "apps": sorted(set(used_apps)),
            "steps": [
                self._serialize_step(step, finished=step.end is not None) for step in record.steps
            ],
        }
        self._write_or_fallback(event)

    def _write_or_fallback(self, event: dict[str, object]) -> None:
        """Write one event, or append it to this worker's fallback file when the database fails.

        Raises OSError when the fallback file cannot be written either.
        """
        event = storable_text(event)
        try:
            with contextlib.closing(self._connect()) as conn, write_transaction(conn):
                self._apply_event(conn, event)
        except sqlite3.Error:
            self._append_fallback(event)

    def _append_fallback(self, event: dict[str, object]) -> None:
        self._files_dir.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(event, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
            "utf-8"
        )
        with self.fallback_path.open("ab") as handle:
            handle.write(payload)

    def _apply_step_upsert(
        self,
        conn: sqlite3.Connection,
        case_id: str,
        variant_id: str,
        step: Mapping[str, object],
        *,
        allow_update: bool,
    ) -> None:
        params = (
            self._run_id,
            case_id,
            variant_id,
            _as_int(step, "step_order"),
            _as_str(step, "title"),
            _as_str(step, "started_at"),
            _as_opt_str(step, "finished_at"),
            _as_str(step, "status"),
            _as_opt_int(step, "eventually_attempts"),
            _as_opt_str(step, "error_message"),
            json.dumps(_as_str_list(step, "screenshots"), separators=(",", ":")),
        )
        if not allow_update:
            conn.execute(
                "INSERT INTO steps ("
                "run_id, case_id, variant_id, step_order, title, started_at, "
                "finished_at, status, eventually_attempts, error_message, screenshots"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id, case_id, variant_id, step_order) DO NOTHING",
                params,
            )
            return
        conn.execute(
            "INSERT INTO steps ("
            "run_id, case_id, variant_id, step_order, title, started_at, "
            "finished_at, status, eventually_attempts, error_message, screenshots"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, case_id, variant_id, step_order) DO UPDATE SET "
            "title = excluded.title, "
            "started_at = excluded.started_at, "
            "finished_at = COALESCE(excluded.finished_at, steps.finished_at), "
            "status = excluded.status, "
            "eventually_attempts = excluded.eventually_attempts, "
            "error_message = excluded.error_message, "
            "screenshots = excluded.screenshots",
            params,
        )

    def _apply_event(self, conn: sqlite3.Connection, event: Mapping[str, object]) -> None:
        op = _as_str(event, "op")
        case_id = _as_str(event, "case_id")
        variant_id = _as_str(event, "variant_id")

        if op == "case_started":
            area = _as_opt_str(event, "area") or ""
            workflow = _as_opt_str(event, "workflow") or ""
            scenario = _as_opt_str(event, "scenario") or ""
            area_title = _as_opt_str(event, "area_title") or ""
            workflow_title = _as_opt_str(event, "workflow_title") or ""
            scenario_title = _as_opt_str(event, "scenario_title") or ""
            case_title = _as_opt_str(event, "case_title") or ""
            conn.execute(
                "INSERT INTO results ("
                "run_id, case_id, variant_id, status, started_at, "
                "area, workflow, scenario, "
                "area_title, workflow_title, scenario_title, case_title"
                ") VALUES (?, ?, ?, 'not run', ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id, case_id, variant_id) DO UPDATE SET "
                "started_at = COALESCE(results.started_at, excluded.started_at), "
                "area = CASE WHEN results.area = '' THEN excluded.area ELSE results.area END, "
                "workflow = CASE WHEN results.workflow = '' THEN excluded.workflow "
                "ELSE results.workflow END, "
                "scenario = CASE WHEN results.scenario = '' THEN excluded.scenario "
                "ELSE results.scenario END, "
                "area_title = CASE WHEN results.area_title = '' THEN excluded.area_title "
                "ELSE results.area_title END, "
                "workflow_title = CASE WHEN results.workflow_title = '' "
                "THEN excluded.workflow_title ELSE results.workflow_title END, "
                "scenario_title = CASE WHEN results.scenario_title = '' "
                "THEN excluded.scenario_title ELSE results.scenario_title END, "
                "case_title = CASE WHEN results.case_title = '' THEN excluded.case_title "
                "ELSE results.case_title END",
                (
                    self._run_id,
                    case_id,
                    variant_id,
                    _as_str(event, "started_at"),
                    area,
                    workflow,
                    scenario,
                    area_title,
                    workflow_title,
                    scenario_title,
                    case_title,
                ),
            )
            tags = list(dict.fromkeys(_as_str_list(event, "tags")))
            if tags:
                conn.executemany(
                    "INSERT OR IGNORE INTO result_tags (run_id, case_id, variant_id, tag) "
                    "VALUES (?, ?, ?, ?)",
                    [(self._run_id, case_id, variant_id, tag) for tag in tags],
                )
            refs = list(dict.fromkeys(_as_pair_list(event, "refs")))
            if refs:
                conn.executemany(
                    "INSERT OR IGNORE INTO result_refs "
                    "(run_id, case_id, variant_id, key, value) VALUES (?, ?, ?, ?, ?)",
                    [(self._run_id, case_id, variant_id, rk, rv) for rk, rv in refs],
                )
            # Finished cases replace these with the apps actually used.
            apps = list(dict.fromkeys(_as_str_list(event, "declared_apps")))
            if apps:
                conn.executemany(
                    "INSERT OR IGNORE INTO result_apps (run_id, case_id, variant_id, app) "
                    "SELECT run_id, case_id, variant_id, ? FROM results "
                    "WHERE run_id = ? AND case_id = ? AND variant_id = ? AND status = 'not run'",
                    [(app, self._run_id, case_id, variant_id) for app in apps],
                )
            return

        if op == "step_started":
            self._apply_step_upsert(conn, case_id, variant_id, event, allow_update=False)
            return

        if op == "step_finished":
            self._apply_step_upsert(conn, case_id, variant_id, event, allow_update=True)
            return

        if op == "case_finished":
            traces = _as_str_list(event, "traces")
            conn.execute(
                "INSERT INTO results ("
                "run_id, case_id, variant_id, status, started_at, finished_at, "
                "failure_phase, failure_message, area, workflow, scenario, "
                "area_title, workflow_title, scenario_title, case_title, seed"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id, case_id, variant_id) DO UPDATE SET "
                "status = excluded.status, "
                "started_at = COALESCE(results.started_at, excluded.started_at), "
                "finished_at = excluded.finished_at, "
                "failure_phase = excluded.failure_phase, "
                "failure_message = excluded.failure_message, "
                "area = excluded.area, "
                "workflow = excluded.workflow, "
                "scenario = excluded.scenario, "
                "area_title = excluded.area_title, "
                "workflow_title = excluded.workflow_title, "
                "scenario_title = excluded.scenario_title, "
                "case_title = excluded.case_title, "
                "seed = excluded.seed",
                (
                    self._run_id,
                    case_id,
                    variant_id,
                    _as_str(event, "status"),
                    _as_opt_str(event, "started_at"),
                    _as_opt_str(event, "finished_at"),
                    _as_opt_str(event, "failure_phase"),
                    _as_opt_str(event, "failure_message"),
                    _as_str(event, "area"),
                    _as_str(event, "workflow"),
                    _as_str(event, "scenario"),
                    _as_str(event, "area_title"),
                    _as_str(event, "workflow_title"),
                    _as_str(event, "scenario_title"),
                    _as_str(event, "case_title"),
                    _as_opt_int(event, "seed"),
                ),
            )
            key = (self._run_id, case_id, variant_id)
            conn.execute(
                "DELETE FROM result_tags WHERE run_id = ? AND case_id = ? AND variant_id = ?",
                key,
            )
            tags = list(dict.fromkeys(_as_str_list(event, "tags")))
            if tags:
                conn.executemany(
                    "INSERT INTO result_tags (run_id, case_id, variant_id, tag) "
                    "VALUES (?, ?, ?, ?)",
                    [(self._run_id, case_id, variant_id, tag) for tag in tags],
                )
            conn.execute(
                "DELETE FROM result_refs WHERE run_id = ? AND case_id = ? AND variant_id = ?",
                key,
            )
            refs = list(dict.fromkeys(_as_pair_list(event, "refs")))
            if refs:
                conn.executemany(
                    "INSERT INTO result_refs (run_id, case_id, variant_id, key, value) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [(self._run_id, case_id, variant_id, rk, rv) for rk, rv in refs],
                )
            conn.execute(
                "DELETE FROM result_apps WHERE run_id = ? AND case_id = ? AND variant_id = ?",
                key,
            )
            apps = _as_str_list(event, "apps")
            if apps:
                conn.executemany(
                    "INSERT INTO result_apps (run_id, case_id, variant_id, app) "
                    "VALUES (?, ?, ?, ?)",
                    [(self._run_id, case_id, variant_id, app) for app in apps],
                )
            conn.execute(
                "DELETE FROM result_traces WHERE run_id = ? AND case_id = ? AND variant_id = ?",
                key,
            )
            if traces:
                conn.executemany(
                    "INSERT INTO result_traces (run_id, case_id, variant_id, trace_order, path) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [
                        (self._run_id, case_id, variant_id, idx, trace_path)
                        for idx, trace_path in enumerate(traces, start=1)
                    ],
                )
            for step in _as_step_dicts(event, "steps"):
                self._apply_step_upsert(conn, case_id, variant_id, step, allow_update=True)
            return

        raise ValueError(f"Unknown fallback event operation: {op}")

    def merge_fallbacks(self) -> int:
        if not self._files_dir.is_dir():
            return 0
        fallback_files = sorted(
            path
            for path in self._files_dir.iterdir()
            if path.is_file()
            and path.name.startswith(_FALLBACK_PREFIX)
            and path.name.endswith(_FALLBACK_SUFFIX)
        )
        merged = 0
        for path in fallback_files:
            try:
                raw = path.read_bytes()
            except OSError:
                _LOG.warning("Could not read the recording fallback file %s", path.name)
                continue
            events, skipped = _parse_fallback_events(raw)
            if events:
                with contextlib.closing(self._connect()) as conn, write_transaction(conn):
                    for event in events:
                        if self._apply_fallback_event(conn, event):
                            merged += 1
                        else:
                            skipped += 1
            path.unlink()
            if skipped:
                _LOG.warning(
                    "Skipped %d unreadable line(s) of the recording fallback file %s",
                    skipped,
                    path.name,
                )
        return merged

    def _apply_fallback_event(self, conn: sqlite3.Connection, event: Mapping[str, object]) -> bool:
        """Apply one merged event on its own savepoint; False, writing nothing, if it is bad."""
        conn.execute("SAVEPOINT fallback_event")
        try:
            self._apply_event(conn, event)
        except KeyError, TypeError, ValueError, sqlite3.IntegrityError:
            conn.execute("ROLLBACK TO fallback_event")
            return False
        finally:
            conn.execute("RELEASE fallback_event")
        return True

    def _read_counts(self, conn: sqlite3.Connection) -> RunCounts:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM results WHERE run_id = ? GROUP BY status",
            (self._run_id,),
        ).fetchall()
        by_status = {str(row["status"]): int(row["cnt"]) for row in rows}
        passed = by_status.get("passed", 0)
        failed = by_status.get("failed", 0)
        error = by_status.get("error", 0)
        skipped = by_status.get("skipped", 0)
        stopped = by_status.get("stopped", 0)
        not_run = by_status.get("not run", 0)
        total = sum(by_status.values())
        return RunCounts(
            total=total,
            passed=passed,
            failed=failed,
            error=error,
            skipped=skipped,
            stopped=stopped,
            not_run=not_run,
        )

    def finish_run(
        self,
        exit_code: int,
        *,
        output_tail: str | None = None,
        stopped: bool = False,
        interrupted: bool | None = None,
        collection_failed: bool = False,
    ) -> tuple[RunState, str | None]:
        self._end_recorded = False
        try:
            self.merge_fallbacks()
            end_ts = format_utc_timestamp(self._clock())
            with contextlib.closing(self._connect()) as conn, write_transaction(conn):
                conn.execute(
                    "UPDATE results SET status = 'stopped', finished_at = ? "
                    "WHERE run_id = ? AND started_at IS NOT NULL AND finished_at IS NULL",
                    (end_ts, self._run_id),
                )
                counts = self._read_counts(conn)
                state, reason = compute_run_outcome(
                    counts,
                    exit_code,
                    masker=self._masker,
                    output_tail=output_tail,
                    stopped=stopped,
                    interrupted=interrupted,
                    collection_failed=collection_failed,
                )
                reason = storable_text(reason)
                conn.execute(
                    "UPDATE runs SET "
                    "finished_at = ?, state = ?, reason = ?, "
                    "total_count = ?, passed_count = ?, failed_count = ?, "
                    "error_count = ?, skipped_count = ?, stopped_count = ?, not_run_count = ? "
                    "WHERE run_id = ?",
                    (
                        end_ts,
                        state,
                        reason,
                        counts.total,
                        counts.passed,
                        counts.failed,
                        counts.error,
                        counts.skipped,
                        counts.stopped,
                        counts.not_run,
                        self._run_id,
                    ),
                )
            self._end_recorded = True
            return state, reason
        except Exception as exc:
            error_reason = self._mask_error(f"Failed to finalise run: {type(exc).__name__}: {exc}")
            end_ts = format_utc_timestamp(self._clock())
            try:
                with contextlib.closing(self._connect()) as conn, write_transaction(conn):
                    conn.execute(
                        "UPDATE runs SET state = 'error', reason = ?, finished_at = ? "
                        "WHERE run_id = ?",
                        (error_reason, end_ts, self._run_id),
                    )
                self._end_recorded = True
            except sqlite3.Error, OSError:
                self._end_recorded = False
            return "error", error_reason


def run_is_live(work_folder: Path, files_dir: Path) -> bool:
    """The starter holds this run's own lock through the handoff and finalisation."""
    return not run_lock_is_free(files_dir, base=work_folder)


def close_abandoned_runs(
    db_path: Path,
    work_folder: Path,
    masker: Masker,
    *,
    keep: str | None = None,
    clock: Clock = _default_clock,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    connection_factory: ConnectionFactory | None = None,
) -> list[str]:
    """Finalise every run still marked 'running' (except `keep`) as interrupted.

    The caller must hold the work folder's run lock. A run whose own lock (on its files folder) is
    held is live even so: its starter holds that lock while it hands the work folder's lock to
    pytest and until it has finalised the run.
    """
    if not db_path.exists():
        return []
    conn = (
        connection_factory(db_path)
        if connection_factory is not None
        else connect_readonly(db_path, busy_timeout_ms=busy_timeout_ms)
    )
    with contextlib.closing(conn):
        rows = conn.execute(
            "SELECT run_id FROM runs WHERE state = 'running' ORDER BY started_at, run_id"
        ).fetchall()
    candidates = [str(row["run_id"]) for row in rows if str(row["run_id"]) != keep]
    closed: list[str] = []
    for run_id in candidates:
        try:
            files_dir = run_files_dir(work_folder, run_id)
            if run_is_live(work_folder, files_dir):
                continue
            recorder = RunRecorder(
                db_path,
                run_id,
                files_dir,
                masker,
                busy_timeout_ms=busy_timeout_ms,
                clock=clock,
                connection_factory=connection_factory,
            )
            recorder.finish_run(_EXIT_INTERRUPTED, interrupted=True)
            ended = recorder.end_recorded
        except Exception:
            ended = False
        if ended:
            closed.append(run_id)
        else:
            # Run ids come from the database; one that is not a run id is never echoed.
            _LOG.warning(
                "Could not close abandoned run %s; it stays running until the next start",
                masker.mask(run_id) if is_run_id(run_id) else "with an invalid run id",
            )
    return closed

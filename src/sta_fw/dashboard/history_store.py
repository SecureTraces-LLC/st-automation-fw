"""Read finished runs and resolve the artifacts History can open from disk."""

from __future__ import annotations

import atexit
import os
import shutil
import sqlite3
import tempfile
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

from sta_fw.dashboard.catalogue_store import Pair
from sta_fw.database import check_database_files, connect_readonly, register_utc_timestamp
from sta_fw.files import open_unlinked_file, unlinked_file
from sta_fw.folders import Folders
from sta_fw.publish import (
    COMPLETE_FILENAME,
    RUN_JSON_FILENAME,
    STAGED_DIRNAME,
    DamagedRunError,
    SyncingRunError,
    read_run_manifest,
    verify_manifest_file,
)
from sta_fw.published_run import (
    ALLURE_REPORT_FILENAME,
    REPORT_FILENAME,
    PublishedFile,
    PublishedRun,
    is_path_variant_placeholder,
    redact_path_text,
)
from sta_fw.records import RESULT_STATUSES
from sta_fw.runs import current_machine, run_files_dir, run_month

_COUNTS = tuple((status, status.replace(" ", "_") + "_count") for status in RESULT_STATUSES)


@dataclass(frozen=True)
class HistoryRun:
    run_id: str
    started_at: datetime
    state: str
    selection: str
    environment: str
    machine: str
    source: str
    counts: tuple[tuple[str, int], ...]
    publish_state: str
    allure_reason: str | None
    traces: tuple[str, ...]
    publication_issue: bool
    can_rerun: bool
    run_json_sha256: str | None


@dataclass(frozen=True)
class ImportIssue:
    month: str
    run_id: str
    state: str
    reason: str


@dataclass(frozen=True)
class HistorySnapshot:
    runs: tuple[HistoryRun, ...] = ()
    issues: tuple[ImportIssue, ...] = ()
    page: int = 0
    total: int = 0


def _saved_traces(conn: sqlite3.Connection, runs: Collection[sqlite3.Row]) -> dict[str, list[str]]:
    machine = current_machine()
    own_ids = {
        str(row["run_id"]) for row in runs if row["source"] == "own" and row["machine"] == machine
    }
    if not own_ids:
        return {}
    traces: dict[str, list[str]] = defaultdict(list)
    marks = ", ".join("?" for _ in own_ids)
    for row in conn.execute(
        f"SELECT run_id, path FROM result_traces WHERE run_id IN ({marks}) "  # noqa: S608
        "ORDER BY case_id, variant_id, trace_order",
        tuple(own_ids),
    ):
        traces[row["run_id"]].append(row["path"])
    return traces


_FINISHED_RUNS = (
    "SELECT runs.*, EXISTS (SELECT 1 FROM published_run_issues AS issue"
    " WHERE issue.run_id = runs.run_id AND issue.month ="
    " substr(runs.run_id, 1, 4) || '-' || substr(runs.run_id, 5, 2)) AS publication_issue,"
    " EXISTS (SELECT 1 FROM results WHERE results.run_id = runs.run_id"
    " AND results.status IN ('failed', 'error')) AS can_rerun"
    " FROM runs WHERE state != 'running' AND finished_at IS NOT NULL"
)


def _history_run(row: sqlite3.Row, traces: Iterable[str]) -> HistoryRun:
    stamp = datetime.fromisoformat(row["started_at"])
    return HistoryRun(
        run_id=row["run_id"],
        started_at=stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp,
        state=row["state"],
        selection=row["selection"],
        environment=row["environment"],
        machine=row["machine"],
        source=row["source"],
        counts=tuple((label, row[column]) for label, column in _COUNTS),
        publish_state=row["publish_state"],
        allure_reason=row["allure_report_reason"],
        traces=tuple(dict.fromkeys(traces)),
        publication_issue=bool(row["publication_issue"]),
        can_rerun=bool(row["can_rerun"]),
        run_json_sha256=row["run_json_sha256"],
    )


def read_history(db_path: Path, *, page: int = 0, size: int = 20) -> HistorySnapshot:
    if size < 1:
        raise ValueError("History page size must be positive")
    if not check_database_files(db_path):
        return HistorySnapshot()
    with closing(connect_readonly(db_path)) as conn:
        register_utc_timestamp(conn)
        conn.execute("BEGIN")
        total = int(
            conn.execute(
                "SELECT count(*) FROM runs WHERE state != 'running' AND finished_at IS NOT NULL"
            ).fetchone()[0]
        )
        page = min(max(0, page), max(0, (total - 1) // size))
        rows = conn.execute(
            _FINISHED_RUNS
            + " ORDER BY utc_timestamp(started_at) DESC, run_id DESC LIMIT ? OFFSET ?",
            (size, page * size),
        ).fetchall()
        traces = _saved_traces(conn, rows)
        issues = tuple(
            ImportIssue(row["month"], row["run_id"], row["state"], row["reason"])
            for row in conn.execute(
                "SELECT month, run_id, state, reason FROM published_run_issues"
                " ORDER BY month DESC, run_id DESC"
            )
        )
    runs = tuple(_history_run(row, traces.get(row["run_id"], ())) for row in rows)
    return HistorySnapshot(runs, issues, page, total)


def read_history_run(db_path: Path, run_id: str) -> HistoryRun | None:
    """One finished run as History shows it, or None while it runs or when it is unknown."""
    if not check_database_files(db_path):
        return None
    with closing(connect_readonly(db_path)) as conn:
        row = conn.execute(_FINISHED_RUNS + " AND run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        traces = _saved_traces(conn, [row])
    return _history_run(row, traces.get(run_id, ()))


@dataclass(frozen=True)
class FailedSelection:
    pairs: tuple[Pair, ...]
    missing: tuple[Pair, ...]


def select_failed(db_path: Path, run_id: str, current: Collection[Pair]) -> FailedSelection:
    if not check_database_files(db_path):
        return FailedSelection((), ())
    with closing(connect_readonly(db_path)) as conn:
        rows = conn.execute(
            "SELECT r.case_id, r.variant_id, r.status, runs.source FROM results AS r"
            " JOIN runs USING (run_id) WHERE r.run_id = ?"
            " AND (runs.source = 'imported' OR r.status IN ('failed', 'error'))"
            " AND runs.state != 'running' AND runs.finished_at IS NOT NULL"
            " ORDER BY r.case_id, r.variant_id",
            (run_id,),
        ).fetchall()
    return _match_rows(rows, current, failed_only=True)


def missing_tests(
    db_path: Path, run_ids: Collection[str], current: Collection[Pair]
) -> dict[str, tuple[int, int]]:
    """For each run with tests no longer in `current`: how many are gone, of how many."""
    if not run_ids or not check_database_files(db_path):
        return {}
    marks = ", ".join("?" for _ in run_ids)
    with closing(connect_readonly(db_path)) as conn:
        rows = conn.execute(
            "SELECT r.run_id, r.case_id, r.variant_id, r.status, runs.source"  # noqa: S608
            f" FROM results AS r JOIN runs USING (run_id) WHERE r.run_id IN ({marks})"
            " ORDER BY r.run_id, r.case_id, r.variant_id",
            tuple(run_ids),
        ).fetchall()
    by_run: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        by_run[row["run_id"]].append(row)
    counts = {}
    for run_id, run_rows in by_run.items():
        gone = len(_match_rows(run_rows, current, failed_only=False).missing)
        if gone:
            counts[run_id] = (gone, len(run_rows))
    return counts


def _match_rows(
    rows: Sequence[sqlite3.Row], current: Collection[Pair], *, failed_only: bool
) -> FailedSelection:
    """Match a run's results to the current cases; imported path variants match by case."""
    placeholders = Counter(
        row["case_id"]
        for row in rows
        if row["source"] == "imported" and is_path_variant_placeholder(row["variant_id"])
    )
    current_pairs = set(current)
    path_variants: dict[str, list[Pair]] = defaultdict(list)
    for case_id, variant_id in current_pairs:
        if case_id in placeholders and redact_path_text(variant_id) != variant_id:
            path_variants[case_id].append((case_id, variant_id))

    selected: list[Pair] = []
    missing: list[Pair] = []
    for row in rows:
        if failed_only and row["status"] not in ("failed", "error"):
            continue
        pair: Pair = (row["case_id"], row["variant_id"])
        case_id, variant_id = pair
        match = pair if pair in current_pairs else None
        if row["source"] == "imported" and is_path_variant_placeholder(variant_id):
            candidates = path_variants[case_id]
            if candidates:
                # Numbers depend on the original selection and can also be literal variant ids.
                match = (
                    candidates[0]
                    if match is None and len(candidates) == 1 and placeholders[case_id] == 1
                    else None
                )
        if match is None:
            missing.append(pair)
        else:
            selected.append(match)
    return FailedSelection(tuple(selected), tuple(missing))


class HistoryFileError(OSError):
    """An artifact is unavailable for this run."""


def _report_location(folders: Folders, entry: HistoryRun) -> tuple[Path, Path]:
    run = run_files_dir(Path(), entry.run_id)
    if entry.publish_state == "published" and not entry.publication_issue:
        return folders.output_root, folders.output.name / run
    if entry.publish_state == "not published" and entry.source == "own":
        return folders.work, run / STAGED_DIRNAME
    raise HistoryFileError("Report files are unavailable for this run")


def resolve_report(folders: Folders, entry: HistoryRun) -> Path:
    base, folder = _report_location(folders, entry)
    return unlinked_file(base, folder / REPORT_FILENAME)


def _accepted_manifest(
    base: Path, folder: Path, entry: HistoryRun, project_name: str
) -> PublishedRun:
    manifest_path = unlinked_file(base, folder / RUN_JSON_FILENAME)
    if entry.publish_state == "not published":
        unlinked_file(base, folder / COMPLETE_FILENAME)
    try:
        snapshot, digest = read_run_manifest(
            manifest_path, project_name, run_month(entry.run_id), entry.run_id, base=base
        )
    except DamagedRunError, SyncingRunError:
        raise HistoryFileError("The report does not have a valid manifest") from None
    if entry.publish_state == "published" and digest != entry.run_json_sha256:
        raise HistoryFileError("The report's manifest differs from the accepted manifest")
    return snapshot


def report_manifest(
    folders: Folders, entry: HistoryRun, project_name: str
) -> tuple[Path, Path, PublishedRun]:
    """The base, the report folder below it and its accepted manifest, for reading report files."""
    base, folder = _report_location(folders, entry)
    return base, folder, _accepted_manifest(base, folder, entry, project_name)


def resolve_allure_report(folders: Folders, entry: HistoryRun, project_name: str) -> Path:
    base, folder = _report_location(folders, entry)
    path = unlinked_file(base, folder / ALLURE_REPORT_FILENAME)
    for manifest_entry in _accepted_manifest(base, folder, entry, project_name).manifest:
        if manifest_entry.path == ALLURE_REPORT_FILENAME:
            try:
                verify_manifest_file(path, manifest_entry, base=base)
            except DamagedRunError, SyncingRunError:
                raise HistoryFileError("The Allure report does not match its manifest") from None
            return path
    raise HistoryFileError("The Allure report is not listed in the manifest")


@cache
def _report_copy_root() -> Path:
    directory = tempfile.TemporaryDirectory(prefix="sta-fw-reports-")
    atexit.register(directory.cleanup)
    return Path(directory.name)


def _copy_manifest_file(base: Path, source: Path, target: Path, entry: PublishedFile) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with open_unlinked_file(source, base=base) as reader, target.open("xb") as writer:
        if os.fstat(reader.fileno()).st_size != entry.size:
            raise HistoryFileError("The report files do not match their manifest")
        remaining = entry.size + 1
        while remaining and (chunk := reader.read(min(remaining, 1024 * 1024))):
            writer.write(chunk)
            remaining -= len(chunk)
    try:
        verify_manifest_file(target, entry, base=target.parent)
    except DamagedRunError, SyncingRunError:
        raise HistoryFileError("The report files do not match their manifest") from None


def prepare_report_to_open(
    folders: Folders, entry: HistoryRun, project_name: str, *, allure: bool = False
) -> Path:
    if entry.publish_state != "published":
        if allure:
            return resolve_allure_report(folders, entry, project_name)
        return resolve_report(folders, entry)

    base, folder = _report_location(folders, entry)
    filename = ALLURE_REPORT_FILENAME if allure else REPORT_FILENAME
    unlinked_file(base, folder / filename)
    snapshot = _accepted_manifest(base, folder, entry, project_name)
    if not any(item.path == filename for item in snapshot.manifest):
        raise HistoryFileError("The report is not listed in the manifest")
    private = Path(tempfile.mkdtemp(dir=_report_copy_root()))
    try:
        for item in snapshot.manifest:
            if item.path == filename or (not allure and item.path.startswith("artifacts/")):
                source = unlinked_file(base, folder / item.path)
                _copy_manifest_file(base, source, private / item.path, item)
    except BaseException:
        shutil.rmtree(private, ignore_errors=True)
        raise
    return private / filename


def resolve_trace(folders: Folders, entry: HistoryRun, trace: str) -> Path:
    relative = Path(trace)
    if (
        entry.source != "own"
        or entry.machine != current_machine()
        or trace not in entry.traces
        or len(relative.parts) != 2
        or relative.parts[0] != "traces"
        or trace != relative.as_posix()
        or ":" in trace
        or relative.suffix.lower() != ".zip"
    ):
        raise HistoryFileError("Trace is unavailable for this run")
    return unlinked_file(folders.work, run_files_dir(Path(), entry.run_id) / relative)

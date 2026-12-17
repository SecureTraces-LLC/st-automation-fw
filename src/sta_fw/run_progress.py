"""Read the recorded status and case progress of a run."""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sta_fw.database import connect_readonly
from sta_fw.files import FileReadError, read_bytes_bounded, unlinked_file
from sta_fw.records import RESULT_STATUSES
from sta_fw.runs import SERIAL_KEYS_FILENAME, run_files_dir

# "running" is shown for a started case whose stored result is still "not run".
COUNT_ORDER = ("running", *RESULT_STATUSES)
UNFINISHED = frozenset({"running", "not run"})


@dataclass(frozen=True)
class CaseProgress:
    case_id: str
    variant_id: str
    title: str
    status: str
    current_step: str | None


@dataclass(frozen=True)
class RunSnapshot:
    run_id: str
    state: str
    reason: str | None
    publish_state: str
    publish_reason: str | None
    backup_note: str | None
    environment: str
    selection: str
    started_at: datetime
    finished_at: datetime | None
    counts: tuple[tuple[str, int], ...]
    cases: tuple[CaseProgress, ...]
    serial_keys: tuple[str, ...]

    @property
    def finished(self) -> bool:
        return self.state != "running"

    @property
    def finished_count(self) -> int:
        return sum(count for status, count in self.counts if status not in UNFINISHED)

    def elapsed(self, now: datetime) -> timedelta:
        end = self.finished_at if self.finished_at is not None else now
        return end - self.started_at


@dataclass(frozen=True)
class EndNotes:
    """Why a run's end could not be recorded, and why its backup was skipped or failed."""

    end_note: str | None = None
    backup_note: str | None = None

    def lines(self) -> tuple[str, ...]:
        return tuple(note for note in (self.end_note, self.backup_note) if note)


def end_notes(snapshot: RunSnapshot | None, starter: EndNotes | None = None) -> EndNotes:
    """The notes of an ended run, as the CLI and the Run page show them.

    Only the run's starter knows an end it could not record. The backup note is the run
    history's, unless the starter holds a newer one it may not have been able to store.
    """
    starter = starter or EndNotes()
    history_note = None if snapshot is None else snapshot.backup_note
    return EndNotes(starter.end_note, starter.backup_note or history_note)


def _parse_utc(text: str) -> datetime:
    parsed = datetime.fromisoformat(text)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _read_serial_keys(work: Path, run_id: str) -> dict[tuple[str, str], str]:
    try:
        relative = run_files_dir(Path(), run_id) / SERIAL_KEYS_FILENAME
        path = unlinked_file(work, relative)
        rows: object = json.loads(read_bytes_bounded(path))
    except OSError, FileReadError, ValueError:
        return {}
    if not isinstance(rows, list):
        return {}
    keys: dict[tuple[str, str], str] = {}
    for row in rows:
        if isinstance(row, list) and len(row) == 3 and all(isinstance(s, str) for s in row):
            keys[row[0], row[1]] = row[2]
    return keys


def read_run_snapshot(db_path: Path, run_id: str) -> RunSnapshot | None:
    if not db_path.is_file():
        return None
    with contextlib.closing(connect_readonly(db_path)) as conn:
        conn.execute("BEGIN")
        run = conn.execute(
            "SELECT state, reason, publish_state, publish_reason, backup_note,"
            " environment, selection, started_at, finished_at "
            "FROM runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if run is None:
            return None
        results = conn.execute(
            "SELECT case_id, variant_id, case_title, status, started_at, finished_at "
            "FROM results WHERE run_id = ? ORDER BY rowid",
            (run_id,),
        ).fetchall()
        # SQLite takes the bare `title` from the row that holds MAX(step_order).
        open_steps = {
            (str(row["case_id"]), str(row["variant_id"])): str(row["title"])
            for row in conn.execute(
                "SELECT case_id, variant_id, title, MAX(step_order) AS step_order FROM steps "
                "WHERE run_id = ? AND finished_at IS NULL GROUP BY case_id, variant_id",
                (run_id,),
            )
        }
    serial = _read_serial_keys(db_path.parent, run_id) if run["state"] == "running" else {}
    counts = dict.fromkeys(COUNT_ORDER, 0)
    cases: list[CaseProgress] = []
    serial_keys: set[str] = set()
    for row in results:
        pair = (str(row["case_id"]), str(row["variant_id"]))
        status = str(row["status"])
        if status == "not run" and row["started_at"] is not None and row["finished_at"] is None:
            status = "running"
            if pair in serial:
                serial_keys.add(serial[pair])
        counts[status] = counts.get(status, 0) + 1
        cases.append(
            CaseProgress(
                case_id=pair[0],
                variant_id=pair[1],
                title=str(row["case_title"]),
                status=status,
                current_step=open_steps.get(pair) if status == "running" else None,
            )
        )
    return RunSnapshot(
        run_id=run_id,
        state=str(run["state"]),
        reason=None if run["reason"] is None else str(run["reason"]),
        publish_state=str(run["publish_state"]),
        publish_reason=None if run["publish_reason"] is None else str(run["publish_reason"]),
        backup_note=None if run["backup_note"] is None else str(run["backup_note"]),
        environment=str(run["environment"]),
        selection=str(run["selection"]),
        started_at=_parse_utc(str(run["started_at"])),
        finished_at=None if run["finished_at"] is None else _parse_utc(str(run["finished_at"])),
        counts=tuple((status, count) for status, count in counts.items() if count),
        cases=tuple(cases),
        serial_keys=tuple(sorted(serial_keys)),
    )

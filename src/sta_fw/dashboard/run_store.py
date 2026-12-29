"""The Run page's data: the runs this dashboard started, and a run's live progress."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Protocol

from sta_fw.database import connect_readonly, database_path, register_utc_timestamp
from sta_fw.recorder import run_is_live
from sta_fw.run_progress import EndNotes, RunSnapshot
from sta_fw.run_request import RunStartError
from sta_fw.runs import is_run_id, run_files_dir

_LOG = logging.getLogger(__name__)

_STATE_WORDS: dict[str, str] = {
    "running": "is running",
    "passed": "passed",
    "failed": "failed",
    "error": "ended with an error",
    "stopped": "was stopped",
    "interrupted": "was interrupted",
}


class LiveRun(Protocol):
    @property
    def run_id(self) -> str: ...

    @property
    def end_note(self) -> str | None: ...

    @property
    def backup_note(self) -> str | None: ...

    def poll(self) -> bool: ...

    def stop(self) -> str: ...


class RunRegistry:
    """The runs started from this dashboard process, so a reloaded page can still stop its run."""

    def __init__(self) -> None:
        self._runs: dict[str, LiveRun] = {}
        # Kept after a run is pruned, so a page reloaded later still shows them.
        self._end_notes: dict[str, EndNotes] = {}
        self._lock = threading.Condition()
        self._pending = 0
        self._closing = False

    def start[T: LiveRun, **P](
        self, launch: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        with self._lock:
            if self._closing:
                raise RunStartError("The dashboard is closing")
            self._pending += 1
        try:
            live = launch(*args, **kwargs)
            self.register(live)
            return live
        finally:
            with self._lock:
                self._pending -= 1
                self._lock.notify_all()

    def register(self, run: LiveRun) -> None:
        with self._lock:
            self._runs[run.run_id] = run

    def _prune_finished(self) -> None:
        for run_id, run in list(self._runs.items()):
            if not run.poll():
                del self._runs[run_id]
                notes = EndNotes(run.end_note, run.backup_note)
                if notes != EndNotes():
                    self._end_notes[run_id] = notes

    def get(self, run_id: str) -> LiveRun | None:
        with self._lock:
            self._prune_finished()
            return self._runs.get(run_id)

    def end_notes(self, run_id: str) -> EndNotes | None:
        """The notes of an ended run this dashboard started, if its end or backup went wrong."""
        with self._lock:
            self._prune_finished()
            return self._end_notes.get(run_id)

    def current_run_id(self) -> str | None:
        with self._lock:
            self._prune_finished()
            return next(reversed(self._runs), None)

    def going(self) -> list[LiveRun]:
        with self._lock:
            self._prune_finished()
            return list(self._runs.values())

    def close_if_idle(self) -> bool:
        """Refuses new starts when no run is going or starting and the dashboard is not already
        closing; False changes nothing."""
        with self._lock:
            self._prune_finished()
            if self._closing or self._runs or self._pending:
                return False
            self._closing = True
            return True

    def reopen(self) -> None:
        with self._lock:
            self._closing = False

    @property
    def closing(self) -> bool:
        with self._lock:
            return self._closing

    def close(self) -> list[LiveRun]:
        with self._lock:
            self._closing = True
            self._lock.wait_for(lambda: self._pending == 0)
        return self.going()


RUNS = RunRegistry()


def newest_running_run_id(work_folder: Path, machine: str) -> str | None:
    """The newest running row of this machine whose own run lock is held."""
    db_path = database_path(work_folder)
    if not db_path.is_file():
        return None
    with contextlib.closing(connect_readonly(db_path)) as conn:
        register_utc_timestamp(conn)
        rows = conn.execute(
            "SELECT run_id FROM runs WHERE state = 'running' AND source = 'own' AND machine = ?"
            " ORDER BY utc_timestamp(started_at) DESC, run_id DESC",
            (machine,),
        ).fetchall()
    for row in rows:
        run_id = str(row["run_id"])
        if is_run_id(run_id) and run_is_live(work_folder, run_files_dir(work_folder, run_id)):
            return run_id
    return None


@dataclass(frozen=True)
class StopOutcome:
    still_going: bool
    problem: str | None = None


def stop_registered_run(registry: RunRegistry, run_id: str) -> StopOutcome:
    """Stops a run this dashboard started; a failure is reported, never raised."""
    live = registry.get(run_id)
    if live is None:
        return StopOutcome(
            still_going=False, problem="You can only stop runs started in this dashboard."
        )
    try:
        live.stop()
    except Exception as exc:
        _LOG.debug("Stopping a run failed: %s", type(exc).__name__)
        try:
            going = live.poll()
        except Exception:
            going = True
        hint = " Select Stop to try again." if going else ""
        return StopOutcome(still_going=going, problem=f"Could not stop the run.{hint}")
    return StopOutcome(still_going=registry.get(run_id) is not None)


def _stop_quietly(live: LiveRun) -> None:
    # A failed Stop leaves the run going, which the caller sees and reports.
    with contextlib.suppress(Exception):
        live.stop()


def stop_started_runs(runs: Sequence[LiveRun], timeout_s: float) -> tuple[list[str], list[str]]:
    """Stops every run this dashboard started that is still going, waiting at most `timeout_s`.

    Returns the ids of the runs that ended and of those still going when the wait ran out.
    """
    stoppers = [
        threading.Thread(target=_stop_quietly, args=(live,), name=f"sta-fw-stop-{live.run_id}")
        for live in runs
    ]
    for stopper in stoppers:
        stopper.daemon = True
        stopper.start()
    deadline = time.monotonic() + timeout_s
    for stopper in stoppers:
        stopper.join(max(deadline - time.monotonic(), 0.0))
    ended: list[str] = []
    left: list[str] = []
    for live in runs:
        try:
            going = live.poll()
        except Exception:
            going = True
        (left if going else ended).append(live.run_id)
    return ended, left


def format_elapsed(elapsed: timedelta) -> str:
    seconds = max(int(elapsed.total_seconds()), 0)
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    parts = [(hours, "hour"), (minutes, "minute"), (seconds, "second")]
    return ", ".join(
        f"{count} {unit}" + ("" if count == 1 else "s")
        for count, unit in parts
        if count or unit == "second"
    )


def status_sentence(snapshot: RunSnapshot, notes: EndNotes | None = None) -> str:
    """The run's state for the live status line; `notes` must already be masked."""
    if notes is not None and notes.end_note and snapshot.state == "running":
        # The history could not be told the run ended, so it still says "running".
        words = "has ended"
    else:
        words = _STATE_WORDS.get(snapshot.state, f"is {snapshot.state}")
    total = len(snapshot.cases)
    noun = "case" if total == 1 else "cases"
    sentence = f"The run {words}. {snapshot.finished_count} of {total} {noun} finished"
    if snapshot.reason:
        sentence += f". {snapshot.reason}"
    if notes is not None:
        for note in notes.lines():
            sentence += f". {note}"
    return sentence

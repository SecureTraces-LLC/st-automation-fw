"""A past run's folder, its failed cases with their evidence, and a zip to share the run."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import zipfile
from collections import defaultdict
from collections.abc import Callable, Collection
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from sta_fw.dashboard.history_store import HistoryFileError, HistoryRun, report_manifest
from sta_fw.database import check_database_files, connect_readonly
from sta_fw.files import check_unlinked_path, open_unlinked_file, unlinked_file
from sta_fw.folders import Folders, safe_folder_name
from sta_fw.publish import RUN_JSON_FILENAME
from sta_fw.runs import current_machine, run_files_dir

_TIMEOUT_MS_RE = re.compile(r"[Tt]imeout (\d+)ms")
_CASE_TIMEOUT_RE = re.compile(r"Case timed out after ([^\n.]+)")
_CONNECTION_MARKS = (
    "net::ERR_",
    "ECONNREFUSED",
    "ConnectError",
    "ConnectionRefusedError",
    "Name or service not known",
    "getaddrinfo failed",
)
NEEDS_A_PERSON = "Needs a person:"
_MISSING_MARKS = ("element(s) not found", "waiting for get_by_", "waiting for locator")
_DETAIL_LIMIT = 300
_SCREENSHOT_SUFFIXES = frozenset({".png", ".jpg", ".jpeg"})
_COPY_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class FailureExplanation:
    kind: str
    sentence: str


@dataclass(frozen=True)
class FailedCase:
    case_id: str
    variant_id: str
    title: str
    status: str
    explanation: FailureExplanation
    detail: str
    screenshots: tuple[str, ...]
    traces: tuple[str, ...]
    passed_on_retry: bool = False


def _seconds(text: str) -> str:
    match = _TIMEOUT_MS_RE.search(text)
    if match is None:
        return ""
    seconds = int(match.group(1)) / 1000
    shown = f"{seconds:g}"
    return f" within {shown} second" + ("" if shown == "1" else "s")


def explain_failure(message: str | None, phase: str | None, status: str) -> FailureExplanation:
    """A short label and one plain sentence a tester who does not read code can act on.

    The rules look for well-known Playwright and framework wording; anything else falls back to a
    general sentence, and the original last error line is still shown beside it.
    """
    text = message or ""
    if NEEDS_A_PERSON in text:
        return FailureExplanation(
            "Needed a person",
            "A sign-in step needed a person (a code, a passkey or a captcha) and nobody could "
            "finish it. Run the case again with the browser shown and finish that step yourself.",
        )
    if phase == "setup":
        return FailureExplanation(
            "Could not get ready",
            "The case stopped while getting ready, before its own steps (for example while "
            "signing in or preparing test data). Check Setup and the environment, then run it "
            "again.",
        )
    if any(mark in text for mark in _CONNECTION_MARKS):
        return FailureExplanation(
            "Could not reach the site",
            "The case could not connect to the site. Check that the site is up and that you "
            "chose the right environment.",
        )
    if case_limit := _CASE_TIMEOUT_RE.search(text):
        return FailureExplanation(
            "Took too long",
            f"The case did not finish within its time limit ({case_limit.group(1).strip()}) and "
            "was stopped.",
        )
    if "TimeoutError" in text and ".goto" in text:
        return FailureExplanation(
            "Page too slow",
            f"A page did not finish loading{_seconds(text)}. The site may be slow or down; "
            "try again, and report it if it keeps happening.",
        )
    if any(mark in text for mark in _MISSING_MARKS) or "TimeoutError" in text:
        return FailureExplanation(
            "Not found on screen",
            f"Something the case looks for did not appear on the screen{_seconds(text)}. "
            "The screen may have changed, or the page did not finish loading.",
        )
    if "AssertionError" in text:
        return FailureExplanation(
            "Check failed",
            "A check did not match what was expected. Open the screenshot to see what the "
            "screen showed.",
        )
    if phase == "teardown":
        return FailureExplanation(
            "Clean-up failed",
            "The case's steps finished, but tidying up afterwards failed.",
        )
    if status == "error":
        return FailureExplanation(
            "Unexpected error",
            "The case stopped with an unexpected error. Share the run with a QA engineer.",
        )
    return FailureExplanation(
        "Failed",
        "The case did not pass. Open the screenshot or the run report for details.",
    )


def failure_detail(message: str | None) -> str:
    """The last error line of a failure message, which names the error in its own words."""
    if not message:
        return ""
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    errors = [line.removeprefix("E").strip() for line in lines if line.startswith("E ")]
    candidates = [line for line in errors if line] or lines
    error_lines = [line for line in candidates if "Error" in line or "error" in line]
    chosen = (error_lines or candidates)[-1] if candidates else ""
    return chosen[:_DETAIL_LIMIT]


def is_on_this_computer(entry: HistoryRun) -> bool:
    return entry.source == "own" and entry.machine == current_machine()


def run_folder(folders: Folders, entry: HistoryRun) -> Path:
    """The run's shared folder once it is shared, otherwise its local folder on this computer."""
    relative = run_files_dir(Path(), entry.run_id)
    if entry.publish_state == "published" and not entry.publication_issue:
        base, path = folders.output_root, folders.output_root / folders.output.name / relative
    elif is_on_this_computer(entry):
        base, path = folders.work, folders.work / relative
    else:
        raise HistoryFileError("This run's folder is not on this computer")
    check_unlinked_path(base, path)
    if not path.is_dir():
        raise FileNotFoundError("Run folder is missing")
    return path


def read_failed_cases(
    db_path: Path, entry: HistoryRun, flaky: Collection[tuple[str, str]] = ()
) -> tuple[FailedCase, ...]:
    """The run's failed and errored cases; screenshots and traces only for runs made here.

    `flaky` holds the cases that passed when the automatic retry ran them again.
    """
    if not check_database_files(db_path):
        return ()
    local = is_on_this_computer(entry)
    with closing(connect_readonly(db_path)) as conn:
        results = conn.execute(
            "SELECT case_id, variant_id, case_title, status, failure_phase, failure_message"
            " FROM results WHERE run_id = ? AND status IN ('failed', 'error')"
            " ORDER BY case_id, variant_id",
            (entry.run_id,),
        ).fetchall()
        screenshots: dict[tuple[str, str], list[str]] = defaultdict(list)
        traces: dict[tuple[str, str], list[str]] = defaultdict(list)
        if local and results:
            for row in conn.execute(
                "SELECT case_id, variant_id, screenshots FROM steps WHERE run_id = ?"
                " AND screenshots != '[]' ORDER BY case_id, variant_id, step_order",
                (entry.run_id,),
            ):
                try:
                    paths = json.loads(row["screenshots"])
                except ValueError:
                    continue
                if isinstance(paths, list):
                    screenshots[(row["case_id"], row["variant_id"])].extend(
                        path for path in paths if isinstance(path, str)
                    )
            for row in conn.execute(
                "SELECT case_id, variant_id, path FROM result_traces WHERE run_id = ?"
                " ORDER BY case_id, variant_id, trace_order",
                (entry.run_id,),
            ):
                traces[(row["case_id"], row["variant_id"])].append(row["path"])
    cases = []
    for row in results:
        key = (row["case_id"], row["variant_id"])
        cases.append(
            FailedCase(
                case_id=row["case_id"],
                variant_id=row["variant_id"],
                title=row["case_title"],
                status=row["status"],
                explanation=explain_failure(
                    row["failure_message"], row["failure_phase"], row["status"]
                ),
                detail=failure_detail(row["failure_message"]),
                screenshots=tuple(dict.fromkeys(screenshots.get(key, ()))),
                traces=tuple(dict.fromkeys(traces.get(key, ()))),
                passed_on_retry=key in flaky,
            )
        )
    return tuple(cases)


def resolve_screenshot(
    folders: Folders, entry: HistoryRun, case: FailedCase, screenshot: str
) -> Path:
    relative = Path(screenshot)
    if (
        not is_on_this_computer(entry)
        or screenshot not in case.screenshots
        or len(relative.parts) != 2
        or relative.parts[0] != "artifacts"
        or screenshot != relative.as_posix()
        or ":" in screenshot
        or relative.suffix.lower() not in _SCREENSHOT_SUFFIXES
    ):
        raise HistoryFileError("Screenshot is unavailable for this run")
    return unlinked_file(folders.work, run_files_dir(Path(), entry.run_id) / relative)


def readable_run_name(entry: HistoryRun, project_name: str, mask: Callable[[str], str]) -> str:
    """A file name people can read: project, local start time, outcome, cases and environment.

    The run id's random ending keeps two runs started in the same minute apart.
    """
    started = entry.started_at.astimezone().strftime("%Y-%m-%d %H%M")
    # Outcome first: the name is cut at 60 characters and the end may not survive.
    parts = [project_name, started, entry.state, entry.selection or "run", entry.environment]
    name = safe_folder_name(" ".join(mask(part) for part in parts if part))
    return f"{name}_{entry.run_id.rsplit('_', 1)[-1]}"


def _add_verified(
    archive: zipfile.ZipFile, source: Path, base: Path, name: str, size: int, sha256: str | None
) -> None:
    digest = hashlib.sha256()
    written = 0
    with open_unlinked_file(source, base=base) as reader, archive.open(name, "w") as writer:
        while chunk := reader.read(_COPY_CHUNK):
            written += len(chunk)
            if written > size:
                break
            digest.update(chunk)
            writer.write(chunk)
    if written != size or (sha256 is not None and digest.hexdigest() != sha256):
        raise HistoryFileError("The report files do not match their manifest")


def share_run(
    folders: Folders,
    entry: HistoryRun,
    project_name: str,
    target_folder: Path,
    file_stem: str,
) -> Path:
    """Zip the run's report files, as listed and checked by its manifest, into `target_folder`.

    Only what the run already shares goes in: the report, run.json and the failure screenshots.
    Browser recordings (traces) stay out, because they can hold typed text, cookies and tokens.
    """
    base, folder, snapshot = report_manifest(folders, entry, project_name)
    target_folder.mkdir(parents=True, exist_ok=True)
    target = target_folder / f"{file_stem}.zip"
    handle, temporary = tempfile.mkstemp(prefix=".sta-share-", suffix=".zip", dir=target_folder)
    os.close(handle)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            manifest_path = unlinked_file(base, folder / RUN_JSON_FILENAME)
            _add_verified(
                archive,
                manifest_path,
                base,
                RUN_JSON_FILENAME,
                manifest_path.lstat().st_size,
                None if entry.publish_state != "published" else entry.run_json_sha256,
            )
            for item in snapshot.manifest:
                source = unlinked_file(base, folder / item.path)
                _add_verified(archive, source, base, item.path, item.size, item.sha256)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target

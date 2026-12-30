"""A past run's folder, its failed cases with their evidence, and a zip to share the run."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zipfile
from collections import defaultdict
from collections.abc import Callable, Collection
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from sta_fw.dashboard.history_store import (
    HistoryFileError,
    HistoryRun,
    report_manifest,
    resolve_trace,
)
from sta_fw.database import check_database_files, connect_readonly
from sta_fw.failure_reasons import failure_reason
from sta_fw.files import check_unlinked_path, open_unlinked_file, unlinked_file
from sta_fw.folders import Folders, safe_folder_name
from sta_fw.publish import RUN_JSON_FILENAME
from sta_fw.published_run import ALLURE_REPORT_FILENAME
from sta_fw.runs import current_machine, run_files_dir

_SCREENSHOT_SUFFIXES = frozenset({".png", ".jpg", ".jpeg"})
_COPY_CHUNK = 1024 * 1024
_SCREENSHOTS_FOLDER = "artifacts/"
_RECORDINGS_FOLDER = "recordings"
_README_FILENAME = "README.txt"
_README_TEXT = (
    "Screenshots were left out of this file, so the screenshot links in report.html "
    "will not open.\n"
)
_README_ALLURE_TEXT = (
    "The Allure report was left out too, because it holds the screenshots inside it.\n"
)


class ShareContents(NamedTuple):
    """What a run has to offer besides its report."""

    screenshots: bool
    recordings: bool


@dataclass(frozen=True)
class FailedCase:
    case_id: str
    variant_id: str
    title: str
    status: str
    reason: str
    # The title of the step that failed; empty when no step failed.
    failed_step: str
    message: str
    screenshots: tuple[str, ...]
    traces: tuple[str, ...]
    passed_on_retry: bool = False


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
        failed_steps: dict[tuple[str, str], str] = {}
        if results:
            for row in conn.execute(
                "SELECT case_id, variant_id, title FROM steps WHERE run_id = ?"
                " AND status IN ('failed', 'error') ORDER BY case_id, variant_id, step_order",
                (entry.run_id,),
            ):
                failed_steps.setdefault((row["case_id"], row["variant_id"]), row["title"])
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
                reason=failure_reason(row["failure_message"], row["failure_phase"]),
                failed_step=failed_steps.get(key, ""),
                message=row["failure_message"] or "",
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


def share_contents(folders: Folders, entry: HistoryRun, project_name: str) -> ShareContents:
    _, _, snapshot = report_manifest(folders, entry, project_name)
    return ShareContents(
        screenshots=any(item.path.startswith(_SCREENSHOTS_FOLDER) for item in snapshot.manifest),
        recordings=is_on_this_computer(entry) and bool(entry.traces),
    )


def share_run(
    folders: Folders,
    entry: HistoryRun,
    project_name: str,
    target_folder: Path,
    file_stem: str,
    *,
    screenshots: bool = True,
    recordings: bool = False,
) -> Path:
    """Zip the run's report files, as listed and checked by its manifest, into `target_folder`.

    Browser recordings go in only when asked for and only from this computer, because they can
    hold typed text, cookies and tokens. They are not in the manifest, so `resolve_trace` checks
    them instead.
    """
    base, folder, snapshot = report_manifest(folders, entry, project_name)
    traces = (
        [resolve_trace(folders, entry, trace) for trace in entry.traces]
        if recordings and is_on_this_computer(entry)
        else []
    )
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
            left_out_allure = False
            for item in snapshot.manifest:
                if not screenshots and item.path.startswith(_SCREENSHOTS_FOLDER):
                    continue
                # The Allure report is one file with every screenshot stored inside it.
                if not screenshots and item.path == ALLURE_REPORT_FILENAME:
                    left_out_allure = True
                    continue
                source = unlinked_file(base, folder / item.path)
                _add_verified(archive, source, base, item.path, item.size, item.sha256)
            if not screenshots:
                readme = _README_TEXT + (_README_ALLURE_TEXT if left_out_allure else "")
                archive.writestr(_README_FILENAME, readme)
            for trace in traces:
                with (
                    open_unlinked_file(trace, base=folders.work) as reader,
                    archive.open(f"{_RECORDINGS_FOLDER}/{trace.name}", "w") as writer,
                ):
                    while chunk := reader.read(_COPY_CHUNK):
                        writer.write(chunk)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target

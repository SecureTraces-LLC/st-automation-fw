"""Stage a run, publish it once, and import the team's published history."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import struct
import zlib
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Literal

from jinja2 import Environment, PackageLoader, select_autoescape
from pydantic import ValidationError

from sta_fw import allure_export
from sta_fw.backup import ensure_project_database
from sta_fw.cleanup_claims import CleanupClaim
from sta_fw.config import Project
from sta_fw.database import (
    DatabaseError,
    check_database_files,
    connect_database,
    connect_readonly,
    database_path,
    ensure_database,
    write_transaction,
)
from sta_fw.failure_reasons import failure_reason
from sta_fw.files import (
    PathOutsideBaseError,
    check_unlinked_path,
    copy_file_synced,
    open_unlinked_file,
    write_bytes_atomic,
)
from sta_fw.folders import Folders, folder_problems
from sta_fw.masking import Masker
from sta_fw.published_run import (
    ALLURE_REPORT_FILENAME,
    REPORT_FILENAME,
    PublishedFile,
    PublishedResult,
    PublishedRun,
    PublishedRunRow,
    insert_run_snapshot,
    read_run_snapshot,
    redact_path_text,
)
from sta_fw.runlock import LOCK_FILENAME, try_file_lock
from sta_fw.runs import (
    current_machine,
    is_run_id,
    is_run_in_month,
    is_run_month,
    run_files_dir,
    run_month,
)

STAGED_DIRNAME = "publish"
RUN_JSON_FILENAME = "run.json"
COMPLETE_FILENAME = "COMPLETE"
MAX_RUN_JSON_BYTES = 50_000_000

_REPORTS = Environment(
    loader=PackageLoader("sta_fw", "reports"),
    autoescape=select_autoescape(default=True),
)
_REPORTS.globals["failure_reason"] = failure_reason

type PublishState = Literal["not published", "published", "already published", "conflict"]
type IssueState = Literal["syncing", "damaged", "conflict"]
type PublishedLocation = tuple[str, str]


@dataclass(frozen=True)
class PublishOutcome:
    state: PublishState
    reason: str | None = None


# Stored as a damaged run's reason, so History can tell this case apart without a new state.
OTHER_PROJECT_REASON = "Run belongs to another project"


class DamagedRunError(Exception):
    """The candidate violates the published format or a path boundary."""


class SyncingRunError(Exception):
    """The candidate may arrive intact later."""


class _PublishConflictError(Exception):
    """A run id is already associated with different published content."""


def _unlinked(base: Path, path: Path) -> Path:
    check_unlinked_path(base, path)
    return path


def _output_runs(folders: Folders) -> Path:
    output_root = folders.output_root.resolve()
    project_dir = _unlinked(output_root, output_root / folders.output.name)
    return _unlinked(project_dir, project_dir / "runs")


def _output_run(folders: Folders, run_id: str) -> Path:
    base = _output_runs(folders)
    return _unlinked(base, base / run_month(run_id) / run_id)


def _file_digest(path: Path, *, base: Path) -> str:
    with open_unlinked_file(path, base=base) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _png_chunk_valid(stream: BinaryIO, kind: bytes, size: int) -> bool:
    crc = zlib.crc32(kind)
    while size:
        block = stream.read(min(size, 65_536))
        if not block:
            return False
        crc = zlib.crc32(block, crc)
        size -= len(block)
    return stream.read(4) == crc.to_bytes(4)


def _is_png(path: Path, *, base: Path) -> bool:
    with open_unlinked_file(path, base=base) as stream:
        if stream.read(8) != b"\x89PNG\r\n\x1a\n":
            return False
        if stream.read(8) != b"\x00\x00\x00\x0dIHDR":
            return False
        if not _png_chunk_valid(stream, b"IHDR", 13):
            return False
        has_image_data = False
        while len(header := stream.read(8)) == 8:
            size, kind = struct.unpack(">I4s", header)
            if kind == b"IHDR" or not _png_chunk_valid(stream, kind, size):
                return False
            if kind == b"IEND":
                return has_image_data and size == 0 and not stream.read(1)
            if kind == b"IDAT" and size:
                has_image_data = True
    return False


def render_report(
    project_name: str, run: PublishedRunRow, results: Sequence[PublishedResult]
) -> str:
    return _REPORTS.get_template("report.html.j2").render(
        project=project_name, run=run, results=results
    )


def _stage_run(
    db_path: Path,
    project: Project,
    run_id: str,
    stage: Path,
    environ: Mapping[str, str],
    masker: Masker | None,
) -> None:
    run_dir = stage.parent
    project_name = project.settings.name
    with TemporaryDirectory(prefix=".stage-", dir=run_dir) as scratch:
        root = Path(scratch)
        artifacts = root / "artifacts"
        artifacts.mkdir()
        staged: dict[Path, str] = {}

        def stage_screenshot(reference: str) -> str | None:
            source = Path(os.path.abspath(run_dir / reference))
            if not source.is_relative_to(run_dir) or source.suffix.lower() != ".png":
                return None
            if source not in staged:
                # A generated filename cannot disclose any part of a local path.
                target = artifacts / f"screenshot-{len(staged) + 1}.png"
                try:
                    copy_file_synced(source, target, base=run_dir)
                except FileNotFoundError, PathOutsideBaseError, ValueError:
                    target.unlink(missing_ok=True)
                    return None
                if not _is_png(target, base=root):
                    target.unlink()
                    return None
                staged[source] = target.relative_to(root).as_posix()
            return staged[source]

        with closing(connect_readonly(db_path)) as conn:
            run, results = read_run_snapshot(conn, run_id, stage_screenshot)
        report = render_report(project_name, run, results)
        write_bytes_atomic(root / REPORT_FILENAME, report.encode("utf-8"))
        report_paths = [REPORT_FILENAME]
        run.allure_report_reason = None
        if project.settings.allure_report:
            run.allure_report_reason = allure_export.build_allure_report(
                project, run, results, root, environ=environ, masker=masker
            )
            if run.allure_report_reason is None:
                report_paths.append(ALLURE_REPORT_FILENAME)
        manifest = [
            PublishedFile(
                path=path,
                size=(root / path).stat().st_size,
                sha256=_file_digest(root / path, base=root),
            )
            for path in (*report_paths, *staged.values())
        ]
        snapshot = PublishedRun(
            schema_version=2 if project.settings.allure_report else 1,
            project=project_name,
            run=run,
            results=results,
            manifest=manifest,
        )
        data = snapshot.model_dump_json().encode("utf-8")
        if len(data) > MAX_RUN_JSON_BYTES:
            raise DamagedRunError("Run data exceeds the 50 MB limit")
        write_bytes_atomic(root / RUN_JSON_FILENAME, data)
        write_bytes_atomic(root / COMPLETE_FILENAME, b"")
        root.rename(stage)


def _existing_publication(target: Path, project_name: str, digest: str) -> PublishState:
    if not target.exists(follow_symlinks=False):
        return "not published"
    path = target / RUN_JSON_FILENAME
    if not path.exists(follow_symlinks=False):
        raise _PublishConflictError("The run folder already exists with different content")
    raw = _read_manifest(path, base=target)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise _PublishConflictError("The run folder already exists with different content")
    snapshot = _parse_snapshot(raw, project_name, target.parent.name, target.name)
    _verify_snapshot(target, snapshot)
    return "already published"


def _publish_staged(stage: Path, target: Path, snapshot: PublishedRun, digest: str) -> PublishState:
    if target.exists(follow_symlinks=False):
        return _existing_publication(target, snapshot.project, digest)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Copy to a private sibling so a failed copy cannot leave a blocked final folder.
    with TemporaryDirectory(prefix=".publish-", dir=target.parent) as scratch:
        dest = Path(scratch) / "run"
        dest.mkdir()
        for rel in [
            *(file.path for file in snapshot.manifest),
            RUN_JSON_FILENAME,
            COMPLETE_FILENAME,
        ]:
            path = dest / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            copy_file_synced(stage / rel, path, base=stage)
        if _file_digest(dest / RUN_JSON_FILENAME, base=dest) != digest:
            raise SyncingRunError("Staged run.json changed during the copy")
        _verify_snapshot(dest, snapshot)
        if target.exists(follow_symlinks=False):
            return _existing_publication(target, snapshot.project, digest)
        try:
            dest.rename(target)
        except OSError:
            # If two publishers finished together, both candidates are non-empty directories.
            if target.exists(follow_symlinks=False):
                return _existing_publication(target, snapshot.project, digest)
            raise
    return "published"


def _publish_own_run(
    project: Project,
    folders: Folders,
    db_path: Path,
    run_id: str,
    *,
    blocks_output: bool,
    environ: Mapping[str, str],
    masker: Masker | None,
) -> PublishOutcome:
    if not check_database_files(db_path):
        return PublishOutcome("not published", "Local history is missing")
    with closing(connect_readonly(db_path)) as conn:
        row = conn.execute(
            "SELECT source, state, finished_at, publish_state, run_json_sha256"
            " FROM runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    if (
        row is None
        or row["source"] != "own"
        or row["state"] == "running"
        or row["finished_at"] is None
    ):
        return PublishOutcome("not published", "Only finished own runs can be published")
    if row["publish_state"] == "published":
        if blocks_output:
            return PublishOutcome("not published", "Output folder is not available for publishing")
        return PublishOutcome(
            _existing_publication(
                _output_run(folders, run_id), project.settings.name, row["run_json_sha256"]
            )
        )
    if row["publish_state"] == "files removed":
        return PublishOutcome("not published")

    work = db_path.parent
    run_dir = _unlinked(work, run_files_dir(work, run_id))
    lock = _unlinked(run_dir, run_dir / ".publish-lock" / LOCK_FILENAME)
    with try_file_lock(lock, base=work) as acquired:
        if not acquired:
            return PublishOutcome("not published", "Run publishing is already in progress")
        if not check_database_files(db_path):
            return PublishOutcome("not published", "Local history is missing")
        with closing(connect_database(db_path)) as conn:
            row = conn.execute(
                "SELECT publish_state, allure_report_reason, run_json_sha256"
                " FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row["publish_state"] != "not published":
                if row["publish_state"] != "published" or blocks_output:
                    return PublishOutcome("not published")
                return PublishOutcome(
                    _existing_publication(
                        _output_run(folders, run_id), project.settings.name, row["run_json_sha256"]
                    )
                )

            stage = _unlinked(run_dir, run_dir / STAGED_DIRNAME)
            was_staged = stage.exists(follow_symlinks=False)
            if not was_staged:
                _stage_run(db_path, project, run_id, stage, environ, masker)

            snapshot, digest = read_published_snapshot(
                stage, project.settings.name, run_month(run_id), run_id
            )
            _verify_snapshot(stage, snapshot)
            if was_staged:
                _check_staged_exports(stage, snapshot)
            if row["allure_report_reason"] != snapshot.run.allure_report_reason:
                with write_transaction(conn):
                    conn.execute(
                        "UPDATE runs SET allure_report_reason = ? WHERE run_id = ?",
                        (snapshot.run.allure_report_reason, run_id),
                    )
            if blocks_output:
                return PublishOutcome(
                    "not published", "Output folder is not available for publishing"
                )

            state = _publish_staged(stage, _output_run(folders, run_id), snapshot, digest)
            if state == "not published":
                return PublishOutcome(state, "The published run folder became unavailable")
            with write_transaction(conn):
                conn.execute(
                    "UPDATE runs SET publish_state = 'published', run_json_sha256 = ?,"
                    " publish_reason = NULL WHERE run_id = ?",
                    (digest, run_id),
                )
            return PublishOutcome(state)


def publish_run(
    project: Project,
    folders: Folders,
    run_id: str,
    *,
    environ: Mapping[str, str] = os.environ,
    masker: Masker | None = None,
) -> PublishOutcome:
    """Publish a finished own run. Report failures without exposing paths or exception text."""
    db_path: Path | None = None
    try:
        problems = folder_problems(folders, project.root, environ=environ)
        if any(problem.blocks_work for problem in problems):
            return PublishOutcome("not published", "Work folder is not available for publishing")
        db_path = database_path(folders.work.resolve())
        if check_database_files(db_path):
            ensure_database(db_path, project_name=project.settings.name)
        outcome = _publish_own_run(
            project,
            folders,
            db_path,
            run_id,
            blocks_output=any(problem.blocks_output for problem in problems),
            environ=environ,
            masker=masker,
        )
    except _PublishConflictError as exc:
        outcome = PublishOutcome("conflict", str(exc))
    except (DamagedRunError, SyncingRunError) as exc:
        outcome = PublishOutcome("not published", str(exc))
    except Exception:
        outcome = PublishOutcome("not published", "Could not publish the run")

    if outcome.reason is not None and db_path is not None:
        reason = masker.mask(outcome.reason) if masker is not None else outcome.reason
        with suppress(DatabaseError, OSError, sqlite3.Error):
            if check_database_files(db_path):
                with closing(connect_database(db_path)) as conn, write_transaction(conn):
                    conn.execute(
                        "UPDATE runs SET publish_reason = ?"
                        " WHERE run_id = ? AND source = 'own' AND publish_state = 'not published'",
                        (reason, run_id),
                    )
    return outcome


def publish_pending(project: Project, folders: Folders) -> None:
    """Retry finished runs recorded on this machine that still need publishing."""
    db_path = database_path(folders.work.resolve())
    if not check_database_files(db_path) or any(
        problem.blocks_work for problem in folder_problems(folders, project.root)
    ):
        return
    ensure_database(db_path, project_name=project.settings.name)
    with closing(connect_readonly(db_path)) as conn:
        pending = conn.execute(
            "SELECT run_id FROM runs WHERE source = 'own' AND publish_state = 'not published'"
            " AND machine = ? AND state != 'running' AND finished_at IS NOT NULL"
            " ORDER BY started_at, run_id",
            (current_machine(),),
        ).fetchall()
    conflicts: dict[PublishedLocation, tuple[IssueState, str]] = {}
    for row in pending:
        run_id = row["run_id"]
        outcome = publish_run(project, folders, run_id)
        if outcome.state == "conflict" and outcome.reason is not None:
            conflicts[run_month(run_id), run_id] = ("conflict", outcome.reason)
    if conflicts:
        with closing(connect_database(db_path)) as conn, write_transaction(conn):
            _write_issues(conn, conflicts)


def read_published_snapshot(
    folder: Path, project_name: str, month: str, run_id: str
) -> tuple[PublishedRun, str]:
    """Load a published snapshot and verify its identity against its storage location."""
    return read_run_manifest(folder / RUN_JSON_FILENAME, project_name, month, run_id, base=folder)


def _read_manifest(path: Path, *, base: Path) -> bytes:
    try:
        with open_unlinked_file(path, base=base) as stream:
            if os.fstat(stream.fileno()).st_size > MAX_RUN_JSON_BYTES:
                raise DamagedRunError("run.json is larger than the 50 MB limit")
            raw = stream.read(MAX_RUN_JSON_BYTES + 1)
    except PathOutsideBaseError:
        raise
    except OSError:
        raise SyncingRunError("Waiting for run.json") from None
    if len(raw) > MAX_RUN_JSON_BYTES:
        raise DamagedRunError("run.json is larger than the 50 MB limit")
    return raw


def read_run_manifest(
    path: Path, project_name: str, month: str, run_id: str, *, base: Path
) -> tuple[PublishedRun, str]:
    """Validate the snapshot and return the digest of the bytes that were parsed."""
    raw = _read_manifest(path, base=base)
    return _parse_snapshot(raw, project_name, month, run_id), hashlib.sha256(raw).hexdigest()


def _parse_snapshot(raw: bytes, project_name: str, month: str, run_id: str) -> PublishedRun:
    if not is_run_in_month(run_id, month):
        raise DamagedRunError("Run id does not belong to this month")
    try:
        snapshot = PublishedRun.model_validate_json(raw)
    except ValidationError:
        raise DamagedRunError("run.json does not match the published run schema") from None
    if snapshot.run.run_id != run_id:
        raise DamagedRunError("Run id does not match its folder")
    if snapshot.project != project_name:
        raise DamagedRunError(OTHER_PROJECT_REASON)
    return snapshot


def verify_manifest_file(path: Path, entry: PublishedFile, *, base: Path) -> None:
    with open_unlinked_file(path, base=base) as stream:
        if (
            os.fstat(stream.fileno()).st_size != entry.size
            or hashlib.file_digest(stream, "sha256").hexdigest() != entry.sha256
        ):
            raise SyncingRunError("Waiting for files to match the manifest")


def _verify_snapshot(folder: Path, snapshot: PublishedRun) -> None:
    try:
        for entry in snapshot.manifest:
            verify_manifest_file(folder / entry.path, entry, base=folder)
        with open_unlinked_file(folder / COMPLETE_FILENAME, base=folder):
            pass
    except PathOutsideBaseError:
        raise
    except OSError:
        raise SyncingRunError("Waiting for files listed in the run folder") from None


def _check_staged_exports(stage: Path, snapshot: PublishedRun) -> None:
    # A pending stage can predate the filters applied when staging, so its exports are rechecked.
    texts = [snapshot.run.reason]
    for result in snapshot.results:
        texts.extend((result.variant_id, result.failure_message))
        texts.extend(step.error_message for step in result.steps)
    if any(redact_path_text(text) != text for text in texts) or any(
        not _is_png(stage / entry.path, base=stage)
        for entry in snapshot.manifest
        if entry.path.endswith(".png")
    ):
        raise DamagedRunError("The staged report contains nonportable text or invalid screenshots")


def _import_one(
    conn: sqlite3.Connection,
    runs_root: Path,
    folder: Path,
    project_name: str,
    month: str,
    run_id: str,
) -> None:
    existing = conn.execute(
        "SELECT runs.run_json_sha256, issue.reason AS pending_conflict FROM runs"
        " LEFT JOIN published_run_issues AS issue ON issue.run_id = runs.run_id"
        " AND issue.month = ? AND issue.state = 'conflict'"
        " AND runs.source = 'own' AND runs.publish_state = 'not published'"
        " AND runs.run_json_sha256 IS NULL WHERE runs.run_id = ?",
        (month, run_id),
    ).fetchone()
    if existing is not None and existing["pending_conflict"] is not None:
        raise _PublishConflictError(existing["pending_conflict"])
    snapshot, digest = read_published_snapshot(folder, project_name, month, run_id)
    if existing is not None and existing["run_json_sha256"] != digest:
        raise _PublishConflictError("This run id already has different run.json content")
    identity = folder.lstat()
    _verify_snapshot(folder, snapshot)
    with write_transaction(conn):
        # Cleanup renames the folder under this same database write lock.
        check_unlinked_path(runs_root, folder)
        if not os.path.samestat(identity, folder.lstat()):
            raise SyncingRunError("Run folder changed during import")
        existing = conn.execute(
            "SELECT run_json_sha256, publish_state FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if existing is None:
            insert_run_snapshot(conn, snapshot, digest)
        elif existing["run_json_sha256"] != digest:
            raise _PublishConflictError("This run id already has different run.json content")
        elif existing["publish_state"] == "files removed":
            conn.execute("UPDATE runs SET publish_state = 'published' WHERE run_id = ?", (run_id,))


def _inspect_candidate(
    conn: sqlite3.Connection, runs_root: Path, folder: Path, project_name: str, month: str
) -> tuple[IssueState, str] | None:
    try:
        safe_folder = _unlinked(runs_root, folder)
        if not stat.S_ISDIR(safe_folder.stat().st_mode):
            raise DamagedRunError("Run location is not a folder")
        _import_one(conn, runs_root, safe_folder, project_name, month, folder.name)
    except _PublishConflictError as exc:
        return "conflict", str(exc)
    except DamagedRunError as exc:
        return "damaged", str(exc)
    except PathOutsideBaseError:
        return "damaged", "A link or changed path was found in the published run folders"
    except sqlite3.IntegrityError:
        return "damaged", "run.json contains duplicate or inconsistent history rows"
    except SyncingRunError as exc:
        return "syncing", str(exc)
    except OSError:
        return "syncing", "Could not read the run folder"
    return None


def _write_issues(
    conn: sqlite3.Connection, issues: Mapping[PublishedLocation, tuple[IssueState, str]]
) -> None:
    conn.executemany(
        "INSERT INTO published_run_issues (month, run_id, state, reason) VALUES (?, ?, ?, ?)"
        " ON CONFLICT (month, run_id) DO UPDATE SET state = excluded.state,"
        " reason = excluded.reason WHERE state != excluded.state OR reason != excluded.reason",
        [(month, run_id, state, reason) for (month, run_id), (state, reason) in issues.items()],
    )


def mark_published_files_removed(conn: sqlite3.Connection, run_ids: Iterable[str]) -> None:
    """Update publication state inside the caller's write transaction."""
    conn.executemany(
        "UPDATE runs SET publish_state = 'files removed'"
        " WHERE run_id = ? AND publish_state = 'published'",
        ((run_id,) for run_id in run_ids),
    )


def _apply_scan(
    conn: sqlite3.Connection,
    runs_root: Path,
    published_before_scan: set[PublishedLocation],
    seen: set[PublishedLocation],
    unreadable_months: set[str],
    issues: dict[PublishedLocation, tuple[IssueState, str]],
) -> None:
    with write_transaction(conn):
        for row in conn.execute("SELECT month, run_id FROM published_run_issues").fetchall():
            key = (row["month"], row["run_id"])
            if key not in issues and key[0] not in unreadable_months:
                conn.execute("DELETE FROM published_run_issues WHERE month = ? AND run_id = ?", key)
        _write_issues(conn, issues)
        missing = published_before_scan - seen
        claimed = set()
        if missing:
            try:
                claimed = {
                    claim.run_id
                    for path in runs_root.iterdir()
                    if (claim := CleanupClaim.parse(path)) is not None
                }
            except FileNotFoundError:
                pass
            except OSError:
                return
        mark_published_files_removed(
            conn,
            (
                run_id
                for month, run_id in missing
                if month not in unreadable_months
                and run_id not in claimed
                and not (runs_root / month / run_id).exists(follow_symlinks=False)
            ),
        )


def import_published_runs(project: Project, folders: Folders) -> None:
    """Scan the project's output and retain results even when their files are removed."""
    if folder_problems(folders, project.root):
        return
    runs_root = _output_runs(folders)
    db_path = database_path(folders.work.resolve())
    published_before_scan = set()
    history_exists = check_database_files(db_path)
    if history_exists:
        ensure_database(db_path, project_name=project.settings.name)
        with closing(connect_readonly(db_path)) as conn:
            published_before_scan = {
                (run_month(run_id), run_id)
                for (run_id,) in conn.execute(
                    "SELECT run_id FROM runs WHERE publish_state = 'published'"
                )
                if is_run_id(run_id)
            }
    try:
        months = sorted(runs_root.iterdir())
    except FileNotFoundError:
        # A missing runs/ on a reachable project folder means it was removed. A missing project
        # folder may mean the output volume is offline, so preserve its last known state.
        if not runs_root.parent.is_dir():
            return
        months = []
    if not history_exists:
        if not months:
            return
        ensure_project_database(folders)
    with closing(connect_database(db_path)) as conn:
        seen: set[PublishedLocation] = set()
        unreadable_months: set[str] = set()
        issues: dict[PublishedLocation, tuple[IssueState, str]] = {}
        for month in months:
            if not is_run_month(month.name):
                continue
            try:
                folders_in_month = sorted(_unlinked(runs_root, month).iterdir())
            except NotADirectoryError:
                continue
            except OSError:
                unreadable_months.add(month.name)
                continue
            for candidate in folders_in_month:
                if not is_run_id(candidate.name):
                    continue
                key = (month.name, candidate.name)
                seen.add(key)
                issue = _inspect_candidate(
                    conn, runs_root, candidate, project.settings.name, month.name
                )
                if issue is not None:
                    issues[key] = issue
        _apply_scan(conn, runs_root, published_before_scan, seen, unreadable_months, issues)

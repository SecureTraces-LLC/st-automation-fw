from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import sys
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from sta_fw import cleanup, publish
from sta_fw.cleanup import CleanupError, CleanupScope, apply_cleanup, plan_cleanup
from sta_fw.cleanup_claims import CleanupClaim, identity_tag
from sta_fw.database import connect_database, database_path, ensure_database, write_transaction
from sta_fw.masking import Masker
from sta_fw.publish import import_published_runs, mark_published_files_removed, publish_run
from sta_fw.published_run import PublishedRun
from sta_fw.recorder import RunRecorder
from sta_fw.runlock import LOCK_FILENAME, RunLock, _try_lock_fd, run_lock_is_free
from sta_fw.runs import run_files_dir
from tests.integration.test_publish import History, _project, _rows, _symlink
from tests.integration.test_publish import history as history
from tests.integration.test_publish import recorded as recorded
from tests.unit.test_recorder import _metadata

pytestmark = pytest.mark.integration

BEFORE = date(2026, 12, 1)
OLD = "20261130T235959Z_HOST_abc123"
ON_DATE = "20261201T000000Z_HOST_abc123"
RUNNING = "20261115T101500Z_HOST_abc123"
UNPUBLISHED = "20261116T101500Z_HOST_abc123"
LOCKED = "20261117T101500Z_HOST_abc123"


def _record_run(
    history: History, run_id: str, *, finished: bool = True, published: bool = True
) -> Path:
    db = database_path(history.own.work)
    folder = run_files_dir(history.own.work, run_id)
    folder.mkdir(parents=True)
    (folder / "trace.zip").write_bytes(b"trace")
    recorder = RunRecorder(
        db,
        run_id,
        folder,
        Masker([], history.project.root),
        clock=lambda: datetime(2026, 12, 10, tzinfo=UTC),
    )
    recorder.create_run(_metadata(run_id))
    if finished:
        recorder.finish_run(0)
    if published:
        assert publish_run(history.project, history.own, run_id).state == "published"
    return folder


def test_cleanup_splits_runs_at_local_midnight(history: History) -> None:
    ist = timezone(timedelta(hours=5, minutes=30), "IST")
    cutoff = datetime(2026, 12, 17, tzinfo=ist).astimezone(UTC)
    before = _record_run(history, "20261216T182959Z_HOST_abc123")
    at = _record_run(history, "20261216T183000Z_HOST_abc123")
    after = _record_run(history, "20261216T183001Z_HOST_abc123")

    plan = plan_cleanup(history.project, history.own, before=cutoff, scope="local")

    assert apply_cleanup(plan) == (before,)
    assert not before.exists()
    assert at.is_dir()
    assert after.is_dir()


@pytest.mark.parametrize("scope", ["local", "published"])
def test_cleanup_previews_and_deletes_only_eligible_runs(
    history: History, tmp_path: Path, scope: CleanupScope
) -> None:
    local = _record_run(history, OLD)
    _record_run(history, ON_DATE)
    _record_run(history, LOCKED)
    running = _record_run(history, RUNNING, finished=False, published=False)
    pending = _record_run(history, UNPUBLISHED, published=False)

    selected_base, other_base = (history.own.work, history.own.output)
    if scope == "published":
        selected_base, other_base = other_base, selected_base
        for run_id in (RUNNING, UNPUBLISHED):
            run_files_dir(selected_base, run_id).mkdir(parents=True)

    selected = run_files_dir(selected_base, OLD)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    foreign_month = selected.parent.parent / "old-runs"
    foreign_name = selected.parent / "foreign"
    wrong_month = selected.parent.parent / "2026-10" / OLD
    invalid_date = selected.parent / "20261131T000000Z_HOST_abc123"
    empty_month = selected.parent.parent / "2026-09"
    invalid_month = selected.parent.parent / "2026-13"
    other_project = run_files_dir(history.own.output_root / "Another", OLD)
    backups = history.own.output / "backups"
    for folder in (
        foreign_month,
        foreign_name,
        wrong_month,
        invalid_date,
        empty_month,
        invalid_month,
        other_project,
        backups,
    ):
        folder.mkdir(parents=True)
    backup = backups / "tester_HOST.sqlite"
    backup.write_bytes(b"backup")
    link = selected.parent / "20261110T101500Z_HOST_abc123"
    _symlink(link, outside, directory=True)
    size = sum(file.stat().st_size for file in selected.rglob("*") if file.is_file())
    locked = run_files_dir(history.own.work, LOCKED)
    db_path = database_path(history.own.work)
    # A rollback-journal sidecar can coexist with the live history and is outside run storage.
    journal = db_path.with_name(f"{db_path.name}-journal")
    journal.write_bytes(b"")

    with RunLock(locked, LOCKED):
        plan = plan_cleanup(history.project, history.own, before=BEFORE, scope=scope)
        assert tuple(run.folder for run in plan.runs) == (selected,)
        assert plan.count == 1
        assert plan.total_bytes == size
        assert selected.is_dir()
        assert empty_month.is_dir()
        assert apply_cleanup(plan) == (selected,)

    assert not selected.exists()
    assert run_files_dir(other_base, OLD).is_dir()
    assert local.exists() == (scope == "published")
    assert empty_month.exists() == (scope == "local")
    assert link.is_symlink()
    assert (outside / "keep.txt").is_file()
    assert all(
        path.exists()
        for path in (
            running,
            pending,
            db_path,
            journal,
            backup,
            foreign_month,
            foreign_name,
            wrong_month,
            invalid_date,
            invalid_month,
            other_project,
            *(
                run_files_dir(selected_base, run_id)
                for run_id in (ON_DATE, RUNNING, UNPUBLISHED, LOCKED)
            ),
        )
    )


def test_removing_published_month_keeps_results(recorded: History) -> None:
    recorded.publish_run()
    recorded.scan()
    own_results = _rows(recorded.own, "results")
    team_results = _rows(recorded.team, "results")
    plan = plan_cleanup(recorded.project, recorded.own, before=date(2027, 1, 1), scope="published")
    assert plan.months == (recorded.remote.parent,)
    assert apply_cleanup(plan) == (recorded.remote,)
    assert not recorded.remote.parent.exists()
    assert recorded.local.is_dir()
    assert [row["publish_state"] for row in _rows(recorded.own, "runs")] == ["files removed"]
    recorded.scan()
    assert [row["publish_state"] for row in _rows(recorded.team, "runs")] == ["files removed"]
    assert _rows(recorded.own, "results") == own_results
    assert _rows(recorded.team, "results") == team_results


def test_published_cleanup_keeps_runs_arriving_after_preview(history: History) -> None:
    _record_run(history, OLD)
    history.scan()
    old = run_files_dir(history.own.output, OLD)
    plan = plan_cleanup(history.project, history.team, before=BEFORE, scope="published")
    assert plan.months == (old.parent,)
    _record_run(history, LOCKED)
    arrived = run_files_dir(history.own.output, LOCKED)

    assert apply_cleanup(plan) == (old,)
    assert not old.exists()
    assert (arrived / "run.json").is_file()
    assert apply_cleanup(plan) == ()


def test_published_cleanup_keeps_other_projects_with_the_same_folder_name(
    history: History, tmp_path: Path
) -> None:
    other_folders = replace(history.own, work=tmp_path / "other-work")
    other = History(_project(tmp_path / "other-project", "Demo?"), other_folders, history.team)
    ensure_database(database_path(other.own.work))
    _record_run(other, OLD)

    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope="published")
    assert plan.count == 0
    assert apply_cleanup(plan) == ()
    assert (run_files_dir(other.own.output, OLD) / "run.json").is_file()


@pytest.mark.parametrize("phase", ["plan", "apply"])
def test_invalid_scope_is_refused_before_filesystem_checks(
    history: History, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    preview = plan_cleanup(history.project, history.own, before=BEFORE, scope="local")
    invalid_scope = cast(CleanupScope, "anything else")

    def unexpected_check(*args: object) -> None:
        pytest.fail("Invalid scope reached the filesystem checks")

    monkeypatch.setattr(cleanup, "folder_problems", unexpected_check)
    if phase == "plan":
        with pytest.raises(ValueError, match="scope"):
            plan_cleanup(history.project, history.own, before=BEFORE, scope=invalid_scope)
    else:
        with pytest.raises(ValueError, match="scope"):
            apply_cleanup(replace(preview, scope=invalid_scope))


@pytest.mark.parametrize("problem", ["missing snapshot", "unknown run", "wrong run id"])
def test_published_cleanup_requires_matching_snapshot_and_local_history(
    history: History, problem: str
) -> None:
    _record_run(history, OLD)
    folders = history.own
    remote = run_files_dir(folders.output, OLD)
    if problem == "missing snapshot":
        (remote / "run.json").unlink()
        reason = "Waiting for run.json"
    elif problem == "unknown run":
        folders = history.team
        reason = "Run has not been imported into local history"
    else:
        _record_run(history, LOCKED)
        wrong = run_files_dir(folders.output, LOCKED) / "run.json"
        (remote / "run.json").write_bytes(wrong.read_bytes())
        reason = "Run id or project does not match its folder"

    plan = plan_cleanup(history.project, folders, before=BEFORE, scope="published")
    assert remote not in [run.folder for run in plan.runs]
    assert {item.folder: item.reason for item in plan.skipped}[remote] == reason
    apply_cleanup(plan)
    assert remote.is_dir()


def test_write_failure_restores_published_folder(
    history: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record_run(history, OLD)
    remote = run_files_dir(history.own.output, OLD)
    identity = remote.lstat().st_ino
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope="published")

    def fail_write(conn: sqlite3.Connection, run_ids: tuple[str, ...]) -> None:
        mark_published_files_removed(conn, run_ids)
        raise sqlite3.OperationalError("injected write failure")

    monkeypatch.setattr(cleanup, "mark_published_files_removed", fail_write)
    with pytest.raises(CleanupError, match="local history"):
        apply_cleanup(plan)
    assert remote.lstat().st_ino == identity
    assert (remote / "report.html").is_file()
    assert [row["publish_state"] for row in _rows(history.own, "runs")] == ["published"]
    assert not list(remote.parent.parent.glob(".cleanup-*"))


def test_uncommitted_claim_is_restored_on_next_preview(
    history: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record_run(history, OLD)
    remote = run_files_dir(history.own.output, OLD)
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope="published")
    rename = Path.rename

    def fail_write(conn: sqlite3.Connection, run_ids: tuple[str, ...]) -> None:
        raise sqlite3.OperationalError("injected write failure")

    def fail_restore(path: Path, target: Path) -> Path:
        if target == remote:
            raise OSError("injected interruption before restore")
        return rename(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(cleanup, "mark_published_files_removed", fail_write)
        patch.setattr(Path, "rename", fail_restore)
        with pytest.raises(OSError, match="injected interruption before restore"):
            apply_cleanup(plan)

    assert not remote.exists()
    assert list(remote.parent.parent.glob(".cleanup-*"))
    import_published_runs(history.project, history.own)
    assert [row["publish_state"] for row in _rows(history.own, "runs")] == ["published"]
    retry = plan_cleanup(history.project, history.own, before=BEFORE, scope="published")
    assert tuple(run.folder for run in retry.runs) == (remote,)
    assert (remote / "report.html").is_file()
    assert not list(remote.parent.parent.glob(".cleanup-*"))


def test_directory_substituted_during_claim_is_preserved(
    history: History, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record_run(history, OLD)
    remote = run_files_dir(history.own.output, OLD)
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope="published")
    parked = tmp_path / "original"

    def substitute(
        root: cleanup._Directory,
        month: cleanup._Directory,
        run: cleanup._Directory,
        container: cleanup._Directory,
        pending: Path,
    ) -> None:
        remote.rename(parked)
        remote.mkdir()
        (remote / "keep.txt").touch()
        remote.rename(pending)

    monkeypatch.setattr(cleanup, "_move_into_claim", substitute)
    assert apply_cleanup(plan) == ()
    assert (remote / "keep.txt").is_file()
    assert (parked / "report.html").is_file()
    assert [row["publish_state"] for row in _rows(history.own, "runs")] == ["published"]


@pytest.mark.parametrize("scope", ["local", "published"])
@pytest.mark.parametrize("recovery", ["plan", "apply"])
def test_partial_purge_is_retried(
    history: History, monkeypatch: pytest.MonkeyPatch, scope: CleanupScope, recovery: str
) -> None:
    local = _record_run(history, OLD)
    original = local if scope == "local" else run_files_dir(history.own.output, OLD)
    preview = plan_cleanup(history.project, history.own, before=BEFORE, scope=scope)
    state = "files removed" if scope == "published" else "published"

    def fail_purge(path: Path) -> None:
        child = path / ("report.html" if scope == "published" else "trace.zip")
        child.unlink()
        raise OSError("injected purge failure")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", fail_purge)
        with pytest.raises(OSError, match="injected purge failure"):
            apply_cleanup(preview)

    assert not original.exists()
    root = original.parent.parent
    assert list(root.glob(".cleanup-*"))
    assert [row["publish_state"] for row in _rows(history.own, "runs")] == [state]
    if recovery == "plan":
        plan_cleanup(history.project, history.own, before=BEFORE, scope=scope)
    else:
        assert apply_cleanup(preview) == ()
    assert not list(root.glob(".cleanup-*"))
    assert not original.exists()


@pytest.mark.parametrize("scope", ["local", "published"])
def test_claim_keeps_run_files_shallow_and_names_its_run(
    history: History, monkeypatch: pytest.MonkeyPatch, scope: CleanupScope
) -> None:
    local = _record_run(history, OLD)
    original = local if scope == "local" else run_files_dir(history.own.output, OLD)
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope=scope)
    created: list[CleanupClaim] = []
    create = CleanupClaim.create

    def record(root: Path, owner: str, identity: tuple[int, int], run_id: str) -> CleanupClaim:
        claim = create(root, owner, identity, run_id)
        created.append(claim)
        return claim

    monkeypatch.setattr(CleanupClaim, "create", record)
    assert apply_cleanup(plan) == (original,)

    (claim,) = created
    assert claim.folder.parent == original.parent.parent
    assert CleanupClaim.parse(claim.folder) == claim
    assert claim.run_id == OLD
    # Windows refuses paths over 260 characters, so a claimed run sits only a little deeper.
    claimed_depth = len(f"{claim.folder.name}/committed")
    assert claimed_depth - len(f"{original.parent.name}/{OLD}") <= 41


@pytest.mark.parametrize("scope", ["local", "published"])
def test_claim_name_taken_by_other_contents_skips_only_that_run(
    history: History, scope: CleanupScope
) -> None:
    old = _record_run(history, OLD)
    other = _record_run(history, ON_DATE.replace("20261201", "20261129"))
    base = history.own.work if scope == "local" else history.own.output
    target, kept = run_files_dir(base, OLD), run_files_dir(base, other.name)
    root = target.parent.parent
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope=scope)
    info = target.lstat()
    owner = cleanup._claim_owner(history.project, history.own)
    taken = root / f".cleanup-{owner}-{identity_tag((info.st_dev, info.st_ino))}-{OLD}"
    (taken / "pending").mkdir(parents=True)

    assert apply_cleanup(plan) == (kept,)
    assert (target / ("trace.zip" if scope == "local" else "report.html")).is_file()
    assert (taken / "pending").is_dir()
    assert old.is_dir()


@pytest.mark.parametrize("replacement", ["before apply", "during claim"])
def test_published_cleanup_skips_month_replaced_by_link(
    history: History, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    _record_run(history, OLD)
    remote = run_files_dir(history.own.output, OLD)
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope="published")
    assert plan.months == (remote.parent,)
    moved = tmp_path / "moved-month"

    def replace_month() -> None:
        remote.parent.rename(moved)
        _symlink(remote.parent, moved, directory=True)

    if replacement == "before apply":
        replace_month()
    else:
        create = CleanupClaim.create

        def substitute(
            root: Path, owner: str, identity: tuple[int, int], run_id: str
        ) -> CleanupClaim:
            replace_month()
            return create(root, owner, identity, run_id)

        monkeypatch.setattr(CleanupClaim, "create", substitute)

    assert apply_cleanup(plan) == ()
    assert remote.parent.is_symlink()
    assert (moved / OLD / "report.html").is_file()
    assert [row["publish_state"] for row in _rows(history.own, "runs")] == ["published"]


@pytest.mark.parametrize("entry", ["month", "run", "file"])
def test_cleanup_refuses_any_reparse_point(
    history: History, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    local = _record_run(history, OLD)
    suspect = {"month": local.parent, "run": local, "file": local / "trace.zip"}[entry]
    lstat = Path.lstat

    def marked_lstat(path: Path) -> os.stat_result:
        info = lstat(path)
        if path != suspect:
            return info
        data = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
        data["st_file_attributes"] = stat.FILE_ATTRIBUTE_REPARSE_POINT
        return cast(os.stat_result, SimpleNamespace(**data))

    monkeypatch.setattr(Path, "lstat", marked_lstat)
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope="local")
    assert plan.count == 0
    apply_cleanup(plan)
    assert (local / "trace.zip").is_file()


@pytest.mark.parametrize("has_runs", [True, False], ids=["with runs", "empty work folder"])
def test_local_apply_refuses_when_work_lock_is_held(history: History, has_runs: bool) -> None:
    if has_runs:
        _record_run(history, OLD)
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope="local")
    with (
        RunLock(history.own.work, LOCKED),
        pytest.raises(CleanupError, match="A run is going; try again when it has finished"),
    ):
        apply_cleanup(plan)
    assert (run_files_dir(history.own.work, OLD) / "trace.zip").is_file() == has_runs


@pytest.mark.parametrize("scope", ["local", "published"])
def test_apply_takes_work_lock_only_for_local_scope(
    history: History, monkeypatch: pytest.MonkeyPatch, scope: CleanupScope
) -> None:
    local = _record_run(history, OLD)
    original = local if scope == "local" else run_files_dir(history.own.output, OLD)
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope=scope)
    rmtree = shutil.rmtree

    def check_lock(path: Path) -> None:
        assert run_lock_is_free(history.own.work) == (scope == "published")
        rmtree(path)

    monkeypatch.setattr(shutil, "rmtree", check_lock)
    assert apply_cleanup(plan) == (original,)
    assert run_lock_is_free(history.own.work)


@pytest.mark.parametrize("scope", ["local", "published"])
def test_run_state_and_individual_lock_are_independent_guards(
    history: History, scope: CleanupScope
) -> None:
    running = _record_run(history, RUNNING)
    pending = _record_run(history, UNPUBLISHED)
    locked = _record_run(history, LOCKED)
    (locked / LOCK_FILENAME).touch()
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope=scope)
    assert plan.count == 3

    with closing(connect_database(database_path(history.own.work))) as db, write_transaction(db):
        db.execute("UPDATE runs SET state = 'running' WHERE run_id = ?", (RUNNING,))
        db.execute(
            "UPDATE runs SET publish_state = 'not published' WHERE run_id = ?", (UNPUBLISHED,)
        )
    with (locked / LOCK_FILENAME).open("r+b") as fd:
        assert _try_lock_fd(fd.fileno())
        assert apply_cleanup(plan) == ()

    for folder in (running, pending, locked):
        assert (folder / "trace.zip").is_file()
        remote = run_files_dir(history.own.output, folder.name)
        assert (remote / "report.html").is_file()


@pytest.mark.parametrize("change", ["run-link", "month-link", "nested-link", "new-file", "lock"])
def test_apply_skips_a_run_that_changes_after_preview(
    history: History, tmp_path: Path, change: str
) -> None:
    local = _record_run(history, OLD)
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope="local")
    assert plan.count == 1
    if change in {"run-link", "month-link"}:
        target = local if change == "run-link" else local.parent
        moved = target.rename(tmp_path / "moved")
        _symlink(target, moved, directory=True)
    elif change == "nested-link":
        _symlink(local / "external", database_path(history.own.work))
    elif change == "new-file":
        (local / "new-trace.zip").write_bytes(b"new trace")
    else:
        with RunLock(local, OLD):
            apply_cleanup(plan)
            assert (local / "trace.zip").is_file()
        return

    apply_cleanup(plan)
    assert (local / "trace.zip").is_file()
    assert database_path(history.own.work).is_file()


def test_cleanup_rechecks_file_bytes_even_when_metadata_matches(
    history: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = _record_run(history, OLD)
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope="local")
    (run,) = plan.runs
    tree = tuple(cleanup._tree(cleanup._directory(run.folder), local.parent.parent))

    def same_metadata(
        _directory: cleanup._Directory, _root: Path
    ) -> Iterator[tuple[Path, os.stat_result]]:
        return iter(tree)

    (local / "trace.zip").write_bytes(b"other")
    with monkeypatch.context() as patch:
        patch.setattr(cleanup, "_tree", same_metadata)
        assert apply_cleanup(plan) == ()
    assert (local / "trace.zip").read_bytes() == b"other"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mountinfo lists bind mounts")
@pytest.mark.parametrize("mount", ["run", "child", "month"])
def test_cleanup_skips_same_device_mounts(
    history: History, monkeypatch: pytest.MonkeyPatch, mount: str
) -> None:
    local = _record_run(history, OLD)
    child = local / "nested mount"
    child.mkdir()
    point = {"run": local, "child": child, "month": local.parent}[mount]
    encoded = str(point).replace(" ", r"\040")
    read_text = Path.read_text

    def read_mountinfo(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == Path("/proc/self/mountinfo"):
            return f"43 41 8:1 /elsewhere {encoded} rw - ext4 /dev/sda rw\n"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_mountinfo)
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope="local")
    assert plan.runs == ()
    assert local.is_dir()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mountinfo lists bind mounts")
def test_cleanup_does_not_preview_a_mounted_empty_month(
    history: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    month = history.own.output / "runs" / "2026-11"
    month.mkdir(parents=True)
    monkeypatch.setattr(cleanup, "linux_mount_points", lambda: {month})
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope="published")
    assert plan.months == ()
    assert apply_cleanup(plan) == ()
    assert month.is_dir()


def test_verified_import_does_not_undo_cleanup(
    history: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record_run(history, OLD)
    remote = run_files_dir(history.own.output, OLD)
    plan = plan_cleanup(history.project, history.own, before=BEFORE, scope="published")
    verify = publish._verify_snapshot

    def verify_then_cleanup(folder: Path, snapshot: PublishedRun) -> None:
        verify(folder, snapshot)
        assert apply_cleanup(plan) == (remote,)

    monkeypatch.setattr(publish, "_verify_snapshot", verify_then_cleanup)
    import_published_runs(history.project, history.own)
    assert not remote.exists()
    assert [row["publish_state"] for row in _rows(history.own, "runs")] == ["files removed"]


def test_local_cleanup_refuses_a_database_owned_by_another_project_name(
    history: History,
) -> None:
    folder = _record_run(history, OLD)
    db_path = database_path(history.own.work)
    before = db_path.read_bytes()
    # "Demo!" shares Demo's folders: safe_folder_name maps both to "Demo".
    renamed = replace(
        history.project, settings=history.project.settings.model_copy(update={"name": "Demo!"})
    )
    folders = replace(history.own, project_name="Demo!")

    with pytest.raises(CleanupError, match="belongs to project 'Demo', not 'Demo!'"):
        plan_cleanup(renamed, folders, before=BEFORE, scope="local")

    assert folder.is_dir()
    assert db_path.read_bytes() == before


def test_local_cleanup_refuses_a_hard_linked_history_and_removes_nothing(
    history: History, tmp_path: Path
) -> None:
    folder = _record_run(history, OLD)
    db_path = database_path(history.own.work)
    try:
        os.link(db_path, tmp_path / "second-name.sqlite")
    except OSError:
        pytest.skip("this file system has no hard links")

    with pytest.raises(CleanupError, match="local history file without links"):
        plan_cleanup(history.project, history.own, before=BEFORE, scope="local")

    assert folder.is_dir()

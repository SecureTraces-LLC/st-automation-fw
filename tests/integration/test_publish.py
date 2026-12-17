from __future__ import annotations

import base64
import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Coroutine, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from nicegui import app as nicegui_app
from nicegui import ui
from playwright.sync_api import Page

from sta_fw import publish
from sta_fw.a11y import assert_accessible
from sta_fw.backup import (
    BACKUPS_DIRNAME,
    BackupError,
    RestoreResult,
    restore_backup,
    write_backup,
)
from sta_fw.config import Project, load_project
from sta_fw.dashboard import app as dashboard
from sta_fw.database import (
    DatabaseError,
    connect_readonly,
    database_path,
    ensure_database,
    load_migrations,
    read_user_version,
)
from sta_fw.files import copy_file_synced
from sta_fw.folders import Folders
from sta_fw.markers import MAX_CATALOGUE_TITLE_LEN
from sta_fw.masking import MAX_STORED_CHARS, Masker
from sta_fw.processes import ProcessTree
from sta_fw.recorder import RunRecorder
from sta_fw.records import CaseRecord, FailureRecord, StepRecord
from sta_fw.runs import run_files_dir
from sta_fw.setup_checks import check_allure_tools
from sta_fw.steps import MAX_STEP_TITLE_LEN
from tests.browser_styles import assert_readable_text
from tests.event_loop import run_on_own_thread
from tests.integration.test_processes import _force_kill_pid, _is_process_alive
from tests.unit.test_recorder import _entry, _metadata

pytestmark = pytest.mark.integration

RUN_ID = "20261216T101500Z_HOST_abc123"
MONTH = "2026-12"
NOW = datetime(2026, 12, 16, 10, 15, tzinfo=UTC)
STEP_SECRET = "synthetic-secret-for-report-test"
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg=="
)
FAILURE = "<script>should appear as text</script>"


@dataclass(frozen=True)
class History:
    project: Project
    own: Folders
    team: Folders

    @property
    def local(self) -> Path:
        return run_files_dir(self.own.work, RUN_ID)

    @property
    def staged(self) -> Path:
        return self.local / publish.STAGED_DIRNAME

    @property
    def remote(self) -> Path:
        return run_files_dir(self.own.output, RUN_ID)

    def publish_run(self) -> None:
        assert publish.publish_run(self.project, self.own, RUN_ID).state == "published"

    def scan(self) -> None:
        publish.import_published_runs(self.project, self.team)


def _project(root: Path, name: str) -> Project:
    (root / "environments").mkdir(parents=True)
    (root / "environments/qa.yaml").write_text("production: false\napps: {}\n")
    (root / "automation.yaml").write_text(f"name: {name}\ndefault_environment: qa\n")
    return load_project(root)


@pytest.fixture
def history(tmp_path: Path) -> History:
    project = _project(tmp_path / "project", "Demo")
    project = replace(
        project, settings=project.settings.model_copy(update={"allure_report": False})
    )
    output = tmp_path / "output"
    own = Folders(output, output / "Demo", tmp_path / "own[qa]")
    team = Folders(output, own.output, tmp_path / "reader")
    for folders in (own, team):
        ensure_database(database_path(folders.work))
    return History(project, own, team)


def _record(
    history: History,
    screenshots: list[str],
    *,
    machine: str = "HOST",
    variant: str = "",
    error: str = FAILURE,
) -> None:
    recorder = RunRecorder(
        database_path(history.own.work),
        RUN_ID,
        history.local,
        Masker([STEP_SECRET], history.project.root),
        clock=lambda: NOW,
    )
    entry = _entry(workflow="colleague", case_title="Colleague's order", variant_id=variant)
    recorder.create_run(replace(_metadata(RUN_ID), machine=machine))
    recorder.seed_not_run_results([entry])
    recorder.record_case_finished(
        entry,
        CaseRecord(
            steps=[
                StepRecord(
                    1,
                    f"Check {STEP_SECRET}",
                    NOW,
                    end=NOW,
                    status="failed",
                    error=f"{error}: {STEP_SECRET}",
                    screenshots=screenshots,
                )
            ],
            failures=[FailureRecord("case", error)],
            status="failed",
            traces=["traces/order.zip"],
        ),
        used_apps=["shop"],
        started_at=NOW,
    )
    recorder.finish_run(1)


@pytest.fixture
def recorded(history: History) -> History:
    (history.local / "artifacts").mkdir(parents=True)
    (history.local / "artifacts/screen.png").write_bytes(_PNG)
    (history.local / "traces").mkdir()
    (history.local / "traces/order.zip").write_bytes(b"private trace")
    _record(history, ["artifacts/screen.png"])
    return history


def _rows(folders: Folders, table: str) -> list[dict[str, object]]:
    with closing(connect_readonly(database_path(folders.work))) as conn:
        return [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]  # noqa: S608


def _state(folders: Folders) -> str:
    (row,) = _rows(folders, "runs")
    return str(row["publish_state"])


def _issue(folders: Folders) -> str:
    (row,) = _rows(folders, "published_run_issues")
    assert row["reason"]
    return str(row["state"])


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if sys.platform != "win32" or exc.winerror not in {5, 1314}:
            raise
        pytest.skip("Creating symlinks requires Developer Mode or an elevated Windows account")


def test_copy_completes_last_and_contains_only_staged_files(
    recorded: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    copied: list[str] = []

    def track(src: Path, dst: Path, *, base: Path) -> None:
        copy_file_synced(src, dst, base=base)
        if dst.is_relative_to(recorded.own.output):
            copied.append(dst.name)

    monkeypatch.setattr(publish, "copy_file_synced", track)
    recorded.publish_run()
    assert copied[-1] == "COMPLETE"
    assert set(copied[:-1]) == {
        "run.json",
        "report.html",
        next((recorded.remote / "artifacts").iterdir()).name,
    }
    assert not list(recorded.remote.rglob("*.zip"))
    assert (recorded.local / "traces/order.zip").is_file()
    assert b"traces/" not in (recorded.remote / "run.json").read_bytes()
    assert _state(recorded.own) == "published"


def test_import_is_idempotent_and_keeps_the_colleagues_hierarchy(recorded: History) -> None:
    recorded.publish_run()
    for _ in range(2):
        recorded.scan()
    (run,) = _rows(recorded.team, "runs")
    assert run["source"] == "imported"
    assert run["run_json_sha256"] == _rows(recorded.own, "runs")[0]["run_json_sha256"]
    (result,) = _rows(recorded.team, "results")
    assert result["area"] == "sales"
    assert result["workflow"] == "colleague"
    assert result["workflow_title"] == "Colleague"
    assert result["scenario_title"] == "Orders scenario"
    assert result["case_title"] == "Colleague's order"
    assert _rows(recorded.team, "cases") == []
    assert _rows(recorded.team, "result_tags")[0]["tag"] == "smoke"
    assert _rows(recorded.team, "result_refs")[0]["value"] == "PROJ-1"
    assert _rows(recorded.team, "result_apps")[0]["app"] == "shop"
    (step,) = _rows(recorded.team, "steps")
    assert json.loads(str(step["screenshots"])) == [
        next((recorded.remote / "artifacts").iterdir()).relative_to(recorded.remote).as_posix()
    ]
    assert _rows(recorded.team, "result_traces") == []
    publish.import_published_runs(recorded.project, recorded.own)
    assert _rows(recorded.own, "runs")[0]["source"] == "own"


def test_import_after_a_failed_restore_creates_no_database(recorded: History) -> None:
    recorded.publish_run()
    team_db = database_path(recorded.team.work)
    team_db.unlink()
    backups = recorded.team.output / BACKUPS_DIRNAME
    backups.mkdir()
    (backups / "alice_PC.sqlite").write_bytes(b"not readable yet")

    with pytest.raises(DatabaseError, match="Database restore failed"):
        recorded.scan()

    assert not team_db.exists()


def test_import_without_history_restores_the_backup_first(recorded: History) -> None:
    recorded.publish_run()
    write_backup(
        database_path(recorded.own.work),
        recorded.team.output / BACKUPS_DIRNAME,
        work_folder=recorded.own.work,
        user="alice",
        machine="PC",
    )
    database_path(recorded.team.work).unlink()

    recorded.scan()

    (run,) = _rows(recorded.team, "runs")
    assert run["source"] == "own"


@pytest.mark.parametrize("change", ["missing", "wrong size", "wrong hash", "missing marker"])
def test_complete_does_not_make_an_incomplete_folder_importable(
    recorded: History, change: str
) -> None:
    recorded.publish_run()
    target = next((recorded.remote / "artifacts").iterdir())
    if change == "missing marker":
        target = recorded.remote / "COMPLETE"
    original = target.read_bytes()
    if change in {"missing", "missing marker"}:
        target.unlink()
    else:
        target.write_bytes(b"x" if change == "wrong size" else b"x" * len(original))
    recorded.scan()
    assert _issue(recorded.team) == "syncing"
    assert _rows(recorded.team, "runs") == []
    target.write_bytes(original)
    recorded.scan()
    assert _state(recorded.team) == "published"
    assert _rows(recorded.team, "published_run_issues") == []


@pytest.mark.parametrize("owner", ["colleague", "own"])
def test_same_id_with_other_content_is_a_conflict(recorded: History, owner: str) -> None:
    recorded.publish_run()
    folders = recorded.own if owner == "own" else recorded.team
    publish.import_published_runs(recorded.project, folders)
    original = _rows(folders, "runs")
    run_json = recorded.remote / "run.json"
    data = json.loads(run_json.read_bytes())
    data["run"]["machine"] = "OTHER"
    altered = json.dumps(data).encode()
    run_json.write_bytes(altered)
    if owner == "own":
        assert publish.publish_run(recorded.project, folders, RUN_ID).state == "conflict"
    publish.import_published_runs(recorded.project, folders)
    assert _issue(folders) == "conflict"
    assert _rows(folders, "runs") == original
    assert run_json.read_bytes() == altered


@pytest.mark.parametrize(
    "damage",
    [
        "invalid JSON",
        "invalid schema",
        "over size limit",
        "traversal",
        "absolute",
        "Windows absolute",
        "outside link",
        "wrong month",
        "wrong run id",
    ],
)
def test_damaged_runs_are_listed_and_skipped(
    recorded: History, tmp_path: Path, damage: str
) -> None:
    recorded.publish_run()
    run_json = recorded.remote / "run.json"
    data = json.loads(run_json.read_bytes())
    artifact = next((recorded.remote / "artifacts").iterdir())
    match damage:
        case "invalid JSON":
            run_json.write_bytes(b"{")
        case "invalid schema":
            data["schema_version"] = 99
        case "over size limit":
            with run_json.open("ab") as stream:
                stream.truncate(publish.MAX_RUN_JSON_BYTES + 1)
        case "traversal":
            data["manifest"][0]["path"] = "../report.html"
        case "absolute":
            data["manifest"][0]["path"] = "/report.html"
        case "Windows absolute":
            data["manifest"][0]["path"] = "C:\\report.html"
        case "outside link":
            outside = tmp_path / "outside.png"
            artifact.rename(outside)
            _symlink(artifact, outside)
        case "wrong month":
            recorded.remote.parent.rename(recorded.remote.parent.with_name("2026-11"))
        case "wrong run id":
            data["run"]["run_id"] = "20261216T101500Z_HOST_other1"
    if damage not in {"invalid JSON", "over size limit", "wrong month"}:
        run_json.write_text(json.dumps(data), encoding="utf-8")
    recorded.scan()
    assert _issue(recorded.team) == "damaged"
    assert _rows(recorded.team, "runs") == []


def test_scan_never_follows_an_outside_run_folder(recorded: History, tmp_path: Path) -> None:
    recorded.publish_run()
    outside = tmp_path / "outside"
    recorded.remote.rename(outside)
    _symlink(recorded.remote, outside, directory=True)
    recorded.scan()
    assert _issue(recorded.team) == "damaged"
    assert _rows(recorded.team, "runs") == []


def test_pending_recovers_when_output_becomes_available(
    recorded: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(platform, "node", lambda: "HOST")
    recorded.own.output_root.mkdir()
    recorded.own.output.write_bytes(b"blocks project folder")
    assert publish.publish_run(recorded.project, recorded.own, RUN_ID).state == "not published"
    assert _state(recorded.own) == "not published"
    assert (recorded.staged / "report.html").is_file()
    expected = (recorded.staged / "run.json").read_bytes()
    recorded.own.output.unlink()
    (recorded.local / "artifacts/screen.png").unlink()
    publish.publish_pending(recorded.project, recorded.own)
    assert _state(recorded.own) == "published"
    assert (recorded.remote / "run.json").read_bytes() == expected


def test_pending_leaves_another_machines_restored_run_unpublished(
    recorded: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    backups = recorded.own.output / "backups"
    write_backup(
        database_path(recorded.own.work),
        backups,
        work_folder=recorded.own.work,
        user="colleague",
        machine="HOST",
    )
    database_path(recorded.team.work).unlink()
    assert (
        restore_backup(recorded.team.work, backups, user="tester", machine="OTHER").restored_from
        == "colleague_HOST.sqlite"
    )
    monkeypatch.setattr(platform, "node", lambda: "OTHER")

    publish.publish_pending(recorded.project, recorded.team)

    assert _state(recorded.team) == "not published"
    assert not recorded.remote.exists()


@pytest.mark.parametrize("valid_snapshot", [True, False], ids=["valid-content", "damaged-content"])
def test_pending_conflict_is_recorded_and_survives_the_scan(
    recorded: History, monkeypatch: pytest.MonkeyPatch, valid_snapshot: bool
) -> None:
    monkeypatch.setattr(platform, "node", lambda: "HOST")
    recorded.own.output_root.mkdir()
    recorded.own.output.write_bytes(b"blocks project folder")
    assert publish.publish_run(recorded.project, recorded.own, RUN_ID).state == "not published"
    recorded.own.output.unlink()
    shutil.copytree(recorded.staged, recorded.remote)
    run_json = recorded.remote / publish.RUN_JSON_FILENAME
    data = json.loads(run_json.read_bytes())
    data["run"]["machine"] = "OTHER"
    incoming = json.dumps(data).encode() if valid_snapshot else b"invalid run.json"
    run_json.write_bytes(incoming)

    if valid_snapshot:
        publish.import_published_runs(recorded.project, recorded.own)
        assert _issue(recorded.own) == "conflict"

    publish.publish_pending(recorded.project, recorded.own)
    (issue,) = _rows(recorded.own, "published_run_issues")
    assert issue["state"] == "conflict"
    assert issue["reason"] == "The run folder already exists with different content"

    publish.import_published_runs(recorded.project, recorded.own)
    assert _rows(recorded.own, "published_run_issues") == [issue]
    assert _state(recorded.own) == "not published"
    assert _rows(recorded.own, "runs")[0]["run_json_sha256"] is None
    assert run_json.read_bytes() == incoming


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not use POSIX file modes")
def test_published_modes_respect_umask(recorded: History) -> None:
    old_mask = os.umask(0o027)
    try:
        recorded.publish_run()
    finally:
        os.umask(old_mask)
    for path in [recorded.remote, *recorded.remote.rglob("*")]:
        assert stat.S_IMODE(path.stat().st_mode) == (0o750 if path.is_dir() else 0o640)


@pytest.mark.parametrize(
    ("field_path", "limit"),
    [
        (("run", "reason"), MAX_STORED_CHARS),
        (("run", "selection"), MAX_STORED_CHARS),
        (("results", 0, "case_title"), MAX_CATALOGUE_TITLE_LEN),
        (("results", 0, "area_title"), MAX_CATALOGUE_TITLE_LEN),
        (("results", 0, "workflow_title"), MAX_CATALOGUE_TITLE_LEN),
        (("results", 0, "scenario_title"), MAX_CATALOGUE_TITLE_LEN),
        (("results", 0, "failure_message"), MAX_STORED_CHARS),
        (("results", 0, "steps", 0, "title"), MAX_STEP_TITLE_LEN),
        (("results", 0, "steps", 0, "error_message"), MAX_STORED_CHARS),
    ],
    ids=[
        "run-reason",
        "selection",
        "case-title",
        "area-title",
        "workflow-title",
        "scenario-title",
        "failure-message",
        "step-title",
        "step-error",
    ],
)
def test_overlong_published_text_is_damaged(
    recorded: History, field_path: tuple[str | int, ...], limit: int
) -> None:
    recorded.publish_run()
    run_json = recorded.remote / publish.RUN_JSON_FILENAME
    data = json.loads(run_json.read_bytes())
    record = data
    for key in field_path[:-1]:
        record = record[key]
    record[field_path[-1]] = "x" * (limit + 1)
    run_json.write_text(json.dumps(data), encoding="utf-8")

    recorded.scan()

    assert _issue(recorded.team) == "damaged"
    assert _rows(recorded.team, "runs") == []


@pytest.mark.parametrize(
    "restore_error",
    [BackupError, RuntimeError, None],
    ids=[
        "backup-error",
        "unexpected-error",
        "no-backup",
    ],
)
def test_dashboard_import_and_close_depend_on_restore_result(
    recorded: History,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    restore_error: type[Exception] | None,
) -> None:
    recorded.publish_run()
    db_path = database_path(recorded.team.work)
    db_path.unlink()
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(recorded.team.output_root))
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(recorded.team.work))
    monkeypatch.setattr(nicegui_app, "_startup_handlers", [])
    monkeypatch.setattr(nicegui_app, "_shutdown_handlers", [])
    monkeypatch.setattr(nicegui_app, "user_middleware", [])
    monkeypatch.setattr(dashboard, "_DASHBOARD_STATE", {"project_root": None})
    monkeypatch.setattr(ui, "page", lambda _path: lambda handler: handler)
    backups = recorded.team.output / "backups"
    close_attempts: list[Path] = []
    backup_on_close = dashboard._backup_database_on_close

    def track_close(root: Path) -> Path | None:
        close_attempts.append(root)
        return backup_on_close(root)

    monkeypatch.setattr(dashboard, "_backup_database_on_close", track_close)
    if restore_error is not None:
        existing = write_backup(
            database_path(recorded.own.work),
            backups,
            work_folder=recorded.own.work,
            user="tester",
            machine="HOST",
        )
        backup_bytes = existing.read_bytes()

        # A restore error can coexist with a recoverable backup.
        def fail_restore(*_args: object, **_kwargs: object) -> RestoreResult:
            raise restore_error("Could not restore run history")

        monkeypatch.setattr("sta_fw.backup.restore_backup", fail_restore)

    async def lifecycle() -> None:
        handlers: list[Callable[[], Coroutine[object, object, None]]] = [
            *nicegui_app._startup_handlers,
            *nicegui_app._shutdown_handlers,
        ]
        for handler in handlers:
            await handler()

    monkeypatch.setattr(ui, "run", lambda **_kwargs: run_on_own_thread(lifecycle()))
    dashboard.run_dashboard(recorded.project.root, 8765, open_browser=False)

    if restore_error is None:
        assert _rows(recorded.team, "runs")[0]["source"] == "imported"
        assert close_attempts == [recorded.project.root]
        assert len(list(backups.glob("*.sqlite"))) == 1
    else:
        assert not db_path.exists()
        assert close_attempts == []
        assert list(backups.glob("*.sqlite")) == [existing]
        assert existing.read_bytes() == backup_bytes
        assert "Database restore failed" in caplog.text


def test_failed_copy_can_retry_without_touching_an_existing_run(
    recorded: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_copy(src: Path, dst: Path, *, base: Path) -> None:
        if dst.name == "COMPLETE":
            raise OSError("simulated interrupted output copy")
        copy_file_synced(src, dst, base=base)

    with monkeypatch.context() as patch:
        patch.setattr(publish, "copy_file_synced", fail_copy)
        assert publish.publish_run(recorded.project, recorded.own, RUN_ID).state == "not published"
    assert not recorded.remote.exists()
    assert (recorded.staged / "run.json").is_file()

    recorded.remote.mkdir()
    existing = recorded.remote / "run.json"
    existing.write_bytes(b"somebody else's content")
    outcome = publish.publish_run(recorded.project, recorded.own, RUN_ID)
    assert outcome.state == "conflict"
    assert existing.read_bytes() == b"somebody else's content"
    assert _state(recorded.own) == "not published"

    shutil.rmtree(recorded.remote)
    shutil.copytree(recorded.staged, recorded.remote)
    assert publish.publish_run(recorded.project, recorded.own, RUN_ID).state == "already published"
    assert _state(recorded.own) == "published"


def test_projects_have_separate_published_histories(recorded: History, tmp_path: Path) -> None:
    recorded.publish_run()
    other = _project(tmp_path / "other-project", "Other")
    folders = Folders(
        recorded.own.output_root, recorded.own.output_root / "Other", recorded.team.work
    )
    folders.output.mkdir()
    publish.import_published_runs(other, folders)
    assert _rows(folders, "runs") == []
    assert _rows(folders, "published_run_issues") == []


def test_staging_skips_outside_links_and_trace_aliases(history: History, tmp_path: Path) -> None:
    (history.local / "artifacts").mkdir(parents=True)
    outside = tmp_path / "private.png"
    outside.write_bytes(b"outside")
    (history.local / "playwright.zip").write_bytes(b"trace")
    _symlink(history.local / "artifacts/escape.png", outside)
    _symlink(history.local / "artifacts/trace.png", history.local / "playwright.zip")
    _record(history, ["artifacts/escape.png", "artifacts/trace.png", "../private.png"])
    history.publish_run()
    assert not list(history.remote.rglob("*.png"))
    assert not list(history.remote.rglob("*.zip"))


def test_staging_names_are_safe_and_unique(history: History) -> None:
    artifacts = history.local / "artifacts"
    artifacts.mkdir(parents=True)
    unusual = "a b.png" if sys.platform == "win32" else "a b?.png"
    (history.local / unusual).write_bytes(_PNG)
    length = 85
    if sys.platform == "win32":
        # Windows refuses longer paths unless long paths are turned on for the machine.
        length = min(length, 259 - len(str(artifacts)) - len("\\..png"))
    long_name = f".{'a' * length}.png"
    other_png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGP4DwABAQEAsTj2FAAAAABJRU5ErkJggg=="
    )
    (artifacts / long_name).write_bytes(other_png)
    _record(history, [f"artifacts/../{unusual}", f"artifacts/{long_name}"])
    history.publish_run()
    files = list((history.remote / "artifacts").iterdir())
    assert len(files) == 2
    assert {file.read_bytes() for file in files} == {_PNG, other_png}
    data = json.loads((history.remote / "run.json").read_bytes())
    assert set(data["results"][0]["steps"][0]["screenshots"]) == {
        f"artifacts/{file.name}" for file in files
    }
    for file in files:
        assert 0 < len(file.name) <= 80
        assert not file.name.startswith(".")
        assert all(char.isascii() and (char.isalnum() or char in "._-") for char in file.name)


def test_removed_month_keeps_own_and_imported_results(recorded: History) -> None:
    recorded.publish_run()
    recorded.scan()
    before = {folders: _rows(folders, "results") for folders in (recorded.own, recorded.team)}
    shutil.rmtree(recorded.remote.parent)
    for folders in (recorded.own, recorded.team):
        publish.import_published_runs(recorded.project, folders)
        assert _state(folders) == "files removed"
        assert _rows(folders, "results") == before[folders]


def test_report_and_snapshot_only_contain_masked_text(recorded: History) -> None:
    recorded.publish_run()
    for name in ("run.json", "report.html"):
        text = (recorded.remote / name).read_text(encoding="utf-8")
        assert STEP_SECRET not in text
        assert "Check ****" in text
        assert str(recorded.project.root) not in text
    html = (recorded.remote / "report.html").read_text(encoding="utf-8")
    assert "2026-12-16 10:15:00 UTC" in html
    assert FAILURE not in html
    assert "&lt;script&gt;should appear as text&lt;/script&gt;" in html


def _allure_enabled(history: History) -> History:
    return replace(history, project=load_project(history.project.root))


def test_direct_publish_upgrades_populated_schema_two(history: History) -> None:
    own = replace(history.own, work=history.own.work.with_name("schema-two"))
    old_schema = replace(history, own=own)
    db_path = database_path(own.work)
    ensure_database(db_path, migrations=load_migrations()[:2])
    _record(old_schema, [])
    with closing(connect_readonly(db_path)) as conn:
        assert read_user_version(conn) == 2

    old_schema.publish_run()

    with closing(connect_readonly(db_path)) as conn:
        assert read_user_version(conn) == 6
    assert _rows(own, "runs")[0]["allure_report_reason"] is None
    assert (old_schema.remote / "report.html").is_file()


def _fake_allure_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str = "ok") -> Path:
    bun_root = tmp_path / "bun-install"
    bin_dir = bun_root / "bin"
    bin_dir.mkdir(parents=True)
    capture = tmp_path / "allure-call.json"
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("BUN_INSTALL", str(bun_root))
    monkeypatch.setenv("ALLURE_EXPORT_TEST_SECRET", STEP_SECRET)
    cli = bun_root / "install/global/node_modules/allure/cli.js"
    if mode != "no-allure":
        cli.parent.mkdir(parents=True)
        cli.touch()
        cli.with_name("package.json").write_text(
            json.dumps({"version": "2.99.0" if mode == "old-allure" else "3.34.1"})
        )
    if mode == "no-bun":
        return capture
    source = bin_dir / "fake_bun.py"
    source.write_text(
        f"mode = {mode!r}\n"
        f"capture = {str(capture)!r}\n"
        f"expected_cli = {str(cli)!r}\n"
        """
import json
import os
import subprocess
import sys
from pathlib import Path
from threading import Event

assert 'ALLURE_EXPORT_TEST_SECRET' not in os.environ
assert 'BUN_INSTALL' not in os.environ
args = sys.argv[1:]
assert args == ['--bun', expected_cli, 'generate', 'results', '--config', 'allurerc.json',
                '--output', 'out']
scratch = Path.cwd()
keys = ('HOME', 'USERPROFILE', 'TMPDIR', 'TEMP', 'TMP', 'XDG_CACHE_HOME', 'BUN_INSTALL_CACHE_DIR')
locations = {key: os.environ[key] for key in keys}
assert all(Path(path).is_relative_to(scratch) and Path(path).is_dir()
           for path in locations.values())
files = {path.name: path.read_bytes().hex() for path in Path('results').iterdir()}
config = json.loads(Path('allurerc.json').read_text(encoding='utf-8'))
call = dict(args=args, cwd=str(scratch), config=config, files=files, locations=locations)
if mode == 'timeout':
    child = subprocess.Popen([sys.executable, '-c', 'from threading import Event; Event().wait()'])
    call['child'] = child.pid
Path(capture).write_text(json.dumps(call), encoding='utf-8')
if mode == 'fail':
    print('Tool output must not be saved')
    raise SystemExit(9)
if mode == 'timeout':
    sys.stdout.write('x' * 1_000_000)
    sys.stdout.flush()
    Event().wait()
if mode != 'no-index':
    target = Path('out/awesome/index.html')
    target.parent.mkdir(parents=True)
    html = '''<html>Allure report<script>window.reportReady = true;</script>
    <script async src="https://www.googletagmanager.com/gtag/js?id=G-DEMO"></script>
    <script>
        window.dataLayer = window.dataLayer || [];
        function gtag(){dataLayer.push(arguments);}
        gtag('js', new Date());
        gtag('config', 'G-DEMO');
    </script>'''
    if mode == 'outside-script':
        html += '<SCRIPT SRC=chunk.js></SCRIPT>'
    if mode == 'outside-style':
        html += '<link rel=stylesheet href=https://example.invalid/report.css>'
    if mode == 'outside-image':
        html += '<img src=https://example.invalid/pixel.png>'
    if mode == 'inline-fetch':
        html += "<script>fetch('https://example.invalid/report.json');</script>"
    if mode == 'leftover-analytics':
        html += "<script>gtag('config', 'G-OTHER');</script>"
    target.write_text(html + '</html>', encoding='utf-8')
""",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        bun = bin_dir / "bun.exe"
        bun.touch()
        start = ProcessTree.start

        def launch(args: Sequence[str], **kwargs: object) -> ProcessTree:
            assert Path(args[0]) == bun
            return start([sys.executable, str(source), *args[1:]], **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(ProcessTree, "start", staticmethod(launch))
    else:
        launcher = bin_dir / "bun"
        launcher.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(source))} "$@"\n'
        )
        launcher.chmod(0o755)
    return capture


def test_allure_report_uses_recorded_results_and_publishes_one_file(
    recorded: History, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = _fake_allure_tools(tmp_path, monkeypatch)
    _allure_enabled(recorded).publish_run()

    call = json.loads(capture.read_bytes())
    assert call["config"] == {
        "name": f"Allure run report - Demo - {RUN_ID}",
        "plugins": {"awesome": {"options": {"singleFile": True, "reportLanguage": "en"}}},
    }
    scratch = Path(call["cwd"])
    assert "own[qa]" in scratch.parts
    assert scratch.is_relative_to(recorded.local)
    assert not scratch.exists()
    files = {name: bytes.fromhex(data) for name, data in call["files"].items()}
    (result_file,) = [name for name in files if name.endswith("-result.json")]
    raw = files.pop(result_file).decode()
    assert STEP_SECRET not in raw
    assert "trace" not in raw
    result = json.loads(raw)
    labels = {(label["name"], label["value"]) for label in result["labels"]}
    assert labels >= {
        ("parentSuite", "Sales"),
        ("suite", "Colleague"),
        ("subSuite", "Orders scenario"),
        ("tag", "smoke"),
        ("ref:jira", "PROJ-1"),
    }
    assert result["name"] == "Colleague's order"
    assert result["status"] == "failed"
    (step,) = result["steps"]
    assert step["name"] == "Check ****"
    assert step["status"] == "failed"
    assert step["start"] == step["stop"] == int(NOW.timestamp() * 1000)
    assert step["statusDetails"] == {"message": f"{FAILURE}: ****"}
    (attachment,) = step["attachments"]
    assert attachment["type"] == "image/png"
    assert attachment["source"] == "1-attachment.png"
    assert files == {attachment["source"]: _PNG}

    html = Path("allure/index.html")
    assert (recorded.staged / html).read_bytes() == (recorded.remote / html).read_bytes()
    text = (recorded.remote / html).read_text(encoding="utf-8")
    assert "window.reportReady = true;" in text
    _assert_allure_is_offline(text)
    assert list((recorded.remote / "allure").iterdir()) == [recorded.remote / html]
    snapshot = json.loads((recorded.remote / "run.json").read_bytes())
    assert any(file["path"] == html.as_posix() for file in snapshot["manifest"])
    recorded.scan()
    assert _state(recorded.team) == "published"


def test_allure_report_title_masks_secrets_and_project_path(
    recorded: History, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = _fake_allure_tools(tmp_path, monkeypatch)
    history = _allure_enabled(recorded)
    settings = history.project.settings.model_copy(
        update={"name": f"{history.project.root}/report-{STEP_SECRET}"}
    )
    project = replace(history.project, settings=settings)
    masker = Masker([STEP_SECRET], project.root)
    assert publish.publish_run(project, history.own, RUN_ID, masker=masker).state == "published"
    assert (
        json.loads(capture.read_bytes())["config"]["name"]
        == f"Allure run report - report-**** - {RUN_ID}"
    )


def test_headless_publication_does_not_import_nicegui(recorded: History, tmp_path: Path) -> None:
    env = {**os.environ, "PATH": str(tmp_path), "BUN_INSTALL": str(tmp_path / "missing-bun")}
    child = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-B",
            "-c",
            """
import sys
from pathlib import Path
from sta_fw.config import load_project
from sta_fw.folders import Folders
from sta_fw.publish import publish_run
root, output, work = map(Path, sys.argv[1:4])
folders = Folders(output, output / 'Demo', work)
assert publish_run(load_project(root), folders, sys.argv[4]).state == 'published'
assert 'sta_fw.dashboard' not in sys.modules
assert 'nicegui' not in sys.modules
""",
            str(recorded.project.root),
            str(recorded.own.output_root),
            str(recorded.own.work),
            RUN_ID,
        ],
        env=env,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert child.returncode == 0, child.stderr.decode(errors="replace")


@pytest.mark.parametrize(
    ("mode", "reason_fragment"),
    [
        ("no-bun", "Bun is not installed"),
        ("no-allure", "Allure 3 is not installed"),
        ("old-allure", "Allure 3 is required"),
        ("fail", "Allure report generation failed"),
        ("no-index", "index.html"),
        ("outside-script", "the Allure report loads outside scripts"),
        ("leftover-analytics", "the Allure report loads outside scripts"),
        ("outside-style", "the Allure report loads outside"),
        ("outside-image", "the Allure report loads outside"),
    ],
)
def test_allure_problems_leave_published_run_and_record_reason(
    recorded: History,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    reason_fragment: str,
) -> None:
    capture = _fake_allure_tools(tmp_path, monkeypatch, mode)
    _allure_enabled(recorded).publish_run()
    assert not (recorded.staged / "allure").exists()
    assert not (recorded.remote / "allure").exists()
    assert not list(recorded.local.glob(".allure-*"))
    assert capture.exists() == (mode not in {"no-bun", "no-allure", "old-allure"})
    snapshot = json.loads((recorded.remote / "run.json").read_bytes())
    reason = snapshot["run"]["allure_report_reason"]
    assert reason_fragment in reason
    assert "Tool output must not be saved" not in reason
    assert snapshot["run"]["state"] == "failed"
    assert snapshot["run"]["reason"] is None
    recorded.scan()
    for folders in (recorded.own, recorded.team):
        (run,) = _rows(folders, "runs")
        assert run["publish_state"] == "published"
        assert run["allure_report_reason"] == reason


def test_allure_timeout_ends_tree_with_inherited_output_handles(
    recorded: History, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sta_fw import allure_export

    capture = _fake_allure_tools(tmp_path, monkeypatch, "timeout")
    monkeypatch.setattr(allure_export, "_BUILD_TIMEOUT_SECONDS", 2)
    wait = ProcessTree.wait

    def wait_once_child_started(tree: ProcessTree, timeout: float | None = None) -> int:
        # Starting Python can take longer than the limit on a loaded machine, so the limit counts
        # from the moment the fake tool has started its child and recorded it.
        deadline = time.monotonic() + 60
        while not capture.exists() and tree.poll() is None:
            assert time.monotonic() < deadline, "The fake Allure tool did not start"
            threading.Event().wait(0.05)
        return wait(tree, timeout=timeout)

    monkeypatch.setattr(ProcessTree, "wait", wait_once_child_started)
    try:
        _allure_enabled(recorded).publish_run()
        assert _rows(recorded.own, "runs")[0]["allure_report_reason"] == (
            "Allure report generation timed out"
        )
        assert not (recorded.remote / "allure").exists()
        assert not _is_process_alive(json.loads(capture.read_bytes())["child"])
    finally:
        if capture.exists():
            child = json.loads(capture.read_bytes())["child"]
            if _is_process_alive(child):
                _force_kill_pid(child)


def test_allure_disabled_does_not_start_export(
    recorded: History, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sta_fw import allure_export

    def unexpected_export(*_args: object, **_kwargs: object) -> str | None:
        pytest.fail("Allure export was called despite allure_report: false")

    monkeypatch.setattr(allure_export, "build_allure_report", unexpected_export)
    capture = _fake_allure_tools(tmp_path, monkeypatch)
    recorded.publish_run()
    assert not capture.exists()
    assert not (recorded.staged / "allure").exists()
    assert not (recorded.remote / "allure").exists()
    snapshot = json.loads((recorded.remote / "run.json").read_bytes())
    assert "allure_report_reason" not in snapshot["run"]
    assert _rows(recorded.own, "runs")[0]["allure_report_reason"] is None


def _assert_allure_is_offline(html: str) -> None:
    assert not re.search(r"googletagmanager|gtag\(", html, re.IGNORECASE)
    assert not re.search(r"<script\s[^>]*\bsrc\s*=", html, re.IGNORECASE)


def test_real_allure_build_when_tools_are_available(recorded: History) -> None:
    warnings = [check.detail for check in check_allure_tools(True) if check.status != "ok"]
    if warnings:
        pytest.skip("Real build requires Bun and Allure 3. " + ". ".join(warnings))
    _allure_enabled(recorded).publish_run()
    report = recorded.remote / "allure/index.html"
    assert report.is_file(), _rows(recorded.own, "runs")[0]["allure_report_reason"]
    html = report.read_text(encoding="utf-8")
    _assert_allure_is_offline(html)
    data = b"\n".join(
        base64.b64decode(value) for value in re.findall(r'd\("[^"]+","([A-Za-z0-9+/=]+)"\)', html)
    )
    assert b"Colleague's order" in data
    assert b"Check ****" in data
    assert STEP_SECRET.encode() not in data
    assert list(report.parent.iterdir()) == [report]


@pytest.mark.browser
def test_report_is_accessible_offline(recorded: History, page: Page) -> None:
    recorded.publish_run()
    requests: list[str] = []

    page.on("request", lambda request: requests.append(request.url))
    page.goto((recorded.remote / "report.html").as_uri())
    assert page.get_by_text(FAILURE, exact=True).count() >= 1
    assert page.locator("script").count() == 0
    assert page.title() == f"Run report - Demo - {RUN_ID}"
    assert page.get_by_text("1 case in this run", exact=True).is_visible()
    assert page.get_by_role("list", name="Case results").get_by_text("1 failed").is_visible()
    assert page.get_by_role("heading", name="Case steps", level=6).is_visible()
    assert_readable_text(page)
    assert page.get_by_role("link", name="Screenshot 1").get_attribute("href") == (
        next((recorded.remote / "artifacts").iterdir()).relative_to(recorded.remote).as_posix()
    )
    assert_accessible(page)
    page.set_viewport_size({"width": 320, "height": 800})
    assert page.evaluate("document.documentElement.scrollWidth") <= 320
    assert_accessible(page)
    assert all(url.startswith("file:") for url in requests)


def test_incomplete_existing_publication_does_not_count(recorded: History) -> None:
    recorded.publish_run()
    (recorded.remote / "report.html").unlink()
    assert publish.publish_run(recorded.project, recorded.own, RUN_ID).state != "already published"


def test_import_refuses_inconsistent_counts(recorded: History) -> None:
    recorded.publish_run()
    manifest = recorded.remote / "run.json"
    data = json.loads(manifest.read_bytes())
    data["run"]["passed_count"] = 1
    data["run"]["failed_count"] = 0
    manifest.write_text(json.dumps(data), encoding="utf-8")
    recorded.scan()
    assert _issue(recorded.team) == "damaged"


def test_import_refuses_blank_allure_reason(recorded: History) -> None:
    recorded.publish_run()
    manifest = recorded.remote / "run.json"
    data = json.loads(manifest.read_bytes())
    data["schema_version"] = 2
    data["run"]["allure_report_reason"] = " \t"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    recorded.scan()
    assert _issue(recorded.team) == "damaged"


def test_publish_does_not_create_target_of_dangling_history_link(
    history: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = database_path(history.team.work)
    db.unlink()
    destination = history.team.work / "missing.sqlite"
    _symlink(db, destination)
    attempted: list[Path] = []

    def track(path: Path) -> Any:
        attempted.append(path)
        return connect_readonly(path)

    monkeypatch.setattr(publish, "connect_readonly", track)
    assert publish.publish_run(history.project, history.team, RUN_ID).state == "not published"
    assert not destination.exists()
    assert not attempted


def test_publish_refuses_hard_linked_lock(recorded: History) -> None:
    victim = recorded.local / "keep"
    victim.write_bytes(b"keep")
    lock = recorded.local / ".publish-lock" / "run.lock"
    lock.parent.mkdir()
    os.link(victim, lock)
    assert publish.publish_run(recorded.project, recorded.own, RUN_ID).state == "not published"
    assert victim.read_bytes() == b"keep"


def test_import_refuses_link_to_run_inside_runs(recorded: History) -> None:
    recorded.publish_run()
    moved = recorded.remote.rename(recorded.remote.with_name("relocated"))
    _symlink(recorded.remote, moved, directory=True)
    recorded.scan()
    assert _issue(recorded.team) == "damaged"
    assert _rows(recorded.team, "runs") == []


def test_import_refuses_file_changed_between_check_and_open(
    recorded: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded.publish_run()
    report = recorded.remote / "report.html"
    spare = report.with_name("spare.html")
    shutil.copyfile(report, spare)
    original = report.with_name("original.html")
    os_open = os.open

    def swap_on_open(path: Path, *args: Any, **kwargs: Any) -> int:
        if path == report and not original.exists():
            report.rename(original)
            spare.rename(report)
        return os_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_on_open)
    recorded.scan()
    assert original.is_file()
    assert _rows(recorded.team, "runs") == []
    assert _issue(recorded.team) == "damaged"


@pytest.mark.parametrize(
    "private",
    [
        "/private/outside/report-only.txt",
        r"C:\Private Data\report.txt",
        "file:///private/report.txt",
    ],
    ids=["posix", "windows", "file-uri"],
)
def test_publish_and_allure_skip_non_png_and_mask_external_paths(
    history: History, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private: str
) -> None:
    capture = _fake_allure_tools(tmp_path, monkeypatch)
    history = _allure_enabled(history)
    screenshot = history.local / "artifacts" / "fake.png"
    screenshot.parent.mkdir(parents=True)
    screenshot.write_bytes(b"not a PNG")
    _record(history, ["artifacts/fake.png"], variant=private, error=f'Could not read "{private}"')
    history.publish_run()

    snapshot = json.loads((history.remote / "run.json").read_bytes())
    assert snapshot["results"][0]["variant_id"].startswith("path-variant-")
    assert snapshot["results"][0]["failure_message"] == "Could not read [path removed]"
    assert snapshot["results"][0]["steps"][0]["screenshots"] == []
    assert not list(history.remote.rglob("*.png"))
    for name in ("run.json", "report.html"):
        assert private not in (history.remote / name).read_text(encoding="utf-8")
    files = json.loads(capture.read_bytes())["files"]
    assert not any(name.endswith(".png") for name in files)
    (data,) = files.values()
    result = json.loads(bytes.fromhex(data))
    assert result["statusDetails"]["message"] == "Could not read [path removed]"
    assert result["parameters"][0]["value"].startswith("path-variant-")


def test_allure_reports_scratch_that_cannot_be_removed(
    recorded: History,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    capture = _fake_allure_tools(tmp_path, monkeypatch)
    rmtree = shutil.rmtree

    def locked_on_windows(path: Path, *args: Any, **kwargs: Any) -> None:
        if Path(path).name.startswith(".allure-"):
            raise PermissionError("synthetic sharing violation")
        rmtree(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", locked_on_windows)
        _allure_enabled(recorded).publish_run()

    scratch = Path(json.loads(capture.read_bytes())["cwd"])
    assert scratch.is_dir()
    (record,) = [record for record in caplog.records if record.name == "sta_fw.allure_export"]
    assert "Allure scratch folder could not be removed" in record.message
    assert str(scratch) not in record.message
    assert (recorded.remote / "allure/index.html").is_file()


@pytest.mark.browser
def test_allure_blocks_network_from_inline_code(
    recorded: History, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, page: Page
) -> None:
    _fake_allure_tools(tmp_path, monkeypatch, "inline-fetch")
    _allure_enabled(recorded).publish_run()
    requests: list[str] = []
    errors: list[str] = []
    page.on("request", lambda request: requests.append(request.url))
    page.on("console", lambda message: errors.append(message.text))
    page.route("https://**", lambda route: route.abort())
    page.goto((recorded.remote / "allure/index.html").as_uri())
    assert page.evaluate("window.reportReady") is True
    assert any("Content Security Policy" in error and "connect-src" in error for error in errors)
    assert all(url.startswith("file:") for url in requests)


def test_changed_file_is_refused_at_publication(
    recorded: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    def change_during_copy(src: Path, dst: Path, *, base: Path) -> None:
        if src == recorded.staged / "report.html":
            src.write_bytes(b"report changed after verification")
        copy_file_synced(src, dst, base=base)

    monkeypatch.setattr(publish, "copy_file_synced", change_during_copy)
    assert publish.publish_run(recorded.project, recorded.own, RUN_ID).state == "not published"
    assert _state(recorded.own) == "not published"
    assert not recorded.remote.exists()


def test_retry_refuses_an_old_stage_with_external_paths(
    recorded: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_copy(*_args: object) -> None:
        raise OSError("simulated offline output")

    with monkeypatch.context() as patch:
        patch.setattr(publish, "_publish_staged", fail_copy)
        assert publish.publish_run(recorded.project, recorded.own, RUN_ID).state == "not published"

    manifest = recorded.staged / "run.json"
    data = json.loads(manifest.read_bytes())
    data["results"][0]["variant_id"] = r"C:\private\report.txt"
    manifest.write_text(json.dumps(data), encoding="utf-8")

    outcome = publish.publish_run(recorded.project, recorded.own, RUN_ID)
    assert outcome.state == "not published"
    assert outcome.reason == "The staged report contains nonportable text or invalid screenshots"
    assert _state(recorded.own) == "not published"
    assert not recorded.remote.exists()

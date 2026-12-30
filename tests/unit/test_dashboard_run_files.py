from __future__ import annotations

import html
import json
import platform
import re
import zipfile
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sta_fw.dashboard.history_store import HistoryFileError, HistoryRun, read_history
from sta_fw.dashboard.run_files import (
    read_failed_cases,
    readable_run_name,
    resolve_screenshot,
    run_folder,
    share_contents,
    share_run,
)
from sta_fw.database import connect_database, connect_readonly, database_path, ensure_database
from sta_fw.files import PathOutsideBaseError
from sta_fw.folders import Folders, downloads_folder
from sta_fw.publish import render_report
from sta_fw.published_run import read_run_snapshot
from sta_fw.runs import run_files_dir

from .test_dashboard_history_store import OWN, RESULTS, TEAM, _accept_manifest, _write, seed_run

PUBLISHED_SHOT = "artifacts/screenshot-1.png"

SHOT = "artifacts/ORD-2_small_s1.png"
GOTO_TIMEOUT = (
    "self = <Zone>\n"
    ">           return await func()\n"
    "E           playwright._impl._errors.TimeoutError: Page.goto: Timeout 10000ms exceeded.\n"
    'E             - navigating to "https://shop.example/cart", waiting until "load"\n'
)
MISSING = (
    "E       AssertionError: Locator expected to be visible\n"
    "E       Error: element(s) not found \n"
    'E         - Expect "to_be_visible" with timeout 5000ms\n'
)


@pytest.fixture
def folders(tmp_path: Path) -> Folders:
    output_root = tmp_path / "output"
    work = tmp_path / "work"
    ensure_database(database_path(work))
    return Folders(output_root, output_root / "Project", work)


@pytest.fixture
def history_db(folders: Folders) -> Path:
    db_path = database_path(folders.work)
    seed_run(db_path, OWN, results=RESULTS, machine=platform.node() or "unknown")
    seed_run(
        db_path,
        TEAM,
        started_at="2026-12-16T10:15:00Z",
        source="imported",
        machine="Team",
        selection="Smoke suite",
        results=(("ORD-9", "", "failed"),),
    )
    with closing(connect_database(db_path)) as conn:
        conn.execute(
            "UPDATE results SET failure_phase = 'case', failure_message = ?"
            " WHERE run_id = ? AND case_id = 'ORD-2' AND variant_id = 'small'",
            (GOTO_TIMEOUT, OWN),
        )
        conn.execute(
            "INSERT INTO steps (run_id, case_id, variant_id, step_order, title, started_at,"
            " status, screenshots) VALUES (?, 'ORD-2', 'small', 1, 'Open cart',"
            " '2026-11-10T10:15:00Z', 'failed', ?)",
            (OWN, json.dumps([SHOT])),
        )
        conn.execute(
            "INSERT INTO result_traces VALUES (?, 'ORD-2', 'small', 1, 'traces/cart.zip')", (OWN,)
        )
        # A timeout or a failed click is stored as an error step, not a failed one.
        conn.execute(
            "INSERT INTO steps (run_id, case_id, variant_id, step_order, title, started_at,"
            " status, screenshots) VALUES (?, 'ORD-1', '', 1, 'Place order',"
            " '2026-11-10T10:15:00Z', 'error', '[]')",
            (OWN,),
        )
        conn.execute("UPDATE results SET failure_message = ? WHERE run_id = ?", (MISSING, TEAM))
    return db_path


def _runs(history_db: Path) -> tuple[HistoryRun, HistoryRun]:
    team, own = read_history(history_db).runs
    return team, own


def test_failed_cases_carry_evidence_only_for_runs_made_here(history_db: Path) -> None:
    team, own = _runs(history_db)
    own_cases = read_failed_cases(history_db, own)
    assert [(case.case_id, case.variant_id) for case in own_cases] == [
        ("ORD-1", ""),
        ("ORD-2", "obsolete"),
        ("ORD-2", "small"),
    ]
    assert own_cases[0].failed_step == "Place order"
    cart = own_cases[2]
    assert cart.reason == "The page did not finish loading within 10 seconds."
    assert cart.failed_step == "Open cart"
    assert cart.screenshots == (SHOT,)
    assert cart.traces == ("traces/cart.zip",)

    (imported,) = read_failed_cases(history_db, team)
    assert imported.reason == "Something the test looks for was not on the page."
    assert imported.failed_step == ""
    assert (imported.screenshots, imported.traces) == ((), ())


def test_history_and_the_run_report_give_the_same_reason(history_db: Path) -> None:
    _, own = _runs(history_db)
    cases = read_failed_cases(history_db, own)
    with closing(connect_readonly(history_db)) as conn:
        run, results = read_run_snapshot(conn, OWN, lambda _reference: None)
    report = render_report("Shop", run, results)

    reasons = re.findall(r'<p class="failure-reason">(.*?)</p>', report)
    assert reasons == [html.escape(case.reason, quote=True) for case in cases]
    assert "The page did not finish loading within 10 seconds." in reasons
    assert report.count("<summary>Technical details</summary>") == 1


def test_screenshot_resolves_inside_the_run_and_refuses_anything_else(
    folders: Folders, history_db: Path
) -> None:
    team, own = _runs(history_db)
    cart = read_failed_cases(history_db, own)[2]
    with pytest.raises(FileNotFoundError):
        resolve_screenshot(folders, own, cart, SHOT)
    shot = _write(run_files_dir(folders.work, OWN) / SHOT)
    assert resolve_screenshot(folders, own, cart, SHOT) == shot

    for bad in ("../secret.png", "artifacts/../../x.png", "traces/cart.zip"):
        with pytest.raises((HistoryFileError, PathOutsideBaseError)):
            resolve_screenshot(folders, own, replace(cart, screenshots=(bad,)), bad)
    with pytest.raises(HistoryFileError):
        resolve_screenshot(folders, team, cart, SHOT)


def test_run_folder_prefers_the_shared_folder_and_falls_back_to_this_computer(
    folders: Folders, history_db: Path
) -> None:
    team, own = _runs(history_db)
    shared = run_files_dir(folders.output, TEAM)
    with pytest.raises(FileNotFoundError):
        run_folder(folders, team)
    shared.mkdir(parents=True)
    assert run_folder(folders, team) == shared

    local = run_files_dir(folders.work, OWN)
    local.mkdir(parents=True)
    unshared = replace(own, publish_state="not published")
    assert run_folder(folders, unshared) == local

    with pytest.raises(HistoryFileError):
        run_folder(folders, replace(team, publication_issue=True))
    with pytest.raises(HistoryFileError):
        run_folder(folders, replace(unshared, machine="elsewhere"))


def test_readable_run_name_is_safe_masked_and_unique() -> None:
    entry = HistoryRun(
        run_id="20261221T082443Z_TEAM-PC_tklh0j",
        started_at=datetime(2026, 12, 21, 8, 24, tzinfo=UTC),
        state="failed",
        selection="Smoke: cart",
        environment="staging-SECRET",
        machine="TEAM-PC",
        source="own",
        counts=(),
        publish_state="published",
        allure_reason=None,
        traces=(),
        publication_issue=False,
        can_rerun=True,
        run_json_sha256=None,
    )
    name = readable_run_name(entry, "Shop tests", lambda text: text.replace("SECRET", "****"))
    assert name.startswith("Shop-tests-2026-12-")
    assert name == "Shop-tests-" + name[11:26] + "-failed-Smoke-cart-staging_tklh0j"
    assert "SECRET" not in name
    assert name.endswith("_tklh0j")
    assert all(char.isalnum() or char in "._-" for char in name)


def test_share_by_default_zips_only_manifest_files_and_no_recordings(
    folders: Folders, history_db: Path, tmp_path: Path
) -> None:
    published = run_files_dir(folders.output, TEAM)
    _write(published / "report.html")
    _accept_manifest(history_db, published, allure=False)
    _write(published / "traces/cart.zip")
    team, _ = _runs(history_db)

    target = tmp_path / "Downloads"
    zipped = share_run(folders, team, "Project", target, "readable-name")
    assert zipped == target / "readable-name.zip"
    with zipfile.ZipFile(zipped) as archive:
        assert sorted(archive.namelist()) == ["report.html", "run.json"]
        assert archive.read("report.html") == b"test file"
    assert [path.name for path in target.iterdir()] == ["readable-name.zip"]


def _own_run_with_evidence(folders: Folders, history_db: Path) -> HistoryRun:
    published = run_files_dir(folders.output, OWN)
    _write(published / "report.html")
    _write(published / PUBLISHED_SHOT)
    _accept_manifest(history_db, published, allure=False, run_id=OWN, extra=(PUBLISHED_SHOT,))
    run_files_dir(folders.work, OWN).joinpath("traces").mkdir(parents=True)
    run_files_dir(folders.work, OWN).joinpath("traces/cart.zip").write_bytes(b"recording")
    _, own = _runs(history_db)
    return own


@pytest.mark.parametrize(
    ("screenshots", "recordings", "expected"),
    [
        (True, False, ["artifacts/screenshot-1.png", "report.html", "run.json"]),
        (False, False, ["README.txt", "report.html", "run.json"]),
        (
            True,
            True,
            ["artifacts/screenshot-1.png", "recordings/cart.zip", "report.html", "run.json"],
        ),
        (False, True, ["README.txt", "recordings/cart.zip", "report.html", "run.json"]),
    ],
)
def test_share_holds_exactly_the_ticked_files(
    folders: Folders,
    history_db: Path,
    tmp_path: Path,
    screenshots: bool,
    recordings: bool,
    expected: list[str],
) -> None:
    own = _own_run_with_evidence(folders, history_db)
    assert share_contents(folders, own, "Project") == (True, True)

    zipped = share_run(
        folders,
        own,
        "Project",
        tmp_path / "Downloads",
        "readable-name",
        screenshots=screenshots,
        recordings=recordings,
    )
    with zipfile.ZipFile(zipped) as archive:
        assert sorted(archive.namelist()) == expected
        if recordings:
            assert archive.read("recordings/cart.zip") == b"recording"
        if not screenshots:
            assert "screenshot" in archive.read("README.txt").decode("utf-8")
    assert not any(run_files_dir(folders.output, OWN).rglob("*recordings*"))


@pytest.mark.parametrize("screenshots", [True, False])
def test_share_leaves_out_the_allure_report_with_the_screenshots(
    folders: Folders, history_db: Path, tmp_path: Path, screenshots: bool
) -> None:
    # The Allure report is one file with the screenshots stored inside it.
    published = run_files_dir(folders.output, OWN)
    _write(published / "report.html")
    _write(published / "allure/index.html")
    _write(published / PUBLISHED_SHOT)
    _accept_manifest(history_db, published, allure=True, run_id=OWN, extra=(PUBLISHED_SHOT,))
    _, own = _runs(history_db)

    zipped = share_run(
        folders, own, "Project", tmp_path / "Downloads", "readable-name", screenshots=screenshots
    )
    with zipfile.ZipFile(zipped) as archive:
        names = sorted(archive.namelist())
        if screenshots:
            assert names == ["allure/index.html", PUBLISHED_SHOT, "report.html", "run.json"]
        else:
            assert names == ["README.txt", "report.html", "run.json"]
            assert "Allure report" in archive.read("README.txt").decode("utf-8")


def test_share_offers_only_what_the_run_has(folders: Folders, history_db: Path) -> None:
    published = run_files_dir(folders.output, TEAM)
    _write(published / "report.html")
    _accept_manifest(history_db, published, allure=False)
    team, _ = _runs(history_db)
    assert share_contents(folders, team, "Project") == (False, False)
    # Recordings from another computer are never offered, even when it asks for them.
    zipped = share_run(folders, team, "Project", folders.work / "zips", "team", recordings=True)
    with zipfile.ZipFile(zipped) as archive:
        assert sorted(archive.namelist()) == ["report.html", "run.json"]


def test_share_refuses_changed_files_and_leaves_no_partial_zip(
    folders: Folders, history_db: Path, tmp_path: Path
) -> None:
    published = run_files_dir(folders.output, TEAM)
    report = _write(published / "report.html")
    _accept_manifest(history_db, published, allure=False)
    report.write_bytes(b"x" * report.stat().st_size)
    team, _ = _runs(history_db)

    target = tmp_path / "Downloads"
    with pytest.raises(HistoryFileError):
        share_run(folders, team, "Project", target, "readable-name")
    assert list(target.iterdir()) == []


def test_downloads_folder_uses_the_known_folder_then_home() -> None:
    assert downloads_folder("win32", {}, lambda _: "D:/Shared/Downloads") == Path(
        "D:/Shared/Downloads"
    )
    assert downloads_folder("win32", {"USERPROFILE": "C:/Users/t"}, lambda _: None) == Path(
        "C:/Users/t/Downloads"
    )
    assert downloads_folder("linux", {"HOME": "/home/t"}) == Path("/home/t/Downloads")

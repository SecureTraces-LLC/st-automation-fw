"""Versioned portable run data and its mapping to the local history tables."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from sta_fw.markers import MAX_CATALOGUE_TITLE_LEN
from sta_fw.masking import MAX_STORED_CHARS
from sta_fw.records import FailurePhase, FinalRunState, ResultStatus, StepStatus
from sta_fw.runs import is_run_id
from sta_fw.steps import MAX_STEP_TITLE_LEN

REPORT_FILENAME = "report.html"
ALLURE_REPORT_FILENAME = "allure/index.html"


def _utc_timestamp(value: str) -> str:
    if not value.endswith("Z") or datetime.fromisoformat(value).tzinfo != UTC:
        raise ValueError("Timestamp must be ISO 8601 UTC")
    return value


type Timestamp = Annotated[str, AfterValidator(_utc_timestamp)]
type SqlInteger = Annotated[int, Field(ge=-(2**63), lt=2**63)]
type Count = Annotated[SqlInteger, Field(ge=0)]
type StoredText = Annotated[str, Field(max_length=MAX_STORED_CHARS)]
type CatalogueTitle = Annotated[str, Field(max_length=MAX_CATALOGUE_TITLE_LEN)]
type StepTitle = Annotated[str, Field(max_length=MAX_STEP_TITLE_LEN)]
type ArtifactPath = Annotated[
    str, Field(pattern=r"^artifacts/[A-Za-z0-9_-][A-Za-z0-9._-]{0,75}\.png$")
]
type ManifestPath = ArtifactPath | Literal["report.html", "allure/index.html"]
type Sha256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type CaseKey = tuple[str, str]

_SCREENSHOTS = TypeAdapter(list[str])
_PATH_VARIANT_PREFIX = "path-variant-"
_PATH_VARIANT_ID = re.compile(rf"{_PATH_VARIANT_PREFIX}[1-9][0-9]*")
_ABSOLUTE_PATH = r"(?:(?i:file:)/+|[A-Za-z]:[/\\]|\\{2,}|/)"
_PATH_IN_TEXT = re.compile(
    rf"""(?P<quote>['"]){_ABSOLUTE_PATH}[^\r\n]*?(?P=quote)"""
    rf"""|(?<![\w/\\:<]){_ABSOLUTE_PATH}[^\r\n<>"']*"""
)


def redact_path_text(text: str | None) -> str | None:
    # An unquoted path may contain spaces, so redact through the rest of its line.
    return None if text is None else _PATH_IN_TEXT.sub("[path removed]", text)


def is_path_variant_placeholder(variant_id: str) -> bool:
    return _PATH_VARIANT_ID.fullmatch(variant_id) is not None


class _SnapshotModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class PublishedRunRow(_SnapshotModel):
    run_id: str
    machine: str
    user_name: str
    environment: str
    selection: StoredText
    parallel_limit: SqlInteger
    git_commit: str | None
    git_dirty: Literal[0, 1] | None
    browser: str
    framework_version: str
    started_at: Timestamp
    finished_at: Timestamp
    state: FinalRunState
    reason: StoredText | None
    total_count: Count
    passed_count: Count
    failed_count: Count
    error_count: Count
    skipped_count: Count
    stopped_count: Count
    not_run_count: Count
    allure_report_reason: StoredText | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PublishedStep(_SnapshotModel):
    step_order: Count
    title: StepTitle
    started_at: Timestamp
    finished_at: Timestamp | None
    status: StepStatus
    eventually_attempts: Count | None
    error_message: StoredText | None
    screenshots: list[ArtifactPath]


class PublishedResult(_SnapshotModel):
    case_id: str
    variant_id: str
    status: ResultStatus
    started_at: Timestamp | None
    finished_at: Timestamp | None
    failure_phase: FailurePhase | None
    failure_message: StoredText | None
    area: str
    workflow: str
    scenario: str
    area_title: CatalogueTitle
    workflow_title: CatalogueTitle
    scenario_title: CatalogueTitle
    case_title: CatalogueTitle
    seed: SqlInteger | None
    tags: list[str]
    refs: list[tuple[str, str]]
    apps: list[str]
    steps: list[PublishedStep]


class PublishedFile(_SnapshotModel):
    path: ManifestPath
    size: Count
    sha256: Sha256


class PublishedRun(_SnapshotModel):
    """The schema for run.json. Storage-specific state and trace paths are local to SQLite."""

    schema_version: Literal[1, 2]
    project: str
    run: PublishedRunRow
    results: list[PublishedResult]
    manifest: list[PublishedFile]

    @model_validator(mode="after")
    def _validate_manifest(self) -> Self:
        if not is_run_id(self.run.run_id):
            raise ValueError("Invalid run id")
        counts = Counter(result.status for result in self.results)
        if (
            self.run.total_count != len(self.results)
            or self.run.passed_count != counts["passed"]
            or self.run.failed_count != counts["failed"]
            or self.run.error_count != counts["error"]
            or self.run.skipped_count != counts["skipped"]
            or self.run.stopped_count != counts["stopped"]
            or self.run.not_run_count != counts["not run"]
        ):
            raise ValueError("Run counts do not match results")
        paths = {file.path for file in self.manifest}
        expected = {REPORT_FILENAME}
        expected.update(
            path for result in self.results for step in result.steps for path in step.screenshots
        )
        has_report = ALLURE_REPORT_FILENAME in paths
        has_reason = self.run.allure_report_reason is not None
        if has_reason and not (self.run.allure_report_reason or "").strip():
            raise ValueError("Allure report reason must not be blank")
        if self.schema_version == 2:
            if has_report == has_reason:
                raise ValueError(
                    "Manifest must include the Allure report or the reason it is absent"
                )
            if has_report:
                expected.add(ALLURE_REPORT_FILENAME)
        elif has_report or has_reason:
            raise ValueError("Allure requires published run schema version 2")
        if paths != expected or len(paths) != len(self.manifest):
            raise ValueError("Manifest must list the report and every referenced screenshot once")
        return self


def _case_key(row: sqlite3.Row) -> CaseKey:
    return str(row["case_id"]), str(row["variant_id"])


def _group_rows(
    conn: sqlite3.Connection, query: str, run_id: str
) -> dict[CaseKey, list[sqlite3.Row]]:
    rows: dict[CaseKey, list[sqlite3.Row]] = defaultdict(list)
    for row in conn.execute(query, (run_id,)):
        rows[_case_key(row)].append(row)
    return rows


def read_run_snapshot(
    conn: sqlite3.Connection,
    run_id: str,
    stage_screenshot: Callable[[str], str | None],
) -> tuple[PublishedRunRow, list[PublishedResult]]:
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    run = PublishedRunRow.model_validate({name: row[name] for name in PublishedRunRow.model_fields})

    tags = _group_rows(conn, "SELECT * FROM result_tags WHERE run_id = ? ORDER BY tag", run_id)
    refs = _group_rows(
        conn, "SELECT * FROM result_refs WHERE run_id = ? ORDER BY key, value", run_id
    )
    apps = _group_rows(conn, "SELECT * FROM result_apps WHERE run_id = ? ORDER BY app", run_id)
    steps = _group_rows(conn, "SELECT * FROM steps WHERE run_id = ? ORDER BY step_order", run_id)
    results = []
    rows = conn.execute(
        "SELECT * FROM results WHERE run_id = ?"
        " ORDER BY area, workflow, scenario, case_id, variant_id",
        (run_id,),
    )
    for row in rows:
        key = _case_key(row)
        result_data = dict(row)
        del result_data["run_id"]
        result_data["failure_message"] = redact_path_text(result_data["failure_message"])
        result_data["tags"] = [tag["tag"] for tag in tags.get(key, ())]
        result_data["refs"] = [(ref["key"], ref["value"]) for ref in refs.get(key, ())]
        result_data["apps"] = [app["app"] for app in apps.get(key, ())]
        result_data["steps"] = [
            _snapshot_step(step, stage_screenshot) for step in steps.get(key, ())
        ]
        results.append(PublishedResult.model_validate(result_data))
    run.reason = redact_path_text(run.reason)
    _redact_variant_paths(results)
    return run, results


def _redact_variant_paths(results: list[PublishedResult]) -> None:
    occupied = {(result.case_id, result.variant_id) for result in results}
    number = 0
    for result in results:
        if redact_path_text(result.variant_id) == result.variant_id:
            continue
        while True:
            number += 1
            variant = f"{_PATH_VARIANT_PREFIX}{number}"
            key = result.case_id, variant
            if key not in occupied:
                break
        occupied.add(key)
        result.variant_id = variant


def _snapshot_step(
    row: sqlite3.Row, stage_screenshot: Callable[[str], str | None]
) -> PublishedStep:
    data = dict(row)
    for name in ("run_id", "case_id", "variant_id"):
        del data[name]
    data["error_message"] = redact_path_text(data["error_message"])
    screenshots = _SCREENSHOTS.validate_json(data["screenshots"], strict=True)
    data["screenshots"] = [
        path for screenshot in screenshots if (path := stage_screenshot(screenshot)) is not None
    ]
    return PublishedStep.model_validate(data)


def insert_run_snapshot(conn: sqlite3.Connection, snapshot: PublishedRun, digest: str) -> None:
    """Insert the run in the caller's transaction, without touching the current catalogue."""
    run_id = snapshot.run.run_id
    conn.execute(
        "INSERT INTO runs (run_id, machine, user_name, environment, selection, parallel_limit,"
        " git_commit, git_dirty, browser, framework_version, started_at, finished_at, state,"
        " reason, total_count, passed_count, failed_count, error_count, skipped_count,"
        " stopped_count, not_run_count, allure_report_reason, source, publish_state,"
        " run_json_sha256)"
        " VALUES (:run_id, :machine, :user_name, :environment, :selection, :parallel_limit,"
        " :git_commit, :git_dirty, :browser, :framework_version, :started_at, :finished_at, :state,"
        " :reason, :total_count, :passed_count, :failed_count, :error_count, :skipped_count,"
        " :stopped_count, :not_run_count, :allure_report_reason, 'imported', 'published', :digest)",
        {
            **snapshot.run.model_dump(),
            "allure_report_reason": snapshot.run.allure_report_reason,
            "digest": digest,
        },
    )
    for result in snapshot.results:
        _insert_result(conn, run_id, result)


def _insert_result(conn: sqlite3.Connection, run_id: str, result: PublishedResult) -> None:
    conn.execute(
        "INSERT INTO results (run_id, case_id, variant_id, status, started_at, finished_at,"
        " failure_phase, failure_message, area, workflow, scenario, area_title, workflow_title,"
        " scenario_title, case_title, seed)"
        " VALUES (:run_id, :case_id, :variant_id, :status, :started_at, :finished_at,"
        " :failure_phase, :failure_message, :area, :workflow, :scenario, :area_title,"
        " :workflow_title, :scenario_title, :case_title, :seed)",
        {"run_id": run_id, **result.model_dump(exclude={"steps", "tags", "refs", "apps"})},
    )
    key = (run_id, result.case_id, result.variant_id)
    conn.executemany(
        "INSERT INTO result_tags (run_id, case_id, variant_id, tag) VALUES (?, ?, ?, ?)",
        [(*key, tag) for tag in result.tags],
    )
    conn.executemany(
        "INSERT INTO result_refs (run_id, case_id, variant_id, key, value) VALUES (?, ?, ?, ?, ?)",
        [(*key, ref_key, value) for ref_key, value in result.refs],
    )
    conn.executemany(
        "INSERT INTO result_apps (run_id, case_id, variant_id, app) VALUES (?, ?, ?, ?)",
        [(*key, app) for app in result.apps],
    )
    conn.executemany(
        "INSERT INTO steps (run_id, case_id, variant_id, step_order, title, started_at,"
        " finished_at, status, eventually_attempts, error_message, screenshots)"
        " VALUES (:run_id, :case_id, :variant_id, :step_order, :title, :started_at, :finished_at,"
        " :status, :eventually_attempts, :error_message, :screenshots)",
        [
            {
                "run_id": run_id,
                "case_id": result.case_id,
                "variant_id": result.variant_id,
                **step.model_dump(exclude={"screenshots"}),
                "screenshots": json.dumps(step.screenshots),
            }
            for step in result.steps
        ],
    )

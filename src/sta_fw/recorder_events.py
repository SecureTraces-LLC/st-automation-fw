"""Recording events: the per-worker fallback files and how an event is written to the database."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping

_FALLBACK_PREFIX = "fallback_"
_FALLBACK_SUFFIX = ".jsonl"
_SAFE_WORKER_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _safe_worker_id(worker_id: str) -> str:
    cleaned = _SAFE_WORKER_RE.sub("_", worker_id).strip("_")
    return cleaned or "worker"


def _as_str(mapping: Mapping[str, object], key: str) -> str:
    value = mapping[key]
    if not isinstance(value, str):
        raise ValueError(f"Expected string for {key}")
    return value


def _as_opt_str(mapping: Mapping[str, object], key: str) -> str | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Expected string or null for {key}")
    return value


def _as_int(mapping: Mapping[str, object], key: str) -> int:
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Expected integer for {key}")
    return value


def _as_opt_int(mapping: Mapping[str, object], key: str) -> int | None:
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Expected integer or null for {key}")
    return value


def _as_str_list(mapping: Mapping[str, object], key: str) -> list[str]:
    value = mapping.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"Expected list of strings for {key}")
    return list(value)


def _as_pair_list(mapping: Mapping[str, object], key: str) -> list[tuple[str, str]]:
    value = mapping.get(key, [])
    if not isinstance(value, list):
        raise ValueError(f"Expected list of pairs for {key}")
    pairs: list[tuple[str, str]] = []
    for item in value:
        if (
            not isinstance(item, list)
            or len(item) != 2
            or not isinstance(item[0], str)
            or not isinstance(item[1], str)
        ):
            raise ValueError(f"Expected [key, value] string pair in {key}")
        pairs.append((item[0], item[1]))
    return pairs


def _as_step_dicts(mapping: Mapping[str, object], key: str) -> list[dict[str, object]]:
    value = mapping.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"Expected list of step objects for {key}")
    return list(value)


def _parse_fallback_line(raw_line: bytes) -> dict[str, object] | None:
    try:
        parsed: object = json.loads(raw_line.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_fallback_events(raw_bytes: bytes) -> tuple[list[dict[str, object]], int]:
    """The events of a fallback file and the number of lines that are not one."""
    # Split strictly on LF bytes: str.splitlines() also splits on U+2028/U+2029 inside JSON text.
    lines = raw_bytes.split(b"\n")
    events: list[dict[str, object]] = []
    bad_lines = 0
    for raw_line in lines[:-1]:
        stripped = raw_line.strip(b" \t\r")
        if not stripped:
            continue
        event = _parse_fallback_line(stripped)
        if event is None:
            bad_lines += 1
        else:
            events.append(event)
    trailing = lines[-1].strip(b" \t\r")
    # Bytes after the last LF come from a torn write; they count only if already complete JSON.
    if trailing and (tail_event := _parse_fallback_line(trailing)) is not None:
        events.append(tail_event)
    return events, bad_lines


def _apply_step_upsert(
    conn: sqlite3.Connection,
    run_id: str,
    case_id: str,
    variant_id: str,
    step: Mapping[str, object],
    *,
    allow_update: bool,
) -> None:
    params = (
        run_id,
        case_id,
        variant_id,
        _as_int(step, "step_order"),
        _as_str(step, "title"),
        _as_str(step, "started_at"),
        _as_opt_str(step, "finished_at"),
        _as_str(step, "status"),
        _as_opt_int(step, "eventually_attempts"),
        _as_opt_str(step, "error_message"),
        json.dumps(_as_str_list(step, "screenshots"), separators=(",", ":")),
    )
    if not allow_update:
        conn.execute(
            "INSERT INTO steps ("
            "run_id, case_id, variant_id, step_order, title, started_at, "
            "finished_at, status, eventually_attempts, error_message, screenshots"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, case_id, variant_id, step_order) DO NOTHING",
            params,
        )
        return
    conn.execute(
        "INSERT INTO steps ("
        "run_id, case_id, variant_id, step_order, title, started_at, "
        "finished_at, status, eventually_attempts, error_message, screenshots"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(run_id, case_id, variant_id, step_order) DO UPDATE SET "
        "title = excluded.title, "
        "started_at = excluded.started_at, "
        "finished_at = COALESCE(excluded.finished_at, steps.finished_at), "
        "status = excluded.status, "
        "eventually_attempts = excluded.eventually_attempts, "
        "error_message = excluded.error_message, "
        "screenshots = excluded.screenshots",
        params,
    )


def apply_event(conn: sqlite3.Connection, run_id: str, event: Mapping[str, object]) -> None:
    op = _as_str(event, "op")
    case_id = _as_str(event, "case_id")
    variant_id = _as_str(event, "variant_id")

    if op == "case_started":
        area = _as_opt_str(event, "area") or ""
        workflow = _as_opt_str(event, "workflow") or ""
        scenario = _as_opt_str(event, "scenario") or ""
        area_title = _as_opt_str(event, "area_title") or ""
        workflow_title = _as_opt_str(event, "workflow_title") or ""
        scenario_title = _as_opt_str(event, "scenario_title") or ""
        case_title = _as_opt_str(event, "case_title") or ""
        conn.execute(
            "INSERT INTO results ("
            "run_id, case_id, variant_id, status, started_at, "
            "area, workflow, scenario, "
            "area_title, workflow_title, scenario_title, case_title"
            ") VALUES (?, ?, ?, 'not run', ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, case_id, variant_id) DO UPDATE SET "
            "started_at = COALESCE(results.started_at, excluded.started_at), "
            "area = CASE WHEN results.area = '' THEN excluded.area ELSE results.area END, "
            "workflow = CASE WHEN results.workflow = '' THEN excluded.workflow "
            "ELSE results.workflow END, "
            "scenario = CASE WHEN results.scenario = '' THEN excluded.scenario "
            "ELSE results.scenario END, "
            "area_title = CASE WHEN results.area_title = '' THEN excluded.area_title "
            "ELSE results.area_title END, "
            "workflow_title = CASE WHEN results.workflow_title = '' "
            "THEN excluded.workflow_title ELSE results.workflow_title END, "
            "scenario_title = CASE WHEN results.scenario_title = '' "
            "THEN excluded.scenario_title ELSE results.scenario_title END, "
            "case_title = CASE WHEN results.case_title = '' THEN excluded.case_title "
            "ELSE results.case_title END",
            (
                run_id,
                case_id,
                variant_id,
                _as_str(event, "started_at"),
                area,
                workflow,
                scenario,
                area_title,
                workflow_title,
                scenario_title,
                case_title,
            ),
        )
        tags = list(dict.fromkeys(_as_str_list(event, "tags")))
        if tags:
            conn.executemany(
                "INSERT OR IGNORE INTO result_tags (run_id, case_id, variant_id, tag) "
                "VALUES (?, ?, ?, ?)",
                [(run_id, case_id, variant_id, tag) for tag in tags],
            )
        refs = list(dict.fromkeys(_as_pair_list(event, "refs")))
        if refs:
            conn.executemany(
                "INSERT OR IGNORE INTO result_refs "
                "(run_id, case_id, variant_id, key, value) VALUES (?, ?, ?, ?, ?)",
                [(run_id, case_id, variant_id, rk, rv) for rk, rv in refs],
            )
        # Finished cases replace these with the apps actually used.
        apps = list(dict.fromkeys(_as_str_list(event, "declared_apps")))
        if apps:
            conn.executemany(
                "INSERT OR IGNORE INTO result_apps (run_id, case_id, variant_id, app) "
                "SELECT run_id, case_id, variant_id, ? FROM results "
                "WHERE run_id = ? AND case_id = ? AND variant_id = ? AND status = 'not run'",
                [(app, run_id, case_id, variant_id) for app in apps],
            )
        return

    if op == "step_started":
        _apply_step_upsert(conn, run_id, case_id, variant_id, event, allow_update=False)
        return

    if op == "step_finished":
        _apply_step_upsert(conn, run_id, case_id, variant_id, event, allow_update=True)
        return

    if op == "case_finished":
        traces = _as_str_list(event, "traces")
        conn.execute(
            "INSERT INTO results ("
            "run_id, case_id, variant_id, status, started_at, finished_at, "
            "failure_phase, failure_message, area, workflow, scenario, "
            "area_title, workflow_title, scenario_title, case_title, seed"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, case_id, variant_id) DO UPDATE SET "
            "status = excluded.status, "
            "started_at = COALESCE(results.started_at, excluded.started_at), "
            "finished_at = excluded.finished_at, "
            "failure_phase = excluded.failure_phase, "
            "failure_message = excluded.failure_message, "
            "area = excluded.area, "
            "workflow = excluded.workflow, "
            "scenario = excluded.scenario, "
            "area_title = excluded.area_title, "
            "workflow_title = excluded.workflow_title, "
            "scenario_title = excluded.scenario_title, "
            "case_title = excluded.case_title, "
            "seed = excluded.seed",
            (
                run_id,
                case_id,
                variant_id,
                _as_str(event, "status"),
                _as_opt_str(event, "started_at"),
                _as_opt_str(event, "finished_at"),
                _as_opt_str(event, "failure_phase"),
                _as_opt_str(event, "failure_message"),
                _as_str(event, "area"),
                _as_str(event, "workflow"),
                _as_str(event, "scenario"),
                _as_str(event, "area_title"),
                _as_str(event, "workflow_title"),
                _as_str(event, "scenario_title"),
                _as_str(event, "case_title"),
                _as_opt_int(event, "seed"),
            ),
        )
        key = (run_id, case_id, variant_id)
        conn.execute(
            "DELETE FROM result_tags WHERE run_id = ? AND case_id = ? AND variant_id = ?",
            key,
        )
        tags = list(dict.fromkeys(_as_str_list(event, "tags")))
        if tags:
            conn.executemany(
                "INSERT INTO result_tags (run_id, case_id, variant_id, tag) VALUES (?, ?, ?, ?)",
                [(run_id, case_id, variant_id, tag) for tag in tags],
            )
        conn.execute(
            "DELETE FROM result_refs WHERE run_id = ? AND case_id = ? AND variant_id = ?",
            key,
        )
        refs = list(dict.fromkeys(_as_pair_list(event, "refs")))
        if refs:
            conn.executemany(
                "INSERT INTO result_refs (run_id, case_id, variant_id, key, value) "
                "VALUES (?, ?, ?, ?, ?)",
                [(run_id, case_id, variant_id, rk, rv) for rk, rv in refs],
            )
        conn.execute(
            "DELETE FROM result_apps WHERE run_id = ? AND case_id = ? AND variant_id = ?",
            key,
        )
        apps = _as_str_list(event, "apps")
        if apps:
            conn.executemany(
                "INSERT INTO result_apps (run_id, case_id, variant_id, app) VALUES (?, ?, ?, ?)",
                [(run_id, case_id, variant_id, app) for app in apps],
            )
        conn.execute(
            "DELETE FROM result_traces WHERE run_id = ? AND case_id = ? AND variant_id = ?",
            key,
        )
        if traces:
            conn.executemany(
                "INSERT INTO result_traces (run_id, case_id, variant_id, trace_order, path) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (run_id, case_id, variant_id, idx, trace_path)
                    for idx, trace_path in enumerate(traces, start=1)
                ],
            )
        for step in _as_step_dicts(event, "steps"):
            _apply_step_upsert(conn, run_id, case_id, variant_id, step, allow_update=True)
        return

    raise ValueError(f"Unknown fallback event operation: {op}")

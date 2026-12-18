CREATE TABLE cases (
    case_id TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    node_id TEXT NOT NULL,
    area TEXT NOT NULL,
    workflow TEXT NOT NULL,
    scenario TEXT NOT NULL,
    area_title TEXT NOT NULL,
    workflow_title TEXT NOT NULL,
    scenario_title TEXT NOT NULL,
    case_title TEXT NOT NULL,
    serial_key TEXT,
    serial_order INTEGER,
    file TEXT NOT NULL,
    line INTEGER NOT NULL,
    removed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (case_id, variant_id)
);

CREATE TABLE case_tags (
    case_id TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    tag TEXT NOT NULL,
    PRIMARY KEY (case_id, variant_id, tag)
);

CREATE TABLE case_refs (
    case_id TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (case_id, variant_id, key, value)
);

CREATE INDEX idx_case_refs_key_value ON case_refs (key, value);

CREATE TABLE case_apps (
    case_id TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    app TEXT NOT NULL,
    PRIMARY KEY (case_id, variant_id, app)
);

CREATE TABLE runs (
    run_id TEXT PRIMARY KEY,
    machine TEXT NOT NULL,
    user_name TEXT NOT NULL,
    environment TEXT NOT NULL,
    selection TEXT NOT NULL DEFAULT '',
    parallel_limit INTEGER NOT NULL,
    git_commit TEXT,
    git_dirty INTEGER,
    browser TEXT NOT NULL,
    browser_visible INTEGER,
    browser_mode TEXT,
    framework_version TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    state TEXT NOT NULL,
    reason TEXT,
    total_count INTEGER NOT NULL DEFAULT 0,
    passed_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    stopped_count INTEGER NOT NULL DEFAULT 0,
    not_run_count INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'own',
    publish_state TEXT NOT NULL DEFAULT 'not published',
    run_json_sha256 TEXT,
    allure_report_reason TEXT,
    publish_reason TEXT,
    backup_note TEXT
);

CREATE INDEX idx_runs_started_at ON runs (started_at);

CREATE TABLE results (
    run_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    failure_phase TEXT,
    failure_message TEXT,
    area TEXT NOT NULL,
    workflow TEXT NOT NULL,
    scenario TEXT NOT NULL,
    area_title TEXT NOT NULL,
    workflow_title TEXT NOT NULL,
    scenario_title TEXT NOT NULL,
    case_title TEXT NOT NULL,
    seed INTEGER,
    PRIMARY KEY (run_id, case_id, variant_id)
);

CREATE INDEX idx_results_case ON results (case_id, variant_id);

CREATE TABLE result_tags (
    run_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    tag TEXT NOT NULL,
    PRIMARY KEY (run_id, case_id, variant_id, tag)
);

CREATE TABLE result_refs (
    run_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (run_id, case_id, variant_id, key, value)
);

CREATE INDEX idx_result_refs_key_value ON result_refs (key, value);

CREATE TABLE result_apps (
    run_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    app TEXT NOT NULL,
    PRIMARY KEY (run_id, case_id, variant_id, app)
);

CREATE TABLE result_traces (
    run_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    trace_order INTEGER NOT NULL,
    path TEXT NOT NULL,
    PRIMARY KEY (run_id, case_id, variant_id, trace_order)
);

CREATE TABLE steps (
    run_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    step_order INTEGER NOT NULL,
    title TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    eventually_attempts INTEGER,
    error_message TEXT,
    screenshots TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (run_id, case_id, variant_id, step_order)
);

CREATE TABLE published_run_issues (
    month TEXT NOT NULL,
    run_id TEXT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (month, run_id)
);

CREATE TABLE project_owner (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);

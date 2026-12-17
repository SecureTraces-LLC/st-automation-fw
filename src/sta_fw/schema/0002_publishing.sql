ALTER TABLE runs ADD COLUMN source TEXT NOT NULL DEFAULT 'own';
ALTER TABLE runs ADD COLUMN publish_state TEXT NOT NULL DEFAULT 'not published';
ALTER TABLE runs ADD COLUMN run_json_sha256 TEXT;

CREATE TABLE published_run_issues (
    month TEXT NOT NULL,
    run_id TEXT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (month, run_id)
);

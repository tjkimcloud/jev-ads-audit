-- B0 foundation tables. Later builds add their tables as new numbered migrations.

CREATE TABLE runs (
    run_id       TEXT PRIMARY KEY,
    workspace    TEXT NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('competitor', 'own', 'chatgpt', 'eval', 'maintenance')),
    status       TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'rolled_back')),
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    code_version TEXT NOT NULL,
    manifest     TEXT NOT NULL  -- JSON: filters, provider + adapter versions, model pins, pack versions
);

CREATE TABLE failures (
    failure_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT NOT NULL REFERENCES runs(run_id),
    stage      TEXT NOT NULL,
    record     TEXT,
    error      TEXT NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 1,
    outcome    TEXT NOT NULL CHECK (outcome IN ('retried_ok', 'skipped', 'marked_missing', 'halted')),
    at         TEXT NOT NULL
);

CREATE TABLE costs (
    cost_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        TEXT NOT NULL REFERENCES runs(run_id),
    provider      TEXT NOT NULL,
    stage         TEXT NOT NULL,
    units         REAL NOT NULL,
    unit          TEXT NOT NULL,
    estimated_usd REAL NOT NULL,
    actual_usd    REAL,  -- filled by monthly invoice reconciliation
    at            TEXT NOT NULL
);

CREATE INDEX idx_failures_run ON failures(run_id);
CREATE INDEX idx_costs_run ON costs(run_id);

-- 002_llm_calls_runs (F3): the model-call log and the runs it is charged to (tech-design 4, 7.1).
-- llm_calls is append-only: one row per attempt, refused calls included (ok = 0, cost_usd = 0).
-- Times are ISO 8601 UTC with an offset. Forward-only: never edit; add a new migration.

CREATE TABLE runs (
    id         INTEGER PRIMARY KEY,
    kind       TEXT    NOT NULL,
    started_at TEXT    NOT NULL,
    ended_at   TEXT,
    cap_usd    REAL    NOT NULL CHECK (cap_usd >= 0),
    spent_usd  REAL    NOT NULL DEFAULT 0 CHECK (spent_usd >= 0),
    outcome    TEXT
);

CREATE TABLE llm_calls (
    id            INTEGER PRIMARY KEY,
    run_id        INTEGER NOT NULL REFERENCES runs (id),
    purpose       TEXT    NOT NULL,
    model         TEXT    NOT NULL,
    prompt_name   TEXT    NOT NULL,
    prompt_sha256 TEXT    NOT NULL,
    input_tokens  INTEGER,
    output_tokens INTEGER,
    cache_read    INTEGER,
    cache_write   INTEGER,
    cost_usd      REAL    NOT NULL CHECK (cost_usd >= 0),
    est_cost_usd  REAL    NOT NULL CHECK (est_cost_usd >= 0),
    ok            INTEGER NOT NULL CHECK (ok IN (0, 1)),
    error         TEXT,
    latency_ms    INTEGER,
    created_at    TEXT    NOT NULL
);

CREATE INDEX llm_calls_created_at ON llm_calls (created_at);
CREATE INDEX llm_calls_run_id ON llm_calls (run_id);

-- Append-only (tech-design 4): rows are never changed or deleted.
CREATE TRIGGER llm_calls_no_update BEFORE UPDATE ON llm_calls
BEGIN
    SELECT RAISE(ABORT, 'llm_calls is append-only');
END;

CREATE TRIGGER llm_calls_no_delete BEFORE DELETE ON llm_calls
BEGIN
    SELECT RAISE(ABORT, 'llm_calls is append-only');
END;

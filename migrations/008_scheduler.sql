-- A4 job scheduler and the single-runner lease (issue #113, tech-design 6.10 and 1).
--
-- job_slots: one row per due time of a timed job, inserted before the job starts (claim), so a
-- restart or a second pass in the same minute never runs it twice. slot_at is the due time in
-- UTC (ISO 8601). outcome: ok, busy, error:<ErrorType>, missed, interrupted, NULL while running.
-- Bookkeeping, not household data: rows older than 35 days are deleted by the scheduler.
CREATE TABLE job_slots (
    job        TEXT    NOT NULL,
    slot_at    TEXT    NOT NULL,
    claimed_at TEXT    NOT NULL,
    ended_at   TEXT,
    outcome    TEXT,
    attempts   INTEGER NOT NULL DEFAULT 1 CHECK (attempts IN (1, 2)),
    PRIMARY KEY (job, slot_at)
);

-- lease: one row (name 'runner') held by the copy that runs the scheduler and the bot poller.
-- holder is a random token per process; a lease not renewed for 90 seconds is stale.
CREATE TABLE lease (
    name       TEXT PRIMARY KEY,
    holder     TEXT NOT NULL,
    taken_at   TEXT NOT NULL,
    renewed_at TEXT NOT NULL
);

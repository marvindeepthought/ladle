-- M2 error store and restarts (issue #135, tech-design 11.4). health_days is written by M3.
--
-- Codes, places and counts only: never an error's text, arguments or any household data.
CREATE TABLE error_signatures (
    id            INTEGER PRIMARY KEY,
    type          TEXT    NOT NULL,
    module        TEXT    NOT NULL,
    function      TEXT    NOT NULL,
    area          TEXT    NOT NULL,
    line          INTEGER NOT NULL,
    first_seen    TEXT    NOT NULL,
    last_seen     TEXT    NOT NULL,
    count         INTEGER NOT NULL CHECK (count >= 1),
    first_release TEXT    NOT NULL,
    last_release  TEXT    NOT NULL,
    UNIQUE (type, module, function, area)
);

-- minute is UTC to the minute (2027-01-04T10:15+00:00), so text compares in time order.
-- Rows older than 90 days are deleted.
CREATE TABLE error_counts (
    signature_id INTEGER NOT NULL REFERENCES error_signatures (id),
    minute       TEXT    NOT NULL,
    release      TEXT    NOT NULL,
    n            INTEGER NOT NULL CHECK (n >= 1),
    PRIMARY KEY (signature_id, minute, release)
);
CREATE INDEX error_counts_minute ON error_counts (minute);

-- One row per start. ended_at stays NULL when the process was killed; the next start then has
-- after_crash = 1. Rows older than 90 days are deleted, never the newest.
CREATE TABLE boots (
    id          INTEGER PRIMARY KEY,
    started_at  TEXT    NOT NULL,
    release     TEXT    NOT NULL,
    after_crash INTEGER NOT NULL CHECK (after_crash IN (0, 1)),
    ended_at    TEXT
);

-- One row per IST date, from the daily checks (M3).
CREATE TABLE health_days (
    date       TEXT PRIMARY KEY,
    verdict    TEXT NOT NULL,
    findings   TEXT NOT NULL CHECK (json_valid(findings)),
    vitals     TEXT NOT NULL CHECK (json_valid(vitals)),
    created_at TEXT NOT NULL
);

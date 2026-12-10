-- 002_events (F2): the raw, append-only event store (prd 8.1 and 8.2, tech-design 4 and 5).
-- app/events.py validates every row before it is written; the CHECKs here are a backstop.
-- Rows are never updated or deleted: the two triggers refuse both. A wrong event is
-- corrected by a later event, never by editing history.
CREATE TABLE events (
    event_id     TEXT    PRIMARY KEY,
    type         TEXT    NOT NULL,
    payload      TEXT    NOT NULL CHECK (json_valid(payload) AND json_type(payload) = 'object'),
    device_role  TEXT    NOT NULL CHECK (device_role IN ('kitchen', 'household', 'system')),
    device_id    TEXT,
    app_version  TEXT    NOT NULL,
    online       INTEGER CHECK (online IN (0, 1)),
    device_ts    TEXT    NOT NULL,
    server_ts    TEXT    NOT NULL,
    household_id INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX events_type_server_ts ON events (type, server_ts);

CREATE TRIGGER events_no_update BEFORE UPDATE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;

CREATE TRIGGER events_no_delete BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;

-- 003_data_model (F4): the tables of tech-design 4, except `events` (F2's migration) and
-- `llm_calls` and `runs` (F3's migration). Forward-only (tech-design 11): never edit this
-- file once applied; add a new one. Columns refer to tables other issues create (an LLM call
-- id, a run id) without a foreign key, so this file applies whichever of them merges first.
--
-- Conventions: booleans are INTEGER 0/1 with a CHECK; times and dates are ISO 8601 TEXT
-- (dates YYYY-MM-DD, times UTC with offset); JSON columns hold JSON text and are checked with
-- json_valid. Every household-data table carries `household_id INTEGER NOT NULL DEFAULT 1`
-- (tech-design 4); v1 has one household. Lists of values in CHECKs come from the prd; a
-- column whose values no spec fixes yet is left open for the issue that writes it.

-- Catalog ----------------------------------------------------------------------------------

CREATE TABLE dishes (
    id              INTEGER PRIMARY KEY,
    household_id    INTEGER NOT NULL DEFAULT 1,
    name_en         TEXT    NOT NULL UNIQUE CHECK (length(trim(name_en)) > 0),
    name_ta         TEXT    NOT NULL CHECK (length(trim(name_ta)) > 0),
    slots           TEXT    NOT NULL CHECK (json_valid(slots) AND json_type(slots) = 'array'),
    main_items      TEXT    NOT NULL
                    CHECK (json_valid(main_items) AND json_type(main_items) = 'array'),
    side            INTEGER NOT NULL DEFAULT 0 CHECK (side IN (0, 1)),
    repeat_gap_days INTEGER NOT NULL DEFAULT 3 CHECK (repeat_gap_days >= 1),
    photo_path      TEXT,
    active          INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
);

CREATE TABLE audio_clips (
    id           INTEGER PRIMARY KEY,
    household_id INTEGER NOT NULL DEFAULT 1,
    dish_id      INTEGER NOT NULL REFERENCES dishes (id),
    provider     TEXT    NOT NULL,
    voice        TEXT    NOT NULL,
    path         TEXT    NOT NULL,
    chosen       INTEGER NOT NULL DEFAULT 0 CHECK (chosen IN (0, 1))
);

-- Items and pantry -------------------------------------------------------------------------

CREATE TABLE items (
    item           TEXT    PRIMARY KEY CHECK (length(trim(item)) > 0),
    household_id   INTEGER NOT NULL DEFAULT 1,
    category       TEXT,
    shelf_days     INTEGER CHECK (shelf_days IS NULL OR shelf_days >= 0),
    perishable     INTEGER NOT NULL DEFAULT 0 CHECK (perishable IN (0, 1)),
    always_stocked INTEGER NOT NULL DEFAULT 0 CHECK (always_stocked IN (0, 1))
);

CREATE TABLE item_aliases (
    raw_name     TEXT    PRIMARY KEY CHECK (length(trim(raw_name)) > 0),
    household_id INTEGER NOT NULL DEFAULT 1,
    item         TEXT    NOT NULL,
    confirmed_at TEXT,
    deleted      INTEGER NOT NULL DEFAULT 0 CHECK (deleted IN (0, 1))
);

CREATE TABLE purchases (
    id            INTEGER PRIMARY KEY,
    household_id  INTEGER NOT NULL DEFAULT 1,
    source        TEXT    NOT NULL,
    store         TEXT,
    account_label TEXT,
    order_ref     TEXT,
    purchased_on  TEXT,
    total         REAL,
    raw_path      TEXT,
    state         TEXT    NOT NULL DEFAULT 'stored'
                  CHECK (state IN ('stored', 'extracted', 'valid', 'invalid', 'applied')),
    confirmed_at  TEXT,
    deleted       INTEGER NOT NULL DEFAULT 0 CHECK (deleted IN (0, 1))
);

CREATE TABLE purchase_lines (
    id           INTEGER PRIMARY KEY,
    household_id INTEGER NOT NULL DEFAULT 1,
    purchase_id  INTEGER NOT NULL REFERENCES purchases (id),
    raw_name     TEXT    NOT NULL,
    item         TEXT,
    qty          REAL,
    unit         TEXT,
    price        REAL,
    category     TEXT
);

CREATE INDEX purchase_lines_by_purchase ON purchase_lines (purchase_id);

CREATE TABLE pantry_items (
    id             INTEGER PRIMARY KEY,
    household_id   INTEGER NOT NULL DEFAULT 1,
    item           TEXT    NOT NULL,
    qty            REAL,
    unit           TEXT,
    bought_on      TEXT,
    expires_on     TEXT,
    status         TEXT    NOT NULL,
    source_line_id INTEGER REFERENCES purchase_lines (id)
);

CREATE INDEX pantry_items_by_status_expiry ON pantry_items (status, expires_on);

CREATE TABLE usual_haul (
    household_id INTEGER NOT NULL DEFAULT 1,
    item         TEXT    NOT NULL CHECK (length(trim(item)) > 0),
    qty          REAL    NOT NULL CHECK (qty > 0),
    unit         TEXT    NOT NULL CHECK (length(trim(unit)) > 0)
);

-- Plans and meals --------------------------------------------------------------------------

-- Append-only: a plan version is never changed or removed.
CREATE TABLE plans (
    version      INTEGER PRIMARY KEY,
    household_id INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT    NOT NULL,
    job          TEXT    NOT NULL,
    inputs       TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(inputs))
);

CREATE TRIGGER plans_no_update BEFORE UPDATE ON plans
BEGIN
    SELECT RAISE(ABORT, 'plans is append-only');
END;

CREATE TRIGGER plans_no_delete BEFORE DELETE ON plans
BEGIN
    SELECT RAISE(ABORT, 'plans is append-only');
END;

-- The current view of each slot: position 0 is the main, 1 and 2 the sides (prd 2, 5.2 rule
-- 5). `row_version` goes up by one on every change; a proposal stores the version it saw and
-- Confirm refuses a stale one (tech-design 1).
CREATE TABLE meals (
    household_id INTEGER NOT NULL DEFAULT 1,
    date         TEXT    NOT NULL,
    slot         TEXT    NOT NULL CHECK (slot IN ('lunch', 'dinner')),
    position     INTEGER NOT NULL DEFAULT 0 CHECK (position BETWEEN 0 AND 2),
    dish_id      INTEGER NOT NULL REFERENCES dishes (id),
    plan_version INTEGER NOT NULL REFERENCES plans (version),
    row_version  INTEGER NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    locked       INTEGER NOT NULL DEFAULT 0 CHECK (locked IN (0, 1)),
    status       TEXT    NOT NULL DEFAULT 'planned'
                 CHECK (status IN ('planned', 'changed', 'skipped')),
    reason       TEXT,
    PRIMARY KEY (household_id, date, slot, position)
);

CREATE TABLE notes (
    id              INTEGER PRIMARY KEY,
    household_id    INTEGER NOT NULL DEFAULT 1,
    text            TEXT    NOT NULL,
    type            TEXT    NOT NULL,
    payload         TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(payload)),
    effective_from  TEXT,
    expires_on      TEXT,
    created_by_role TEXT    NOT NULL
);

CREATE TABLE days (
    household_id   INTEGER NOT NULL DEFAULT 1,
    date           TEXT    NOT NULL,
    told_cook      TEXT    CHECK (told_cook IS NULL OR told_cook IN ('yes', 'no')),
    skipped_reason TEXT,
    PRIMARY KEY (household_id, date)
);

-- Capture, alerts and the bot --------------------------------------------------------------

-- Append-only in tech-design 4: one row per run, written when the run ends.
CREATE TABLE capture_runs (
    id               INTEGER PRIMARY KEY,
    household_id     INTEGER NOT NULL DEFAULT 1,
    account_label    TEXT    NOT NULL,
    started_at       TEXT    NOT NULL,
    steps            INTEGER NOT NULL DEFAULT 0,
    orders_seen      INTEGER NOT NULL DEFAULT 0,
    orders_saved     INTEGER NOT NULL DEFAULT 0,
    cost_usd         REAL    NOT NULL DEFAULT 0,
    outcome          TEXT,
    screenshots_path TEXT
);

CREATE TRIGGER capture_runs_no_update BEFORE UPDATE ON capture_runs
BEGIN
    SELECT RAISE(ABORT, 'capture_runs is append-only');
END;

CREATE TRIGGER capture_runs_no_delete BEFORE DELETE ON capture_runs
BEGIN
    SELECT RAISE(ABORT, 'capture_runs is append-only');
END;

CREATE TABLE alerts (
    id                INTEGER PRIMARY KEY,
    kind              TEXT    NOT NULL,
    message           TEXT    NOT NULL,
    raised_at         TEXT    NOT NULL,
    cleared_at        TEXT,
    notified_raise_at TEXT,
    notified_clear_at TEXT
);

-- At most one open alert per kind.
CREATE UNIQUE INDEX alerts_one_open_per_kind ON alerts (kind) WHERE cleared_at IS NULL;

-- One row: the next getUpdates offset.
CREATE TABLE bot_offset (
    id             INTEGER PRIMARY KEY CHECK (id = 1),
    last_update_id INTEGER NOT NULL
);

-- Append-only; kept as the eval source (tech-design 4). `llm_call_id` points at F3's
-- llm_calls table, without a foreign key (see the header).
CREATE TABLE bot_messages (
    id           INTEGER PRIMARY KEY,
    household_id INTEGER NOT NULL DEFAULT 1,
    update_id    INTEGER UNIQUE,
    role         TEXT    NOT NULL,
    text         TEXT,
    sent_at      TEXT,
    received_at  TEXT,
    action       TEXT    CHECK (action IS NULL OR json_valid(action)),
    llm_call_id  INTEGER
);

CREATE TRIGGER bot_messages_no_update BEFORE UPDATE ON bot_messages
BEGIN
    SELECT RAISE(ABORT, 'bot_messages is append-only');
END;

CREATE TRIGGER bot_messages_no_delete BEFORE DELETE ON bot_messages
BEGIN
    SELECT RAISE(ABORT, 'bot_messages is append-only');
END;

-- `id` is random (tech-design 4), so a proposal can't be guessed from a button. `row_version`
-- is the touched row's version when proposed (NULL when the action touches no row); Confirm
-- applies only if it still matches.
CREATE TABLE proposals (
    id           TEXT    PRIMARY KEY CHECK (length(id) >= 16),
    household_id INTEGER NOT NULL DEFAULT 1,
    role         TEXT    NOT NULL,
    chat_ref     TEXT    NOT NULL,
    action       TEXT    NOT NULL,
    fields       TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(fields)),
    touched_row  TEXT,
    row_version  INTEGER CHECK (row_version IS NULL OR row_version >= 1),
    message_id   INTEGER,
    created_at   TEXT    NOT NULL,
    expires_at   TEXT    NOT NULL,
    outcome      TEXT    CHECK (outcome IS NULL OR outcome IN
                     ('confirmed', 'cancelled', 'expired', 'stale', 'late_declined')),
    decided_at   TEXT,
    reproposed   INTEGER NOT NULL DEFAULT 0 CHECK (reproposed IN (0, 1))
);

-- Append-only; one notice per job run. `run_id` points at F3's runs table, without a
-- foreign key (see the header).
CREATE TABLE fallback_notices (
    run_id  INTEGER PRIMARY KEY,
    reasons TEXT    NOT NULL CHECK (json_valid(reasons) AND json_type(reasons) = 'array'),
    sent_at TEXT
);

CREATE TRIGGER fallback_notices_no_update BEFORE UPDATE ON fallback_notices
BEGIN
    SELECT RAISE(ABORT, 'fallback_notices is append-only');
END;

CREATE TRIGGER fallback_notices_no_delete BEFORE DELETE ON fallback_notices
BEGIN
    SELECT RAISE(ABORT, 'fallback_notices is append-only');
END;

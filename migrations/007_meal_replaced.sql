-- 007_meal_replaced (P4, tech-design 6.6, decisions.md 11 Dec): a position that a replan or a
-- swap drops (a side the new main doesn't take) is kept with status 'replaced', never deleted.
-- SQLite can't change a CHECK in place, so meals is rebuilt and every row copied unchanged.
-- Nothing references meals and it has no triggers, indexes or views of its own.
-- Forward-only: never edit this file.
CREATE TABLE meals_007 (
    household_id INTEGER NOT NULL DEFAULT 1,
    date         TEXT    NOT NULL,
    slot         TEXT    NOT NULL CHECK (slot IN ('lunch', 'dinner')),
    position     INTEGER NOT NULL DEFAULT 0 CHECK (position BETWEEN 0 AND 2),
    dish_id      INTEGER NOT NULL REFERENCES dishes (id),
    plan_version INTEGER NOT NULL REFERENCES plans (version),
    row_version  INTEGER NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    locked       INTEGER NOT NULL DEFAULT 0 CHECK (locked IN (0, 1)),
    status       TEXT    NOT NULL DEFAULT 'planned'
                 CHECK (status IN ('planned', 'changed', 'skipped', 'replaced')),
    reason       TEXT,
    PRIMARY KEY (household_id, date, slot, position)
);

INSERT INTO meals_007 (household_id, date, slot, position, dish_id, plan_version, row_version,
                       locked, status, reason)
SELECT household_id, date, slot, position, dish_id, plan_version, row_version, locked, status,
       reason
FROM meals;

DROP TABLE meals;
ALTER TABLE meals_007 RENAME TO meals;

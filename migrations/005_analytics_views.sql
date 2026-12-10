-- 005_analytics_views (V1): the prd 8.3 measures as read-only SQL views (tech-design 5.1).
-- Every view reads `events` (cost reads `llm_calls`), so a replay or dry run gets the same
-- numbers from the same events. Time is IST, a fixed +05:30 (+330 minutes): kitchen
-- measures use device_ts, every other event server_ts. Weeks start on Monday. "Latest" is
-- the highest server_ts, ties to the row stored later (rowid). Rates are NULL on a zero
-- denominator. Forward-only: to change a definition, add a migration that drops and
-- recreates the view; never edit this file.

-- Helpers (not measures) ---------------------------------------------------------------

-- Every event with its IST time and date, and an ordering key for "latest".
CREATE VIEW va_events AS
SELECT
    e.rowid AS seq,
    e.type,
    e.payload,
    e.server_ts,
    julianday(e.server_ts) AS server_jd,
    datetime(
        CASE WHEN e.type IN ('heartbeat', 'audio_play') THEN e.device_ts ELSE e.server_ts END,
        '+330 minutes'
    ) AS ist_ts,
    date(
        CASE WHEN e.type IN ('heartbeat', 'audio_play') THEN e.device_ts ELSE e.server_ts END,
        '+330 minutes'
    ) AS ist_date
FROM events AS e;

-- The latest meal_status_set per (date, slot).
CREATE VIEW va_slot_status AS
SELECT date, slot, status
FROM (
    SELECT
        json_extract(payload, '$.date') AS date,
        json_extract(payload, '$.slot') AS slot,
        json_extract(payload, '$.status') AS status,
        row_number() OVER (
            PARTITION BY json_extract(payload, '$.date'), json_extract(payload, '$.slot')
            ORDER BY server_jd DESC, seq DESC
        ) AS rn
    FROM va_events
    WHERE type = 'meal_status_set'
)
WHERE rn = 1;

-- The latest day_skipped per date (reason `unskip` undoes a skip).
CREATE VIEW va_day_skip AS
SELECT date, reason
FROM (
    SELECT
        json_extract(payload, '$.date') AS date,
        json_extract(payload, '$.reason') AS reason,
        row_number() OVER (
            PARTITION BY json_extract(payload, '$.date') ORDER BY server_jd DESC, seq DESC
        ) AS rn
    FROM va_events
    WHERE type = 'day_skipped'
)
WHERE rn = 1;

-- The calendar ---------------------------------------------------------------------------

CREATE VIEW v_calendar AS
WITH RECURSIVE
    bounds AS (
        SELECT
            (SELECT min(d) FROM (
                SELECT date(server_ts, '+330 minutes') AS d FROM events
                UNION ALL
                SELECT json_extract(payload, '$.date') FROM events
                WHERE type IN ('told_cook_answered', 'day_skipped')
            )) AS lo,
            (SELECT max(date(server_ts, '+330 minutes')) FROM events) AS hi
    ),
    span(date) AS (
        SELECT lo FROM bounds WHERE lo IS NOT NULL AND lo <= hi
        UNION ALL
        SELECT date(span.date, '+1 day') FROM span, bounds WHERE span.date < bounds.hi
    )
SELECT
    date,
    date(date, '-' || ((CAST(strftime('%w', date) AS INTEGER) + 6) % 7) || ' days')
        AS week_start,
    CASE WHEN strftime('%w', date) = '0' THEN 0 ELSE 1 END AS cook_day
FROM span;

-- Followed days (the success measure, prd 8.3 and 8.4) ----------------------------------

CREATE VIEW v_counted_days AS
SELECT
    date,
    week_start,
    skipped,
    slots_skipped,
    CASE WHEN skipped = 0 AND slots_skipped < 2 THEN 1 ELSE 0 END AS counted
FROM (
    SELECT
        c.date,
        c.week_start,
        CASE WHEN s.reason IS NOT NULL AND s.reason <> 'unskip' THEN 1 ELSE 0 END AS skipped,
        (SELECT count(*) FROM va_slot_status AS m
         WHERE m.date = c.date AND m.status = 'skipped') AS slots_skipped
    FROM v_calendar AS c
    LEFT JOIN va_day_skip AS s ON s.date = c.date
    WHERE c.cook_day = 1
);

CREATE VIEW v_followed_days AS
SELECT
    d.date,
    d.week_start,
    d.counted,
    a.answer,
    CASE WHEN d.counted = 1 AND a.answer = 'no' THEN 1 ELSE 0 END AS followed
FROM v_counted_days AS d
LEFT JOIN (
    SELECT date, answer
    FROM (
        SELECT
            json_extract(payload, '$.date') AS date,
            json_extract(payload, '$.answer') AS answer,
            row_number() OVER (
                PARTITION BY json_extract(payload, '$.date') ORDER BY server_jd DESC, seq DESC
            ) AS rn
        FROM va_events
        WHERE type = 'told_cook_answered'
    )
    WHERE rn = 1
) AS a ON a.date = d.date;

CREATE VIEW v_followed_share_weekly AS
SELECT
    week_start,
    sum(counted) AS counted_days,
    sum(followed) AS followed_days,
    CASE WHEN sum(counted) = 0 THEN NULL ELSE CAST(sum(followed) AS REAL) / sum(counted) END
        AS share
FROM v_followed_days
GROUP BY week_start;

-- Screen used ------------------------------------------------------------------------------

CREATE VIEW v_screen_used AS
SELECT
    date,
    week_start,
    counted,
    plays,
    CASE WHEN counted = 1 AND plays >= 1 THEN 1 ELSE 0 END AS used
FROM (
    SELECT
        d.date,
        d.week_start,
        d.counted,
        (SELECT count(*) FROM va_events AS e
         WHERE e.type = 'audio_play' AND e.ist_date = d.date
           AND ((time(e.ist_ts) >= '09:00:00' AND time(e.ist_ts) < '11:00:00')
             OR (time(e.ist_ts) >= '17:00:00' AND time(e.ist_ts) < '19:00:00'))) AS plays
    FROM v_counted_days AS d
);

CREATE VIEW v_screen_used_weekly AS
SELECT
    week_start,
    sum(counted) AS counted_days,
    sum(used) AS used_days,
    CASE WHEN sum(counted) = 0 THEN NULL ELSE CAST(sum(used) AS REAL) / sum(counted) END
        AS share
FROM v_screen_used
GROUP BY week_start;

-- Swap rate --------------------------------------------------------------------------------

CREATE VIEW v_swap_rate AS
WITH
    planned AS (
        SELECT DISTINCT json_extract(s.value, '$.date') AS date,
                        json_extract(s.value, '$.slot') AS slot
        FROM va_events AS e, json_each(e.payload, '$.slots') AS s
        WHERE e.type = 'plan_generated'
    ),
    swapped AS (
        SELECT DISTINCT json_extract(payload, '$.date') AS date,
                        json_extract(payload, '$.slot') AS slot
        FROM va_events
        WHERE type = 'meal_swapped'
    ),
    meals AS (
        SELECT date, slot, 1 AS is_planned, 0 AS is_swapped FROM planned
        UNION ALL
        SELECT date, slot, 0, 1 FROM swapped
    ),
    per_meal AS (
        SELECT date, slot, max(is_planned) AS p, max(is_swapped) AS w
        FROM meals
        WHERE strftime('%w', date) <> '0'
        GROUP BY date, slot
    )
SELECT
    date(date, '-' || ((CAST(strftime('%w', date) AS INTEGER) + 6) % 7) || ' days')
        AS week_start,
    sum(p) AS meals_planned,
    sum(w) AS meals_swapped,
    CASE WHEN sum(p) = 0 THEN NULL ELSE CAST(sum(w) AS REAL) / sum(p) END AS rate
FROM per_meal
GROUP BY week_start;

-- Bot understood rate ([guess] definition, prd 8.3) ----------------------------------------

CREATE VIEW v_bot_understood AS
WITH
    msgs AS (
        SELECT
            seq,
            server_jd,
            ist_date,
            lead(server_jd) OVER w AS next_jd,
            lead(json_extract(payload, '$.clarify_turn')) OVER w AS next_clarify
        FROM va_events
        WHERE type = 'bot_message'
        WINDOW w AS (
            PARTITION BY json_extract(payload, '$.user_role') ORDER BY server_jd, seq
        )
    ),
    judged AS (
        SELECT
            ist_date,
            CASE
                WHEN next_jd IS NOT NULL
                 AND next_clarify = 0
                 AND (next_jd - server_jd) * 86400.0 <= 120.0
                 AND NOT EXISTS (
                     SELECT 1 FROM va_events AS p
                     WHERE p.type = 'bot_proposal'
                       AND json_extract(p.payload, '$.outcome') = 'confirmed'
                       AND p.server_jd BETWEEN msgs.server_jd AND msgs.next_jd
                 )
                THEN 0 ELSE 1
            END AS understood
        FROM msgs
    )
SELECT
    date(ist_date, '-' || ((CAST(strftime('%w', ist_date) AS INTEGER) + 6) % 7) || ' days')
        AS week_start,
    count(*) AS messages,
    sum(understood) AS understood,
    CAST(sum(understood) AS REAL) / count(*) AS rate
FROM judged
GROUP BY week_start;

-- Unprompted messages ----------------------------------------------------------------------

CREATE VIEW v_unprompted_weekly AS
SELECT
    date(ist_date, '-' || ((CAST(strftime('%w', ist_date) AS INTEGER) + 6) % 7) || ' days')
        AS week_start,
    json_extract(payload, '$.user_role') AS user_role,
    json_extract(payload, '$.kind') AS kind,
    count(*) AS pushes
FROM va_events
WHERE type = 'bot_push' AND json_extract(payload, '$.delivered') = 1
GROUP BY 1, 2, 3;

CREATE VIEW v_unprompted_per_person_weekly AS
SELECT week_start, user_role, sum(pushes) AS pushes
FROM v_unprompted_weekly
WHERE kind <> 'told_cook_question'
GROUP BY week_start, user_role;

-- Proposal outcomes ------------------------------------------------------------------------

CREATE VIEW v_proposal_outcomes_weekly AS
WITH
    outcomes AS (
        SELECT ist_date, outcome
        FROM (
            SELECT
                ist_date,
                json_extract(payload, '$.outcome') AS outcome,
                row_number() OVER (
                    PARTITION BY json_extract(payload, '$.proposal_id')
                    ORDER BY server_jd DESC, seq DESC
                ) AS rn
            FROM va_events
            WHERE type = 'bot_proposal'
        )
        WHERE rn = 1
        UNION ALL
        SELECT ist_date, 'rejected'
        FROM va_events
        WHERE type = 'bot_message' AND json_extract(payload, '$.rules_refused') = 1
    ),
    weekly AS (
        SELECT
            date(ist_date, '-' || ((CAST(strftime('%w', ist_date) AS INTEGER) + 6) % 7)
                 || ' days') AS week_start,
            outcome,
            count(*) AS n
        FROM outcomes
        GROUP BY 1, 2
    )
SELECT
    week_start,
    outcome,
    n,
    CAST(n AS REAL) / sum(n) OVER (PARTITION BY week_start) AS share
FROM weekly;

-- Kitchen uptime ---------------------------------------------------------------------------

CREATE VIEW v_kitchen_uptime AS
WITH up AS (
    SELECT ist_date AS date, count(DISTINCT minute / 15) AS windows_up
    FROM (
        SELECT
            ist_date,
            CAST(strftime('%H', ist_ts) AS INTEGER) * 60
                + CAST(strftime('%M', ist_ts) AS INTEGER) - 480 AS minute
        FROM va_events
        WHERE type = 'heartbeat'
    )
    WHERE minute >= 0 AND minute < 780
    GROUP BY ist_date
)
SELECT
    c.date,
    c.cook_day,
    52 AS windows,
    coalesce(up.windows_up, 0) AS windows_up,
    coalesce(up.windows_up, 0) / 52.0 AS share
FROM v_calendar AS c
LEFT JOIN up ON up.date = c.date;

-- Intake corrections -----------------------------------------------------------------------

CREATE VIEW v_intake_corrections_weekly AS
WITH
    latest AS (
        SELECT purchase_id, ist_date, lines, dupe
        FROM (
            SELECT
                json_extract(payload, '$.purchase_id') AS purchase_id,
                ist_date,
                json_extract(payload, '$.lines') AS lines,
                json_extract(payload, '$.dupe') AS dupe,
                row_number() OVER (
                    PARTITION BY json_extract(payload, '$.purchase_id')
                    ORDER BY server_jd DESC, seq DESC
                ) AS rn
            FROM va_events
            WHERE type = 'intake_extracted'
        )
        WHERE rn = 1 AND dupe = 0
    ),
    per_purchase AS (
        SELECT
            l.ist_date,
            l.lines,
            (SELECT count(DISTINCT json_extract(c.payload, '$.line_id'))
             FROM va_events AS c
             WHERE c.type = 'line_corrected'
               AND json_extract(c.payload, '$.purchase_id') = l.purchase_id) AS corrected
        FROM latest AS l
    )
SELECT
    date(ist_date, '-' || ((CAST(strftime('%w', ist_date) AS INTEGER) + 6) % 7) || ' days')
        AS week_start,
    sum(lines) AS lines_extracted,
    sum(corrected) AS lines_corrected,
    CASE WHEN sum(lines) = 0 THEN NULL ELSE CAST(sum(corrected) AS REAL) / sum(lines) END
        AS rate
FROM per_purchase
GROUP BY 1;

-- Cost per day and month (llm_calls, F3) -----------------------------------------------------

CREATE VIEW v_cost_daily AS
SELECT
    date(created_at, '+330 minutes') AS date,
    count(*) AS calls,
    sum(cost_usd) AS cost_usd
FROM llm_calls
GROUP BY 1;

CREATE VIEW v_cost_monthly AS
SELECT
    strftime('%Y-%m', created_at, '+330 minutes') AS month,
    count(*) AS calls,
    sum(cost_usd) AS cost_usd
FROM llm_calls
GROUP BY 1;

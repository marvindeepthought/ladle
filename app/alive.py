"""Is the path that sends every alert working? (issue M1, tech-design 11.5)

`/alive` is opened by an outside checker, which messages Kirushanth when it answers 503. So it
fails only when Ladle can't tell him itself: the alert job, the bot's line to Telegram, unsent
alerts, a crash loop, or the database. An offline kitchen or a failed job has its own alert.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from app import alerts, errors

# First guesses, reviewed 10 Jan 2027 (tech-design 11.5).
ALERT_JOB_WITHIN = timedelta(minutes=45)  # three 15-minute slots
TELEGRAM_WITHIN = timedelta(minutes=10)
START_GRACE = timedelta(minutes=5)
UNSENT_FOR = timedelta(minutes=30)
CRASH_WINDOW = timedelta(hours=1)
CRASH_LIMIT = 3


def _alert_job_ok(conn: sqlite3.Connection, now: datetime) -> bool:
    # job_slots times are UTC ISO 8601 text to the second (6.10), so text compares in time order.
    since = (now - ALERT_JOB_WITHIN).astimezone(UTC).isoformat(timespec="seconds")
    row = conn.execute(
        "SELECT 1 FROM job_slots WHERE job = 'alerts' AND outcome = 'ok' AND ended_at >= ? LIMIT 1",
        (since,),
    ).fetchone()
    return row is not None


def _telegram_ok(now: datetime, started_at: datetime, telegram_at: datetime | None) -> bool:
    if now - started_at <= START_GRACE:
        return True
    return telegram_at is not None and now - telegram_at <= TELEGRAM_WITHIN


def failing(
    conn: sqlite3.Connection,
    now: datetime,
    *,
    started_at: datetime,
    telegram_at: datetime | None,
) -> list[str]:
    """The codes of the conditions that fail at `now`; empty when up. Read only."""
    unsent = alerts.oldest_unsent(conn)
    holds = {
        "alert_job": _alert_job_ok(conn, now),
        "telegram": _telegram_ok(now, started_at, telegram_at),
        "unsent_alert": unsent is None or now - unsent <= UNSENT_FOR,
        "crashes": errors.crashes_since(conn, now - CRASH_WINDOW) < CRASH_LIMIT,
    }
    return [code for code, ok in holds.items() if not ok]

"""Daily checks and the weekly Health section (issue M3, tech-design 11.6).

Job `alerts` calls `after_alerts` every 15 minutes, after its own work is committed. That takes
one memory sample and, once a day from 03:30 IST, runs every check in `CHECKS` and stores one
`health_days` row. Nothing is sent: `cost_line.send_due` puts `weekly_section` under the Sunday
cost line, with the checks run again at that moment.

It all runs inside the app: a second process ran the 256 MB machine out of memory.

Findings, vitals and texts hold numbers, dates and codes only: never a dish, an item, a name, bill
text or a Telegram ID (prd 8.6). What each code means and what to do: `specs/health-runbook.md`.
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import shutil
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from app import (
    alerts,
    backup,
    bugs,
    clock,
    cost_line,
    db,
    errors,
    github,
    kitchen,
    llm,
    rules,
    scheduler,
)

log = logging.getLogger(__name__)

RUN_FROM = time(3, 30)  # IST: after the 03:00 backup
DAY = timedelta(days=1)
WEEK = timedelta(days=7)
QUARTER = timedelta(minutes=15)

# Thresholds: first guesses, reviewed 10 Jan 2027 (11.6).
JOB_OPEN_MAX = timedelta(hours=1)
QUESTION_CLOSED = time(22, 0)
KITCHEN_CLOSED = time(21, 0)
KITCHEN_WINDOWS_MIN = 42  # of 52 quarter hours, 80%
ANSWER_AFTER = timedelta(hours=3)
ANSWERS_NONE = 3
IDLE_DAYS = 7
BILL_BY = time(21, 0)  # Sunday, when the week plan is made
MODEL_DOWN_RUNS = 2
SPEND_FROM_DAY = 7
SPEND_SHARE = 0.8
STUCK_AFTER = timedelta(hours=1)
BACKUP_MAX_AGE = timedelta(hours=26)
BACKUP_SMALL_SHARE = 0.5
MEMORY_LOW_MB = 15
CRASH_LOOP = 2  # crashes since the work was due that make it skip itself
DISK_FULL_PCT = 70.0
MEDIA_DAYS = 7
MACHINE_MB = 256
CLOCK_OFF = timedelta(minutes=10)
CLOCK_BEATS_MIN = 4
DATE_NOTICE = timedelta(days=14)
BUG_OLD = timedelta(days=30)
HARDENING_OLD = timedelta(days=35)
GITHUB_STALE = timedelta(hours=48)
FAILED_SUNDAYS_MAX = 4  # how far back a returned bug is still named
DRAFTS_MAX = 8  # links in one message: Telegram limits the size of a message's buttons

MESSAGE_MAX = 4000  # Telegram's limit is 4,096
COST_LINE_ROOM = 400  # left for the cost line above the section

# Dates that need a person. Edited by hand; [assumed] ones have no fetched source.
DATES: dict[str, date] = {
    "github_comment_limit": date(2027, 6, 8),  # [assumed]
    "sonnet_5_5_retirement": date(2027, 9, 28),  # earliest
    "anthropic_credits": date(2027, 12, 1),  # [assumed]
}

Level = Literal["recovered", "action"]
Mark = Literal["glitch", "fault"]
ACTION: Level = "action"
RECOVERED: Level = "recovered"
GLITCH: Mark = "glitch"
FAULT: Mark = "fault"
OK = "ok"


@dataclass(frozen=True)
class Finding:
    check: str
    code: str
    level: Level
    mark: Mark | None
    params: dict[str, object]


@dataclass(frozen=True)
class Readings:
    """What the machine says now; None when it couldn't be read."""

    memory_free_mb: int | None
    memory_total_mb: int | None
    memory_min_mb: int | None  # lowest sample since the last daily run, this one included
    disk_pct: float | None
    backup_bytes: int | None  # the newest archive this process made
    # The last daily GitHub read (11.7): not tried off Fly; tried and None when it failed.
    github: dict[str, Any] | None = None
    github_tried: bool = False
    github_error: str | None = None  # why it failed: a code of github.read


@dataclass(frozen=True)
class Context:
    conn: sqlite3.Connection
    db_path: Path
    now: datetime
    since: datetime
    readings: Readings

    @property
    def today(self) -> date:
        return self.now.astimezone(clock.IST).date()

    @property
    def weekly(self) -> bool:
        return self.now - self.since >= WEEK

    def in_window(self, at: datetime) -> bool:
        return self.since < at <= self.now


# --------------------------------------------------------------------------- readings

_memory_min: int | None = None  # lowest free MB sampled since the last daily run


def read_memory() -> tuple[int, int] | None:
    """Free and total memory in whole MB, or None where /proc/meminfo can't be read."""
    try:
        fields = {
            name: int(rest.split()[0]) // 1024
            for name, _, rest in (
                line.partition(":")
                for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines()
            )
            if name in ("MemAvailable", "MemTotal")
        }
        return fields["MemAvailable"], fields["MemTotal"]
    except (OSError, ValueError, LookupError):
        return None


def read_disk(db_path: Path) -> float | None:
    """Percent used of the volume that holds the database, or None."""
    try:
        usage = shutil.disk_usage(Path(db_path).parent)
    except OSError:
        return None
    room = usage.used + usage.free
    return round(100 * usage.used / room, 1) if room else None


def _guarded[T](part: str, read: Callable[[], T], otherwise: T) -> T:
    """What `read` gives, or `otherwise` when it raises: one part must not cost the others."""
    try:
        return read()
    except Exception as exc:  # noqa: BLE001 (by type only)
        log.warning("health: %s not read: %s", part, type(exc).__name__)
        return otherwise


def _lowest(*values: int | None) -> int | None:
    return min((v for v in values if v is not None), default=None)


def _read(db_path: Path) -> Readings:
    memory = _guarded("memory", read_memory, None)
    free, total = memory if memory is not None else (None, None)
    disk = _guarded("disk", lambda: read_disk(db_path), None)
    return Readings(free, total, _lowest(_memory_min, free), disk, backup.last_bytes)


# The IST date, and what github.read gave on it.
_github_read: tuple[date, tuple[dict[str, Any] | None, str | None]] | None = None


def _read_github(now: datetime) -> tuple[dict[str, Any] | None, str | None]:
    """Today's one read of GitHub: a daily run that couldn't be stored doesn't read again."""
    global _github_read
    if _github_read is None or _github_read[0] != _ist_date(now):
        _github_read = (_ist_date(now), github.read(now))
    return _github_read[1]


def _stored(conn: sqlite3.Connection, readings: Readings, now: datetime) -> Readings:
    """The readings with GitHub's from the newest daily row."""
    row = conn.execute(
        "SELECT vitals, created_at FROM health_days WHERE created_at <= ?"
        " ORDER BY date DESC LIMIT 1",
        (_stamp(now),),
    ).fetchone()
    if row is None:
        return readings
    vitals = json.loads(row[0])
    if "github" not in vitals:
        return readings
    fresh = now - _at(row[1]) <= GITHUB_STALE
    return replace(readings, github=vitals["github"] if fresh else None, github_tried=True)


def _with_github(conn: sqlite3.Connection, readings: Readings, now: datetime) -> Readings:
    unread = replace(readings, github_tried=github.enabled())
    return _guarded("stored GitHub reading", lambda: _stored(conn, readings, now), unread)


# --------------------------------------------------------------------------- helpers


def _stamp(at: datetime) -> str:
    """The form F2 and F3 store times in, so text compares."""
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


def _slot_stamp(at: datetime) -> str:
    """The form A4 stores `job_slots` times in."""
    return at.astimezone(UTC).isoformat(timespec="seconds")


def _at(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _ist_date(at: datetime) -> date:
    return at.astimezone(clock.IST).date()


def _ist(day: date, at: time) -> datetime:
    return datetime.combine(day, at, tzinfo=clock.IST)


def _first(conn: sqlite3.Connection, sql: str, *args: object) -> datetime | None:
    """The time a one-value query gives, or None."""
    row = conn.execute(sql, args).fetchone()
    return _at(row[0]) if row and row[0] is not None else None


def _skipped(conn: sqlite3.Connection) -> set[str]:
    return {
        str(d) for (d,) in conn.execute("SELECT date FROM days WHERE skipped_reason IS NOT NULL")
    }


def _cook_days(ctx: Context, closes: time, after: date) -> Iterator[date]:
    """Cook days later than `after` whose `closes` (IST) has passed, newest first."""
    skipped = _skipped(ctx.conn)
    day = ctx.today
    while day > after:
        if day.weekday() != 6 and day.isoformat() not in skipped and _ist(day, closes) <= ctx.now:
            yield day
        day -= DAY


# --------------------------------------------------------------------------- the checks


def _is_bad(outcome: str | None) -> bool:
    """A slot outcome that is a failure; NULL (still open) is judged by the caller."""
    return outcome is None or outcome.startswith("error:") or outcome in ("missed", "interrupted")


def _planned_since(ctx: Context, slot_at: str) -> bool:
    """A week plan (Plan now) ended well after this slot was due."""
    rows = ctx.conn.execute(
        "SELECT started_at FROM runs WHERE kind = 'week_plan' AND ended_at IS NOT NULL"
        " AND (outcome = 'ok' OR outcome LIKE 'fallback:%') ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return rows is not None and _at(rows[0]) > _at(slot_at)


def _jobs(ctx: Context) -> list[Finding]:
    found: list[Finding] = []
    open_since = _slot_stamp(ctx.now - JOB_OPEN_MAX)
    for job in (entry.job for entry in scheduler.SCHEDULE):
        # A slot open for under an hour is still running: not judged yet.
        rows = ctx.conn.execute(
            "SELECT slot_at, outcome FROM job_slots WHERE job = ?"
            " AND (outcome IS NOT NULL OR claimed_at <= ?) ORDER BY slot_at DESC",
            (job, open_since),
        ).fetchall()
        if not rows:
            continue
        newest_at, newest = rows[0]
        if _is_bad(newest) and not (job == "week_plan" and _planned_since(ctx, newest_at)):
            found.append(Finding("jobs", "job_down", ACTION, FAULT, {"job": job}))
            continue
        n = sum(_is_bad(outcome) and ctx.in_window(_at(at)) for at, outcome in rows)
        if n:
            found.append(Finding("jobs", "job_recovered", RECOVERED, GLITCH, {"job": job, "n": n}))

    gaps = _alert_gaps(ctx)
    if gaps:
        minutes = gaps * int(QUARTER / timedelta(minutes=1))
        found.append(Finding("jobs", "app_down", RECOVERED, GLITCH, {"minutes": minutes}))
    return found


def _alert_gaps(ctx: Context) -> int:
    """Quarter hours in the window with no `alerts` slot: the app wasn't running."""
    first = _first(ctx.conn, "SELECT MIN(slot_at) FROM job_slots WHERE job = 'alerts'")
    if first is None:
        return 0
    stored = {
        at
        for (at,) in ctx.conn.execute(
            "SELECT slot_at FROM job_slots WHERE job = 'alerts' AND slot_at >= ?",
            (_slot_stamp(ctx.since),),
        )
    }
    midnight = _ist(ctx.today, time())
    slot = midnight + (ctx.now - midnight) // QUARTER * QUARTER
    gaps = 0
    # The slot that is due right now may not be claimed yet, so only quarters that are over count.
    slot -= QUARTER
    while slot > ctx.since and slot > first:
        gaps += _slot_stamp(slot) not in stored
        slot -= QUARTER
    return gaps


def _messages(ctx: Context) -> list[Finding]:
    return [*_question(ctx), *_sunday(ctx)]


def _question(ctx: Context) -> list[Finding]:
    asked = {
        _ist_date(_at(at))
        for (at,) in ctx.conn.execute(
            "SELECT started_at FROM runs WHERE kind = 'told_cook_question'"
        )
    }
    if not asked:
        return []
    answered = {d for (d,) in ctx.conn.execute("SELECT date FROM days WHERE told_cook IS NOT NULL")}
    n = 0
    for i, day in enumerate(_cook_days(ctx, QUESTION_CLOSED, after=min(asked))):
        missed = day not in asked and day.isoformat() not in answered
        if i == 0 and missed:
            return [Finding("messages", "question_down", ACTION, FAULT, {})]
        if not ctx.in_window(_ist(day, QUESTION_CLOSED)):
            break
        n += missed
    return [Finding("messages", "question_recovered", RECOVERED, GLITCH, {"n": n})] if n else []


def _sunday(ctx: Context) -> list[Finding]:
    sent = {
        cost_line.latest_slot(_at(at))
        for (at,) in ctx.conn.execute(
            "SELECT started_at FROM runs WHERE kind = ?", (cost_line.RUN_KIND,)
        )
    }
    if not sent:
        return []
    newest = slot = cost_line.latest_slot(ctx.now)
    while slot > min(sent):
        closed = _ist(slot.date() + DAY, cost_line.CATCH_UP[1])
        if slot not in sent and closed <= ctx.now:
            if slot == newest:
                return [Finding("messages", "sunday_down", ACTION, FAULT, {})]
            if ctx.in_window(closed):
                return [Finding("messages", "sunday_recovered", RECOVERED, GLITCH, {})]
        if closed <= ctx.since:
            break
        slot -= WEEK
    return []


def _kitchen(ctx: Context) -> list[Finding]:
    first_beat = _first(
        ctx.conn, "SELECT MIN(server_ts) FROM events WHERE type = 'heartbeat'"
    )  # fmt: skip
    if first_beat is None:
        first_plan = alerts.first_plan_at(ctx.conn)
        if first_plan is None or ctx.now - first_plan < alerts.KITCHEN_NEVER_AFTER:
            return []
        days = (ctx.now - first_plan) // DAY
        return [Finding("kitchen", "kitchen_never", ACTION, None, {"days": days})]

    windows: dict[str, int] | None = None
    found: list[Finding] = []
    patchy = 0
    for i, day in enumerate(_cook_days(ctx, KITCHEN_CLOSED, after=_ist_date(first_beat))):
        judged = ctx.in_window(_ist(day, KITCHEN_CLOSED))
        if i > 0 and not judged:
            break
        if windows is None:
            oldest = min(day, _ist_date(ctx.since))
            windows = {
                d: int(up)
                for d, up in ctx.conn.execute(
                    "SELECT date, windows_up FROM v_kitchen_uptime WHERE date >= ?",
                    (oldest.isoformat(),),
                )
            }
        up = windows.get(day.isoformat(), 0)
        if i == 0 and up == 0:
            params: dict[str, object] = {"date": day.isoformat()}
            found.append(Finding("kitchen", "kitchen_silent", ACTION, None, params))
        elif judged and up < KITCHEN_WINDOWS_MIN:
            patchy += 1
    if patchy:
        found.append(Finding("kitchen", "kitchen_patchy", RECOVERED, None, {"n": patchy}))
    return found


def _answers(ctx: Context) -> list[Finding]:
    skipped = _skipped(ctx.conn)
    answered = {
        str(d) for (d,) in ctx.conn.execute("SELECT date FROM days WHERE told_cook IS NOT NULL")
    }
    asked: list[tuple[datetime, bool]] = []  # newest first: sent at, answered
    for (stamp,) in ctx.conn.execute(
        "SELECT started_at FROM runs WHERE kind = 'told_cook_question' AND started_at <= ?"
        " ORDER BY started_at DESC",
        (_stamp(ctx.now - ANSWER_AFTER),),
    ):
        at = _at(stamp)
        day = _ist_date(at).isoformat()
        if day not in skipped:
            asked.append((at, day in answered))
    week = [done for at, done in asked if at > ctx.now - WEEK]
    counts: dict[str, object] = {"answered": sum(week), "asked": len(week)}
    if not week or all(week):
        return []
    newest = [done for _, done in asked[:ANSWERS_NONE]]
    if len(newest) == ANSWERS_NONE and not any(newest):
        return [Finding("answers", "answers_none", ACTION, None, counts)]
    return [Finding("answers", "answers_some", RECOVERED, None, counts)]


# A message, or a tap: the events a button or a confirmed bill leaves behind. `intake_confirmed`
# by the 24-hour job and proposals that ran out are Ladle's own.
_LAST_USE = """
SELECT MAX(at) FROM (
    SELECT MAX(received_at) AS at FROM bot_messages
    UNION ALL
    SELECT MAX(server_ts) FROM events
    WHERE type IN ('told_cook_answered', 'intake_discarded', 'line_corrected')
    UNION ALL
    SELECT MAX(server_ts) FROM events
    WHERE type = 'bot_proposal' AND json_extract(payload, '$.outcome') <> 'expired'
    UNION ALL
    SELECT MAX(server_ts) FROM events
    WHERE type = 'intake_confirmed' AND json_extract(payload, '$.how') <> 'auto_24h'
)
"""


def _use(ctx: Context) -> list[Finding]:
    first_plan = alerts.first_plan_at(ctx.conn)
    if first_plan is None:
        return []
    days = (ctx.now - (_first(ctx.conn, _LAST_USE) or first_plan)) // DAY
    return [Finding("use", "bot_idle", ACTION, None, {"days": days})] if days >= IDLE_DAYS else []


def _bills(ctx: Context) -> list[Finding]:
    first_plan = alerts.first_plan_at(ctx.conn)
    if first_plan is None:
        return []
    sunday = ctx.today - timedelta(days=(ctx.today.weekday() + 1) % 7)
    if _ist(sunday, BILL_BY) > ctx.now:
        sunday -= WEEK
    n = 0
    while sunday >= _ist_date(first_plan) and rules.shop_bill(ctx.conn, sunday) == "none":
        n += 1
        sunday -= WEEK
    if n >= 2:
        return [Finding("bills", "bill_none", ACTION, None, {"n": n})]
    return [Finding("bills", "bill_missed", RECOVERED, None, {})] if n else []


def _model(ctx: Context) -> list[Finding]:
    """Runs by their last model call that was really sent (a cap's refusal never left Ladle)."""
    rows = ctx.conn.execute(
        "SELECT r.started_at, c.ok FROM runs r JOIN llm_calls c ON c.id = ("
        " SELECT MAX(id) FROM llm_calls WHERE run_id = r.id"
        " AND coalesce(error, '') NOT IN ('cap_run', 'cap_month'))"
        " WHERE r.kind NOT IN ('eval', 'test') ORDER BY r.started_at DESC, r.id DESC"
    )
    newest: list[bool] = []
    failed = 0
    for started, ok in rows:
        inside = ctx.in_window(_at(started))
        if not inside and len(newest) >= MODEL_DOWN_RUNS:
            break
        if len(newest) < MODEL_DOWN_RUNS:
            newest.append(bool(ok))
        failed += inside and not ok
    if len(newest) == MODEL_DOWN_RUNS and not any(newest):
        return [Finding("model", "model_down", ACTION, FAULT, {})]
    if failed:
        return [Finding("model", "model_recovered", RECOVERED, GLITCH, {"n": failed})]
    return []


def _spend(ctx: Context) -> list[Finding]:
    if ctx.today.day < SPEND_FROM_DAY:
        return []
    start = _ist(ctx.today.replace(day=1), time())
    days = calendar.monthrange(ctx.today.year, ctx.today.month)[1]
    (spent,) = ctx.conn.execute(
        "SELECT coalesce(SUM(cost_usd), 0) FROM llm_calls WHERE created_at >= ?",
        (_stamp(start),),
    ).fetchone()
    heading_for = float(spent) / ((ctx.now - start) / timedelta(days=days))
    if heading_for <= SPEND_SHARE * llm.MONTH_CAP_USD:
        return []
    return [Finding("spend", "spend_high", ACTION, None, {"usd": round(heading_for, 2)})]


def _stuck(ctx: Context) -> list[Finding]:
    found: list[Finding] = []
    uploads = ctx.conn.execute(
        "SELECT MIN(e.server_ts) FROM purchases p JOIN events e ON e.type = 'bill_uploaded'"
        " AND json_extract(e.payload, '$.purchase_id') = p.id"
        " WHERE p.deleted = 0 AND p.state IN ('stored', 'extracted') GROUP BY p.id"
    ).fetchall()
    bills = sum(ctx.in_window(_at(at) + STUCK_AFTER) for (at,) in uploads)
    if bills:
        found.append(Finding("stuck", "bill_stuck", ACTION, FAULT, {"n": bills}))
    expiries = ctx.conn.execute("SELECT expires_at FROM proposals WHERE outcome IS NULL").fetchall()
    proposals = sum(_at(at) + STUCK_AFTER <= ctx.now for (at,) in expiries)
    if proposals:
        found.append(Finding("stuck", "proposal_stuck", ACTION, FAULT, {"n": proposals}))
    return found


def _backups(ctx: Context) -> list[Finding]:
    found: list[Finding] = []
    age = alerts.backup_age(ctx.conn, ctx.now)
    if age is not None and age > BACKUP_MAX_AGE:
        hours = age // timedelta(hours=1)
        found.append(Finding("backups", "backup_old", ACTION, FAULT, {"hours": hours}))

    # Newest first, with the day the daily run stored it. The size in memory is also in the newest
    # row once the daily run has stored it, so the same size twice in a row is one backup.
    stored = ctx.conn.execute(
        "SELECT date, json_extract(vitals, '$.backup_bytes') FROM health_days ORDER BY date DESC"
    ).fetchall()
    sizes: list[tuple[str, int]] = []
    for day, size in ((ctx.today.isoformat(), ctx.readings.backup_bytes), *stored):
        if size is not None and sizes and size == sizes[-1][1]:
            sizes[-1] = (str(day), int(size))  # the same backup, first seen on this earlier day
        elif size is not None:
            sizes.append((str(day), int(size)))
    # The daily run judges the newest one; the weekly message every one of its week, or a bad
    # Monday would only ever be the word `fault`.
    oldest = _ist_date(ctx.since).isoformat()
    small = any(
        size < BACKUP_SMALL_SHARE * before
        for n, ((day, size), (_, before)) in enumerate(pairwise(sizes))
        if n == 0 or (ctx.weekly and day > oldest)
    )
    if small:
        found.append(Finding("backups", "backup_small", ACTION, FAULT, {}))
    return found


def _memory_lowest(ctx: Context) -> int | None:
    """The lowest free memory of this run's samples and, for the week, of its stored rows.

    A daily run never reads the rows: yesterday's can be a few seconds under 24 hours old.
    """
    if not ctx.weekly:
        return ctx.readings.memory_min_mb
    stored = ctx.conn.execute(
        "SELECT MIN(json_extract(vitals, '$.memory_min_mb')) FROM health_days"
        " WHERE created_at > ? AND created_at <= ?",
        (_stamp(ctx.since), _stamp(ctx.now)),
    ).fetchone()[0]
    return _lowest(ctx.readings.memory_min_mb, stored)


def _memory(ctx: Context) -> list[Finding]:
    found: list[Finding] = []
    lowest = _memory_lowest(ctx)
    if lowest is not None and lowest < MEMORY_LOW_MB:
        found.append(Finding("memory", "memory_low", RECOVERED, GLITCH, {"mb": lowest}))
    crashes = errors.crashes_since(ctx.conn, ctx.now - WEEK)
    if crashes:
        mark = FAULT if errors.crashes_since(ctx.conn, ctx.now - DAY) else None
        found.append(Finding("memory", "crashed", ACTION, mark, {"n": crashes}))
    return found


def _disk(ctx: Context) -> list[Finding]:
    pct = ctx.readings.disk_pct
    if pct is None or pct <= DISK_FULL_PCT:
        return []
    return [Finding("disk", "disk_full", ACTION, FAULT, {"pct": pct})]


def _media(ctx: Context) -> list[Finding]:
    configured = os.environ.get(kitchen.MEDIA_ENV, "")
    media = Path(configured) if configured else ctx.db_path.parent / backup.MEDIA_DIR
    rows = ctx.conn.execute(
        "SELECT d.photo_path, (SELECT path FROM audio_clips a WHERE a.dish_id = d.id"
        " AND a.chosen = 1 ORDER BY a.id LIMIT 1) FROM dishes d WHERE d.id IN ("
        " SELECT dish_id FROM meals WHERE date >= ? AND date < ?"
        " AND status NOT IN ('skipped', 'replaced'))",
        (ctx.today.isoformat(), (ctx.today + MEDIA_DAYS * DAY).isoformat()),
    ).fetchall()
    n = sum(
        bool(photo and kitchen.resolve_in(media, "photo", photo) is None)
        or bool(clip and kitchen.resolve_in(media, "audio", clip) is None)
        for photo, clip in rows
    )
    return [Finding("media", "media_missing", ACTION, GLITCH, {"n": n})] if n else []


def _settings(ctx: Context) -> list[Finding]:
    if not os.environ.get("FLY_APP_NAME"):
        return []
    on = []
    if os.environ.get(clock.DRY_RUN_ENV) == "1":
        on.append(clock.DRY_RUN_ENV)
    if os.environ.get(backup.DIR_ENV, "").strip():
        on.append(backup.DIR_ENV)
    found = [Finding("settings", "setting_on", ACTION, GLITCH, {"name": name}) for name in on]

    said = os.environ.get("FLY_VM_MEMORY_MB", "").strip()
    total = ctx.readings.memory_total_mb
    size: int | None = None
    if said.isdigit():
        size = int(said) if int(said) != MACHINE_MB else None
    elif total is not None and total > MACHINE_MB:
        size = total
    if size is not None:
        found.append(Finding("settings", "machine_size", ACTION, None, {"mb": size}))
    return found


def _clock(ctx: Context) -> list[Finding]:
    first_beat = _first(ctx.conn, "SELECT MIN(server_ts) FROM events WHERE type = 'heartbeat'")
    if first_beat is None:
        return []
    day = next(_cook_days(ctx, KITCHEN_CLOSED, after=_ist_date(first_beat) - DAY), None)
    if day is None:
        return []
    gaps = [
        abs(_at(device) - _at(server))
        for device, server in ctx.conn.execute(
            "SELECT device_ts, server_ts FROM events WHERE type = 'heartbeat'"
            " AND server_ts >= ? AND server_ts < ?",
            (_stamp(_ist(day, time())), _stamp(_ist(day + DAY, time()))),
        )
    ]
    if len(gaps) < CLOCK_BEATS_MIN or min(gaps) <= CLOCK_OFF:
        return []
    minutes = min(gaps) // timedelta(minutes=1)
    return [Finding("clock", "clock_off", ACTION, GLITCH, {"minutes": minutes})]


def _new_bugs(ctx: Context) -> tuple[list[bugs.Bug], list[bugs.Bug]]:
    """Bugs first seen in the last 7 days, and those of them seen in the last 24 hours. The weekly
    message goes back to the one before it when that is longer ago, or to the start."""
    start: datetime | None = ctx.now - WEEK
    if ctx.weekly:
        told = bugs.last_message(ctx.conn, ctx.now)
        start = min(told, ctx.now - WEEK) if told else None
    new = [
        bug
        for bug in bugs.stream(ctx.conn)
        if bug.first_seen <= ctx.now and (start is None or bug.first_seen > start)
    ]
    return new, [bug for bug in new if bug.last_seen > ctx.now - DAY]


def _new_errors(ctx: Context) -> tuple[int, int]:
    new, still = _new_bugs(ctx)
    return len(new), len(still)


def _errors(ctx: Context) -> list[Finding]:
    new, still = _new_bugs(ctx)
    filed = bugs.filed(ctx.readings.github)
    found: list[Finding] = []
    if n := sum(bug.key not in filed for bug in still):
        found.append(Finding("errors", "error_new", ACTION, GLITCH, {"n": n}))
    if stopped := len(new) - len(still):
        found.append(Finding("errors", "error_stopped", RECOVERED, None, {"n": stopped}))
    return found


def _regressions(ctx: Context) -> list[Finding]:
    found: list[Finding] = []
    for worse in bugs.regressions(ctx.conn, ctx.now, ctx.since):
        params = {k: v for k, v in asdict(worse).items() if k != "active"}
        if worse.active:
            found.append(Finding("regressions", "regression", ACTION, GLITCH, params))
        else:
            found.append(Finding("regressions", "regression_over", RECOVERED, None, params))
    informed, read_since = _last_informed(ctx)
    back_again = bugs.returned(
        ctx.conn, ctx.readings.github, ctx.now, informed, read_since=read_since
    )
    for back in back_again:
        found.append(Finding("regressions", "bug_returned", ACTION, GLITCH, asdict(back)))
    return found


def _last_informed(ctx: Context) -> tuple[datetime, datetime]:
    """When the last weekly message with a good reading was sent, and when that was read. A
    message without one named no returned bug, so the next good one must."""
    if ctx.weekly:
        for weeks in range(1 + FAILED_SUNDAYS_MAX):
            at = ctx.since - weeks * WEEK
            row = ctx.conn.execute(
                "SELECT created_at, json_type(vitals, '$.github') FROM health_days"
                " WHERE created_at <= ? ORDER BY date DESC LIMIT 1",
                (_stamp(at),),
            ).fetchone()
            if row and row[1] == "object" and at - _at(row[0]) <= GITHUB_STALE:
                return at, _at(row[0])
    return ctx.since, ctx.since


def _read_since(ctx: Context) -> datetime:
    """When GitHub was read for the message before: what happened later that Sunday is news."""
    if ctx.weekly:
        before = _first(
            ctx.conn,
            "SELECT MAX(created_at) FROM health_days WHERE created_at <= ?"
            " AND json_type(vitals, '$.github') = 'object'",
            _stamp(ctx.since),
        )
        return before or ctx.since
    return ctx.since


def _reruns(ctx: Context) -> int:
    """Runs on main in the window that passed only on a re-run. A reading looks back 48 hours, so
    the week joins its daily rows."""
    readings = [ctx.readings.github]
    if ctx.weekly:
        readings += [
            json.loads(stored)
            for (stored,) in ctx.conn.execute(
                "SELECT json_extract(vitals, '$.github') FROM health_days"
                " WHERE created_at > ? AND created_at <= ?",
                (_stamp(ctx.since), _stamp(ctx.now)),
            )
            if stored is not None
        ]
    runs = {run["id"]: run["at"] for reading in readings if reading for run in reading["reruns"]}
    since = _read_since(ctx)
    return sum(since < _at(at) <= ctx.now for at in runs.values())


def _github(ctx: Context) -> list[Finding]:
    if not ctx.readings.github_tried:
        return []
    found: list[Finding] = []
    reading = ctx.readings.github
    if reading is not None:
        found += [Finding("github", "main_red", ACTION, None, {"name": n}) for n in reading["red"]]
    if n := _reruns(ctx):
        found.append(Finding("github", "main_rerun", RECOVERED, None, {"n": n}))
    if reading is None:
        return [*found, Finding("github", "github_unread", RECOVERED, None, {})]
    old = [
        (_at(issue["created_at"]), int(issue["issue"]))
        for issue in reading["open"]
        if ctx.now - _at(issue["created_at"]) > BUG_OLD
    ]
    if old:
        opened, number = min(old)
        params: dict[str, object] = {
            "n": len(old),
            "issue": number,
            "days": (ctx.now - opened) // DAY,
        }
        found.append(Finding("github", "bug_old", ACTION, None, params))
    ran = reading["hardening_at"]
    if ran is None or ctx.now - _at(ran) > HARDENING_OLD:
        days = None if ran is None else (ctx.now - _at(ran)) // DAY
        found.append(Finding("github", "hardening_old", ACTION, None, {"days": days}))
    return found


def _dates(ctx: Context) -> list[Finding]:
    return [
        Finding("dates", "date_due", ACTION, None, {"name": name, "date": day.isoformat()})
        for name, day in DATES.items()
        if abs(day - ctx.today) <= DATE_NOTICE
    ]


def _days(ctx: Context) -> list[Finding]:
    stored = {str(d) for (d,) in ctx.conn.execute("SELECT date FROM health_days")}
    if not stored:
        return []
    wanted = [(ctx.today - n * DAY).isoformat() for n in range(1, 7)]
    n = sum(day > min(stored) and day not in stored for day in wanted)
    return [Finding("days", "day_missing", RECOVERED, None, {"n": n})] if n else []


_FAULT_ALERTS = frozenset(
    {
        alerts.NO_PLAN,
        alerts.NO_PLAN_TODAY,
        alerts.SPEND_LIMIT,
        alerts.BOT_LOOP,
        alerts.KITCHEN_FAILING,
        alerts.BOT_FAILING,
    }
)


def _alerts(ctx: Context) -> list[Finding]:
    """Open alerts that no check above already says."""
    said = {alerts.JOB_FAILED, alerts.KITCHEN_NEVER, alerts.NO_BACKUP}
    try:
        if any(f.code == "kitchen_silent" for f in _kitchen(ctx)):
            said.add(alerts.KITCHEN_OFFLINE)
    except Exception as exc:  # noqa: BLE001 (a broken kitchen check must not hide the alerts)
        log.warning("health check alerts: kitchen not read: %s", type(exc).__name__)
    return [
        Finding(
            "alerts",
            "alert_open",
            ACTION,
            FAULT if alert.kind in _FAULT_ALERTS else None,
            {"kind": alert.kind},
        )
        for alert in alerts.open_alerts(ctx.conn)
        if alert.kind.split(":", 1)[0] not in said
    ]


CHECKS: dict[str, Callable[[Context], list[Finding]]] = {
    "jobs": _jobs,
    "messages": _messages,
    "kitchen": _kitchen,
    "answers": _answers,
    "use": _use,
    "bills": _bills,
    "model": _model,
    "spend": _spend,
    "stuck": _stuck,
    "backups": _backups,
    "memory": _memory,
    "disk": _disk,
    "media": _media,
    "settings": _settings,
    "clock": _clock,
    "errors": _errors,
    "regressions": _regressions,
    "github": _github,
    "dates": _dates,
    "days": _days,
    "alerts": _alerts,
}


# --------------------------------------------------------------------------- running them


def _run_checks(ctx: Context) -> list[Finding]:
    found: list[Finding] = []
    for name, check in CHECKS.items():
        try:
            found += check(ctx)
        except Exception as exc:  # noqa: BLE001 (one broken check must not hide the others)
            log.warning("health check %s failed: %s", name, type(exc).__name__)
            params: dict[str, object] = {"name": name, "error": type(exc).__name__}
            found.append(Finding(name, "check_failed", ACTION, GLITCH, params))
    return found


def _connect(db_path: Path) -> sqlite3.Connection:
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def evaluate(db_path: Path, now: datetime, since: datetime) -> list[Finding]:
    """Every check's findings for `(since, now]`. Reads only."""
    path = Path(db_path)
    with closing(_connect(path)) as conn:
        return _run_checks(Context(conn, path, now, since, _with_github(conn, _read(path), now)))


def verdict(findings: Sequence[Finding]) -> str:
    marks = {f.mark for f in findings}
    return FAULT if FAULT in marks else GLITCH if GLITCH in marks else OK


def _backups_7d(ctx: Context) -> tuple[int, int]:
    """Nightly backups that ended well, and those that were due, in the last 7 days."""
    entry = next(e for e in scheduler.SCHEDULE if e.job == "backup")
    first = _first(ctx.conn, "SELECT MIN(slot_at) FROM job_slots WHERE job = 'backup'")
    if first is None:
        return 0, 0
    (good,) = ctx.conn.execute(
        "SELECT COUNT(*) FROM job_slots WHERE job = 'backup' AND outcome = 'ok'"
        " AND slot_at > ? AND slot_at <= ?",
        (_slot_stamp(ctx.now - WEEK), _slot_stamp(ctx.now)),
    ).fetchone()
    due = 0
    slot = entry.latest_slot(ctx.now.astimezone(clock.IST))
    while slot > ctx.now - WEEK and slot >= first:
        due += 1
        slot -= DAY
    return int(good), due


def _crashes_7d(ctx: Context) -> int | None:
    return _guarded("crashes", lambda: errors.crashes_since(ctx.conn, ctx.now - WEEK), None)


def _vitals(ctx: Context) -> dict[str, object]:
    unread: tuple[int | None, int | None] = (None, None)
    good, due = _guarded("backups", lambda: _backups_7d(ctx), unread)
    read: dict[str, object] = {}
    if ctx.readings.github_tried:
        read["github"] = ctx.readings.github
    if ctx.readings.github_error:
        read["github_error"] = ctx.readings.github_error
    return read | {
        "memory_free_mb": ctx.readings.memory_free_mb,
        "memory_min_mb": ctx.readings.memory_min_mb,
        "disk_pct": ctx.readings.disk_pct,
        "crashes_7d": _crashes_7d(ctx),
        "backups_ok_7d": good,
        "backups_due_7d": due,
        "backup_bytes": ctx.readings.backup_bytes,
    }


def crash_loop(db_path: Path, since: datetime) -> bool:
    """Whether the app crashed so often since `since`, when work was due, that the work itself may
    be the cause. False when the crashes can't be counted. Never raises."""

    def crashes() -> int:
        with closing(_connect(db_path)) as conn:
            return errors.crashes_since(conn, since)

    return _guarded("crashes", crashes, 0) >= CRASH_LOOP


def _skipped_day(ctx: Context) -> tuple[list[Finding], dict[str, object]]:
    """The findings and vitals of a day whose run is skipped, because it may kill the process."""
    crashes = _crashes_7d(ctx)
    params: dict[str, object] = {"name": "daily_run", "error": "crashed"}
    findings = [
        Finding("daily_run", "check_failed", ACTION, GLITCH, params),
        Finding("memory", "crashed", ACTION, FAULT, {"n": crashes}),
    ]
    vitals = dict.fromkeys(_vitals(ctx)) | {"crashes_7d": crashes}
    return findings, vitals


def _run_day(db_path: Path, now: datetime) -> bool:
    """Do today's run unless its row exists; True when a row was stored."""
    today = _ist_date(now).isoformat()
    with closing(_connect(db_path)) as conn:
        if conn.execute("SELECT 1 FROM health_days WHERE date = ?", (today,)).fetchone():
            return False
    skip = crash_loop(db_path, _ist(_ist_date(now), RUN_FROM))
    readings = replace(_read(db_path), github_tried=github.enabled())
    if readings.github_tried and not skip:  # with no connection open: it can take up to 30 seconds
        unread: tuple[dict[str, Any] | None, str | None] = (None, "error")
        reading, error = _guarded("GitHub", lambda: _read_github(now), unread)
        readings = replace(readings, github=reading, github_error=error)
    with closing(_connect(db_path)) as conn:
        ctx = Context(conn, db_path, now, now - DAY, readings)
        findings, vitals = _skipped_day(ctx) if skip else (_run_checks(ctx), _vitals(ctx))
    with closing(db.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO health_days (date, verdict, findings, vitals, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                today,
                verdict(findings),
                json.dumps([asdict(f) for f in findings]),
                json.dumps(vitals),
                _stamp(now),
            ),
        )
    return True


def after_alerts(db_path: Path) -> None:
    """Sample memory, then do the daily run if it is due (11.6). Never raises."""
    global _memory_min
    try:
        memory = _guarded("memory", read_memory, None)
        if memory is not None:
            _memory_min = _lowest(_memory_min, memory[0])
        now = clock.now()
        if now.astimezone(clock.IST).time() >= RUN_FROM and _run_day(Path(db_path), now):
            _memory_min = None
    except Exception as exc:  # noqa: BLE001 (by type only; the next check tries again)
        log.warning("daily health run failed: %s", type(exc).__name__)


# --------------------------------------------------------------------------- words


def _count(n: object, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


_JOB_WORDS: Mapping[str, str] = MappingProxyType(
    {
        "week_plan": "the Sunday week plan",
        "daily_check": "the 8 PM check of tomorrow's plan",
        "backup": "the nightly backup",
        "bill_auto_apply": "the job that saves waiting bills",
        "alerts": "the alert check",
    }
)

# One line per code: what happened, then the first thing to do. `specs/health-runbook.md` has the
# longer version.
_TEXTS: Mapping[str, Callable[[Mapping[str, object]], str]] = MappingProxyType(
    {
        "job_down": lambda p: (
            f"{_job(p)} failed the last time it was due. "
            + (
                "Send Plan now to the bot."
                if p["job"] == "week_plan"
                else "Ask Claude to look at the job."
            )
        ),
        "job_recovered": lambda p: (
            f"{_job(p)} failed {_count(p['n'], 'time', 'times')}, then worked. Nothing to do."
        ),
        "app_down": lambda p: (
            f"Ladle was off for about {p['minutes']} minutes, then came back. "
            "Nothing to do unless it repeats."
        ),
        "question_down": lambda p: (
            "The last 8 PM question was not sent. Send /admin to see if the bot is well."
        ),
        "question_recovered": lambda p: (
            f"The 8 PM question was not sent on {_count(p['n'], 'day', 'days')}, "
            "then went out again. Nothing to do."
        ),
        "sunday_down": lambda p: (
            "The last Sunday message was never sent. Send /admin to see if the bot is well."
        ),
        "sunday_recovered": lambda p: (
            "An earlier Sunday message was never sent. Nothing to do now that this one is."
        ),
        "kitchen_never": lambda p: (
            f"The kitchen screen has never connected, {_count(p['days'], 'day', 'days')} after "
            "the first plan. Open the pairing link on the kitchen phone."
        ),
        "kitchen_silent": lambda p: (
            f"The kitchen screen was off all day on {p['date']}. "
            "Check that the phone is charged, on Wi-Fi and showing the page."
        ),
        "kitchen_patchy": lambda p: (
            f"The kitchen screen was off for part of {_count(p['n'], 'day', 'days')}. "
            "Keep the phone plugged in with the page open."
        ),
        "answers_none": lambda p: (
            f"The last 3 questions at 8 PM got no answer ({p['answered']} of {p['asked']} "
            "answered this week). Answer tonight's, or ask to drop the question."
        ),
        "answers_some": lambda p: (
            f"{p['answered']} of {p['asked']} questions at 8 PM were answered this week. "
            "Tap Yes or No tonight."
        ),
        "bot_idle": lambda p: (
            f"Nobody has used the bot for {p['days']} days. "
            "Send it /today, or decide to stop using Ladle."
        ),
        "bill_none": lambda p: (
            f"No bill for the last {p['n']} Sundays, so plans assume the usual shop. "
            "Send the bot a photo of the next bill."
        ),
        "bill_missed": lambda p: (
            "No bill for the last Sunday, so the plan assumes the usual shop. "
            "Send a photo of the next bill."
        ),
        "model_down": lambda p: (
            "The last 2 runs that used the model failed. "
            "Check the credit and status pages of the Claude Console."
        ),
        "model_recovered": lambda p: (
            f"{_count(p['n'], 'run', 'runs')} failed at the model, then it worked. Nothing to do."
        ),
        "spend_high": lambda p: (
            f"Model spend is heading for ${p['usd']:.2f} this month, close to the "
            f"${llm.MONTH_CAP_USD:g} cap. Send /admin to see the alerts."
        ),
        "bill_stuck": lambda p: (
            f"{_count(p['n'], 'bill', 'bills')} never got past reading. "
            "Send the photo to the bot again."
        ),
        "proposal_stuck": lambda p: (
            f"{_count(p['n'], 'question', 'questions')} with Confirm buttons never closed. "
            "Ask Claude to look at the bot."
        ),
        "backup_old": lambda p: (
            f"The last good backup is {p['hours']} hours old. Ask Claude to look at the backup job."
        ),
        "backup_small": lambda p: (
            "A backup came out at under half the size of the one before. "
            "Ask Claude to check it before the old ones are deleted."
        ),
        "memory_low": lambda p: (
            f"Free memory fell to {p['mb']} MB. Nothing to do unless Ladle also crashed."
        ),
        "crashed": lambda p: (
            f"Ladle crashed and restarted {_count(p['n'], 'time', 'times')} in 7 days. "
            "Ask Claude to look at memory and errors."
        ),
        "disk_full": lambda p: f"The disk is {p['pct']:g}% full. Ask Claude what can be deleted.",
        "media_missing": lambda p: (
            f"{_count(p['n'], 'dish', 'dishes')} planned this week lost a photo or sound file. "
            "Ask Claude to put the files back."
        ),
        "setting_on": lambda p: (
            f"The test setting {p['name']} is on in the live app. Ask Claude how to remove it."
        ),
        "machine_size": lambda p: (
            f"The machine has {p['mb']} MB of memory, not {MACHINE_MB}, which costs more. "
            f"Set it back to {MACHINE_MB} MB on Fly."
        ),
        "clock_off": lambda p: (
            f"The kitchen phone's clock is {p['minutes']} minutes off, so it can show the wrong "
            "meal. Turn on automatic date and time on the phone."
        ),
        "error_new": lambda p: (
            f"{_count(p['n'], 'new kind of error is', 'new kinds of error are')} still happening. "
            "Tap its Draft issue button, or ask Claude to file it if there is none."
        ),
        "error_stopped": lambda p: (
            f"{_count(p['n'], 'new kind of error', 'new kinds of error')} came and "
            "stopped. Nothing to do unless it returns."
        ),
        "regression": lambda p: (
            f"{_errors_of(p)} went from {p['before']} to {p['after']} in the day after release "
            f"{p['release']}. Ask Claude to fix it or go back a release."
        ),
        "regression_over": lambda p: (
            f"{_errors_of(p)} went from {p['before']} to {p['after']} in the day after release "
            f"{p['release']}, then stopped. Nothing to do unless it returns."
        ),
        "bug_returned": lambda p: (
            f"Bug {p['key']} came back in release {p['release']} after issue {p['issue']} was "
            "closed. Reopen the issue, unless its fix isn't deployed yet."
        ),
        "main_red": lambda p: (
            f"The newest {p['name']} run on main failed. Ask Claude to look at it on GitHub."
        ),
        "main_rerun": lambda p: (
            f"{_count(p['n'], 'run', 'runs')} on main passed only on a second try. "
            "Ask Claude about the flaky test if it repeats."
        ),
        "bug_old": lambda p: (
            f"{_count(p['n'], 'bug is', 'bugs are')} open for over 30 days, the oldest is issue "
            f"{p['issue']} at {p['days']} days. Decide: fix it, accept it or close it."
        ),
        "hardening_old": lambda p: (
            (
                "The monthly check of the GitHub settings has never run. "
                if p["days"] is None
                else f"The monthly check of the GitHub settings last ran {p['days']} days ago. "
            )
            + "Switch the hardening workflow on again under Actions."
        ),
        "github_unread": lambda p: (
            "GitHub not read, so failed runs and open bugs are missing here. "
            "Nothing to do unless it repeats."
        ),
        "date_due": lambda p: (
            f"{str(p['name']).replace('_', ' ')} is due on {p['date']}. "
            "Read its line in the health runbook."
        ),
        "day_missing": lambda p: (
            f"The daily checks did not run on {_count(p['n'], 'day', 'days')}. "
            "Nothing to do unless it repeats."
        ),
        "alert_open": lambda p: (
            f"The alert {p['kind']} is still open. Send /admin to read what it says."
        ),
        "check_failed": lambda p: (
            f"The health check {p['name']} failed itself ({p['error']}). "
            "Ask Claude to fix the check."
        ),
    }
)
CODES = tuple(_TEXTS)


def _job(p: Mapping[str, object]) -> str:
    words = _JOB_WORDS.get(str(p["job"]), f"job {p['job']}")
    return words[0].upper() + words[1:]


def _errors_of(p: Mapping[str, object]) -> str:
    return "All errors together" if p["key"] is None else f"Error {p['key']}"


def text(finding: Finding) -> str:
    """One plain line that ends with the first thing to do."""
    return _TEXTS[finding.code](finding.params)


# --------------------------------------------------------------------------- the weekly section

_NOT_USED = frozenset({"bot_idle", "kitchen_never", "kitchen_silent"})


def _headline(findings: Sequence[Finding]) -> str:
    if any(f.level == ACTION and f.mark == FAULT for f in findings):
        return "Health: something is broken"
    if any(f.code in _NOT_USED for f in findings):
        return "Health: running fine, not being used"
    return "Health: running fine"


def _day_words(ctx: Context, slot: datetime) -> str:
    """A word per date of the slot's week: each day is judged by the run of the morning after."""
    stored = dict(ctx.conn.execute("SELECT date, verdict FROM health_days").fetchall())
    first = min(stored, default=None)
    words = []
    for n in range(6, -1, -1):
        day = _ist_date(slot) - n * DAY
        judged_on = day + DAY
        if judged_on > ctx.today:
            word = verdict(evaluate(ctx.db_path, ctx.now, ctx.now - DAY))
        elif first is None or judged_on.isoformat() < first:
            word = "-"
        else:
            word = stored.get(judged_on.isoformat(), "no check")
        words.append(f"{'MTWTFSS'[day.weekday()]} {word}")
    return ", ".join(words)


def _finding_lines(findings: Sequence[Finding], shown: int) -> list[str]:
    """The first `shown` findings under their headings, and how many were left out."""
    lines: list[str] = []
    for i, finding in enumerate(findings[:shown]):
        if i == 0 or findings[i - 1].level != finding.level:
            lines.append("Needs action:" if finding.level == ACTION else "Recovered:")
        lines.append(f"- {text(finding)}")
    if shown < len(findings):
        lines.append(f"- and {len(findings) - shown} more")
    return lines


def _open_bugs(ctx: Context) -> str:
    """The last part of the Bugs line, with its comma."""
    if not ctx.readings.github_tried:
        return ""
    if ctx.readings.github is None:
        return ", GitHub not read"
    opened = [_at(issue["created_at"]) for issue in ctx.readings.github["open"]]
    if not opened:
        return ", 0 open"
    days = f"{(ctx.now - min(opened)) // DAY} days"
    return f", {len(opened)} open, the oldest {days}"


def _closing_lines(ctx: Context, findings: Sequence[Finding]) -> list[str]:
    def new_ones() -> str:
        new, still = _new_errors(ctx)
        return f"{new} new, {still} still happening"

    def memory_low() -> str:
        lowest = _memory_lowest(ctx)
        return "memory not read" if lowest is None else f"{lowest} MB memory free at the lowest"

    def backups() -> str:
        good, due = _backups_7d(ctx)
        return f"backups {good} of {due}"

    bugs_part = _guarded("new errors", new_ones, "new ones not read")
    codes = [f.code for f in findings if f.check == "regressions"]
    worse = "regressions not read" if "check_failed" in codes else f"{len(codes)} regressions"
    opened = _guarded("open bugs", lambda: _open_bugs(ctx), ", GitHub not read")
    crashes = _crashes_7d(ctx)
    crashed = "crashes not read" if crashes is None else f"{crashes} crashes"
    memory = _guarded("memory", memory_low, "memory not read")
    backed_up = _guarded("backups", backups, "backups not read")
    pct = ctx.readings.disk_pct
    disk = "disk not read" if pct is None else f"disk {pct:g}%"
    return [
        f"Bugs: {bugs_part}, {worse}{opened}.",
        f"Vitals: {crashed}, {memory}, {backed_up}, {disk}.",
    ]


def weekly_section(db_path: Path, slot: datetime, now: datetime) -> str:
    """The Health section under the Sunday cost line, checked at `now` (11.6)."""
    path = Path(db_path)
    with closing(_connect(path)) as conn:
        ctx = Context(conn, path, now, now - WEEK, _with_github(conn, _read(path), now))
        found = _run_checks(ctx)
        days = _guarded("days", lambda: _day_words(ctx, slot), "Days not read")
        head = [_headline(found), days]
        if not found:
            return "\n".join(head)
        ordered = sorted(found, key=lambda f: f.level != ACTION)  # stable: action first
        closing_lines = _closing_lines(ctx, found)
    shown = len(ordered)
    while True:
        section = "\n".join([*head, *_finding_lines(ordered, shown), *closing_lines])
        if len(section) <= MESSAGE_MAX - COST_LINE_ROOM or shown == 0:
            return section
        shown -= 1


def draft_links(db_path: Path, now: datetime) -> tuple[list[bugs.Draft], int]:
    """The Draft issue links for this Sunday message, and how many didn't fit (11.7)."""
    with closing(_connect(Path(db_path))) as conn:
        reading = _stored(conn, Readings(None, None, None, None, None), now).github
        found = bugs.drafts(conn, reading, now)
    return found[:DRAFTS_MAX], max(0, len(found) - DRAFTS_MAX)

"""Alerts: conditions, raise and clear, and sending (issue A1, prd 9, tech-design 11.2).

An alert is a row in F4's `alerts` table, at most one open per `kind`. `evaluate` checks the
condition-based kinds and raises or clears them; `jobs.run` raises and clears
`job_failed:<job>`; `llm.py` raises `spend_limit`; B4's loop guard may raise `bot_loop`.
`send_pending` sends one message per recipient when an alert is raised and one when it is
cleared, never again while it stays open (the `notified_*` columns survive a restart).

Messages are fixed text plus at most a job name, an error type or a capture account label:
never household data, model text or Telegram IDs (prd 8.6).
"""

from __future__ import annotations

import asyncio
import calendar
import json
import logging
import sqlite3
import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from app import __version__, clock, db, errors, events, jobs, llm

if TYPE_CHECKING:
    from app.bot.poller import BotUser
    from app.bot.telegram import TelegramClient

log = logging.getLogger(__name__)

APP_VERSION = __version__

# Kinds (tech-design 11.2). Three carry a suffix: ":<job>" or ":<account_label>".
JOB_FAILED = "job_failed"
NO_PLAN = "no_plan"
NO_PLAN_TODAY = "no_plan_today"
KITCHEN_OFFLINE = "kitchen_offline"
KITCHEN_STALE = "kitchen_stale"
COST_50 = "cost_50"
COST_80 = "cost_80"
COST_PURPOSE = "cost_purpose"
SPEND_LIMIT = "spend_limit"
BOT_LOOP = "bot_loop"
LOGIN_NEEDED = "login_needed"
CAPTURE_GAP = "capture_gap"
CAPTURE_MISSING = "capture_missing"
PUSH_BUDGET_KIND = "push_budget"
KITCHEN_NEVER = "kitchen_never"
KITCHEN_FAILING = "kitchen_failing"
BOT_FAILING = "bot_failing"
NO_BACKUP = "no_backup"

# Job alerts go to every user; every other kind is an ops alert, admin only (prd 9).
JOB_KINDS = frozenset({JOB_FAILED, NO_PLAN, NO_PLAN_TODAY})

# Thresholds: prd 9 and cost-estimate.md, Tracking cost ([guess] where they say so).
KITCHEN_OFFLINE_AFTER = timedelta(hours=2)
KITCHEN_WINDOW = (time(10, 0), time(21, 0))  # 2 hours inside 8 AM to 9 PM
KITCHEN_STALE_S = 36 * 3600
NO_PLAN_FROM = time(21, 30)  # Sunday
NO_PLAN_TODAY_FROM = time(7, 0)
COST_LINES = ((COST_50, 0.5), (COST_80, 0.8))
PURPOSE_CHECK_FROM_DAY = 7
PURPOSE_FACTOR = 2.0
BOT_LOOP_LIMIT = 50
BOT_RUN_KIND = "bot_message"
BOT_LOOP_GUARD_ACTION = "loop_guard"  # bot_message action when B4's guard refuses
CAPTURE_DUE = time(9, 0)  # Monday
KITCHEN_NEVER_AFTER = timedelta(hours=24)
NO_BACKUP_AFTER = timedelta(hours=48)
# Stored errors (11.4) by area: this many inside `within`, looked for in the last `lookback`, which
# is one check longer, so a burst that falls across two checks is still seen.
FAILING_ERRORS = 3
KITCHEN_AREAS = ("route:/kitchen", "route:/events", "route:/k/")
KITCHEN_FAILING_WITHIN = timedelta(minutes=15)
BOT_AREAS = ("app.bot.update",)
BOT_FAILING_WITHIN = timedelta(hours=1)
CHECK_EVERY = timedelta(minutes=15)  # section 6: the scheduler runs job `alerts` this often
# Unprompted messages per person in 7 days (prd 5.1 step 7 [guess]; P5, tech-design 6.9).
# The weekly cost line counts (prd open item 12); the 8 PM question and mirror lines don't.
PUSH_BUDGET = 3
PUSH_BUDGET_WINDOW = timedelta(days=7)
PUSH_BUDGET_KINDS = ("fallback", "alert", "cost_weekly")
_PUSH_NAMESPACE = uuid.UUID("6f0f3f5e-5f0b-4b0e-9c57-3a1d9b6c2e11")  # any fixed value

# Monthly estimate per group, USD (cost-estimate.md table), and the purposes in each group.
PURPOSE_MONTH_EST_USD: Mapping[str, float] = MappingProxyType(
    {
        "extraction": 0.80,
        "week_plan": 0.30,
        "daily_check": 0.70,
        "notes": 0.60,
        "bot_intent": 3.60,
        "swap_preference": 0.65,
    }
)
PURPOSE_GROUPS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "extraction": ("extraction",),
        "week_plan": ("week_plan",),
        "daily_check": ("daily_check",),
        "notes": ("note_parse", "normalization"),
        "bot_intent": ("bot_intent",),
        "swap_preference": ("swap_preference",),
    }
)

_FIXED_MESSAGES: Mapping[str, str] = MappingProxyType(
    {
        NO_PLAN: "No plan: a day from tomorrow to Saturday has no lunch or dinner planned.",
        NO_PLAN_TODAY: "No plan today: lunch or dinner is not planned.",
        KITCHEN_OFFLINE: "Kitchen offline: no heartbeat for 2 hours.",
        KITCHEN_STALE: "Kitchen stale: the kitchen's cached plan is over 36 hours old.",
        COST_50: f"Cost: model spend this month passed 50% of the ${llm.MONTH_CAP_USD:g} cap.",
        COST_80: f"Cost: model spend this month passed 80% of the ${llm.MONTH_CAP_USD:g} cap.",
        SPEND_LIMIT: "Spend limit hit: the model API refused a call for a spend limit.",
        BOT_LOOP: f"Bot loop: {BOT_LOOP_LIMIT} bot model calls in an hour; model calls stopped.",
        CAPTURE_MISSING: "Capture didn't run: no capture run in the last week.",
        PUSH_BUDGET_KIND: (
            f"Too many messages: someone got over {PUSH_BUDGET} unprompted messages in 7 days; "
            "cut a message type."
        ),
        KITCHEN_NEVER: (
            "Kitchen never connected: the first plan is over 24 hours old and no kitchen screen "
            "has opened it."
        ),
        KITCHEN_FAILING: (
            f"Kitchen failing: the kitchen page had {FAILING_ERRORS} or more errors in 15 minutes."
        ),
        BOT_FAILING: (
            f"Bot failing: {FAILING_ERRORS} or more messages or taps ended in an error in an hour."
        ),
        NO_BACKUP: "No backup: the last good backup is over 48 hours old.",
    }
)


@dataclass(frozen=True)
class Alert:
    id: int
    kind: str
    message: str
    raised_at: str
    cleared_at: str | None

    def __getitem__(self, key: str) -> object:
        return getattr(self, key)


# --------------------------------------------------------------------------- raise and clear


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


def _parse(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else None


def raise_alert(conn: sqlite3.Connection, kind: str, message: str) -> bool:
    """Open an alert of `kind` unless one is open. Never commits."""
    if conn.execute(
        "SELECT 1 FROM alerts WHERE kind = ? AND cleared_at IS NULL", (kind,)
    ).fetchone():
        return False
    conn.execute(
        "INSERT INTO alerts (kind, message, raised_at) VALUES (?, ?, ?)",
        (kind, message, _stamp(clock.now())),
    )
    return True


def clear_alert(conn: sqlite3.Connection, kind: str, *, quiet: bool = False) -> bool:
    """Clear the open alert of `kind`, if any. Never commits.

    `quiet` marks the clear as already sent, so no "Cleared" message goes out: for an alert
    whose date ran out rather than being fixed (tech-design 11.2).
    """
    now = _stamp(clock.now())
    cur = conn.execute(
        "UPDATE alerts SET cleared_at = ?, notified_clear_at = CASE WHEN ? THEN ? END "
        "WHERE kind = ? AND cleared_at IS NULL",
        (now, quiet, now, kind),
    )
    return cur.rowcount > 0


def open_alerts(conn: sqlite3.Connection) -> list[Alert]:
    """Open alerts, oldest first (B4's /admin reply)."""
    rows = conn.execute(
        "SELECT id, kind, message, raised_at, cleared_at FROM alerts "
        "WHERE cleared_at IS NULL ORDER BY raised_at, id"
    ).fetchall()
    return [Alert(*row) for row in rows]


def _set(conn: sqlite3.Connection, kind: str, on: bool, message: str) -> None:
    if on:
        raise_alert(conn, kind, message)
    else:
        clear_alert(conn, kind)


def _open_kinds(conn: sqlite3.Connection, prefix: str) -> set[str]:
    rows = conn.execute(
        "SELECT kind FROM alerts WHERE cleared_at IS NULL AND kind LIKE ? ESCAPE '\\'",
        (prefix.replace("_", "\\_") + ":%",),
    ).fetchall()
    return {r[0] for r in rows}


def job_failed_message(name: str, error_type: str) -> str:
    return f"Job failed: {name} ({error_type})."


def record_job_result(db_path: Path, name: str, error: BaseException | None) -> None:
    """Raise or clear `job_failed:<name>` in its own connection (called by `jobs.run`)."""
    kind = f"{JOB_FAILED}:{name}"
    conn = db.connect(Path(db_path))
    try:
        conn.execute("BEGIN IMMEDIATE")
        if error is None:
            clear_alert(conn, kind)
        else:
            raise_alert(conn, kind, job_failed_message(name, type(error).__name__))
        conn.execute("COMMIT")
    finally:
        conn.close()


def record_spend_limit(db_path: Path) -> None:
    """Raise `spend_limit` in its own connection (called by `llm.py`)."""
    conn = db.connect(Path(db_path))
    try:
        conn.execute("BEGIN IMMEDIATE")
        raise_alert(conn, SPEND_LIMIT, _FIXED_MESSAGES[SPEND_LIMIT])
        conn.execute("COMMIT")
    finally:
        conn.close()


# --------------------------------------------------------------------------- conditions


def _cook_day(day: date) -> bool:
    return day.weekday() != 6  # Mon to Sat


def _skipped(conn: sqlite3.Connection, day: date) -> bool:
    row = conn.execute(
        "SELECT 1 FROM days WHERE date = ? AND skipped_reason IS NOT NULL", (day.isoformat(),)
    ).fetchone()
    return row is not None


def _planned(conn: sqlite3.Connection, day: date) -> bool:
    row = conn.execute(
        "SELECT COUNT(DISTINCT slot) FROM meals WHERE date = ? AND position = 0 "
        "AND slot IN ('lunch', 'dinner')",
        (day.isoformat(),),
    ).fetchone()
    return int(row[0]) == 2


def _unplanned(conn: sqlite3.Connection, day: date) -> bool:
    return not _skipped(conn, day) and not _planned(conn, day)


def _window_saturday(now: datetime) -> date | None:
    """Saturday of the open no_plan window (from Sunday 21:30), or None outside one."""
    today = now.date()
    days_since_sunday = (today.weekday() + 1) % 7
    if days_since_sunday == 0 and now.time() < NO_PLAN_FROM:
        return None  # last week's window ended on Saturday
    return today - timedelta(days=days_since_sunday) + timedelta(days=6)


def _any_unplanned(conn: sqlite3.Connection, first: date, last: date) -> bool:
    day = first
    while day <= last:
        if _cook_day(day) and _unplanned(conn, day):
            return True
        day += timedelta(days=1)
    return False


def _open_raised_on(conn: sqlite3.Connection, kind: str) -> date | None:
    row = conn.execute(
        "SELECT raised_at FROM alerts WHERE kind = ? AND cleared_at IS NULL", (kind,)
    ).fetchone()
    at = _parse(row[0]) if row else None
    return at.astimezone(clock.IST).date() if at else None


def _no_plan(conn: sqlite3.Connection, now: datetime) -> None:
    today = now.date()
    saturday = _window_saturday(now)
    if saturday is not None and _any_unplanned(conn, today + timedelta(days=1), saturday):
        raise_alert(conn, NO_PLAN, _FIXED_MESSAGES[NO_PLAN])
        return
    raised_on = _open_raised_on(conn, NO_PLAN)
    if raised_on is None:
        return
    # Fixed only if every day of the alert's window from today on is planned or skipped; a
    # window that closed, or a today still unplanned (no_plan_today's job), clears quietly.
    first_saturday = _window_saturday(datetime.combine(raised_on, time(23, 59), tzinfo=clock.IST))
    fixed = (
        first_saturday is not None
        and today <= first_saturday
        and not _any_unplanned(conn, today, first_saturday)
    )
    clear_alert(conn, NO_PLAN, quiet=not fixed)


def _no_plan_today(conn: sqlite3.Connection, now: datetime) -> None:
    today = now.date()
    if _cook_day(today) and now.time() >= NO_PLAN_TODAY_FROM and _unplanned(conn, today):
        raise_alert(conn, NO_PLAN_TODAY, _FIXED_MESSAGES[NO_PLAN_TODAY])
        return
    raised_on = _open_raised_on(conn, NO_PLAN_TODAY)
    if raised_on is not None:
        # Its date ran out (not fixed): clear without a message.
        clear_alert(conn, NO_PLAN_TODAY, quiet=raised_on != today)


def _newest_heartbeat(conn: sqlite3.Connection) -> tuple[datetime, int] | None:
    row = conn.execute(
        "SELECT server_ts, json_extract(payload, '$.cache_age_s') FROM events "
        "WHERE type = 'heartbeat' ORDER BY server_ts DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    at = _parse(row[0])
    if at is None:
        return None
    return at, int(row[1] or 0)


def kitchen_offline(conn: sqlite3.Connection, now_utc: datetime) -> bool:
    """The `kitchen_offline` raise condition (11.2); /healthz answers 503 on it (11.3).

    True when the IST time is 10:00 to 21:00, a heartbeat was ever stored, and the newest one
    by `server_ts` is 2 hours old or more. Read only.
    """
    newest = _newest_heartbeat(conn)
    if newest is None:
        return False
    in_window = KITCHEN_WINDOW[0] <= now_utc.astimezone(clock.IST).time() <= KITCHEN_WINDOW[1]
    return in_window and now_utc - newest[0] >= KITCHEN_OFFLINE_AFTER


def _kitchen(conn: sqlite3.Connection, now_utc: datetime, now_ist: datetime) -> None:
    newest = _newest_heartbeat(conn)
    if newest is None:
        clear_alert(conn, KITCHEN_OFFLINE)
        clear_alert(conn, KITCHEN_STALE)
        return
    at, cache_age_s = newest
    if now_utc - at < KITCHEN_OFFLINE_AFTER:
        clear_alert(conn, KITCHEN_OFFLINE)
    elif kitchen_offline(conn, now_utc):
        raise_alert(conn, KITCHEN_OFFLINE, _FIXED_MESSAGES[KITCHEN_OFFLINE])
    _set(conn, KITCHEN_STALE, cache_age_s > KITCHEN_STALE_S, _FIXED_MESSAGES[KITCHEN_STALE])


def first_plan_at(conn: sqlite3.Connection) -> datetime | None:
    """When the oldest plan was made (11.2, 11.6)."""
    (oldest,) = conn.execute("SELECT MIN(created_at) FROM plans").fetchone()
    return _parse(oldest) if oldest else None


def _kitchen_never(conn: sqlite3.Connection, now_utc: datetime) -> None:
    first = first_plan_at(conn)
    never = (
        first is not None
        and now_utc - first >= KITCHEN_NEVER_AFTER
        and _newest_heartbeat(conn) is None
    )
    _set(conn, KITCHEN_NEVER, never, _FIXED_MESSAGES[KITCHEN_NEVER])


def _failing(conn: sqlite3.Connection, now_utc: datetime) -> None:
    for kind, areas, within in (
        (KITCHEN_FAILING, KITCHEN_AREAS, KITCHEN_FAILING_WITHIN),
        (BOT_FAILING, BOT_AREAS, BOT_FAILING_WITHIN),
    ):
        most = errors.burst(conn, now_utc, areas, within=within, lookback=within + CHECK_EVERY)
        _set(conn, kind, most >= FAILING_ERRORS, _FIXED_MESSAGES[kind])


def backup_age(conn: sqlite3.Connection, now_utc: datetime) -> timedelta | None:
    """Time since the newest good nightly backup ended; with none ever, since the first was due;
    None before any was due (11.2, 11.6)."""
    ended, first_due = conn.execute(
        "SELECT MAX(CASE WHEN outcome = 'ok' THEN ended_at END), MIN(slot_at) FROM job_slots "
        "WHERE job = 'backup'"
    ).fetchone()
    at = _parse(ended or first_due) if ended or first_due else None
    return now_utc - at if at is not None else None


def _no_backup(conn: sqlite3.Connection, now_utc: datetime) -> None:
    age = backup_age(conn, now_utc)
    late = age is not None and age > NO_BACKUP_AFTER
    _set(conn, NO_BACKUP, late, _FIXED_MESSAGES[NO_BACKUP])


def _cost(conn: sqlite3.Connection, now_utc: datetime, now_ist: datetime) -> None:
    start, end = llm._month_bounds(now_utc)
    rows = conn.execute(
        "SELECT purpose, COALESCE(SUM(cost_usd), 0) FROM llm_calls "
        "WHERE created_at >= ? AND created_at < ? GROUP BY purpose",
        (start, end),
    ).fetchall()
    by_purpose = {str(p): float(c) for p, c in rows}
    total = sum(by_purpose.values())
    for kind, share in COST_LINES:
        _set(conn, kind, total > share * llm.MONTH_CAP_USD, _FIXED_MESSAGES[kind])

    day = now_ist.day
    days_in_month = calendar.monthrange(now_ist.year, now_ist.month)[1]
    for group, estimate in PURPOSE_MONTH_EST_USD.items():
        kind = f"{COST_PURPOSE}:{group}"
        spent = sum(by_purpose.get(p, 0.0) for p in PURPOSE_GROUPS[group])
        line = PURPOSE_FACTOR * estimate * day / days_in_month
        over = day >= PURPOSE_CHECK_FROM_DAY and spent > line
        message = f"Cost: {group} spend this month is over 2x its estimate."
        _set(conn, kind, over, message)


def _spend_limit(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT raised_at FROM alerts WHERE kind = ? AND cleared_at IS NULL", (SPEND_LIMIT,)
    ).fetchone()
    if row is None:
        return
    newer_ok = conn.execute(
        "SELECT 1 FROM llm_calls WHERE ok = 1 AND created_at > ? LIMIT 1", (row[0],)
    ).fetchone()
    if newer_ok is not None:
        clear_alert(conn, SPEND_LIMIT)


def bot_calls_last_hour(conn: sqlite3.Connection, now: datetime | None = None) -> int:
    """Model calls in the last 60 minutes charged to bot runs (B4's loop guard reads it too)."""
    at = clock.now() if now is None else now
    row = conn.execute(
        "SELECT COUNT(*) FROM llm_calls c JOIN runs r ON r.id = c.run_id "
        "WHERE r.kind = ? AND c.created_at > ?",
        (BOT_RUN_KIND, _stamp(at - timedelta(hours=1))),
    ).fetchone()
    return int(row[0])


def fixed_message(kind: str) -> str:
    """The fixed alert text for a kind without a variable part (B4's loop guard uses it)."""
    return _FIXED_MESSAGES[kind]


def _guard_refused_last_hour(conn: sqlite3.Connection, now_utc: datetime) -> bool:
    """B4's loop guard refused a message in the last 60 minutes (tech-design 8.5, 11.2)."""
    row = conn.execute(
        "SELECT 1 FROM events WHERE type = 'bot_message' AND server_ts > ? "
        "AND json_extract(payload, '$.action') = ? LIMIT 1",
        (_stamp(now_utc - timedelta(hours=1)), BOT_LOOP_GUARD_ACTION),
    ).fetchone()
    return row is not None


def _bot_loop(conn: sqlite3.Connection, now_utc: datetime) -> None:
    count = bot_calls_last_hour(conn, now_utc)
    if count > BOT_LOOP_LIMIT:
        raise_alert(conn, BOT_LOOP, _FIXED_MESSAGES[BOT_LOOP])
    elif not _guard_refused_last_hour(conn, now_utc):
        clear_alert(conn, BOT_LOOP)


def _capture(conn: sqlite3.Connection, now_utc: datetime, now_ist: datetime) -> None:
    newest: dict[str, tuple[datetime, str | None, int, int]] = {}
    starts: list[datetime] = []
    for label, started, outcome, seen, saved in conn.execute(
        "SELECT account_label, started_at, outcome, orders_seen, orders_saved FROM capture_runs"
    ):
        at = _parse(started)
        if at is None:
            continue
        starts.append(at)
        current = newest.get(label)
        if current is None or at > current[0]:
            newest[label] = (at, outcome, int(seen), int(saved))

    labels = set(newest)
    labels |= {k.split(":", 1)[1] for k in _open_kinds(conn, LOGIN_NEEDED)}
    labels |= {k.split(":", 1)[1] for k in _open_kinds(conn, CAPTURE_GAP)}
    for label in sorted(labels):
        run = newest.get(label)
        login = run is not None and run[1] == "login_needed"
        gap = run is not None and run[2] > run[3]
        _set(
            conn,
            f"{LOGIN_NEEDED}:{label}",
            login,
            f"Login needed: capture account {label} needs a new login.",
        )
        _set(
            conn,
            f"{CAPTURE_GAP}:{label}",
            gap,
            f"Capture gap: account {label} saw more orders than it saved.",
        )

    if not starts:
        clear_alert(conn, CAPTURE_MISSING)
        return
    today = now_ist.date()
    monday = today - timedelta(days=today.weekday())
    due = datetime.combine(monday, CAPTURE_DUE, tzinfo=clock.IST)
    if now_ist < due:
        due -= timedelta(days=7)
    window_start = (due - timedelta(days=7)).astimezone(UTC)
    ran = any(window_start <= at for at in starts)
    if now_ist >= due:
        _set(conn, CAPTURE_MISSING, not ran, _FIXED_MESSAGES[CAPTURE_MISSING])


def push_budget(conn: sqlite3.Connection) -> None:
    """Raise `push_budget` when a role got over PUSH_BUDGET unprompted pushes in 7 days (6.9).

    Counts delivered `bot_push` events of PUSH_BUDGET_KINDS by `user_role`, except the alerts
    that go only to admins (M3); clears quietly when no role is over. Never commits.
    """
    now = clock.now()
    pushes = conn.execute(
        "SELECT event_id, json_extract(payload, '$.user_role') FROM events "
        "WHERE type = 'bot_push' AND server_ts >= ? AND server_ts <= ? "
        "AND json_extract(payload, '$.delivered') = 1 "
        "AND json_extract(payload, '$.kind') IN (SELECT value FROM json_each(?)) "
        "AND json_extract(payload, '$.user_role') IS NOT NULL",
        (_stamp(now - PUSH_BUDGET_WINDOW), _stamp(now), json.dumps(PUSH_BUDGET_KINDS)),
    ).fetchall()
    ops = [
        alert_id
        for alert_id, kind in conn.execute("SELECT id, kind FROM alerts")
        if _group(kind) == "ops"
    ]
    roles = {role for _, role in pushes}
    to_admins = {
        _push_id(alert_id, what, role)
        for alert_id in ops
        for what in ("raise", "clear")
        for role in roles
    }
    per_role = Counter(role for event_id, role in pushes if event_id not in to_admins)
    if max(per_role.values(), default=0) > PUSH_BUDGET:
        raise_alert(conn, PUSH_BUDGET_KIND, _FIXED_MESSAGES[PUSH_BUDGET_KIND])
    else:
        clear_alert(conn, PUSH_BUDGET_KIND, quiet=True)


def evaluate(conn: sqlite3.Connection) -> None:
    """Raise or clear every condition-based kind (not `job_failed:*`). Never commits."""
    now_utc = clock.now()
    now_ist = now_utc.astimezone(clock.IST)
    _no_plan(conn, now_ist)
    _no_plan_today(conn, now_ist)
    _kitchen(conn, now_utc, now_ist)
    _cost(conn, now_utc, now_ist)
    _spend_limit(conn)
    _bot_loop(conn, now_utc)
    _capture(conn, now_utc, now_ist)
    _kitchen_never(conn, now_utc)
    _failing(conn, now_utc)
    _no_backup(conn, now_utc)
    push_budget(conn)


def check(db_path: Path) -> None:
    """Job `alerts`: evaluate every condition in one transaction, then the daily checks (11.6)."""
    conn = db.connect(Path(db_path))
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            evaluate(conn)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()

    from app import health  # imported here: health reads this module

    health.after_alerts(Path(db_path))  # never raises


jobs.JOBS["alerts"] = check


# --------------------------------------------------------------------------- sending


def _group(kind: str) -> str:
    return "job" if kind.split(":", 1)[0] in JOB_KINDS else "ops"


def recipients(kind: str, users: Mapping[int, BotUser]) -> list[BotUser]:
    """Job alerts: every user; ops alerts: admins only (prd 9). Ordered by role."""
    chosen = [u for u in users.values() if _group(kind) == "job" or u.admin]
    return sorted(chosen, key=lambda u: u.role)


def _push_id(alert_id: int, what: str, role: str) -> str:
    """The event id of one alert push. It can be worked out again from the alert, so
    `push_budget` can tell which pushes were ops alerts without a new event field (6.9)."""
    return str(uuid.uuid5(_PUSH_NAMESPACE, f"{alert_id}:{what}:{role}"))


def _push_event(
    conn: sqlite3.Connection, alert_id: int, what: str, user: BotUser, delivered: bool
) -> None:
    events.record(
        conn,
        {
            "event_id": _push_id(alert_id, what, user.role),
            "type": "bot_push",
            "device_role": "system",
            "app_version": APP_VERSION,
            "device_ts": clock.now().isoformat(timespec="milliseconds"),
            "payload": {
                "kind": "alert",
                "job_run_id": None,
                "delivered": delivered,
                "user_role": user.role,
            },
        },
    )


# Every raise and clear still to be sent, with the time it began to wait.
_PENDING = (
    "SELECT id, kind, message, 'raise', raised_at FROM alerts "
    "WHERE cleared_at IS NULL AND notified_raise_at IS NULL "
    "UNION ALL "
    "SELECT id, kind, message, 'clear', cleared_at FROM alerts "
    "WHERE cleared_at IS NOT NULL AND notified_raise_at IS NOT NULL "
    "AND notified_clear_at IS NULL "
    "ORDER BY id"
)


def oldest_unsent(conn: sqlite3.Connection) -> datetime | None:
    """When the longest-waiting unsent raise or clear began to wait (/alive, 11.5)."""
    waiting = [at for row in conn.execute(_PENDING) if (at := _parse(row[4])) is not None]
    return min(waiting, default=None)


async def send_pending(db_path: Path, client: TelegramClient, users: Mapping[int, BotUser]) -> int:
    """Send each raise and each clear not yet sent; returns how many messages went out."""
    path = Path(db_path)
    conn = db.connect(path)
    try:
        pending = conn.execute(_PENDING).fetchall()
    finally:
        conn.close()

    sent = 0
    for alert_id, kind, message, what, _ in pending:
        text = f"Alert: {message}" if what == "raise" else f"Cleared: {message}"
        targets = recipients(kind, users)
        results: list[tuple[BotUser, bool]] = []
        for user in targets:
            try:
                await client.send_message(user.chat_id, text)
            except Exception as exc:  # noqa: BLE001 (any client failure: log type only)
                log.warning("alert send failed: %s", type(exc).__name__)
                results.append((user, False))
            else:
                results.append((user, True))
                sent += 1
        if targets and not any(ok for _, ok in results):
            continue  # nothing reached anyone: try again next time
        column = "notified_raise_at" if what == "raise" else "notified_clear_at"
        conn = db.connect(path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                f"UPDATE alerts SET {column} = ? WHERE id = ?",  # noqa: S608 (fixed names)
                (_stamp(clock.now()), alert_id),
            )
            for user, ok in results:
                _push_event(conn, alert_id, what, user, ok)
            conn.execute("COMMIT")
        finally:
            conn.close()
    return sent


CHECK_EVERY_S = int(CHECK_EVERY.total_seconds())
SEND_EVERY_S = 60.0  # the loop beside the poller sends what the job raised or cleared


async def run_loop(
    db_path: Path,
    client: TelegramClient,
    users: Mapping[int, BotUser],
    stop: asyncio.Event,
    *,
    every_s: float = SEND_EVERY_S,
) -> None:
    """Send pending raises and clears every minute (11.2). The scheduler runs job `alerts`
    (A4, 6.10); this loop only sends, because a job gets no bot client."""
    while not stop.is_set():
        try:
            await send_pending(db_path, client, users)
        except Exception as exc:  # noqa: BLE001 (log by type only; next round retries)
            log.warning("alerts send failed: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=every_s)
        except TimeoutError:
            pass

"""Fallback messages and anti-bloat (issue P5, prd 5.1 steps 6 and 7, tech-design 6.9).

A job that fell back puts its reasons on its own `runs` row (`fallback:<codes>`, 6.2). This
module turns each such run into at most one two-line message to both users, kept lean:

- the same causes as the previous run of that kind are not sent again (decided quiet);
- a run that ended over 24 hours ago is decided quiet;
- from 22:00 to 07:00 IST only a week-plan run is sent; the others wait for 07:00;
- each send writes its `fallback_notices` row and one `bot_push` per recipient, then the push
  budget check (`alerts.push_budget`, 11.2).

`fallback_notices` is append-only, so a run is decided once: with `sent_at` set when the
message went out, NULL when it was decided quiet. A run waiting for 07:00 has no row.
The text is fixed words plus weekday and slot names; chat IDs and text never reach a log.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from app import __version__, alerts, clock, db, events

if TYPE_CHECKING:
    from app.bot.poller import BotUser
    from app.bot.telegram import TelegramClient

log = logging.getLogger(__name__)

FALLBACK_KINDS = ("week_plan", "daily_check", "bill_auto_apply")
PREFIX = "fallback:"
# Message codes in message order (6.9); `unfilled` and unknown codes are never messaged.
RUN_CODES = ("no_bill", "invalid_bill", "cap", "model_error")
SLOT_CODES = ("filled_by_code", "relaxation")
CODE_ORDER = RUN_CODES + SLOT_CODES
SLOT_ORDER = ("lunch", "dinner")
# Kinds whose consecutive runs are compared; every bill_auto_apply run is a new bill.
CONSECUTIVE_KINDS = frozenset({"week_plan", "daily_check"})
TOO_OLD = timedelta(hours=24)
QUIET = (time(22, 0), time(7, 0))  # prd 5.1 step 7 [guess]
QUIET_EXEMPT = frozenset({"week_plan"})
CHECK_EVERY_S = 300
PLAN_NOW_JOB = "plan_now"  # plans.job of a week_plan run started by plan_now (P3, B9)

LABELS: Mapping[str, str] = {
    "week_plan": "week plan",
    "daily_check": "tomorrow's check",
    "bill_auto_apply": "bill",
}
SECOND_LINE: Mapping[str, str] = {
    "week_plan": "The week is on the kitchen screen; ask the bot to swap anything.",
    "daily_check": "Tomorrow's meals are on the kitchen screen; ask the bot to swap anything.",
    "bill_auto_apply": "Its lines are in spend and pantry as read; tell the bot to fix any.",
}
_USUAL_HAUL = "so it planned from the pantry and the usual haul"
_CODE = "so code planned alone"
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")  # %a, C locale


@dataclass(frozen=True)
class Cause:
    code: str
    date: date | None = None
    slot: str | None = None


# --------------------------------------------------------------------------- reading a run


def outcome_codes(outcome: str | None) -> list[str]:
    """The codes of a `fallback:` outcome, in outcome order (empty for anything else)."""
    if not outcome or not outcome.startswith(PREFIX):
        return []
    return [c for c in (part.strip() for part in outcome[len(PREFIX) :].split(",")) if c]


def _sort_key(c: Cause) -> tuple[int, str, int]:
    slot_rank = SLOT_ORDER.index(c.slot) if c.slot in SLOT_ORDER else len(SLOT_ORDER)
    return (
        CODE_ORDER.index(c.code),
        c.date.isoformat() if c.date else "",
        slot_rank,
    )


def _linked_slots(conn: sqlite3.Connection, run_id: int) -> list[dict[str, object]]:
    """The `plan_generated` slots of every plan stored with `inputs.run_id = run_id`."""
    versions = [
        int(v)
        for (v,) in conn.execute(
            "SELECT version FROM plans WHERE json_extract(inputs, '$.run_id') = ?", (run_id,)
        )
    ]
    if not versions:
        return []
    slots: list[dict[str, object]] = []
    rows = conn.execute(
        "SELECT payload FROM events WHERE type = 'plan_generated' "
        "AND CAST(json_extract(payload, '$.plan_version') AS INTEGER) "
        "IN (SELECT value FROM json_each(?))",
        (json.dumps(versions),),
    ).fetchall()
    for (payload,) in rows:
        try:
            data = json.loads(payload)
        except (TypeError, ValueError):
            continue
        for slot in data.get("slots") or []:
            if isinstance(slot, dict):
                slots.append(slot)
    return slots


def _slot_cause(code: str, slot: Mapping[str, object]) -> Cause | None:
    if code == "filled_by_code":
        hit = slot.get("filled_by_code") is True and bool(slot.get("chosen"))
    else:
        hit = bool(slot.get("relaxations"))
    if not hit:
        return None
    try:
        day = date.fromisoformat(str(slot.get("date")))
    except ValueError:
        return None
    name = slot.get("slot")
    return Cause(code, day, str(name)) if isinstance(name, str) else None


def _causes_of(conn: sqlite3.Connection, run_id: int, outcome: str | None) -> tuple[Cause, ...]:
    codes = [c for c in dict.fromkeys(outcome_codes(outcome)) if c in CODE_ORDER]
    found: set[Cause] = set()
    linked = _linked_slots(conn, run_id) if any(c in SLOT_CODES for c in codes) else []
    for code in codes:
        if code in RUN_CODES:
            found.add(Cause(code))
            continue
        per_slot = {c for c in (_slot_cause(code, s) for s in linked) if c is not None}
        found |= per_slot or {Cause(code)}
    return tuple(sorted(found, key=_sort_key))


def causes(conn: sqlite3.Connection, run_id: int) -> tuple[Cause, ...]:
    """The run's message causes, in message order (6.9)."""
    row = conn.execute("SELECT outcome FROM runs WHERE id = ?", (run_id,)).fetchone()
    return _causes_of(conn, run_id, row[0] if row else None)


# --------------------------------------------------------------------------- text


def _slots_text(group: Sequence[Cause]) -> str:
    named = [c for c in group if c.date is not None and c.slot is not None]
    if not named:
        return "some meals"
    return ", ".join(f"{WEEKDAYS[c.date.weekday()]} {c.slot}" for c in named if c.date)


def render(kind: str, found: Sequence[Cause]) -> str:
    """Two lines: what happened and what it means for the cooking (6.9)."""
    ordered = sorted(found, key=_sort_key)
    parts: list[str] = []
    for code in CODE_ORDER:
        group = [c for c in ordered if c.code == code]
        if not group:
            continue
        if code == "no_bill":
            parts.append(f"no bill by 9 PM, {_USUAL_HAUL}")
        elif code == "invalid_bill":
            if kind == "bill_auto_apply":
                parts.append("a bill that failed its check was used as read after 24 hours")
            else:
                parts.append(f"the bill failed its check, {_USUAL_HAUL}")
        elif code == "cap":
            parts.append(f"the model budget ran out, {_CODE}")
        elif code == "model_error":
            parts.append(f"the model failed, {_CODE}")
        elif code == "filled_by_code":
            parts.append(f"code filled {_slots_text(group)}")
        else:
            parts.append(f"rules were relaxed for {_slots_text(group)}")
    label = LABELS.get(kind, kind)
    return f"Ladle {label}: {'; '.join(parts)}.\n{SECOND_LINE.get(kind, '')}".rstrip()


# --------------------------------------------------------------------------- deciding


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


def in_quiet_hours(now: datetime) -> bool:
    local = now.astimezone(clock.IST).time()
    return local >= QUIET[0] or local < QUIET[1]


def is_plan_now(conn: sqlite3.Connection, run_id: int) -> bool:
    """A `week_plan` run made by plan_now: a linked plan with job `plan_now` (6.9).

    plan_now answers in its own reply (B9), so its run gets no fallback notice and is not
    part of the Sunday job's same-cause chain.
    """
    row = conn.execute(
        "SELECT 1 FROM plans WHERE json_extract(inputs, '$.run_id') = ? AND job = ? LIMIT 1",
        (run_id, PLAN_NOW_JOB),
    ).fetchone()
    return row is not None


def _stored_plan(conn: sqlite3.Connection, run_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM plans WHERE json_extract(inputs, '$.run_id') = ? LIMIT 1", (run_id,)
    ).fetchone()
    return row is not None


def _previous_causes(conn: sqlite3.Connection, run_id: int, kind: str) -> set[Cause]:
    rows = conn.execute(
        "SELECT id, outcome FROM runs WHERE kind = ? AND id < ? AND ended_at IS NOT NULL "
        "AND (outcome = 'ok' OR outcome LIKE 'fallback:%') ORDER BY id DESC",
        (kind, run_id),
    )
    for prev_id, outcome in rows:
        if kind == "week_plan" and (
            is_plan_now(conn, int(prev_id)) or (outcome == "ok" and not _stored_plan(conn, prev_id))
        ):
            # plan_now, or a run that stored nothing (plan_now or Sunday with nothing left to
            # plan, which can't be told apart): it says nothing about the Sunday causes.
            continue
        return set(_causes_of(conn, int(prev_id), outcome))
    return set()


@dataclass(frozen=True)
class _Due:
    run_id: int
    kind: str
    reasons: list[str]
    send: tuple[Cause, ...]  # empty: decide quiet


def _undecided(conn: sqlite3.Connection) -> list[tuple[int, str, str, str]]:
    rows = conn.execute(
        "SELECT r.id, r.kind, r.outcome, r.ended_at FROM runs r "
        "LEFT JOIN fallback_notices n ON n.run_id = r.id "
        "WHERE r.kind IN (SELECT value FROM json_each(?)) AND r.outcome LIKE 'fallback:%' "
        "AND r.ended_at IS NOT NULL AND n.run_id IS NULL ORDER BY r.id",
        (json.dumps(FALLBACK_KINDS),),
    ).fetchall()
    return [(int(a), str(b), str(c), str(d)) for a, b, c, d in rows]


def _decide(conn: sqlite3.Connection, now: datetime) -> list[_Due]:
    """Each undecided run that can be decided now (quiet hours leave a run waiting)."""
    out: list[_Due] = []
    quiet = in_quiet_hours(now)
    for run_id, kind, outcome, ended_at in _undecided(conn):
        reasons = outcome_codes(outcome)
        ended = _parse(ended_at)
        if ended is not None and now - ended > TOO_OLD:
            out.append(_Due(run_id, kind, reasons, ()))
            continue
        if kind == "week_plan" and is_plan_now(conn, run_id):
            out.append(_Due(run_id, kind, reasons, ()))  # plan_now's own reply says it
            continue
        found = _causes_of(conn, run_id, outcome)
        if kind in CONSECUTIVE_KINDS:
            before = _previous_causes(conn, run_id, kind)
            found = tuple(c for c in found if c not in before)
        if found and quiet and kind not in QUIET_EXEMPT:
            continue  # waits for 07:00, no row
        out.append(_Due(run_id, kind, reasons, found))
    return out


# --------------------------------------------------------------------------- sending


def _push_event(
    conn: sqlite3.Connection, run_id: int, user: BotUser, delivered: bool, at: datetime
) -> None:
    events.record(
        conn,
        {
            "event_id": str(uuid.uuid4()),
            "type": "bot_push",
            "device_role": "system",
            "app_version": __version__,
            "device_ts": at.isoformat(timespec="milliseconds"),
            "payload": {
                "kind": "fallback",
                "job_run_id": run_id,
                "delivered": delivered,
                "user_role": user.role,
            },
        },
    )


def _write(
    path: Path,
    due: _Due,
    sent_at: datetime | None,
    results: Sequence[tuple[BotUser, bool]],
    now: datetime,
) -> None:
    conn = db.connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO fallback_notices (run_id, reasons, sent_at) "
                "VALUES (?, ?, ?)",
                (due.run_id, json.dumps(due.reasons), _stamp(sent_at) if sent_at else None),
            )
            if cur.rowcount != 1:
                # Another sender decided this run first: its pushes are already counted.
                conn.execute("ROLLBACK")
                return
            for user, ok in results:
                _push_event(conn, due.run_id, user, ok, now)
            if results:
                alerts.push_budget(conn)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()


async def send_due(db_path: Path, client: TelegramClient, users: Mapping[int, BotUser]) -> int:
    """Decide and send every due fallback notice (6.9); returns how many messages went out."""
    targets = sorted(users.values(), key=lambda u: u.role)
    if not targets:
        return 0
    path = Path(db_path)
    now = clock.now()
    conn = db.connect(path)
    try:
        pending = _decide(conn, now)
    finally:
        conn.close()

    sent = 0
    for due in pending:
        if not due.send:
            _write(path, due, None, (), now)
            continue
        text = render(due.kind, due.send)
        results: list[tuple[BotUser, bool]] = []
        for user in targets:
            try:
                await client.send_message(user.chat_id, text)
            except Exception as exc:  # noqa: BLE001 (any client failure: log type only)
                log.warning("fallback send failed: %s", type(exc).__name__)
                results.append((user, False))
            else:
                results.append((user, True))
                sent += 1
        if not any(ok for _, ok in results):
            continue  # nothing reached anyone: try again next check
        _write(path, due, clock.now(), results, clock.now())
    return sent


async def run_loop(
    db_path: Path,
    client: TelegramClient,
    users: Mapping[int, BotUser],
    stop: asyncio.Event,
    *,
    every_s: float = CHECK_EVERY_S,
) -> None:
    """Until the scheduler exists: `send_due` every 5 minutes beside the poller (6.9)."""
    while not stop.is_set():
        try:
            await send_due(db_path, client, users)
        except Exception as exc:  # noqa: BLE001 (log by type only; next round retries)
            log.warning("fallback check failed: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=every_s)
        except TimeoutError:
            pass

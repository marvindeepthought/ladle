"""The weekly cost line to Kirushanth (issue B7, prd 4.2, tech-design 7.3).

The same message carries the Health section under the line (M3, tech-design 11.6).

Sunday 21:30 IST, one plain line to each admin user: the week's model spend by purpose group
and the month against the cap, as `llm_calls` has it. Figures are taken at the slot (the
Sunday 21:30), so a line sent late by the Monday catch-up says the same thing.

The line is sent at most once per slot: a `runs` row of kind `cost_weekly` started at or after
the slot means that week is done. Sending writes that row and one `bot_push` event per
recipient in one transaction; a send that reached nobody writes nothing and is retried on the
next check while the slot is still due.

The text holds only figures and fixed words. Chat IDs and the text never reach a log or event.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from app import __version__, clock, db, errors, events, llm

if TYPE_CHECKING:
    from app.bot.poller import BotUser
    from app.bot.telegram import TelegramClient

log = logging.getLogger(__name__)

SLOT_TIME = time(21, 30)  # Sunday, IST (decisions.md 7 Dec)
SUNDAY = 6  # date.weekday()
WEEK = timedelta(days=7)
# When a slot may be sent (7.3, [guess]): the first 30 minutes after it, or the Monday after
# it from 07:00 to 22:00 IST, so a missed line never arrives in the quiet hours (prd 5.1).
SEND_GRACE = timedelta(minutes=30)
CATCH_UP = (time(7, 0), time(22, 0))

RUN_KIND = "cost_weekly"
CHECK_EVERY_S = 300
LINKS_FAILED = "The Draft issue links failed. Ask Claude to file the new bugs."
HEALTH_FAILED = "Health: not checked, the checks failed. Send /admin."

# Purpose groups, in line order (cost-estimate.md, Tracking cost item 2). A purpose in no
# group counts under OTHER, so the groups always add up to the week total.
GROUPS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "bot": ("bot_intent", "swap_preference", "note_parse"),
        "planner": ("week_plan", "daily_check"),
        "intake": ("extraction", "normalization"),
    }
)
OTHER = "other"
_GROUP_OF = {purpose: name for name, purposes in GROUPS.items() for purpose in purposes}


@dataclass(frozen=True)
class CostFigures:
    week_usd: float
    by_group: dict[str, float]
    month_usd: float
    cap_usd: float


def _ist(at: datetime) -> datetime:
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("needs a time with a UTC offset")
    return at.astimezone(clock.IST)


def _stamp(at: datetime) -> str:
    """The format F3 writes `llm_calls.created_at` and `runs.started_at` in, so text compares."""
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


def latest_slot(now: datetime) -> datetime:
    """The latest Sunday 21:30 IST at or before `now`, in IST."""
    local = _ist(now)
    slot = datetime.combine(local.date(), SLOT_TIME, tzinfo=clock.IST)
    slot -= timedelta(days=(local.weekday() - SUNDAY) % 7)
    if slot > local:
        slot -= WEEK
    return slot


def due(now: datetime) -> datetime | None:
    """The slot whose line may be sent at `now`, else None (7.3)."""
    local = _ist(now)
    slot = latest_slot(local)
    if local < slot + SEND_GRACE:
        return slot
    monday = slot.date() + timedelta(days=1)
    if local.date() == monday and CATCH_UP[0] <= local.time() < CATCH_UP[1]:
        return slot
    return None


def _month_start(slot: datetime) -> datetime:
    local = _ist(slot)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def figures(conn: sqlite3.Connection, slot: datetime) -> CostFigures:
    """The week `[slot - 7 days, slot)` by group, and the IST month up to the slot."""
    end = _ist(slot)
    rows = conn.execute(
        "SELECT purpose, COALESCE(SUM(cost_usd), 0) FROM llm_calls "
        "WHERE created_at >= ? AND created_at < ? GROUP BY purpose",
        (_stamp(end - WEEK), _stamp(end)),
    ).fetchall()
    by_group = dict.fromkeys(GROUPS, 0.0)
    other = 0.0
    week = 0.0
    for purpose, cost in rows:
        amount = float(cost)
        week += amount
        group = _GROUP_OF.get(str(purpose))
        if group is None:
            other += amount
        else:
            by_group[group] += amount
    if other > 0:
        by_group[OTHER] = other
    (month,) = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE created_at >= ? AND created_at < ?",
        (_stamp(_month_start(end)), _stamp(end)),
    ).fetchone()
    return CostFigures(
        week_usd=week, by_group=by_group, month_usd=float(month), cap_usd=llm.MONTH_CAP_USD
    )


def render(f: CostFigures) -> str:
    """One plain line: figures and fixed words only."""
    groups = ", ".join(f"{name} ${amount:.2f}" for name, amount in f.by_group.items())
    return (
        f"Ladle this week: ${f.week_usd:.2f} ({groups}). "
        f"Month: ${f.month_usd:.2f} of ${f.cap_usd:g}."
    )


def _already_sent(conn: sqlite3.Connection, slot: datetime) -> bool:
    row = conn.execute(
        "SELECT 1 FROM runs WHERE kind = ? AND started_at >= ? LIMIT 1",
        (RUN_KIND, _stamp(slot)),
    ).fetchone()
    return row is not None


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
                "kind": "cost_weekly",
                "job_run_id": run_id,
                "delivered": delivered,
                "user_role": user.role,
            },
        },
    )


def _crash_loop(db_path: Path, slot: datetime) -> bool:
    """Whether building the section may be what keeps killing the app (11.6)."""
    try:
        from app import health

        return health.crash_loop(db_path, slot)
    except Exception as exc:  # noqa: BLE001 (log by type only)
        log.warning("crash count failed: %s", type(exc).__name__)
        return False


def _health_section(db_path: Path, slot: datetime, now: datetime) -> str:
    """The Health section, or one line saying it failed: it must never cost him the cost line."""
    try:
        from app import health  # imported here: health reads this module's slots

        return health.weekly_section(db_path, slot, now)
    except Exception as exc:  # noqa: BLE001 (log by type only)
        log.warning("health section failed: %s", type(exc).__name__)
        return HEALTH_FAILED


def _draft_links(db_path: Path, now: datetime) -> tuple[list[tuple[str, str]], str]:
    """The (label, url) of each Draft issue button (11.7), and a line on bugs that got none."""
    try:
        from app import health

        links, more = health.draft_links(db_path, now)
        line = ""
        if more == 1:
            line = "1 more new bug has no link. Ask Claude to file it."
        elif more:
            line = f"{more} more new bugs have no link. Ask Claude to file them."
        return [(link.label, link.url) for link in links], line
    except Exception as exc:  # noqa: BLE001 (log by type only; the message goes out without them)
        log.warning("draft links failed: %s", type(exc).__name__)
        return [], LINKS_FAILED


async def send_due(db_path: Path, client: TelegramClient, users: Mapping[int, BotUser]) -> int:
    """Send this week's message to each admin if it is due and not yet sent; returns sends."""
    now = clock.now()
    slot = due(now)
    if slot is None:
        return 0
    targets = sorted((u for u in users.values() if u.admin), key=lambda u: u.role)
    if not targets:
        return 0
    path = Path(db_path)
    conn = db.connect(path)
    try:
        if _already_sent(conn, slot):
            return 0
        line = render(figures(conn, slot))
    finally:
        conn.close()
    # Errors wait in memory for up to 30 seconds; one from before `now` must be in this message,
    # because the next one only links bugs first seen after it.
    await asyncio.to_thread(errors.flush, path)
    section, without = HEALTH_FAILED, ""
    links: list[tuple[str, str]] = []
    skip = await asyncio.to_thread(_crash_loop, path, slot)
    if not skip:
        section = await asyncio.to_thread(_health_section, path, slot, now)
        links, without = await asyncio.to_thread(_draft_links, path, now)
    text = f"{line}\n\n{section}"
    if without:
        text += f"\n{without}"

    results: list[tuple[BotUser, bool]] = []
    for user in targets:
        try:
            if links:
                await client.send_links(user.chat_id, text, links)
            else:
                await client.send_message(user.chat_id, text)
        except Exception as exc:  # noqa: BLE001 (any client failure: log type only)
            log.warning("cost line send failed: %s", type(exc).__name__)
            results.append((user, False))
        else:
            results.append((user, True))
    sent = sum(ok for _, ok in results)
    if not sent:
        return 0  # nothing reached anyone: try again next check

    stamp = _stamp(now)
    conn = db.connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "INSERT INTO runs (kind, started_at, ended_at, cap_usd, spent_usd, outcome) "
                "VALUES (?, ?, ?, 0, 0, ?)",
                (RUN_KIND, stamp, stamp, "sent_no_health" if skip else "sent"),
            )
            if cur.lastrowid is None:
                raise RuntimeError("runs insert returned no id")
            run_id = int(cur.lastrowid)
            for user, ok in results:
                _push_event(conn, run_id, user, ok, now)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()
    return sent


async def run_loop(
    db_path: Path,
    client: TelegramClient,
    users: Mapping[int, BotUser],
    stop: asyncio.Event,
    *,
    every_s: float = CHECK_EVERY_S,
) -> None:
    """Until the scheduler exists: `send_due` every 5 minutes beside the poller (7.3)."""
    while not stop.is_set():
        try:
            await send_due(db_path, client, users)
        except Exception as exc:  # noqa: BLE001 (log by type only; next round retries)
            log.warning("cost line check failed: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=every_s)
        except TimeoutError:
            pass

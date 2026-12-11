"""The told-the-cook question and answer (issue B6; contract in tech-design 8.7).

At 20:00 IST Monday to Saturday the bot asks each user whose `BOT_USERS` entry has
`told_cook: true` "Did anyone tell the cook what to cook today?" with Yes and No buttons (prd 4.2,
decisions.md 7 Dec). The first answer counts: it is stored in `days.told_cook` with a
`told_cook_answered` event, and the other person's copy is edited to show it. A typed answer goes
through B3's proposals as the `told_cook` action, which is also the only way to change an answer.

No migration: `days.told_cook` holds the latest answer and the events hold the history (V1's
views read them). The question is sent at most once per date: a `runs` row of kind
`told_cook_question` started at or after that date's 20:00 IST marks it sent. Message ids of the
question copies are kept in memory only, so a restart loses them (known limit: the other copy is
then not edited, its buttons still work).

Telegram IDs never reach the database, events or logs; logs carry exception types only.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

from app import __version__, clock, db, events
from app.bot import actions
from app.bot.poller import BotUser
from app.bot.proposals import Fields, ProposalSpec, long_day
from app.bot.telegram import TelegramClient

log = logging.getLogger(__name__)

QUESTION_TIME = time(20, 0)  # IST, prd 4.2
ASK_UNTIL = time(22, 0)  # IST, start of prd 5.1 step 7's quiet hours [guess]
RUN_KIND = "told_cook_question"
CHECK_EVERY_S = 300

YES_LABEL = "Yes"
NO_LABEL = "No"
TOO_OLD = "That day is too far back to answer."
ALREADY_ANSWERED = (
    'That day already has an answer. To change it, tell me, like "the cook was told today".'
)
OTHER_CHAT = "(in the other chat)"

PREFIX = "t:"
_CALLBACK = re.compile(r"^t:(\d{4}-\d{2}-\d{2}):(yes|no)$")
_SUNDAY = 6

CallbackHandler = Callable[[BotUser, str | None], Awaitable[Any]]


def question_text(d: date) -> str:
    return f"Did anyone tell the cook what to cook today, {long_day(d)}?"


def answer_phrase(answer: str) -> str:
    return (
        "someone told the cook what to cook"
        if answer == "yes"
        else "nobody told the cook what to cook"
    )


def _label(answer: str) -> str:
    return YES_LABEL if answer == "yes" else NO_LABEL


def due(now: datetime) -> date | None:
    """The IST date whose question may be sent at `now`, else None (8.7)."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("needs a time with a UTC offset")
    local = now.astimezone(clock.IST)
    if local.weekday() == _SUNDAY:
        return None
    if not QUESTION_TIME <= local.time() < ASK_UNTIL:
        return None
    return local.date()


def _stamp(at: datetime) -> str:
    """The format `runs.started_at` is written in (F3), so text compares."""
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


def _event(conn: sqlite3.Connection, type_: str, payload: dict[str, Any], role: str) -> None:
    events.record(
        conn,
        {
            "event_id": str(uuid.uuid4()),
            "type": type_,
            "device_role": role,
            "app_version": __version__,
            "device_ts": clock.now().isoformat(timespec="milliseconds"),
            "payload": payload,
        },
    )


def stored_answer(conn: sqlite3.Connection, d: date) -> str | None:
    row = conn.execute(
        "SELECT told_cook FROM days WHERE household_id = 1 AND date = ?", (d.isoformat(),)
    ).fetchone()
    return None if row is None or row[0] is None else str(row[0])


def _skipped(conn: sqlite3.Connection, d: date) -> bool:
    row = conn.execute(
        "SELECT skipped_reason FROM days WHERE household_id = 1 AND date = ?", (d.isoformat(),)
    ).fetchone()
    return row is not None and row[0] is not None


def record_answer(
    conn: sqlite3.Connection, d: date, answer: str, previous: str | None, via: str
) -> None:
    """Store the answer and its `told_cook_answered` event; never commits."""
    conn.execute(
        "INSERT INTO days (household_id, date, told_cook) VALUES (1, ?, ?) "
        "ON CONFLICT (household_id, date) DO UPDATE SET told_cook = excluded.told_cook",
        (d.isoformat(), answer),
    )
    _event(
        conn,
        "told_cook_answered",
        {"date": d.isoformat(), "answer": answer, "previous_answer": previous, "via": via},
        "household",
    )


# ----------------------------------------------------------------------------- typed answer


def _check(conn: sqlite3.Connection, f: Fields) -> str | None:
    if stored_answer(conn, f["date"]) == f["answer"]:
        return f"{long_day(f['date'])} already says {answer_phrase(f['answer'])}."
    return None


def _render(conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
    day, phrase = long_day(f["date"]), answer_phrase(f["answer"])
    if stored_answer(conn, f["date"]) is None:
        return f"Record for {day}: {phrase}?", f"Recorded for {day}: {phrase}."
    return f"Change {day} to: {phrase}?", f"Changed {day} to: {phrase}."


def _apply(conn: sqlite3.Connection, f: Fields, role: str) -> None:
    previous = stored_answer(conn, f["date"])
    if previous == f["answer"]:
        return  # the same answer landed since proposing: nothing to change
    record_answer(conn, f["date"], f["answer"], previous, "typed")


SPEC = ProposalSpec("told_cook", "none", _check, _render, _apply)


# ----------------------------------------------------------------------------- question and taps


class ToldCook:
    def __init__(self, db_path: Path, client: TelegramClient, users: Mapping[int, BotUser]) -> None:
        self.db_path = Path(db_path)
        self.client = client
        self.users = dict(users)
        # date -> role -> message id of that role's copy of the question (memory only).
        self._copies: dict[date, dict[str, int]] = {}

    # ------------------------------------------------------------------ asking

    def _already_sent(self, conn: sqlite3.Connection, d: date) -> bool:
        start = datetime.combine(d, QUESTION_TIME, tzinfo=clock.IST)
        row = conn.execute(
            "SELECT 1 FROM runs WHERE kind = ? AND started_at >= ? LIMIT 1",
            (RUN_KIND, _stamp(start)),
        ).fetchone()
        return row is not None

    async def ask_due(self) -> int:
        """Send today's question if it is due and not sent yet; returns questions sent."""
        now = clock.now()
        d = due(now)
        if d is None:
            return 0
        targets = sorted((u for u in self.users.values() if u.told_cook), key=lambda u: u.role)
        if not targets:
            return 0
        conn = db.connect(self.db_path)
        try:
            if (
                _skipped(conn, d)
                or stored_answer(conn, d) is not None
                or self._already_sent(conn, d)
            ):
                return 0
        finally:
            conn.close()

        text = question_text(d)
        buttons = [(YES_LABEL, f"{PREFIX}{d.isoformat()}:yes"), (NO_LABEL, f"{PREFIX}{d}:no")]
        results: list[tuple[BotUser, bool]] = []
        for user in targets:
            try:
                message_id = await self.client.send_buttons(user.chat_id, text, buttons)
            except Exception as exc:  # noqa: BLE001 (any client failure: log type only)
                log.warning("told-cook question send failed: %s", type(exc).__name__)
                results.append((user, False))
            else:
                self._copies.setdefault(d, {})[user.role] = message_id
                results.append((user, True))
        # Copies older than the 8.2 window can't be answered any more: forget them.
        start = actions.window_start(d)
        for old in [k for k in self._copies if k < start]:
            del self._copies[old]
        sent = sum(ok for _, ok in results)
        if not sent:
            return 0  # nothing reached anyone: try again next check

        conn = db.connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                stamp = _stamp(now)
                cur = conn.execute(
                    "INSERT INTO runs (kind, started_at, ended_at, cap_usd, spent_usd, outcome) "
                    "VALUES (?, ?, ?, 0, 0, 'sent')",
                    (RUN_KIND, stamp, stamp),
                )
                if cur.lastrowid is None:
                    raise RuntimeError("runs insert returned no id")
                run_id = int(cur.lastrowid)
                for user, ok in results:
                    _event(
                        conn,
                        "bot_push",
                        {
                            "kind": "told_cook_question",
                            "job_run_id": run_id,
                            "delivered": ok,
                            "user_role": user.role,
                        },
                        "system",
                    )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        return sent

    # ------------------------------------------------------------------ taps

    async def on_callback(self, user: BotUser, data: str | None) -> bool:
        """Handle a `t:` button tap; returns False (doing nothing) for any other data."""
        if not (data or "").startswith(PREFIX):
            return False
        match = _CALLBACK.fullmatch(data or "")
        if match is None:
            return True
        try:
            d = date.fromisoformat(match.group(1))
        except ValueError:
            return True
        answer = match.group(2)
        today = clock.now_ist().date()
        if d.weekday() == _SUNDAY or d > today or d < actions.window_start(today):
            await self._send(user, TOO_OLD)
            return True

        conn = db.connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                current = stored_answer(conn, d)
                wrote = current is None
                if wrote:
                    record_answer(conn, d, answer, None, "button")
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        shown = answer if wrote else (current or answer)
        if not wrote and current != answer:
            await self._send(user, ALREADY_ANSWERED)
        copies = self._copies.get(d, {})
        mine = copies.get(user.role)
        if mine is not None:
            await self._edit(user, mine, f"Answered: {_label(shown)}.")
        if wrote:
            for other in self.users.values():
                if other.role == user.role or other.role not in copies:
                    continue
                await self._edit(
                    other, copies[other.role], f"Answered: {_label(shown)} {OTHER_CHAT}."
                )
        return True

    def route(self, fallback: CallbackHandler) -> Callable[[BotUser, str | None], Awaitable[None]]:
        """The poller's callback handler: `t:` taps here, anything else to `fallback`."""

        async def handle(user: BotUser, data: str | None) -> None:
            if not await self.on_callback(user, data):
                await fallback(user, data)

        return handle

    async def _send(self, user: BotUser, text: str) -> None:
        try:
            await self.client.send_message(user.chat_id, text)
        except Exception as exc:  # noqa: BLE001 (any client failure: log type only)
            log.warning("told-cook reply failed: %s", type(exc).__name__)

    async def _edit(self, user: BotUser, message_id: int, text: str) -> None:
        try:
            await self.client.edit_message(user.chat_id, message_id, text)
        except Exception as exc:  # noqa: BLE001 (any client failure: log type only)
            log.warning("told-cook edit failed: %s", type(exc).__name__)

    # ------------------------------------------------------------------ loop

    async def run_loop(self, stop: asyncio.Event, *, every_s: float = CHECK_EVERY_S) -> None:
        """Until the scheduler exists: `ask_due` every 5 minutes beside the poller (8.7)."""
        while not stop.is_set():
            try:
                await self.ask_due()
            except Exception as exc:  # noqa: BLE001 (log by type only; next round retries)
                log.warning("told-cook check failed: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=every_s)
            except TimeoutError:
                pass

"""plan_now through the bot (issue B9; contract in tech-design 8.9).

A `ProposalSpec` of kind `none`: the proposal names how many open meals P3's week plan would
plan (`week_plan.open_slots`), and Confirm writes nothing itself. Once the Confirm has committed,
`after` runs P3's `week_plan.plan_now` (the whole job, under the Sunday job's one-at-a-time
lock; it commits itself, so it never runs inside the Confirm transaction) in a worker thread and
sends the person who confirmed one line when it ends. Logs carry exception types only.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Mapping
from datetime import date
from pathlib import Path

from app import clock, jobs, week_plan
from app.bot.poller import BotUser, update_log
from app.bot.proposals import Fields, ProposalSpec, long_day
from app.bot.telegram import TelegramClient
from app.llm import LLM

log = logging.getLogger(__name__)

DONE = "Planning now. I'll tell you when it's ready."
BUSY = "A plan is already being made. It will be on the kitchen screen shortly."
FAILED = "Planning failed. The old plan stays; try again later."
NOTHING_PLANNED = "Nothing was left to plan."
FALLBACK_SUFFIX = " Some were filled by the simple planner."


def _today() -> date:
    return clock.now_ist().date()


class PlanNow:
    def __init__(
        self,
        db_path: Path,
        client: TelegramClient,
        users: Mapping[int, BotUser],
        *,
        llm: LLM | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.client = client
        self.users = dict(users)
        self.llm = llm
        self._tasks: set[asyncio.Task[None]] = set()
        self.spec = ProposalSpec(
            "plan_now",
            "none",
            self._check,
            self._render,
            self._apply,
            recheck=self._check,
            after=self._after,
        )

    # ------------------------------------------------------------------ the proposal

    def _check(self, conn: sqlite3.Connection, f: Fields) -> str | None:
        today = _today()
        if week_plan.open_slots(conn):
            return None
        return f"Nothing is left to plan for the week of {long_day(week_plan.target_week(today))}."

    def _render(self, conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
        today = _today()
        n = len(week_plan.open_slots(conn))
        monday = long_day(week_plan.target_week(today))
        meals = "meal" if n == 1 else "meals"
        return (
            f"Plan the {n} open {meals} for the week of {monday}? "
            "Meals already set, swapped or eaten stay as they are.",
            DONE,
        )

    def _apply(self, conn: sqlite3.Connection, f: Fields, role: str) -> None:
        """Nothing to write inside Confirm: the `bot_proposal` event is the framework's, and the
        plan itself is made by `after` once the Confirm has committed."""

    # ------------------------------------------------------------------ after Confirm

    async def _after(self, f: Fields, role: str) -> None:
        user = next((u for u in self.users.values() if u.role == role), None)
        if user is None:
            return
        task = asyncio.create_task(self._run(user, week_plan.target_week(_today())))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Wait for a running plan (tests, shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _run(self, user: BotUser, monday: date) -> None:
        try:
            outcome = await asyncio.to_thread(week_plan.plan_now, self.db_path, llm=self.llm)
        except jobs.JobBusy:
            text = BUSY
        except Exception as exc:  # noqa: BLE001 (the job failed: log the type only)
            update_log.warning("plan_now failed: %s", type(exc).__name__)
            text = FAILED
        else:
            n = len(outcome.planned)
            if n == 0:
                text = NOTHING_PLANNED
            else:
                meals = "meal" if n == 1 else "meals"
                week = getattr(outcome, "monday", None) or monday
                text = f"Planned {n} {meals} for the week of {long_day(week)}."
                if str(outcome.outcome).startswith("fallback:"):
                    text += FALLBACK_SUFFIX
        try:
            await self.client.send_message(user.chat_id, text)
        except Exception as exc:  # noqa: BLE001 (any client failure: log type only)
            log.warning("plan_now reply failed: %s", type(exc).__name__)

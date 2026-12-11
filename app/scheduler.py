"""The job scheduler and the single-runner lease (issue A4, tech-design 6.10 and 1).

A plain asyncio tick on `app.clock`, not APScheduler: it needs no new pin, and a test freezes
the clock and calls `tick()` instead of waiting. Every timed job runs through `jobs.run`, so the
per-kind lock, the `runs` rows and A1's `job_failed:<job>` alert stay as they are.

Each due time of a job is a slot, claimed by inserting its `job_slots` row before the job runs,
so a restart or a second pass in the same minute never runs it twice. Only an entry's latest
slot is looked at: run if still inside its catch-up window, else marked `missed` and logged.

The lease (`lease` table, one row named `runner`) makes sure one copy of the app runs the
scheduler and the bot poller: `run` waits for it before it ticks or calls `on_lease`.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import secrets
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Literal

from app import clock, jobs

log = logging.getLogger(__name__)

LEASE_NAME = "runner"
LEASE_TTL_S = 90  # a lease not renewed for this long is stale (6.10)
TICK_EVERY_S = 30.0
KEEP_DAYS = 35  # job_slots rows older than this are deleted

OK = "ok"
BUSY = "busy"
MISSED = "missed"
INTERRUPTED = "interrupted"

Kind = Literal["weekly", "daily", "every"]
RunJob = Callable[[str, Path], None]


@dataclass(frozen=True)
class Entry:
    """One timed job. `weekdays` uses Monday = 0. For `every`, slots fall every `every_min`
    minutes from IST midnight and the window is that slot only. Otherwise the slot is `at` on
    each listed weekday and the window ends `until_days` later at `until` (IST)."""

    job: str
    kind: Kind
    at: time = time(0, 0)
    weekdays: frozenset[int] = frozenset(range(7))
    every_min: int = 0
    until_days: int = 0
    until: time = time(0, 0)

    def latest_slot(self, now_ist: datetime) -> datetime:
        """The last due time at or before `now_ist`, in IST."""
        if self.kind == "every":
            midnight = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
            minutes = (now_ist - midnight) // timedelta(minutes=1)
            return midnight + timedelta(minutes=minutes - minutes % self.every_min)
        for back in range(8):
            day = now_ist.date() - timedelta(days=back)
            candidate = datetime.combine(day, self.at, tzinfo=clock.IST)
            if day.weekday() in self.weekdays and candidate <= now_ist:
                return candidate
        raise ValueError(f"no slot for {self.job} in the last week")  # an empty weekday set

    def window_end(self, slot_ist: datetime) -> datetime:
        """The end (exclusive) of the slot's catch-up window, in IST."""
        if self.kind == "every":
            return slot_ist + timedelta(minutes=self.every_min)
        day = slot_ist.date() + timedelta(days=self.until_days)
        return datetime.combine(day, self.until, tzinfo=clock.IST)


WEEKDAYS = frozenset(range(5))  # Monday to Friday

# Tech-design 6 and 6.10. The catch-up windows are guesses for his review (🆕 in 6.10).
SCHEDULE: tuple[Entry, ...] = (
    Entry(
        "week_plan",
        "weekly",
        at=time(21, 0),
        weekdays=frozenset({6}),
        until_days=1,
        until=time(7, 0),
    ),  # fmt: skip
    Entry("daily_check", "daily", at=time(20, 0), weekdays=WEEKDAYS, until=time(23, 0)),
    Entry("backup", "daily", at=time(3, 0), until_days=1, until=time(0, 0)),
    Entry("bill_auto_apply", "every", every_min=15),
    Entry("alerts", "every", every_min=15),
)


@dataclass(frozen=True)
class Slot:
    job: str
    at: datetime  # the due time, UTC
    attempts: int = 1


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="seconds")


def _connect(path: Path) -> sqlite3.Connection:
    """Open the existing database (never create it: a deleted database must stay missing so a
    restore at the next start still runs, 11.1 and 11.3). Transactions are explicit."""
    uri = f"{Path(path).resolve().as_uri()}?mode=rw"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _begin(path: Path) -> sqlite3.Connection:
    conn = _connect(path)
    conn.execute("BEGIN IMMEDIATE")
    return conn


# --- the lease -----------------------------------------------------------------------------


def take_lease(db_path: Path, holder: str) -> bool:
    """Take the runner lease if it is free, ours, or stale; else write nothing (6.10)."""
    now = clock.now()
    conn = _begin(Path(db_path))
    try:
        row = conn.execute(
            "SELECT holder, renewed_at FROM lease WHERE name = ?", (LEASE_NAME,)
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO lease (name, holder, taken_at, renewed_at) VALUES (?, ?, ?, ?)",
                (LEASE_NAME, holder, _stamp(now), _stamp(now)),
            )
        elif row[0] == holder:
            conn.execute(
                "UPDATE lease SET renewed_at = ? WHERE name = ?", (_stamp(now), LEASE_NAME)
            )
        elif datetime.fromisoformat(row[1]) < now - timedelta(seconds=LEASE_TTL_S):
            conn.execute(
                "UPDATE lease SET holder = ?, taken_at = ?, renewed_at = ? WHERE name = ?",
                (holder, _stamp(now), _stamp(now), LEASE_NAME),
            )
        else:
            conn.execute("ROLLBACK")
            return False
        conn.execute("COMMIT")
        return True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def renew_lease(db_path: Path, holder: str) -> bool:
    """Renew the lease; False when `holder` no longer holds it."""
    conn = _connect(Path(db_path))
    try:
        cur = conn.execute(
            "UPDATE lease SET renewed_at = ? WHERE name = ? AND holder = ?",
            (_stamp(clock.now()), LEASE_NAME, holder),
        )
        return cur.rowcount == 1
    finally:
        conn.close()


def release_lease(db_path: Path, holder: str) -> None:
    """Delete the lease row, only if `holder` holds it."""
    conn = _connect(Path(db_path))
    try:
        conn.execute("DELETE FROM lease WHERE name = ? AND holder = ?", (LEASE_NAME, holder))
    finally:
        conn.close()


# --- the scheduler -------------------------------------------------------------------------


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


class Scheduler:
    """Runs `SCHEDULE` through `run_job` (default `jobs.run`) on `db_path` (6.10).

    `paused` (tests only, set by `app.main` from `LADLE_SCHEDULER=off`): the loop still takes
    the lease and calls `on_lease`, but claims and runs no slot.
    """

    def __init__(
        self,
        db_path: Path,
        *,
        run_job: RunJob = jobs.run,
        schedule: tuple[Entry, ...] = SCHEDULE,
        paused: bool = False,
    ) -> None:
        self.db_path = Path(db_path)
        self.run_job = run_job
        self.schedule = schedule
        self.paused = paused
        self.holder = secrets.token_hex(8)

    def claim_due(self) -> list[Slot]:
        """Claim every slot to run now, mark missed ones, prune old rows; one transaction."""
        now = clock.now()
        now_ist = now.astimezone(clock.IST)
        claimed: list[Slot] = []
        conn = _begin(self.db_path)
        try:
            conn.execute(
                "DELETE FROM job_slots WHERE slot_at < ?",
                (_stamp(now - timedelta(days=KEEP_DAYS)),),
            )
            for entry in self.schedule:
                slot_ist = entry.latest_slot(now_ist)
                key = (entry.job, _stamp(slot_ist))
                inside = now_ist < entry.window_end(slot_ist)
                row = conn.execute(
                    "SELECT outcome, attempts FROM job_slots WHERE job = ? AND slot_at = ?", key
                ).fetchone()
                if row is None and inside:
                    conn.execute(
                        "INSERT INTO job_slots (job, slot_at, claimed_at) VALUES (?, ?, ?)",
                        (*key, _stamp(now)),
                    )
                    claimed.append(Slot(entry.job, slot_ist.astimezone(UTC)))
                elif row is None:
                    conn.execute(
                        "INSERT INTO job_slots (job, slot_at, claimed_at, ended_at, outcome)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (*key, _stamp(now), _stamp(now), MISSED),
                    )
                    log.warning("missed %s (slot %s)", entry.job, key[1])
                elif row[0] == INTERRUPTED and row[1] == 1 and inside:
                    conn.execute(
                        "UPDATE job_slots SET attempts = 2, outcome = NULL, ended_at = NULL,"
                        " claimed_at = ? WHERE job = ? AND slot_at = ?",
                        (_stamp(now), *key),
                    )
                    claimed.append(Slot(entry.job, slot_ist.astimezone(UTC), attempts=2))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return claimed

    def run_slot(self, slot: Slot) -> str:
        """Run one claimed slot's job and record its outcome; never raises for the job."""
        try:
            self.run_job(slot.job, self.db_path)
            outcome = OK
        except jobs.JobBusy:
            outcome = BUSY
            log.warning("job busy: %s", slot.job)
        except Exception as exc:  # noqa: BLE001 (log by type only; the text may hold data)
            outcome = f"error:{type(exc).__name__}"
            log.warning("job %s failed: %s", slot.job, type(exc).__name__)
        conn = _connect(self.db_path)
        try:
            conn.execute(
                "UPDATE job_slots SET ended_at = ?, outcome = ?"
                " WHERE job = ? AND slot_at = ? AND attempts = ?",
                (_stamp(clock.now()), outcome, slot.job, _stamp(slot.at), slot.attempts),
            )
        finally:
            conn.close()
        return outcome

    def tick(self) -> list[str]:
        """One pass at `clock.now()`: claim, then run each slot here, in schedule order."""
        ran: list[str] = []
        for slot in self.claim_due():
            self.run_slot(slot)
            ran.append(slot.job)
        return ran

    def mark_interrupted(self) -> None:
        """Rows left open by a process that is gone (we hold the lease) become interrupted."""
        conn = _connect(self.db_path)
        try:
            conn.execute(
                "UPDATE job_slots SET outcome = ?, ended_at = ? WHERE ended_at IS NULL",
                (INTERRUPTED, _stamp(clock.now())),
            )
        finally:
            conn.close()

    async def run(
        self,
        stop: asyncio.Event,
        *,
        every_s: float = TICK_EVERY_S,
        on_lease: Callable[[], Awaitable[None] | None] | None = None,
    ) -> None:
        """Wait for the lease, call `on_lease` once, then tick every `every_s` until `stop`.

        Each claimed slot runs in its own thread, so a slow job doesn't hold up the others; a
        job still running at `stop` is not waited for (the next start marks it interrupted).
        """
        waiting_logged = False
        while not stop.is_set():
            try:
                if await asyncio.to_thread(take_lease, self.db_path, self.holder):
                    break
            except Exception as exc:  # noqa: BLE001
                log.warning("scheduler: lease not taken: %s", type(exc).__name__)
            else:
                if not waiting_logged:
                    log.warning("scheduler: another copy holds the lease; waiting")
                    waiting_logged = True
            await _wait(stop, every_s)
        if stop.is_set():
            return
        running: set[asyncio.Future[str]] = set()
        try:
            try:
                await asyncio.to_thread(self.mark_interrupted)
            except Exception as exc:  # noqa: BLE001 (a pass later still runs; log type only)
                log.warning("scheduler: open slots not marked: %s", type(exc).__name__)
            if on_lease is not None:
                result = on_lease()
                if inspect.isawaitable(result):
                    await result
            while not stop.is_set():
                try:
                    held = await asyncio.to_thread(renew_lease, self.db_path, self.holder)
                except Exception as exc:  # noqa: BLE001
                    log.warning("scheduler: lease not renewed: %s", type(exc).__name__)
                    held = True  # a locked database is not a lost lease; try again next pass
                if not held:
                    log.error("scheduler: lease taken by another copy; no more jobs start")
                    await stop.wait()
                    break
                slots: list[Slot] = []
                if not self.paused:
                    try:
                        slots = await asyncio.to_thread(self.claim_due)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("scheduler: pass failed: %s", type(exc).__name__)
                for slot in slots:
                    task = asyncio.ensure_future(asyncio.to_thread(self.run_slot, slot))
                    running.add(task)
                    task.add_done_callback(running.discard)
                await _wait(stop, every_s)
        finally:
            try:
                await asyncio.to_thread(release_lease, self.db_path, self.holder)
            except Exception as exc:  # noqa: BLE001
                log.warning("scheduler: lease not released: %s", type(exc).__name__)

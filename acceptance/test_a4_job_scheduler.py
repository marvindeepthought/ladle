"""A4 Job scheduler and the single-runner lease (GitHub issue #113, specs/issues.md A4).

Not prd 12's A4 (restore dry run, acceptance/test_a4_backup_restore.py): issue A4 gives no
prd 12 ID, so its acceptance bullets are numbered in order and each test name carries its
part (as F5 did):

    A4.1 one scheduler   started by `app.main` whether or not the bot secrets are set; runs each
                         timed job of tech-design 6 through `jobs.run` at its IST time read
                         through `app.clock`: week_plan Sun 21:00, daily_check 20:00 Mon to
                         Fri, backup daily 03:00, bill_auto_apply and alerts every 15 min. A
                         `JobBusy` or job error is logged by type and never stops it.
    A4.2 once            on the fake clock, Sun 21:00 IST runs week_plan exactly once; 20:00 on
                         a Tuesday runs daily_check once; a restart in the same minute runs
                         neither again.
    A4.3 catch-up        a run missed while the app was down runs once at start inside its
                         window; outside it, it is skipped and logged (windows in 6.10).
    A4.4 lease           a lease row in SQLite taken at start; a second copy runs neither the
                         scheduler nor the poller.
    A4.5 bot loops       the loops beside the poller stay loops (6.10) and start only once the
                         lease is held (`on_lease`); tested with A4.4's app.main test. The
                         "until the scheduler exists" notes are spec text (already changed in
                         commit 4adcdce), checked by review, not here.
    A4.6 library         a plain asyncio tick on `app.clock`, no new pin: every test below
                         drives the scheduler by freezing `app.clock`; one also checks that no
                         APScheduler pin was added.
    A4.7 no new event    jobs already write `runs` rows; a scheduler pass writes no event.
                         (The 🆕 spec marks and CLAUDE.md are checked by review.)

Interface contract: tech-design 6.10 (commit 4adcdce), with 6.1 (clock, jobs) and 1 (lease):

    app/scheduler.py
        SCHEDULE                      tuple of Entry(job, ...): week_plan, daily_check,
                                      backup, bill_auto_apply, alerts, in that order
        Scheduler(db_path, *, run_job=jobs.run)
            tick() -> list[str]       one pass at clock.now(); names of the jobs run, in order
            claim_due() -> list[Slot] / run_slot(slot) -> str   tick's two halves
            async run(stop, *, every_s=30, on_lease=None)
        take_lease(db_path, holder) -> bool / renew_lease(db_path, holder) -> bool /
        release_lease(db_path, holder); LEASE_TTL_S = 90
    migrations/008_scheduler.sql      tables job_slots (job, slot_at UTC ISO, claimed_at,
                                      ended_at, outcome, attempts) and lease (name, holder,
                                      taken_at, renewed_at)

Catch-up windows (6.10): week_plan until Mon 07:00, daily_check until 23:00 the same day,
backup until 23:59 the same day, the 15-minute jobs that slot only. Times in tests stay a
minute clear of each window's end, since the contract does not say whether the end itself is
inside.

Dates: Sun 2026-12-13 (a Sunday, as in F5 and P3) to Sat 2026-12-19. Jobs are stand-ins (a
recording `run_job`, or stand-ins put in `jobs.JOBS` for the `jobs.run` test), so nothing
here plans, backs up or calls a model; no network, no Telegram (a fake client), no secrets.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import inspect
import json
import logging
import re
import socket
import sqlite3
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DB_ENV = "LADLE_DB_PATH"
IST = timezone(timedelta(hours=5, minutes=30))

ORDER = ("week_plan", "daily_check", "backup", "bill_auto_apply", "alerts")
QUARTER = ("bill_auto_apply", "alerts")

# Text a failing job's error could carry (a dish, a note); it must never reach the logs.
PRIVATE_MARKER = "a4-private-marker-quillpod"

BOT_USERS_RAW = json.dumps(
    [
        {"user_id": 7001, "chat_id": 7001, "role": "k", "admin": True, "told_cook": True},
        {"user_id": 7002, "chat_id": 7002, "role": "w", "admin": False, "told_cook": True},
    ]
)


def ist(day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    """A time in December 2026, IST."""
    return datetime(2026, 12, day, hour, minute, second, tzinfo=IST)


SUN_2100 = ist(13, 21, 0)


# --- helpers ---------------------------------------------------------------------------


def _purge_app_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def _import(name: str, why: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"A4: cannot import {name} ({why}, tech-design 6.10): {exc!r}")


def _parse_utc(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class Recorder:
    """A stand-in for `jobs.run(name, db_path)`: notes each call and what it saw."""

    def __init__(self, clock: ModuleType, raises: dict[str, BaseException] | None = None) -> None:
        self.clock = clock
        self.raises = raises or {}
        self.calls: list[tuple[str, Path, datetime, int]] = []
        self.lock = threading.Lock()

    def __call__(self, name: str, db_path: Any = None, *args: Any, **kwargs: Any) -> None:
        with self.lock:
            self.calls.append((name, Path(db_path), self.clock.now(), threading.get_ident()))
        if name in self.raises:
            raise self.raises[name]

    def names(self) -> list[str]:
        with self.lock:
            return [c[0] for c in self.calls]

    def count(self, name: str) -> int:
        return self.names().count(name)


class World:
    """A migrated temp database plus app.clock, app.jobs and app.scheduler loaded together."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("TELEGRAM_BOT_TOKEN", "BOT_USERS", "ANTHROPIC_API_KEY", "LADLE_RESTORE"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(DB_ENV, raising=False)
        _purge_app_modules(monkeypatch)
        self.monkeypatch = monkeypatch
        self.db_path = tmp_path / "ladle.db"
        db = _import("app.db", "F1's migration runner")
        db.migrate(self.db_path)
        self.clock = _import("app.clock", "F5's fake clock")
        self.jobs = _import("app.jobs", "F5's job registry")
        self.sched = _import("app.scheduler", "the scheduler module")
        if not hasattr(self.sched, "Scheduler"):
            pytest.fail("A4: app.scheduler has no Scheduler (tech-design 6.10)")

    def scheduler(self, run_job: Callable[..., Any] | None = None) -> Any:
        if run_job is None:
            return self.sched.Scheduler(self.db_path)
        return self.sched.Scheduler(self.db_path, run_job=run_job)

    def tick(self, scheduler: Any, at: datetime) -> list[str]:
        with self.clock.frozen(at):
            ran = scheduler.tick()
        assert isinstance(ran, list), "A4: tick() must return the list of job names it ran"
        return ran

    def rows(self, job: str | None = None) -> list[dict[str, Any]]:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            sql = "SELECT * FROM job_slots"
            args: tuple[Any, ...] = ()
            if job is not None:
                sql += " WHERE job = ?"
                args = (job,)
            return [dict(r) for r in conn.execute(sql + " ORDER BY slot_at, job", args)]

    def lease_rows(self) -> list[dict[str, Any]]:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM lease")]

    def event_count(self) -> int:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])


def _drive(make: Callable[[], Awaitable[Any]], *, timeout: float = 20.0) -> Any:
    """Run one async scenario on a fresh loop. The scenario itself releases any job it blocked
    before it returns, so shutting the default executor down never waits long."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(asyncio.wait_for(make(), timeout))
    finally:
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


async def _until(pred: Callable[[], bool], what: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            pytest.fail(f"A4: timed out waiting for {what}")
        await asyncio.sleep(0.02)


def _start_run(
    world: World, scheduler: Any, at: datetime, stop: asyncio.Event, on_lease: Any = None
) -> asyncio.Task[Any]:
    """Start Scheduler.run as a task whose context holds the frozen clock at `at`."""
    with world.clock.frozen(at):
        return asyncio.ensure_future(scheduler.run(stop, every_s=0.05, on_lease=on_lease))


async def _stop(task: asyncio.Task[Any], stop: asyncio.Event) -> None:
    stop.set()
    try:
        await asyncio.wait_for(task, 5.0)
    except TimeoutError:
        pytest.fail("A4: Scheduler.run did not return after stop was set (tech-design 6.10)")


def _counting(world: World, run_job: Callable[..., Any]) -> Any:
    """A Scheduler whose claim_due passes are counted (the loop calls claim_due, 6.10)."""

    class Counting(world.sched.Scheduler):  # type: ignore[misc,name-defined]
        passes = 0

        def claim_due(self) -> Any:
            type(self).passes += 1
            return super().claim_due()

    return Counting(world.db_path, run_job=run_job)


# --- A4.1 one scheduler runs every timed job at its IST time through jobs.run ----------


def test_A4_1_schedule_lists_the_five_timed_jobs_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    schedule = getattr(world.sched, "SCHEDULE", None)
    assert isinstance(schedule, tuple), "A4: SCHEDULE must be a tuple of Entry (6.10)"
    assert tuple(e.job for e in schedule) == ORDER
    world.jobs.load_all()
    missing = [name for name in ORDER if name not in world.jobs.JOBS]
    assert not missing, f"A4: scheduled jobs not in jobs.JOBS: {missing}"
    default = inspect.signature(world.sched.Scheduler).parameters["run_job"].default
    assert default is world.jobs.run, "A4: Scheduler's run_job must default to jobs.run (6.10)"


def test_A4_1_tick_runs_jobs_through_jobs_run_on_the_fake_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the default run_job, a pass at Sun 21:00 IST runs the due jobs' functions from
    jobs.JOBS, in SCHEDULE order, in the calling thread, at the frozen time, on the scheduler's
    database; the pass writes no event (A4.7) and needs no new pin (A4.6)."""
    world = World(tmp_path, monkeypatch)
    world.jobs.load_all()  # import the real job modules first, so the stand-ins stay put
    seen: list[tuple[str, Path, datetime, int]] = []
    for name in ORDER:

        def stand_in(db_path: Path, _name: str = name) -> None:
            seen.append((_name, Path(db_path), world.clock.now(), threading.get_ident()))

        world.monkeypatch.setitem(world.jobs.JOBS, name, stand_in)
    events_before = world.event_count()

    ran = world.tick(world.scheduler(), SUN_2100)

    # Sun 21:00: week_plan due; backup's 03:00 slot still in its window; both 15-min jobs.
    assert ran == ["week_plan", "backup", "bill_auto_apply", "alerts"]
    assert [s[0] for s in seen] == ran
    me = threading.get_ident()
    for name, db_path, now, thread in seen:
        assert db_path == world.db_path, f"A4: {name} ran on another database"
        assert now == SUN_2100.astimezone(UTC), f"A4: {name} did not see the frozen clock"
        assert thread == me, f"A4: tick must run {name} in the calling thread (6.10)"
    assert world.event_count() == events_before, "A4: the scheduler writes no event (A4.7)"
    assert all(r["outcome"] == "ok" for r in world.rows() if r["job"] in ran)

    pins = (REPO_ROOT / "pyproject.toml").read_text() + (
        REPO_ROOT / "requirements.lock"
    ).read_text()
    assert "apscheduler" not in pins.lower(), "A4: 6.10 chose a plain asyncio tick, no new pin"


# (job, due time, expected to run at it) after a pass one minute earlier.
DUE_CASES = [
    ("week_plan", ist(13, 21, 0), True),  # Sunday 21:00
    ("week_plan", ist(19, 21, 0), False),  # Saturday
    ("week_plan", ist(16, 21, 0), False),  # Wednesday
    ("daily_check", ist(14, 20, 0), True),  # Monday
    ("daily_check", ist(15, 20, 0), True),  # Tuesday
    ("daily_check", ist(18, 20, 0), True),  # Friday
    ("daily_check", ist(19, 20, 0), False),  # Saturday
    ("daily_check", ist(13, 20, 0), False),  # Sunday
    ("daily_check", ist(15, 19, 0), False),  # Tuesday, an hour early
    ("backup", ist(16, 3, 0), True),
    ("backup", ist(16, 4, 0), False),  # 03:00 already run at the pass before
    ("bill_auto_apply", ist(16, 10, 15), True),
    ("bill_auto_apply", ist(16, 10, 7), False),  # same slot as 10:06
    ("alerts", ist(16, 10, 30), True),
    ("alerts", ist(16, 10, 7), False),
]


@pytest.mark.parametrize(("job", "at", "runs"), DUE_CASES, ids=lambda v: str(v))
def test_A4_1_each_job_runs_at_its_ist_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, job: str, at: datetime, runs: bool
) -> None:
    world = World(tmp_path, monkeypatch)
    rec = Recorder(world.clock)
    s = world.scheduler(rec)
    world.tick(s, at - timedelta(minutes=1))
    before = rec.count(job)
    ran = world.tick(s, at)
    assert (job in ran) is runs, f"A4: {job} at {at.isoformat()}: ran {ran}"
    assert rec.count(job) - before == (1 if runs else 0)


def test_A4_1_busy_and_failing_jobs_are_logged_by_type_and_never_stop_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    world = World(tmp_path, monkeypatch)
    caplog.set_level(logging.DEBUG)
    world.jobs.load_all()
    calls: list[str] = []

    def ok(name: str) -> Callable[[Path], None]:
        return lambda db_path: calls.append(name)

    def failing(db_path: Path) -> None:
        calls.append("backup")
        raise ValueError(PRIVATE_MARKER)

    for name in ORDER:
        world.monkeypatch.setitem(world.jobs.JOBS, name, ok(name))
    world.monkeypatch.setitem(world.jobs.JOBS, "backup", failing)

    s = world.scheduler()  # the real jobs.run: its own per-kind lock gives JobBusy
    # Another thread holds the week_plan lock (a plan_now in the background, P3).
    holding, done = threading.Event(), threading.Event()

    def hold_week_plan() -> None:
        with world.jobs.hold("week_plan"):
            holding.set()
            done.wait(10)

    holder = threading.Thread(target=hold_week_plan, daemon=True)
    holder.start()
    assert holding.wait(5)
    try:
        ran = world.tick(s, SUN_2100)  # must not raise
    finally:
        done.set()
        holder.join(5)

    assert "week_plan" not in calls, "A4: a busy week_plan must not run"
    assert "bill_auto_apply" in calls and "alerts" in calls, "A4: later jobs still run"
    outcomes = {r["job"]: r["outcome"] for r in world.rows()}
    assert outcomes["week_plan"] == "busy"
    assert outcomes["backup"] == "error:ValueError"
    assert outcomes["bill_auto_apply"] == "ok" and outcomes["alerts"] == "ok"
    assert all(r["ended_at"] for r in world.rows()), "A4: ended_at is set after each run"
    assert "bill_auto_apply" in ran and "alerts" in ran
    assert "ValueError" in caplog.text, "A4: the error is logged by its type"
    assert "JobBusy" in caplog.text or "busy" in caplog.text.lower()
    assert PRIVATE_MARKER not in caplog.text, "A4: an error is logged by type only"

    # The scheduler keeps going: the next 15-minute slot runs, and nothing re-runs.
    calls.clear()
    ran = world.tick(s, SUN_2100 + timedelta(minutes=15))
    assert ran == ["bill_auto_apply", "alerts"]


# --- A4.1 / A4.4 / A4.5 app.main starts the scheduler; the bot waits for the lease -------


class FakeScheduler:
    """Stands in for app.scheduler.Scheduler inside app.main's lifespan."""

    grant_lease = False
    instances: list[FakeScheduler] = []

    def __init__(self, db_path: Any, *args: Any, **kwargs: Any) -> None:
        self.db_path = Path(db_path)
        self.run_calls = 0
        FakeScheduler.instances.append(self)

    async def run(self, stop: Any, *args: Any, on_lease: Any = None, **kwargs: Any) -> None:
        self.run_calls += 1
        if self.grant_lease and on_lease is not None:
            result = on_lease()
            if inspect.isawaitable(result):
                await result
        while not stop.is_set():
            await asyncio.sleep(0.02)


class FakeTelegramClient:
    """Answers every client call with nothing; it never reaches Telegram."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.under_chat: dict[int, str] = {}  # M5 (tech-design 11.8)

    def __getattr__(self, name: str) -> Any:
        async def noop(*args: Any, **kwargs: Any) -> Any:
            return [] if name == "get_updates" else None

        return noop


def _boot_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    bot_secrets: bool,
    grant_lease: bool,
    wait_s: float,
) -> tuple[list[FakeScheduler], list[int]]:
    for name in ("TELEGRAM_BOT_TOKEN", "BOT_USERS", "ANTHROPIC_API_KEY", "LADLE_RESTORE"):
        monkeypatch.delenv(name, raising=False)
    db_path = tmp_path / "ladle.db"
    monkeypatch.setenv(DB_ENV, str(db_path))
    if bot_secrets:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "a4-test-not-a-token")
        monkeypatch.setenv("BOT_USERS", BOT_USERS_RAW)
    _purge_app_modules(monkeypatch)
    sched = _import("app.scheduler", "the scheduler module")
    FakeScheduler.instances = []
    monkeypatch.setattr(FakeScheduler, "grant_lease", grant_lease)
    monkeypatch.setattr(sched, "Scheduler", FakeScheduler)

    poller_runs: list[int] = []
    telegram = _import("app.bot.telegram", "B1's client")
    poller_mod = _import("app.bot.poller", "B1's poller")
    monkeypatch.setattr(telegram, "PTBClient", FakeTelegramClient)

    async def fake_poller_run(self: Any, stop: Any, *args: Any, **kwargs: Any) -> None:
        poller_runs.append(1)
        while not stop.is_set():
            await asyncio.sleep(0.02)

    monkeypatch.setattr(poller_mod.Poller, "run", fake_poller_run)

    main = _import("app.main", "F1's app")
    from fastapi.testclient import TestClient

    with TestClient(main.app):
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            done = FakeScheduler.instances and FakeScheduler.instances[0].run_calls
            if done and (poller_runs or not (grant_lease and bot_secrets)):
                break
            time.sleep(0.02)
        if not (grant_lease and bot_secrets):
            time.sleep(0.5)  # give a wrongly started poller time to show
    return FakeScheduler.instances, poller_runs


@pytest.mark.parametrize("bot_secrets", [False, True], ids=["no_bot_secrets", "bot_secrets"])
def test_A4_1_app_main_starts_one_scheduler_with_or_without_bot_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bot_secrets: bool
) -> None:
    instances, _ = _boot_main(
        tmp_path, monkeypatch, bot_secrets=bot_secrets, grant_lease=False, wait_s=5.0
    )
    assert len(instances) == 1, "A4: app.main must start exactly one Scheduler"
    assert instances[0].db_path == tmp_path / "ladle.db"
    assert instances[0].run_calls == 1, "A4: the lifespan must start Scheduler.run once"


def test_A4_4_poller_waits_for_the_lease(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A copy that has not got the lease (on_lease never called) runs no poller (A4.4, A4.5)."""
    _, poller_runs = _boot_main(
        tmp_path, monkeypatch, bot_secrets=True, grant_lease=False, wait_s=5.0
    )
    assert poller_runs == [], "A4: the poller must start only inside on_lease (6.10)"


def test_A4_5_poller_starts_inside_on_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, poller_runs = _boot_main(
        tmp_path, monkeypatch, bot_secrets=True, grant_lease=True, wait_s=5.0
    )
    assert poller_runs == [1], "A4: once the lease is held, on_lease starts the poller once"


# --- A4.2 once per slot, also across a restart -----------------------------------------


def test_A4_2_sunday_2100_runs_week_plan_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    rec = Recorder(world.clock)
    s = world.scheduler(rec)
    assert "week_plan" not in world.tick(s, ist(13, 20, 59))
    assert "week_plan" in world.tick(s, SUN_2100)
    for at in (ist(13, 21, 0, 20), ist(13, 21, 0, 50), ist(13, 21, 14)):
        assert "week_plan" not in world.tick(s, at)
    restarted = world.scheduler(rec)  # a restart in the same minute
    assert "week_plan" not in world.tick(restarted, ist(13, 21, 0, 40))
    assert rec.count("week_plan") == 1
    assert rec.count("daily_check") == 0, "A4: no daily check on a Sunday"
    rows = world.rows("week_plan")
    sunday = [r for r in rows if _parse_utc(r["slot_at"]) == SUN_2100.astimezone(UTC)]
    assert len(sunday) == 1 and sunday[0]["outcome"] == "ok" and sunday[0]["attempts"] == 1


def test_A4_2_tuesday_2000_runs_daily_check_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    rec = Recorder(world.clock)
    s = world.scheduler(rec)
    world.tick(s, ist(15, 19, 59))
    assert "daily_check" in world.tick(s, ist(15, 20, 0))
    assert "daily_check" not in world.tick(s, ist(15, 20, 0, 30))
    restarted = world.scheduler(rec)
    assert "daily_check" not in world.tick(restarted, ist(15, 20, 0, 45))
    assert rec.count("daily_check") == 1
    assert rec.count("week_plan") == 0, "A4: Sunday's week plan is past its window on Tuesday"


def test_A4_2_a_claimed_slot_is_not_claimed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """claim_due inserts the slot's row before the job starts, so a second pass (another
    tick, or a restart) in the same minute finds it and does not run it again."""
    world = World(tmp_path, monkeypatch)
    rec = Recorder(world.clock)
    s = world.scheduler(rec)
    with world.clock.frozen(SUN_2100):
        slots = s.claim_due()
    assert len(slots) == 4, "A4: week_plan, backup and the two 15-minute jobs are due"
    assert rec.calls == [], "A4: claim_due claims, it does not run"
    open_rows = world.rows()
    assert {r["job"] for r in open_rows} >= {"week_plan", "backup", "bill_auto_apply", "alerts"}
    for r in open_rows:
        if r["job"] != "daily_check":
            assert r["ended_at"] is None and r["outcome"] is None and r["attempts"] == 1
            assert r["claimed_at"]
    with world.clock.frozen(SUN_2100 + timedelta(seconds=20)):
        assert world.scheduler(rec).claim_due() == []
        assert world.scheduler(rec).tick() == []
    with world.clock.frozen(SUN_2100 + timedelta(seconds=30)):
        outcomes = [s.run_slot(slot) for slot in slots]
    assert outcomes == ["ok"] * 4
    assert sorted(rec.names()) == sorted(["week_plan", "backup", "bill_auto_apply", "alerts"])


def test_A4_2_fifteen_minute_jobs_run_once_per_quarter_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    rec = Recorder(world.clock)
    s = world.scheduler(rec)
    times = [ist(16, 10, m) for m in (0, 1, 5, 14, 15, 16, 29, 30, 44, 45, 59)]
    for at in times:
        world.tick(s, at)
    world.tick(world.scheduler(rec), ist(16, 10, 59, 30))  # restart in the same slot
    for job in QUARTER:
        assert rec.count(job) == 4, f"A4: {job} at :00, :15, :30, :45 once each"
        slots = sorted(_parse_utc(r["slot_at"]) for r in world.rows(job))
        expected = [ist(16, 10, m).astimezone(UTC) for m in (0, 15, 30, 45)]
        assert slots == expected, f"A4: {job} slot_at must be each due time in UTC"


# --- A4.3 a missed run catches up once inside its window, else is skipped and logged ----

CATCH_UP = [
    # (job, last pass before the outage, start inside the window, start after it)
    ("week_plan", ist(13, 20, 50), ist(14, 6, 59), ist(14, 7, 1)),
    ("daily_check", ist(15, 19, 50), ist(15, 22, 59), ist(15, 23, 1)),
    ("backup", ist(16, 2, 50), ist(16, 23, 58), ist(17, 2, 30)),
]


@pytest.mark.parametrize(
    ("job", "down", "inside", "outside"), CATCH_UP, ids=[c[0] for c in CATCH_UP]
)
def test_A4_3_missed_run_catches_up_once_inside_its_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    job: str,
    down: datetime,
    inside: datetime,
    outside: datetime,
) -> None:
    world = World(tmp_path, monkeypatch)
    rec = Recorder(world.clock)
    world.tick(world.scheduler(rec), down)
    before = rec.count(job)
    started = world.scheduler(rec)  # the app comes back up
    assert job in world.tick(started, inside), f"A4: missed {job} must run at start"
    assert job not in world.tick(started, inside + timedelta(seconds=30))
    assert job not in world.tick(world.scheduler(rec), inside + timedelta(seconds=40))
    assert rec.count(job) - before == 1


@pytest.mark.parametrize(
    ("job", "down", "inside", "outside"), CATCH_UP, ids=[c[0] for c in CATCH_UP]
)
def test_A4_3_missed_run_outside_its_window_is_skipped_and_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    job: str,
    down: datetime,
    inside: datetime,
    outside: datetime,
) -> None:
    world = World(tmp_path, monkeypatch)
    caplog.set_level(logging.DEBUG)
    rec = Recorder(world.clock)
    world.tick(world.scheduler(rec), down)  # may itself mark an older slot missed

    def missed_rows() -> int:
        return sum(1 for r in world.rows(job) if r["outcome"] == "missed")

    before, rows_before = rec.count(job), missed_rows()
    logged_before = caplog.text.count(f"missed {job}")
    started = world.scheduler(rec)
    assert job not in world.tick(started, outside)
    assert rec.count(job) == before, f"A4: {job} past its window must not run"
    assert missed_rows() == rows_before + 1, f"A4: the skipped {job} slot is kept as missed"
    assert caplog.text.count(f"missed {job}") == logged_before + 1, f"A4: log 'missed {job}'"
    world.tick(started, outside + timedelta(seconds=30))
    world.tick(world.scheduler(rec), outside + timedelta(seconds=40))
    assert caplog.text.count(f"missed {job}") == logged_before + 1, "A4: logged once per slot"
    assert missed_rows() == rows_before + 1
    assert rec.count(job) == before


def test_A4_3_week_plan_on_a_fresh_start_after_its_window_is_missed_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first start on Tuesday: Sunday's week plan and Monday's daily check are long past."""
    world = World(tmp_path, monkeypatch)
    rec = Recorder(world.clock)
    ran = world.tick(world.scheduler(rec), ist(15, 12, 0))
    assert "week_plan" not in ran and "daily_check" not in ran
    assert {r["outcome"] for r in world.rows("week_plan")} == {"missed"}
    assert {r["outcome"] for r in world.rows("daily_check")} == {"missed"}


def test_A4_3_only_the_latest_quarter_hour_slot_runs_after_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    rec = Recorder(world.clock)
    world.tick(world.scheduler(rec), ist(16, 9, 50))  # ran the 09:45 slot
    rec.calls.clear()
    ran = world.tick(world.scheduler(rec), ist(16, 10, 50))  # down through 10:00 to 10:30
    assert [n for n in ran if n in QUARTER] == list(QUARTER)
    for job in QUARTER:
        assert rec.count(job) == 1, f"A4: only {job}'s latest slot runs"
        slots = {_parse_utc(r["slot_at"]) for r in world.rows(job)}
        assert ist(16, 10, 45).astimezone(UTC) in slots
        for minute in (0, 15, 30):
            assert ist(16, 10, minute).astimezone(UTC) not in slots, "A4: older slots untouched"


def test_A4_3_job_interrupted_by_a_restart_runs_once_more_in_its_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run open at shutdown is marked interrupted at the next start and, still inside its
    window, claimed again with attempts = 2 and run once."""
    world = World(tmp_path, monkeypatch)
    dead = world.scheduler(Recorder(world.clock))
    with world.clock.frozen(SUN_2100):
        assert dead.claim_due(), "A4: Sunday 21:00 has due slots"
    # The process died with the claimed rows open.
    rec = Recorder(world.clock)
    s = _counting(world, rec)

    async def scenario() -> None:
        stop = asyncio.Event()
        task = _start_run(world, s, SUN_2100 + timedelta(minutes=5), stop)
        await _until(lambda: rec.count("week_plan") >= 1, "the interrupted week plan to re-run")
        await _until(lambda: s.passes >= 3, "a few more scheduler passes")
        await _stop(task, stop)

    _drive(scenario)
    assert rec.count("week_plan") == 1
    row = next(r for r in world.rows("week_plan") if _parse_utc(r["slot_at"]) == SUN_2100)
    assert row["attempts"] == 2 and row["outcome"] == "ok" and row["ended_at"]


def test_A4_3_job_interrupted_twice_is_not_run_a_third_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    dead = world.scheduler(Recorder(world.clock))
    with world.clock.frozen(SUN_2100):
        dead.claim_due()

    started = threading.Event()
    release = threading.Event()

    def blocking(name: str, db_path: Any = None, *a: Any, **k: Any) -> None:
        if name == "week_plan":
            started.set()
            release.wait(15)

    second = world.scheduler(blocking)
    rec = Recorder(world.clock)
    third = _counting(world, rec)

    async def scenario() -> None:
        try:
            stop = asyncio.Event()
            task = _start_run(world, second, SUN_2100 + timedelta(minutes=5), stop)
            await _until(started.is_set, "the second attempt to start")
            await _stop(task, stop)  # shut down while the week plan is still running
            row = next(r for r in world.rows("week_plan") if _parse_utc(r["slot_at"]) == SUN_2100)
            assert row["attempts"] == 2 and row["ended_at"] is None
            stop = asyncio.Event()
            task = _start_run(world, third, SUN_2100 + timedelta(minutes=6), stop)
            await _until(lambda: third.passes >= 3, "the third start's passes")
            await _stop(task, stop)
        finally:
            release.set()

    _drive(scenario)
    assert rec.count("week_plan") == 0, "A4: only one re-run per slot (attempts = 2)"
    row = next(r for r in world.rows("week_plan") if _parse_utc(r["slot_at"]) == SUN_2100)
    assert row["attempts"] == 2


def test_A4_3_slot_rows_older_than_35_days_are_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    rec = Recorder(world.clock)
    world.tick(world.scheduler(rec), SUN_2100)
    assert world.rows("week_plan")
    later = SUN_2100 + timedelta(days=36)
    s = _counting(world, rec)

    async def scenario() -> None:
        stop = asyncio.Event()
        task = _start_run(world, s, later, stop)
        await _until(lambda: s.passes >= 2, "scheduler passes")
        await _stop(task, stop)

    _drive(scenario)
    cutoff = later.astimezone(UTC) - timedelta(days=35)
    old = [r for r in world.rows() if _parse_utc(r["slot_at"]) < cutoff]
    assert old == [], "A4: job_slots rows older than 35 days are deleted"


# --- A4.4 the single-runner lease ------------------------------------------------------


def test_A4_4_migration_008_adds_job_slots_and_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    assert (REPO_ROOT / "migrations" / "008_scheduler.sql").is_file()
    with contextlib.closing(sqlite3.connect(world.db_path)) as conn:
        cols = {
            table: {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for table in ("job_slots", "lease")
        }
        versions = {int(r[0]) for r in conn.execute("SELECT version FROM schema_migrations")}
    assert cols["job_slots"] >= {"job", "slot_at", "claimed_at", "ended_at", "outcome", "attempts"}
    assert cols["lease"] >= {"name", "holder", "taken_at", "renewed_at"}
    assert 8 in versions


def test_A4_4_take_renew_and_release_the_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    sched, db = world.sched, world.db_path
    assert sched.LEASE_TTL_S == 90
    with world.clock.frozen(SUN_2100):
        assert sched.take_lease(db, "copy-a") is True
        assert sched.take_lease(db, "copy-a") is True, "A4: the holder may take it again"
        held = world.lease_rows()
        assert sched.take_lease(db, "copy-b") is False
        assert world.lease_rows() == held, "A4: a refused take writes nothing"
        assert sched.renew_lease(db, "copy-b") is False
    with world.clock.frozen(SUN_2100 + timedelta(seconds=60)):
        assert sched.take_lease(db, "copy-b") is False, "A4: a lease renewed 60 s ago is live"
        assert sched.renew_lease(db, "copy-a") is True
    with world.clock.frozen(SUN_2100 + timedelta(seconds=140)):
        assert sched.take_lease(db, "copy-b") is False, "A4: renewal moved the 90 s window"
    with world.clock.frozen(SUN_2100 + timedelta(seconds=60 + 91)):
        assert sched.take_lease(db, "copy-b") is True, "A4: a stale lease can be taken"
        assert sched.renew_lease(db, "copy-a") is False, "A4: copy-a lost it"
        sched.release_lease(db, "copy-a")
        assert [r["holder"] for r in world.lease_rows()] == ["copy-b"]
        sched.release_lease(db, "copy-b")
        assert world.lease_rows() == []
        assert sched.take_lease(db, "copy-a") is True
    rows = world.lease_rows()
    assert len(rows) == 1 and rows[0]["name"] == "runner"


def test_A4_4_second_copy_runs_nothing_until_it_holds_the_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    other = "f00dfacecafe0042"  # another process's token
    with world.clock.frozen(SUN_2100):
        assert world.sched.take_lease(world.db_path, other) is True
    rec = Recorder(world.clock)
    s = _counting(world, rec)
    leased: list[int] = []

    async def scenario() -> None:
        stop = asyncio.Event()
        task = _start_run(
            world, s, SUN_2100 + timedelta(seconds=10), stop, lambda: leased.append(1)
        )
        await asyncio.sleep(0.6)  # many retry periods at every_s = 0.05
        assert leased == [], "A4: on_lease (the bot) must wait for the lease"
        assert rec.calls == [] and s.passes == 0, "A4: no job runs without the lease"
        assert world.rows() == [], "A4: no slot is claimed without the lease"
        assert [r["holder"] for r in world.lease_rows()] == [other]
        world.sched.release_lease(world.db_path, other)  # the other copy stops cleanly
        await _until(lambda: leased == [1], "on_lease once the lease is free")
        await _until(lambda: rec.count("week_plan") == 1, "jobs once the lease is held")
        await _stop(task, stop)

    _drive(scenario)
    assert leased == [1], "A4: on_lease is called once"


def test_A4_4_lost_lease_stops_ticking_and_is_not_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    rec = Recorder(world.clock)
    s = _counting(world, rec)
    thief = "0badc0de0badc0de"

    async def scenario() -> None:
        stop = asyncio.Event()
        task = _start_run(world, s, SUN_2100, stop)
        await _until(lambda: s.passes >= 2, "scheduler passes")
        with contextlib.closing(sqlite3.connect(world.db_path)) as conn:
            conn.execute("UPDATE lease SET holder = ?", (thief,))
            conn.commit()
        await asyncio.sleep(0.3)
        passes = s.passes
        await asyncio.sleep(0.5)
        assert s.passes == passes, "A4: after losing the lease the loop starts no more passes"
        await _stop(task, stop)

    _drive(scenario)
    assert [r["holder"] for r in world.lease_rows()] == [thief], "A4: never release another's"


def test_A4_4_clean_stop_releases_the_lease_and_holder_is_a_random_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    rec = Recorder(world.clock)
    s = _counting(world, rec)
    seen: list[list[dict[str, Any]]] = []

    async def scenario() -> None:
        stop = asyncio.Event()
        task = _start_run(world, s, SUN_2100, stop, lambda: seen.append(world.lease_rows()))
        await _until(lambda: s.passes >= 1, "a scheduler pass")
        await _stop(task, stop)

    _drive(scenario)
    assert seen and len(seen[0]) == 1, "A4: the lease is held when on_lease runs"
    holder = str(seen[0][0]["holder"])
    assert re.fullmatch(r"[0-9a-f]{16}", holder), "A4: holder is secrets.token_hex(8)"
    assert socket.gethostname() not in holder
    assert world.lease_rows() == [], "A4: a clean stop releases the lease at once"


def test_A4_3_interrupted_run_outside_its_window_is_not_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside its window the interrupted slot stays interrupted and is not run again."""
    world = World(tmp_path, monkeypatch)
    with world.clock.frozen(ist(15, 20, 0)):
        world.scheduler(Recorder(world.clock)).claim_due()  # daily_check claimed, then a crash
    rec = Recorder(world.clock)
    s = _counting(world, rec)

    async def scenario() -> None:
        stop = asyncio.Event()
        task = _start_run(world, s, ist(15, 23, 30), stop)
        await _until(lambda: s.passes >= 2, "scheduler passes")
        await _stop(task, stop)

    _drive(scenario)
    assert rec.count("daily_check") == 0
    row = next(r for r in world.rows("daily_check") if _parse_utc(r["slot_at"]) == ist(15, 20, 0))
    assert row["outcome"] == "interrupted" and row["attempts"] == 1

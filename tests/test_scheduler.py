"""Unit tests for app.scheduler and its start in app.main (A4, tech-design 6.10)."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import clock, db, main, scheduler

IST = clock.IST


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    return path


def entry(job: str) -> scheduler.Entry:
    return next(e for e in scheduler.SCHEDULE if e.job == job)


@pytest.mark.parametrize(
    ("job", "now", "slot", "end"),
    [
        ("week_plan", at(14, 6, 0), at(13, 21), at(14, 7)),  # Mon morning: Sunday's slot
        ("week_plan", at(13, 20, 59), at(6, 21), at(7, 7)),  # Sunday before 21:00: last week
        ("daily_check", at(19, 12), at(18, 20), at(18, 23)),  # Saturday: Friday's slot
        ("daily_check", at(14, 20), at(14, 20), at(14, 23)),
        ("backup", at(14, 2, 59), at(13, 3), at(14, 0)),
        ("alerts", at(14, 10, 44), at(14, 10, 30), at(14, 10, 45)),
    ],
)
def test_latest_slot_and_window(job: str, now: datetime, slot: datetime, end: datetime) -> None:
    e = entry(job)
    assert e.latest_slot(now) == slot
    assert e.window_end(slot) == end


def test_paused_scheduler_takes_the_lease_and_calls_on_lease_but_runs_nothing(
    db_path: Path,
) -> None:
    calls: list[str] = []
    leased: list[int] = []
    s = scheduler.Scheduler(db_path, run_job=lambda name, path: calls.append(name), paused=True)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(s.run(stop, every_s=0.01, on_lease=lambda: leased.append(1)))
        await asyncio.sleep(0.2)
        stop.set()
        await asyncio.wait_for(task, 5)

    with clock.frozen(at(13, 21)):
        asyncio.run(go())
    assert leased == [1]
    assert calls == []


def test_lease_calls_never_create_a_missing_database(tmp_path: Path) -> None:
    missing = tmp_path / "gone.db"
    with pytest.raises(Exception):  # noqa: B017 (sqlite's error type is enough)
        scheduler.take_lease(missing, "a" * 16)
    assert not missing.exists()


def test_claim_writes_utc_slot_times(db_path: Path) -> None:
    s = scheduler.Scheduler(db_path, run_job=lambda name, path: None)
    with clock.frozen(at(13, 21)):
        slots = s.claim_due()
    week = next(x for x in slots if x.job == "week_plan")
    assert week.at == at(13, 21).astimezone(UTC)
    assert week.at.tzinfo is UTC


def test_old_rows_are_pruned(db_path: Path) -> None:
    s = scheduler.Scheduler(db_path, run_job=lambda name, path: None)
    with clock.frozen(at(1, 3)):
        s.tick()
    with clock.frozen(at(1, 3) + timedelta(days=36)):
        s.tick()
    conn = db.connect(db_path)
    try:
        cutoff = (at(1, 3) + timedelta(days=1)).astimezone(UTC).isoformat()
        (old,) = conn.execute(
            "SELECT COUNT(*) FROM job_slots WHERE slot_at < ?", (cutoff,)
        ).fetchone()
    finally:
        conn.close()
    assert old == 0


@pytest.mark.parametrize(
    ("value", "fly", "paused"),
    [("off", "", True), ("off", "ladle-kitchen", False), ("", "", False), ("on", "", False)],
)
def test_scheduler_off_switch_is_ignored_on_fly(
    monkeypatch: pytest.MonkeyPatch, value: str, fly: str, paused: bool
) -> None:
    monkeypatch.setenv(main.SCHEDULER_ENV, value)
    if fly:
        monkeypatch.setenv("FLY_APP_NAME", fly)
    else:
        monkeypatch.delenv("FLY_APP_NAME", raising=False)
    assert main.scheduler_paused() is paused


def test_the_running_app_registers_every_scheduled_job(tmp_path: Path) -> None:
    """Starting the app registers every job SCHEDULE names (dry-run sitting: daily_check was
    missing, so its slot failed with UnknownJob). A fresh interpreter, so no other test's
    imports register the job first."""
    import subprocess
    import sys

    code = (
        "from fastapi.testclient import TestClient\n"
        "from app import jobs, main, scheduler\n"
        "with TestClient(main.app):\n"
        "    missing = {e.job for e in scheduler.SCHEDULE} - set(jobs.JOBS)\n"
        "print(sorted(missing))\n"
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "LADLE_DB_PATH": str(tmp_path / "ladle.db"),
        "LADLE_SCHEDULER": "off",
    }
    out = subprocess.run(  # noqa: S603 (this interpreter, fixed code)
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
    )
    assert out.stdout.strip().splitlines()[-1] == "[]"

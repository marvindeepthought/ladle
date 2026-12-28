"""Unit tests for A1's builder choices (tech-design 11.2).

acceptance/test_a5_alerts.py covers the contract; these cover what it leaves out: a busy job
raises no alert, a failed alert write never hides a job's error, the loop runs and stops, and
the app starts the loop only beside the poller.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app import alerts, clock, db, events, jobs
from app.bot import poller as bot_poller

IST = timezone(timedelta(hours=5, minutes=30))
USERS_RAW = json.dumps(
    [
        {"user_id": 101, "chat_id": 101, "role": "k", "admin": True, "told_cook": False},
        {"user_id": 102, "chat_id": 202, "role": "w", "admin": False, "told_cook": True},
    ]
)


class Fake:
    def __init__(self) -> None:
        self.sends: list[tuple[int, str]] = []

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        return []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.sends.append((chat_id, text))

    async def answer_callback(self, callback_id: str) -> None:
        return None


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    return path


def _open(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {r[0] for r in conn.execute("SELECT kind FROM alerts WHERE cleared_at IS NULL")}
    finally:
        conn.close()


def test_busy_job_raises_no_alert(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started, release = threading.Event(), threading.Event()

    def slow(path: Path) -> None:
        started.set()
        release.wait(5)

    monkeypatch.setitem(jobs.JOBS, "unit_slow", slow)
    worker = threading.Thread(target=jobs.run, args=("unit_slow", db_path))
    worker.start()
    assert started.wait(5)
    with pytest.raises(jobs.JobBusy):
        jobs.run("unit_slow", db_path)
    release.set()
    worker.join(5)
    assert _open(db_path) == set()


def test_failed_alert_write_keeps_the_jobs_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(path: Path) -> None:
        raise KeyError("x")

    monkeypatch.setitem(jobs.JOBS, "unit_boom", boom)
    # No such directory: the alert write fails, the job's own error still comes out.
    with pytest.raises(KeyError):
        jobs.run("unit_boom", tmp_path / "missing" / "ladle.db")


def test_ops_alert_goes_to_admin_only_and_job_alert_to_all() -> None:
    users = bot_poller.load_users(USERS_RAW)
    assert [u.role for u in alerts.recipients("job_failed:x", users)] == ["k", "w"]
    assert [u.role for u in alerts.recipients("no_plan", users)] == ["k", "w"]
    assert [u.role for u in alerts.recipients("cost_50", users)] == ["k"]
    assert [u.role for u in alerts.recipients("capture_gap:a", users)] == ["k"]


def test_messages_hold_no_exception_text(db_path: Path) -> None:
    with clock.frozen(datetime(2026, 12, 16, 11, 0, tzinfo=IST)):
        alerts.record_job_result(db_path, "unit", ValueError("secret-ish text"))
    conn = sqlite3.connect(db_path)
    (message,) = conn.execute("SELECT message FROM alerts").fetchone()
    conn.close()
    assert message == "Job failed: unit (ValueError)."


def test_run_loop_sends_and_stops(db_path: Path) -> None:
    users = bot_poller.load_users(USERS_RAW)
    client = Fake()
    with clock.frozen(datetime(2026, 12, 16, 11, 0, tzinfo=IST)):
        alerts.record_job_result(db_path, "unit", ValueError())

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(alerts.run_loop(db_path, client, users, stop, every_s=60))
        for _ in range(100):
            if client.sends:
                break
            await asyncio.sleep(0.02)
        stop.set()
        await asyncio.wait_for(task, 5)

    # A Sunday before 21:30: no plan alert is due, so only the job alert is sent.
    with clock.frozen(datetime(2026, 12, 13, 12, 0, tzinfo=IST)):
        asyncio.run(go())
    assert sorted(chat for chat, _ in client.sends) == [101, 202]


def test_cost_purpose_groups_cover_known_purposes() -> None:
    from app import llm

    grouped = {p for group in alerts.PURPOSE_GROUPS.values() for p in group}
    assert grouped == set(llm.PURPOSES)
    assert set(alerts.PURPOSE_GROUPS) == set(alerts.PURPOSE_MONTH_EST_USD)


def _plan_week(db_path: Path, skip: set[str] | None = None) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO dishes (id, name_en, name_ta, slots, main_items, side)"
        " VALUES (1, 'D', 'D', '[\"lunch\", \"dinner\"]', '[\"x\"]', 0)"
    )
    conn.execute(
        "INSERT INTO plans (version, created_at, job, inputs)"
        " VALUES (1, '2026-12-13T15:30:00+00:00', 'week_plan', '{}')"
    )
    for d in range(14, 20):
        day = f"2026-12-{d}"
        if skip and day in skip:
            continue
        for slot in ("lunch", "dinner"):
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version)"
                " VALUES (?, ?, 0, 1, 1)",
                (day, slot),
            )
    conn.commit()
    conn.close()


def _round(db_path: Path, at: datetime) -> list[tuple[int, str]]:
    users = bot_poller.load_users(USERS_RAW)
    client = Fake()
    with clock.frozen(at):
        alerts.check(db_path)
        asyncio.run(alerts.send_pending(db_path, client, users))
    return client.sends


def test_no_plan_today_running_out_clears_quietly(db_path: Path) -> None:
    _plan_week(db_path, skip={"2026-12-16"})
    _beat(db_path, datetime(2026, 12, 15, 20, 0, tzinfo=IST))  # else `kitchen_never` (M3)
    sent = _round(db_path, datetime(2026, 12, 16, 7, 5, tzinfo=IST))
    assert {text.split(":")[0] for _, text in sent} == {"Alert"}
    assert _round(db_path, datetime(2026, 12, 17, 0, 5, tzinfo=IST)) == []
    assert _open(db_path) == set()


def test_no_plan_with_saturday_still_unplanned_clears_quietly(db_path: Path) -> None:
    _plan_week(db_path, skip={"2026-12-19"})
    raised = _round(db_path, datetime(2026, 12, 13, 21, 30, tzinfo=IST))
    assert len(raised) == 2 and all(t.startswith("Alert: No plan:") for _, t in raised)
    # Saturday 00:05: tomorrow-to-Saturday is empty; Saturday is unplanned, so not "fixed".
    later = _round(db_path, datetime(2026, 12, 19, 0, 5, tzinfo=IST))
    assert all(not t.startswith("Cleared: No plan:") for _, t in later)
    assert "no_plan" not in _open(db_path)


def _beat(db_path: Path, at: datetime) -> None:
    conn = sqlite3.connect(db_path)
    try:
        with clock.frozen(at), conn:
            events.record(
                conn,
                {
                    "event_id": str(uuid.uuid4()),
                    "type": "heartbeat",
                    "device_role": "kitchen",
                    "app_version": "test",
                    "device_ts": at.isoformat(),
                    "device_id": "kitchen-test",
                    "payload": {"cache_age_s": 0, "online": True},
                },
            )
    finally:
        conn.close()


def _offline(db_path: Path, at: datetime) -> bool:
    conn = sqlite3.connect(db_path)
    try:
        return alerts.kitchen_offline(conn, at.astimezone(UTC))
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("beat", "at", "offline"),
    [
        ((10, 0), (12, 0), True),  # exactly 2 hours: offline (11.2 "none in the last 2 hours")
        ((10, 0, 1), (12, 0), False),  # one second short of 2 hours
        ((7, 0), (10, 0), True),  # window opens at 10:00 inclusive
        ((7, 0), (9, 59), False),
        ((7, 0), (21, 0), True),  # window closes at 21:00 inclusive
        ((7, 0), (21, 0, 1), False),
    ],
)
def test_kitchen_offline_boundaries(
    db_path: Path, beat: tuple[int, ...], at: tuple[int, ...], offline: bool
) -> None:
    _beat(db_path, datetime(2026, 12, 16, *beat, tzinfo=IST))
    assert _offline(db_path, datetime(2026, 12, 16, *at, tzinfo=IST)) is offline


def test_kitchen_offline_matches_the_alert(db_path: Path) -> None:
    """The alerts job raises kitchen_offline exactly when /healthz would answer 503."""
    _beat(db_path, datetime(2026, 12, 16, 8, 0, tzinfo=IST))
    for hour, minute in [(9, 0), (10, 30), (12, 0), (20, 59), (21, 30)]:
        at = datetime(2026, 12, 16, hour, minute, tzinfo=IST)
        conn = db.connect(db_path)
        try:
            conn.execute("DELETE FROM alerts")
            with clock.frozen(at):
                alerts.evaluate(conn)
        finally:
            conn.close()
        assert (alerts.KITCHEN_OFFLINE in _open(db_path)) is _offline(db_path, at), (hour, minute)

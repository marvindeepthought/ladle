"""Unit tests for P5's builder choices (tech-design 6.9, 11.2 push_budget).

acceptance/test_p5_fallback_messages.py covers the contract; these cover what it leaves out:
the weekly cost line counts toward the push budget (prd open item 12), the loop sends and
stops, a loop round that raises keeps looping, and the app starts the loop beside the poller.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app import __version__, alerts, db, events
from app import clock as app_clock
from app.bot import notify
from app.bot import poller as bot_poller

IST = timezone(timedelta(hours=5, minutes=30))
USERS = bot_poller.load_users(
    json.dumps(
        [
            {"user_id": 101, "chat_id": 101, "role": "k", "admin": True, "told_cook": False},
            {"user_id": 102, "chat_id": 202, "role": "w", "admin": False, "told_cook": True},
        ]
    )
)
MON = datetime(2026, 12, 14, 9, 0, tzinfo=IST)


class Fake:
    def __init__(self, fail: bool = False) -> None:
        self.sends: list[tuple[int, str]] = []
        self.fail = fail

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        return []

    async def send_message(self, chat_id: int, text: str) -> None:
        if self.fail:
            raise RuntimeError("down")
        self.sends.append((chat_id, text))

    async def answer_callback(self, callback_id: str) -> None:
        return None


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    return path


def _push(conn: sqlite3.Connection, kind: str, role: str) -> None:
    events.record(
        conn,
        {
            "event_id": str(uuid.uuid4()),
            "type": "bot_push",
            "device_role": "system",
            "app_version": __version__,
            "device_ts": app_clock.now().isoformat(),
            "payload": {"kind": kind, "job_run_id": None, "delivered": True, "user_role": role},
        },
    )


def _run(conn: sqlite3.Connection, kind: str, outcome: str, at: datetime) -> int:
    stamp = at.astimezone(UTC).isoformat(timespec="milliseconds")
    cur = conn.execute(
        "INSERT INTO runs (kind, started_at, ended_at, cap_usd, outcome) VALUES (?, ?, ?, 0, ?)",
        (kind, stamp, stamp, outcome),
    )
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _open(conn: sqlite3.Connection, kind: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM alerts WHERE kind = ? AND cleared_at IS NULL", (kind,)
    ).fetchone()
    return row is not None


def test_weekly_cost_line_counts_toward_the_budget(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        with app_clock.frozen(MON):
            for kind in ("fallback", "fallback", "fallback", "cost_weekly"):
                _push(conn, kind, "k")
            alerts.push_budget(conn)
            assert _open(conn, alerts.PUSH_BUDGET_KIND)
    finally:
        conn.close()


def test_told_cook_and_mirror_pushes_do_not_count(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        with app_clock.frozen(MON):
            for kind in ("fallback", "fallback", "told_cook_question", "mirror", "mirror"):
                _push(conn, kind, "w")
            alerts.push_budget(conn)
            assert not _open(conn, alerts.PUSH_BUDGET_KIND)
    finally:
        conn.close()


def test_loop_sends_then_stops(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        _run(conn, "week_plan", "fallback:no_bill", MON)
        conn.commit()
    finally:
        conn.close()
    fake = Fake()

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(notify.run_loop(db_path, fake, USERS, stop, every_s=0.01))
        for _ in range(200):
            if fake.sends:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, timeout=2)

    with app_clock.frozen(MON + timedelta(minutes=2)):
        asyncio.run(go())
    assert [chat for chat, _ in fake.sends] == [101, 202]


def test_loop_keeps_going_after_a_failed_round(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def boom(*_: Any) -> int:
        nonlocal calls
        calls += 1
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(notify, "send_due", boom)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(notify.run_loop(db_path, Fake(), USERS, stop, every_s=0.01))
        for _ in range(200):
            if calls >= 2:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(go())
    assert calls >= 2


def test_render_bill_auto_apply() -> None:
    text = notify.render("bill_auto_apply", [notify.Cause("invalid_bill")])
    assert text == (
        "Ladle bill: a bill that failed its check was used as read after 24 hours.\n"
        "Its lines are in spend and pantry as read; tell the bot to fix any."
    )


def test_app_starts_the_loop_beside_the_poller() -> None:
    source = (Path(__file__).parents[1] / "app" / "main.py").read_text()
    assert "bot_notify.run_loop(path, client, users, stop)" in source


def _plan(conn: sqlite3.Connection, run_id: int, job: str, at: datetime) -> None:
    conn.execute(
        "INSERT INTO plans (created_at, job, inputs) VALUES (?, ?, ?)",
        (at.astimezone(UTC).isoformat(), job, json.dumps({"slots": 1, "run_id": run_id})),
    )


def test_plan_now_run_is_never_sent_and_skipped_in_the_chain(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        sunday = MON - timedelta(hours=12)  # Sunday 21:00 IST
        sun = _run(conn, "week_plan", "fallback:no_bill", sunday)
        _plan(conn, sun, "week_plan", sunday)
        tue = MON + timedelta(days=1)
        now_run = _run(conn, "week_plan", "fallback:no_bill", tue)
        _plan(conn, now_run, "plan_now", tue)
        conn.commit()
    finally:
        conn.close()
    fake = Fake()
    with app_clock.frozen(sunday + timedelta(minutes=2)):
        asyncio.run(notify.send_due(db_path, fake, USERS))
    assert len(fake.sends) == 2  # the Sunday run, to both
    with app_clock.frozen(tue + timedelta(minutes=2)):
        asyncio.run(notify.send_due(db_path, fake, USERS))
    assert len(fake.sends) == 2, "plan_now answers in its own reply (6.9)"
    conn = db.connect(db_path)
    try:
        row = conn.execute(
            "SELECT sent_at FROM fallback_notices WHERE run_id = ?", (now_run,)
        ).fetchone()
        assert row is not None and row[0] is None
        # Next Sunday, still no bill: the previous run is last Sunday's, so it stays quiet.
        nxt = sunday + timedelta(days=7)
        nxt_run = _run(conn, "week_plan", "fallback:no_bill", nxt)
        _plan(conn, nxt_run, "week_plan", nxt)
        conn.commit()
    finally:
        conn.close()
    with app_clock.frozen(nxt + timedelta(minutes=2)):
        asyncio.run(notify.send_due(db_path, fake, USERS))
    assert len(fake.sends) == 2


def test_clean_plan_now_does_not_clear_the_sunday_cause(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        sunday = MON - timedelta(hours=12)
        sun = _run(conn, "week_plan", "fallback:no_bill", sunday)
        _plan(conn, sun, "week_plan", sunday)
        tue = MON + timedelta(days=1)
        clean = _run(conn, "week_plan", "ok", tue)
        _plan(conn, clean, "plan_now", tue)
        nxt = sunday + timedelta(days=7)
        nxt_run = _run(conn, "week_plan", "fallback:no_bill", nxt)
        _plan(conn, nxt_run, "week_plan", nxt)
        conn.execute(
            "INSERT INTO fallback_notices (run_id, reasons, sent_at) VALUES (?, '[]', 'x')",
            (sun,),
        )
        conn.commit()
    finally:
        conn.close()
    fake = Fake()
    with app_clock.frozen(nxt + timedelta(minutes=2)):
        asyncio.run(notify.send_due(db_path, fake, USERS))
    assert fake.sends == []


def test_run_that_stored_nothing_does_not_clear_the_sunday_cause(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        sunday = MON - timedelta(hours=12)
        sun = _run(conn, "week_plan", "fallback:no_bill", sunday)
        _plan(conn, sun, "week_plan", sunday)
        conn.execute(
            "INSERT INTO fallback_notices (run_id, reasons, sent_at) VALUES (?, '[]', 'x')",
            (sun,),
        )
        _run(conn, "week_plan", "ok", MON + timedelta(days=1))  # plan_now, nothing left
        nxt = sunday + timedelta(days=7)
        nxt_run = _run(conn, "week_plan", "fallback:no_bill", nxt)
        _plan(conn, nxt_run, "week_plan", nxt)
        conn.commit()
    finally:
        conn.close()
    fake = Fake()
    with app_clock.frozen(nxt + timedelta(minutes=2)):
        asyncio.run(notify.send_due(db_path, fake, USERS))
    assert fake.sends == []

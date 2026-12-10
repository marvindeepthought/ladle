"""V1 Analytics views (GitHub issue #24, specs/issues.md V1).

Criterion V1 (checks): each view in prd 8.3 has a fixture test: events in -> expected number
out (followed share, screen used, swap rate, bot understood, unprompted per person, proposal
outcomes, kitchen uptime, intake corrections, cost per day); the week-1 backfill script
stores told_cook_answered with device_role = system. Each test name carries V1 and the
measure.

Specs read: prd 8.1 to 8.4, tech-design 4, 5, 5.1 (the contract), 6.1 and 7.1.

Interface contract (tech-design 5.1, names only):

    migrations/005_analytics_views.sql   read-only SQL views, created on app startup:
        v_calendar (date, week_start, cook_day)
        v_counted_days (date, week_start, skipped, slots_skipped, counted)
        v_followed_days (date, week_start, counted, answer, followed)
        v_followed_share_weekly (week_start, counted_days, followed_days, share)
        v_screen_used (date, week_start, counted, plays, used)
        v_screen_used_weekly (week_start, counted_days, used_days, share)
        v_swap_rate (week_start, meals_planned, meals_swapped, rate)
        v_bot_understood (week_start, messages, understood, rate)
        v_unprompted_weekly (week_start, user_role, kind, pushes)
        v_unprompted_per_person_weekly (week_start, user_role, pushes)
        v_proposal_outcomes_weekly (week_start, outcome, n, share)
        v_kitchen_uptime (date, cook_day, windows, windows_up, share)
        v_intake_corrections_weekly (week_start, lines_extracted, lines_corrected, rate)
        v_cost_daily (date, calls, cost_usd)
        v_cost_monthly (month, calls, cost_usd)
    Time is IST (+05:30): device_ts for heartbeat and audio_play, server_ts for every other
    event, llm_calls.created_at for cost. Weeks start Monday; a meal or day belongs to the
    week of its `date` field. Latest = highest server_ts, ties to the one stored later. Rates
    are NULL when the denominator is 0.
    scripts/backfill_told_cook.py <file> with LADLE_DB_PATH; --check <file> needs no DB.
    File {"told_cook": [{"date", "answer"}]}; cook days only, not after today (IST), once
    each, no other fields. Writes told_cook_answered (via backfill, previous_answer the old
    value, device_role system) and days.told_cook only where the answer differs.

Events are written through F2's `app.events.record(conn, raw)` inside `app.clock.frozen(at)`
(tech-design 6.1), so each server_ts is a chosen time; kitchen events also carry a chosen
device_ts. Cost rows come from F3's `app.llm.LLM` with a fake client and a fixed `now`, so
`llm_calls.created_at` has exactly the format the app writes. Dates are in Nov 2026 (in the
past), so "today" never cuts a window. Every value is synthetic; no network, no model, no
Telegram.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from pytest import approx

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKFILL = REPO_ROOT / "scripts" / "backfill_told_cook.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "v1"
WEEK1_FILE = FIXTURES / "told_cook_week1.json"
DB_ENV = "LADLE_DB_PATH"

IST = timezone(timedelta(hours=5, minutes=30))

# Mon 16 Nov 2026 to Sun 22 Nov, then the week of Mon 23 Nov.
W1 = "2026-11-16"
W2 = "2026-11-23"

VIEWS = (
    "v_calendar",
    "v_counted_days",
    "v_followed_days",
    "v_followed_share_weekly",
    "v_screen_used",
    "v_screen_used_weekly",
    "v_swap_rate",
    "v_bot_understood",
    "v_unprompted_weekly",
    "v_unprompted_per_person_weekly",
    "v_proposal_outcomes_weekly",
    "v_kitchen_uptime",
    "v_intake_corrections_weekly",
    "v_cost_daily",
    "v_cost_monthly",
)


def ist(day: str, hh: int, mm: int = 0, ss: int = 0) -> datetime:
    d = date.fromisoformat(day)
    return datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=IST)


def nov(n: int) -> str:
    return f"2026-11-{n:02d}"


# --- helpers ---------------------------------------------------------------------------


def _purge_app_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def _import(name: str, why: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"V1: cannot import {name} ({why}): {exc!r}")


def _boot_app(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fully migrated database: F1's app applies every migration on startup."""
    with monkeypatch.context() as m:
        m.setenv(DB_ENV, str(db_path))
        _purge_app_modules(m)
        module = _import("app.main", "F1's app, whose startup runs the migrations")
        from fastapi.testclient import TestClient

        with TestClient(module.app):
            pass


class Store:
    """A migrated temp DB plus F2's record() under F5's frozen clock."""

    def __init__(self, db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.db_path = db_path
        _boot_app(db_path, monkeypatch)
        _purge_app_modules(monkeypatch)
        self.clock = _import("app.clock", "the fake clock, tech-design 6.1")
        self.events = _import("app.events", "the event store, F2")
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self._message_id = 0

    def close(self) -> None:
        self.conn.close()

    @staticmethod
    def raw(etype: str, payload: dict[str, Any], device_ts: datetime, role: str) -> dict[str, Any]:
        return {
            "event_id": str(uuid.uuid4()),
            "type": etype,
            "device_role": role,
            "app_version": "0.0.0-test",
            "device_ts": device_ts.isoformat(),
            "payload": payload,
        }

    def add(
        self,
        etype: str,
        payload: dict[str, Any],
        at: datetime,
        *,
        role: str = "household",
        device_ts: datetime | None = None,
    ) -> None:
        """Record one event with server_ts = `at` (and device_ts = `at` unless given)."""
        self.add_same_time(at, [(etype, payload, role, device_ts)])

    def add_same_time(
        self, at: datetime, items: list[tuple[str, dict[str, Any], str, datetime | None]]
    ) -> None:
        """Record several events with one server_ts, in list order (later = stored later)."""
        with self.clock.frozen(at), self.conn:
            for etype, payload, role, device_ts in items:
                raw = self.raw(etype, payload, device_ts or at, role)
                assert self.events.record(self.conn, raw) is True, f"V1: {etype} not stored"

    # Event builders, fields from prd 8.1 and tech-design 5 ---------------------------

    def told(self, day: str, answer: str, at: datetime) -> None:
        self.add(
            "told_cook_answered",
            {"date": day, "answer": answer, "previous_answer": None, "via": "button"},
            at,
        )

    def skip_day(self, day: str, reason: str, at: datetime) -> None:
        self.add("day_skipped", {"date": day, "reason": reason}, at)

    def status(self, day: str, slot: str, status: str, at: datetime) -> None:
        self.add(
            "meal_status_set",
            {
                "date": day,
                "slot": slot,
                "status": status,
                "changed_by": "k",
                "previous_status": "planned",
                "via": "bot",
            },
            at,
        )

    def heartbeat(self, device_ts: datetime, at: datetime, *, online: bool = True) -> None:
        self.add(
            "heartbeat",
            {"cache_age_s": 30, "online": online},
            at,
            role="kitchen",
            device_ts=device_ts,
        )

    def audio(self, device_ts: datetime, at: datetime) -> None:
        self.add(
            "audio_play", {"dish_id": 3, "slot": "lunch"}, at, role="kitchen", device_ts=device_ts
        )

    def plan(self, slots: list[tuple[str, str]], at: datetime, version: int) -> None:
        self.add(
            "plan_generated",
            {
                "job": "week_plan",
                "plan_version": version,
                "slots": [
                    {
                        "date": d,
                        "slot": s,
                        "candidates": [{"dish_id": 1, "score": 0.9}],
                        "chosen": [1],
                        "reason": "fits the week",
                        "rule_failures": [],
                        "retries": 0,
                        "relaxations": [],
                        "filled_by_code": False,
                    }
                    for d, s in slots
                ],
            },
            at,
            role="system",
        )

    def swap(self, day: str, slot: str, at: datetime) -> None:
        self.add(
            "meal_swapped",
            {
                "date": day,
                "slot": slot,
                "from_dish": 1,
                "to_dish": 2,
                "offered_rank": 1,
                "via": "bot",
            },
            at,
        )

    def bot_message(
        self,
        user_role: str,
        at: datetime,
        *,
        clarify_turn: int = 0,
        rules_refused: bool | None = None,
    ) -> None:
        self._message_id += 1
        payload: dict[str, Any] = {
            "message_id": self._message_id,
            "user_role": user_role,
            "action": "swap_meal",
            "fields_ok": True,
            "model_ok": True,
            "clarify_turn": clarify_turn,
            "cost_usd": 0.01,
        }
        if rules_refused is not None:
            payload["rules_refused"] = rules_refused
        self.add("bot_message", payload, at)

    @staticmethod
    def proposal_payload(pid: str, outcome: str) -> dict[str, Any]:
        return {
            "proposal_id": f"v1proposal{pid}synthetic",
            "action": "swap_meal",
            "row_version": 1,
            "outcome": outcome,
        }

    def proposal(self, pid: str, outcome: str, at: datetime) -> None:
        self.add("bot_proposal", self.proposal_payload(pid, outcome), at)

    def push(
        self, kind: str, at: datetime, *, user_role: str | None, delivered: bool = True
    ) -> None:
        payload: dict[str, Any] = {"kind": kind, "job_run_id": 1, "delivered": delivered}
        if user_role is not None:
            payload["user_role"] = user_role
        try:
            self.add("bot_push", payload, at, role="system")
        except self.events.EventError as exc:
            pytest.fail(
                "V1: bot_push must carry an optional user_role (k or w), one event per "
                f"recipient (prd 8.1, tech-design 5.1): {exc!r}"
            )

    def extracted(self, purchase_id: int, lines: int, at: datetime, *, dupe: bool = False) -> None:
        self.add(
            "intake_extracted",
            {
                "purchase_id": purchase_id,
                "source": "photo",
                "lines": lines,
                "total_ok": True,
                "dupe": dupe,
            },
            at,
            role="system",
        )

    def corrected(self, purchase_id: int, line_id: int, fld: str, at: datetime) -> None:
        self.add(
            "line_corrected",
            {"purchase_id": purchase_id, "line_id": line_id, "field": fld, "old": "1", "new": "2"},
            at,
        )

    # Reading the views ----------------------------------------------------------------

    def view(self, name: str) -> list[dict[str, Any]]:
        return read_view(self.conn, name)


def read_view(conn: sqlite3.Connection, name: str) -> list[dict[str, Any]]:
    assert name in VIEWS
    found = conn.execute(
        "SELECT type FROM sqlite_master WHERE name = ?",
        (name,),
    ).fetchone()
    assert found is not None, (
        f"V1: the migrations did not create the view `{name}` (tech-design 5.1, "
        "migrations/005_analytics_views.sql)"
    )
    assert found[0] == "view", f"V1: `{name}` is a {found[0]}, expected a read-only view"
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute(f"SELECT * FROM {name}")]  # noqa: S608


def by(rows: list[dict[str, Any]], key: str) -> dict[Any, dict[str, Any]]:
    out: dict[Any, dict[str, Any]] = {}
    for r in rows:
        assert r[key] not in out, f"V1: two rows for {key} = {r[key]!r}"
        out[r[key]] = r
    return out


def pick(row: dict[str, Any], *cols: str) -> tuple[Any, ...]:
    missing = [c for c in cols if c not in row]
    assert not missing, f"V1: view row lacks columns {missing} (tech-design 5.1): {sorted(row)}"
    return tuple(row[c] for c in cols)


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    s = Store(tmp_path / "ladle.db", monkeypatch)
    try:
        yield s
    finally:
        s.close()


def test_v1_all_views_exist(store: Store) -> None:
    for name in VIEWS:
        store.view(name)


# --- calendar, counted days, followed share --------------------------------------------


def test_v1_calendar_has_no_rows_without_events(store: Store) -> None:
    assert store.view("v_calendar") == []
    assert store.view("v_followed_days") == []
    assert store.view("v_followed_share_weekly") == []


def _followed_fixture(s: Store) -> None:
    s.told(nov(16), "no", ist(nov(16), 20, 30))
    # Tue: yes, then no later -> latest no.
    s.told(nov(17), "yes", ist(nov(17), 20, 30))
    s.told(nov(17), "no", ist(nov(17), 21, 0))
    # Wed: no, then yes later -> latest yes, not followed.
    s.told(nov(18), "no", ist(nov(18), 20, 30))
    s.told(nov(18), "yes", ist(nov(18), 21, 0))
    # Thu 19: no answer at all -> counted, not followed.
    # Fri: skipped (guests) -> not counted even though answered no.
    s.skip_day(nov(20), "guests", ist(nov(20), 8, 0))
    s.told(nov(20), "no", ist(nov(20), 20, 30))
    # Sat: skipped, then unskipped -> counted; answered no -> followed.
    s.skip_day(nov(21), "guests", ist(nov(21), 7, 0))
    s.skip_day(nov(21), "unskip", ist(nov(21), 9, 0))
    s.told(nov(21), "no", ist(nov(21), 20, 30))
    # Sun 22: not a cook day, even when answered.
    s.told(nov(22), "no", ist(nov(22), 20, 30))
    # Mon 23: both slots skipped -> not counted.
    s.status(nov(23), "lunch", "skipped", ist(nov(23), 9, 0))
    s.status(nov(23), "dinner", "skipped", ist(nov(23), 9, 5))
    s.told(nov(23), "no", ist(nov(23), 20, 30))
    # Tue 24: one slot skipped -> still counted; followed.
    s.status(nov(24), "lunch", "skipped", ist(nov(24), 9, 0))
    s.told(nov(24), "no", ist(nov(24), 20, 30))
    # Wed 25: lunch skipped then set back to planned, dinner skipped -> 1 slot skipped;
    # unanswered -> counted, not followed.
    s.status(nov(25), "lunch", "skipped", ist(nov(25), 9, 0))
    s.status(nov(25), "lunch", "planned", ist(nov(25), 10, 0))
    s.status(nov(25), "dinner", "skipped", ist(nov(25), 10, 0))
    # Thu 26: yes and no at the same server_ts -> the one stored later (no) wins.
    tie_at = ist(nov(26), 20, 30)
    s.add_same_time(
        tie_at,
        [
            (
                "told_cook_answered",
                {"date": nov(26), "answer": a, "previous_answer": None, "via": "button"},
                "household",
                None,
            )
            for a in ("yes", "no")
        ],
    )
    # A skip for a future date, recorded on Thu 26: the calendar stops at the newest
    # server_ts (Thu 26 21:00 IST), so 27 Nov to 2 Dec get no rows.
    s.skip_day("2026-12-02", "travel", ist(nov(26), 21, 0))


def test_v1_calendar(store: Store) -> None:
    _followed_fixture(store)
    cal = by(store.view("v_calendar"), "date")
    assert sorted(cal) == [nov(d) for d in range(16, 27)], (
        "V1: the calendar must run from the earliest date to the newest server_ts's IST date"
    )
    for d in range(16, 27):
        row = cal[nov(d)]
        expected_week = W1 if d <= 22 else W2
        expected_cook = 0 if d == 22 else 1
        assert pick(row, "week_start", "cook_day") == (expected_week, expected_cook), nov(d)


def test_v1_followed_share(store: Store) -> None:
    _followed_fixture(store)

    counted = by(store.view("v_counted_days"), "date")
    assert nov(22) not in counted, "V1: Sunday is not a cook day"
    expected_counted = {
        16: (0, 0, 1),
        17: (0, 0, 1),
        18: (0, 0, 1),
        19: (0, 0, 1),
        20: (1, 0, 0),
        21: (0, 0, 1),
        23: (0, 2, 0),
        24: (0, 1, 1),
        25: (0, 1, 1),
        26: (0, 0, 1),
    }
    assert sorted(counted) == [nov(d) for d in expected_counted]
    for d, want in expected_counted.items():
        got = pick(counted[nov(d)], "skipped", "slots_skipped", "counted")
        assert got == want, f"V1: v_counted_days {nov(d)}: {got}, expected {want}"

    followed = by(store.view("v_followed_days"), "date")
    expected_followed = {
        16: (1, "no", 1),
        17: (1, "no", 1),
        18: (1, "yes", 0),
        19: (1, None, 0),  # unanswered counted day: not followed
        20: (0, "no", 0),  # skipped day: not counted
        21: (1, "no", 1),  # unskipped
        23: (0, "no", 0),  # both slots skipped
        24: (1, "no", 1),
        25: (1, None, 0),
        26: (1, "no", 1),  # tie at the same server_ts: stored later wins
    }
    assert sorted(followed) == [nov(d) for d in expected_followed]
    for d, want in expected_followed.items():
        got = pick(followed[nov(d)], "counted", "answer", "followed")
        assert got == want, f"V1: v_followed_days {nov(d)}: {got}, expected {want}"
        assert followed[nov(d)]["week_start"] == (W1 if d <= 22 else W2)

    weekly = by(store.view("v_followed_share_weekly"), "week_start")
    assert sorted(weekly) == [W1, W2]
    assert pick(weekly[W1], "counted_days", "followed_days") == (5, 3)
    assert weekly[W1]["share"] == approx(3 / 5)
    assert pick(weekly[W2], "counted_days", "followed_days") == (3, 2)
    assert weekly[W2]["share"] == approx(2 / 3)


def test_v1_followed_share_null_when_nothing_counted(store: Store) -> None:
    store.skip_day(nov(16), "guests", ist(nov(16), 8, 0))
    weekly = by(store.view("v_followed_share_weekly"), "week_start")
    assert sorted(weekly) == [W1]
    assert pick(weekly[W1], "counted_days", "followed_days", "share") == (0, 0, None), (
        "V1: a week with no counted day must show share NULL, not 0"
    )


# --- screen used ------------------------------------------------------------------------


def test_v1_screen_used(store: Store) -> None:
    s = store
    sent = 21, 30  # the kitchen sends its batch at night: server_ts is outside every window

    def at(d: int) -> datetime:
        return ist(nov(d), *sent)

    # Mon: every play just outside a window.
    for hh, mm, ss in ((8, 59, 59), (11, 0, 0), (16, 59, 59), (19, 0, 0)):
        s.audio(ist(nov(16), hh, mm, ss), at(16))
    # Tue: both edges of the morning window.
    s.audio(ist(nov(17), 9, 0, 0), at(17))
    s.audio(ist(nov(17), 10, 59, 59), at(17))
    # Wed: device_ts given in UTC; 11:30Z = 17:00 IST, 13:29:59Z = 18:59:59 IST (in),
    # 03:29:59Z = 08:59:59 IST (out).
    s.audio(datetime(2026, 11, 18, 11, 30, tzinfo=UTC), at(18))
    s.audio(datetime(2026, 11, 18, 13, 29, 59, tzinfo=UTC), at(18))
    s.audio(datetime(2026, 11, 18, 3, 29, 59, tzinfo=UTC), at(18))
    # Thu: skipped day with a play -> not counted, not used.
    s.skip_day(nov(19), "guests", ist(nov(19), 8, 0))
    s.audio(ist(nov(19), 9, 30), at(19))
    # Fri: played offline at 10:00, sent Sat morning -> counts for Fri by device_ts.
    s.audio(ist(nov(20), 10, 0), ist(nov(21), 8, 0))
    # Sat: no plays; a heartbeat keeps the calendar running to Sat.
    s.heartbeat(ist(nov(21), 21, 29), at(21))

    rows = by(store.view("v_screen_used"), "date")
    expected = {
        16: (1, 0, 0),
        17: (1, 2, 1),
        18: (1, 2, 1),
        19: (0, 1, 0),
        20: (1, 1, 1),
        21: (1, 0, 0),
    }
    assert sorted(rows) == [nov(d) for d in expected]
    for d, want in expected.items():
        got = pick(rows[nov(d)], "counted", "plays", "used")
        assert got == want, f"V1: v_screen_used {nov(d)}: {got}, expected {want}"
        assert rows[nov(d)]["week_start"] == W1

    weekly = by(store.view("v_screen_used_weekly"), "week_start")
    assert sorted(weekly) == [W1]
    assert pick(weekly[W1], "counted_days", "used_days") == (5, 3)
    assert weekly[W1]["share"] == approx(3 / 5)


# --- swap rate --------------------------------------------------------------------------


def test_v1_swap_rate(store: Store) -> None:
    s = store
    week1 = [(nov(d), slot) for d in range(16, 22) for slot in ("lunch", "dinner")]
    s.plan(week1, ist(nov(15), 21, 0), version=1)
    # The daily check replans Wed lunch (same meal again) and names a Sunday slot.
    s.plan([(nov(18), "lunch"), (nov(22), "lunch")], ist(nov(17), 20, 0), version=2)
    s.swap(nov(16), "lunch", ist(nov(16), 12, 0))
    s.swap(nov(17), "dinner", ist(nov(17), 18, 0))
    s.swap(nov(17), "dinner", ist(nov(17), 18, 30))  # swapped twice: one swapped meal
    s.swap(nov(19), "lunch", ist(nov(18), 21, 0))
    # Next week's plan is made on Sunday; its meals belong to the week of their date.
    s.plan([(nov(23), "lunch"), (nov(23), "dinner")], ist(nov(22), 21, 0), version=3)
    s.swap(nov(23), "lunch", ist(nov(22), 21, 30))
    s.heartbeat(ist(nov(23), 12, 0), ist(nov(23), 12, 0))

    weekly = by(store.view("v_swap_rate"), "week_start")
    assert W1 in weekly and W2 in weekly, f"V1: v_swap_rate weeks {sorted(weekly)}"
    assert pick(weekly[W1], "meals_planned", "meals_swapped") == (12, 3)
    assert weekly[W1]["rate"] == approx(0.25)
    assert pick(weekly[W2], "meals_planned", "meals_swapped") == (2, 1)
    assert weekly[W2]["rate"] == approx(0.5)


# --- bot understood ---------------------------------------------------------------------


def test_v1_bot_understood(store: Store) -> None:
    s = store
    t = ist(nov(16), 10, 0)

    def sec(n: int) -> datetime:
        return t + timedelta(seconds=n)

    s.bot_message("k", sec(0))  # rephrased 60 s later, nothing confirmed: not understood
    s.bot_message("k", sec(60))  # next k clarify-0 message 121 s later: understood
    s.bot_message("k", sec(181))  # next k clarify-0 message at 600 s: understood
    s.bot_message("w", sec(210))  # w rephrases 90 s later: not understood
    s.bot_message("k", sec(240), clarify_turn=1)  # an answer to the bot, not a rephrase
    s.bot_message("w", sec(300))  # nothing follows from w: understood
    s.bot_message("k", sec(600))  # a confirmed proposal before the next one: understood
    s.proposal("a", "confirmed", sec(630))
    s.bot_message("k", sec(660))  # only a cancelled proposal before the next: not understood
    s.proposal("b", "cancelled", sec(690))
    s.bot_message("k", sec(720))  # next k message is days later: understood
    # Sun 22 23:59:30 IST, then 60 s later Mon 23 00:00:30 IST: the first is not understood
    # and belongs to the first week; the second to the next week.
    s.bot_message("k", ist(nov(22), 23, 59, 30))
    s.bot_message("k", ist(nov(23), 0, 0, 30))

    weekly = by(store.view("v_bot_understood"), "week_start")
    assert sorted(weekly) == [W1, W2]
    assert pick(weekly[W1], "messages", "understood") == (10, 6)
    assert weekly[W1]["rate"] == approx(0.6)
    assert pick(weekly[W2], "messages", "understood") == (1, 1)
    assert weekly[W2]["rate"] == approx(1.0)


# --- unprompted per person --------------------------------------------------------------


def test_v1_unprompted_per_person(store: Store) -> None:
    s = store
    s.push("fallback", ist(nov(16), 21, 5), user_role="k")
    s.push("alert", ist(nov(17), 10, 0), user_role="k")
    s.push("alert", ist(nov(18), 10, 0), user_role="k")
    s.push("told_cook_question", ist(nov(16), 20, 0), user_role="k")
    s.push("mirror", ist(nov(17), 12, 0), user_role="k", delivered=False)  # not delivered
    s.push("cost_weekly", ist(nov(16), 9, 0), user_role="w")
    s.push("told_cook_question", ist(nov(16), 20, 0), user_role="w")
    s.push("alert", ist(nov(19), 10, 0), user_role=None)  # no recipient: user_role NULL
    # IST week boundary: 18:29Z Sun is 23:59 IST (first week); 18:30Z is Mon 00:00 IST.
    s.push("alert", datetime(2026, 11, 22, 18, 29, tzinfo=UTC), user_role="k")
    s.push("mirror", datetime(2026, 11, 22, 18, 30, tzinfo=UTC), user_role="k")

    by_kind = {
        pick(r, "week_start", "user_role", "kind"): r["pushes"]
        for r in store.view("v_unprompted_weekly")
        if r["pushes"]
    }
    assert by_kind == {
        (W1, "k", "fallback"): 1,
        (W1, "k", "alert"): 3,
        (W1, "k", "told_cook_question"): 1,
        (W1, "w", "cost_weekly"): 1,
        (W1, "w", "told_cook_question"): 1,
        (W1, None, "alert"): 1,
        (W2, "k", "mirror"): 1,
    }

    per_person = {
        pick(r, "week_start", "user_role"): r["pushes"]
        for r in store.view("v_unprompted_per_person_weekly")
        if r["pushes"]
    }
    assert per_person == {
        (W1, "k"): 4,  # the 8 PM question is left out
        (W1, "w"): 1,
        (W1, None): 1,
        (W2, "k"): 1,
    }


# --- proposal outcomes ------------------------------------------------------------------


def test_v1_proposal_outcomes(store: Store) -> None:
    s = store
    s.proposal("p1", "confirmed", ist(nov(16), 10, 0))
    s.proposal("p2", "cancelled", ist(nov(16), 11, 0))
    # p3 expired in the first week; its late decline on Monday makes it a second-week
    # late_declined (the latest event per proposal_id, in the week of its IST time).
    s.proposal("p3", "expired", ist(nov(22), 23, 0))
    s.proposal("p3", "late_declined", ist(nov(23), 9, 0))
    # p4: confirmed and stale at the same server_ts; the one stored later (stale) wins.
    tie_at = ist(nov(17), 10, 0)
    s.add_same_time(
        tie_at,
        [
            ("bot_proposal", Store.proposal_payload("p4", o), "household", None)
            for o in ("confirmed", "stale")
        ],
    )
    s.proposal("p5", "stale", ist(nov(18), 10, 0))
    s.proposal("p6", "confirmed", ist(nov(19), 10, 0))
    # Rules refused a dish twice (no proposal made): counted as rejected.
    s.bot_message("k", ist(nov(18), 12, 0), rules_refused=True)
    s.bot_message("w", ist(nov(20), 12, 0), rules_refused=True)
    s.bot_message("k", ist(nov(20), 13, 0), rules_refused=False)
    s.bot_message("k", ist(nov(20), 14, 0))

    rows = store.view("v_proposal_outcomes_weekly")
    got = {pick(r, "week_start", "outcome"): (r["n"], r["share"]) for r in rows}
    expected = {
        (W1, "confirmed"): (2, 2 / 7),
        (W1, "cancelled"): (1, 1 / 7),
        (W1, "stale"): (2, 2 / 7),
        (W1, "rejected"): (2, 2 / 7),
        (W2, "late_declined"): (1, 1.0),
    }
    assert set(got) == set(expected), (
        f"V1: outcome rows {sorted(got, key=str)}; only outcomes that occurred get a row"
    )
    for key, (n, share) in expected.items():
        assert got[key][0] == n, f"V1: {key} n = {got[key][0]}, expected {n}"
        assert got[key][1] == approx(share), f"V1: {key} share = {got[key][1]}"


# --- kitchen uptime ---------------------------------------------------------------------


def test_v1_kitchen_uptime(store: Store) -> None:
    s = store
    mon = nov(16)

    def beat(dev: datetime, *, sent: datetime | None = None, online: bool = True) -> None:
        s.heartbeat(dev, sent or dev + timedelta(seconds=5), online=online)

    beat(ist(nov(15), 10, 0))  # Sunday: one window up
    beat(ist(mon, 7, 59, 59))  # before 08:00: no window
    beat(ist(mon, 8, 0, 0))  # window 0
    beat(ist(mon, 8, 14, 59))  # window 0 again
    beat(ist(mon, 8, 15, 0))  # window 1
    beat(datetime(2026, 11, 16, 4, 0, tzinfo=UTC))  # 09:30 IST: window 6
    beat(ist(mon, 12, 7), online=False)  # window 16: offline but alive
    beat(ist(mon, 13, 0), sent=ist(nov(17), 8, 0))  # window 20, sent the next morning
    beat(ist(mon, 20, 44, 59))  # window 50
    beat(ist(mon, 20, 45, 0))  # window 51
    beat(ist(mon, 21, 0, 0))  # 21:00: no window
    # Tue 17: no heartbeat at all. Wed 18 keeps the calendar past Tue.
    beat(ist(nov(18), 12, 0))

    rows = by(store.view("v_kitchen_uptime"), "date")
    assert sorted(rows) == [nov(15), nov(16), nov(17), nov(18)]
    assert pick(rows[nov(15)], "cook_day", "windows", "windows_up") == (0, 52, 1)
    assert rows[nov(15)]["share"] == approx(1 / 52)
    assert pick(rows[mon], "cook_day", "windows", "windows_up") == (1, 52, 7)
    assert rows[mon]["share"] == approx(7 / 52)
    assert pick(rows[nov(17)], "cook_day", "windows", "windows_up") == (1, 52, 0)
    assert rows[nov(17)]["share"] == approx(0.0)


# --- intake corrections -----------------------------------------------------------------


def test_v1_intake_corrections(store: Store) -> None:
    s = store
    # Purchase 1: extracted twice; the latest (12 lines) counts. Line 101 corrected in two
    # fields counts once; line 102 once.
    s.extracted(1, 10, ist(nov(16), 10, 0))
    s.extracted(1, 12, ist(nov(17), 10, 0))
    s.corrected(1, 101, "qty", ist(nov(17), 11, 0))
    s.corrected(1, 101, "unit", ist(nov(17), 11, 1))
    s.corrected(1, 102, "qty", ist(nov(17), 11, 2))
    # Purchase 2: a duplicate bill: skipped with its corrections.
    s.extracted(2, 5, ist(nov(16), 12, 0), dupe=True)
    s.corrected(2, 201, "qty", ist(nov(16), 12, 5))
    # Purchase 3: extracted Sun 23:00 IST (first week), corrected the next Tuesday: counts
    # for the extraction's week.
    s.extracted(3, 4, ist(nov(22), 23, 0))
    s.corrected(3, 301, "price", ist(nov(24), 10, 0))
    # Purchase 4: its latest extraction says dupe: skipped.
    s.extracted(4, 6, ist(nov(18), 10, 0))
    s.extracted(4, 6, ist(nov(18), 19, 0), dupe=True)
    s.corrected(4, 401, "qty", ist(nov(18), 20, 0))
    # Purchase 5: second week, no lines: rate NULL.
    s.extracted(5, 0, ist(nov(25), 10, 0))

    weekly = by(store.view("v_intake_corrections_weekly"), "week_start")
    assert sorted(weekly) == [W1, W2]
    assert pick(weekly[W1], "lines_extracted", "lines_corrected") == (16, 3)
    assert weekly[W1]["rate"] == approx(3 / 16)
    assert pick(weekly[W2], "lines_extracted", "lines_corrected", "rate") == (0, 0, None), (
        "V1: a week with 0 lines extracted must show rate NULL"
    )


# --- cost per day and month -------------------------------------------------------------

PROMPT_TEXT = "A synthetic V1 test prompt.\n"
IN_PRICE = 2.0 / 1_000_000  # tech-design 7.1, Sonnet 5.5
OUT_PRICE = 10.0 / 1_000_000


def _usage(inp: int, out: int) -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=inp,
        output_tokens=out,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )


def _message(inp: int, out: int) -> SimpleNamespace:
    return SimpleNamespace(
        id="msg_fake",
        type="message",
        role="assistant",
        model="claude-sonnet-5-5",
        content=[SimpleNamespace(type="text", text="ok")],
        stop_reason="end_turn",
        stop_sequence=None,
        usage=_usage(inp, out),
    )


@dataclass
class _FakeMessages:
    outcomes: list[Any]
    created: list[dict[str, Any]] = field(default_factory=list)

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=100)

    def create(self, **request: Any) -> Any:
        self.created.append(request)
        assert self.outcomes, "V1 test: more model calls than planned"
        return self.outcomes.pop(0)


class _FakeClient:
    def __init__(self, outcomes: list[Any]) -> None:
        self.messages = _FakeMessages(list(outcomes))


class _Clock:
    def __init__(self) -> None:
        self.at = datetime(2026, 11, 16, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.at


@pytest.fixture
def prompt_name() -> Iterator[str]:
    spec = importlib.util.find_spec("app")
    if spec is None or not spec.submodule_search_locations:
        pytest.fail("V1: the `app` package cannot be found")
    folder = Path(next(iter(spec.submodule_search_locations))) / "prompts"
    made = not folder.exists()
    folder.mkdir(exist_ok=True)
    name = f"zz_v1_acceptance_{uuid.uuid4().hex}"
    path = folder / f"{name}.md"
    path.write_bytes(PROMPT_TEXT.encode())
    try:
        yield name
    finally:
        path.unlink(missing_ok=True)
        if made and folder.exists() and not any(folder.iterdir()):
            folder.rmdir()


def test_v1_cost_daily(store: Store, prompt_name: str) -> None:
    llm_mod = _import("app.llm", "F3's model wrapper, which writes llm_calls")
    plan = [  # (UTC time of the call, input tokens, output tokens)
        (datetime(2026, 11, 16, 18, 29, tzinfo=UTC), 1000, 100),  # Mon 23:59 IST: $0.003
        (datetime(2026, 11, 16, 18, 30, tzinfo=UTC), 2000, 200),  # Tue 00:00 IST: $0.006
        (datetime(2026, 11, 30, 18, 29, tzinfo=UTC), 500, 50),  # 30 Nov 23:59 IST: $0.0015
        (datetime(2026, 11, 30, 18, 30, tzinfo=UTC), 1000, 0),  # 1 Dec 00:00 IST: $0.002
    ]
    clock = _Clock()
    client = _FakeClient([_message(i, o) for _, i, o in plan])
    llm = llm_mod.LLM(store.db_path, client, month_cap_usd=14.0, now=clock)
    run_id = llm.start_run("test", cap_usd=1.0)
    for at, _, _ in plan:
        clock.at = at
        llm.call(
            purpose="bot_intent",
            run_id=run_id,
            prompt=prompt_name,
            messages=[{"role": "user", "content": "synthetic v1 message"}],
        )
    # A call refused by its run cap on Tue (IST): a row with cost 0 that still counts.
    clock.at = datetime(2026, 11, 17, 6, 0, tzinfo=UTC)
    tiny = llm.start_run("test", cap_usd=0.000001)
    with pytest.raises(llm_mod.CapExceeded):
        llm.call(
            purpose="bot_intent",
            run_id=tiny,
            prompt=prompt_name,
            messages=[{"role": "user", "content": "synthetic v1 message"}],
        )
    assert len(client.messages.created) == 4

    daily = by(store.view("v_cost_daily"), "date")
    expected = {
        "2026-11-16": (1, 0.003),
        "2026-11-17": (2, 0.006),
        "2026-11-30": (1, 0.0015),
        "2026-12-01": (1, 0.002),
    }
    assert sorted(daily) == sorted(expected)
    for day, (calls, cost) in expected.items():
        assert daily[day]["calls"] == calls, f"V1: v_cost_daily {day} calls {daily[day]}"
        assert daily[day]["cost_usd"] == approx(cost), f"V1: v_cost_daily {day} {daily[day]}"

    monthly = by(store.view("v_cost_monthly"), "month")
    assert sorted(monthly) == ["2026-11", "2026-12"]
    assert monthly["2026-11"]["calls"] == 4
    assert monthly["2026-11"]["cost_usd"] == approx(0.003 + 0.006 + 0.0015)
    assert monthly["2026-12"]["calls"] == 1
    assert monthly["2026-12"]["cost_usd"] == approx(0.002)


# --- week-1 backfill --------------------------------------------------------------------


def _run_backfill(args: list[str], db_path: Path | None) -> subprocess.CompletedProcess[str]:
    if not BACKFILL.is_file():
        pytest.fail("V1: scripts/backfill_told_cook.py does not exist (tech-design 5.1)")
    env = dict(os.environ)
    env.pop(DB_ENV, None)
    if db_path is not None:
        env[DB_ENV] = str(db_path)
    return subprocess.run(  # noqa: S603
        [sys.executable, str(BACKFILL), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _out(result: subprocess.CompletedProcess[str]) -> str:
    return f"exit {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def _db_state(db_path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        events = [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY rowid").fetchall()]
        days = {
            r["date"]: r["told_cook"]
            for r in conn.execute("SELECT date, told_cook FROM days").fetchall()
        }
    return events, days


@pytest.fixture
def backfill_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A migrated DB where 8 Dec already holds `yes` and 9 Dec holds `yes`."""
    db_path = tmp_path / "ladle.db"
    _boot_app(db_path, monkeypatch)
    with contextlib.closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("INSERT INTO days (date, told_cook) VALUES ('2026-12-08', 'yes')")
        conn.execute("INSERT INTO days (date, told_cook) VALUES ('2026-12-09', 'yes')")
    return db_path


def test_v1_backfill_stores_told_cook_answered_as_system(backfill_db: Path) -> None:
    result = _run_backfill([str(WEEK1_FILE)], backfill_db)
    assert result.returncode == 0, _out(result)
    for day in ("2026-12-07", "2026-12-08", "2026-12-09"):
        assert day not in result.stdout + result.stderr, (
            f"V1: the backfill must print counts only, not dates: {_out(result)}"
        )

    events, days = _db_state(backfill_db)
    assert days == {"2026-12-07": "no", "2026-12-08": "yes", "2026-12-09": "no"}, (
        f"V1: days.told_cook after the backfill: {days}"
    )
    told = [e for e in events if e["type"] == "told_cook_answered"]
    assert len(events) == len(told) == 2, (
        "V1: expected one told_cook_answered for 7 Dec and one for 9 Dec (8 Dec already "
        f"held its answer), got {[(e['type'], e['payload']) for e in events]}"
    )
    payloads = {json.loads(e["payload"])["date"]: json.loads(e["payload"]) for e in told}
    assert payloads["2026-12-07"] == {
        "date": "2026-12-07",
        "answer": "no",
        "previous_answer": None,
        "via": "backfill",
    }
    assert payloads["2026-12-09"] == {
        "date": "2026-12-09",
        "answer": "no",
        "previous_answer": "yes",
        "via": "backfill",
    }
    for e in told:
        assert e["device_role"] == "system", f"V1: device_role {e['device_role']!r} (prd 8.4)"
        assert e["server_ts"], "V1: server_ts not set"

    # The stored answers feed the followed-day view.
    with contextlib.closing(sqlite3.connect(backfill_db)) as conn:
        followed = by(read_view(conn, "v_followed_days"), "date")
    assert pick(followed["2026-12-07"], "counted", "answer", "followed") == (1, "no", 1)


def test_v1_backfill_second_run_writes_nothing(backfill_db: Path) -> None:
    first = _run_backfill([str(WEEK1_FILE)], backfill_db)
    assert first.returncode == 0, _out(first)
    before = _db_state(backfill_db)
    second = _run_backfill([str(WEEK1_FILE)], backfill_db)
    assert second.returncode == 0, _out(second)
    assert _db_state(backfill_db) == before, "V1: the same file twice wrote again"


VALID_ENTRY = {"date": "2026-12-07", "answer": "no"}

# (problem, bad entry, field the problem line must name, value that must not be printed)
PROBLEMS = [
    ("sunday", {"date": "2026-12-06", "answer": "no"}, "date", "2026-12-06"),
    ("future", {"date": "2099-01-05", "answer": "no"}, "date", "2099-01-05"),
    ("duplicate", {"date": "2026-12-07", "answer": "yes"}, "date", None),
    ("bad_answer", {"date": "2026-12-08", "answer": "maybe"}, "answer", "maybe"),
    ("missing_answer", {"date": "2026-12-08"}, "answer", None),
    ("bad_date", {"date": "08-12-2026", "answer": "no"}, "date", "08-12-2026"),
    ("extra_field", {"date": "2026-12-08", "answer": "no", "cook": "zzq"}, "cook", "zzq"),
]


def _problem_file(tmp_path: Path, bad: dict[str, Any]) -> Path:
    path = tmp_path / "told_cook_problem.json"
    path.write_text(json.dumps({"told_cook": [VALID_ENTRY, bad]}), encoding="utf-8")
    return path


def test_v1_backfill_check_valid_file(tmp_path: Path) -> None:
    no_db = tmp_path / "never.db"
    result = _run_backfill(["--check", str(WEEK1_FILE)], no_db)
    assert result.returncode == 0, _out(result)
    lines = result.stdout.strip().splitlines()
    assert lines and lines[-1].strip() == "0 errors", _out(result)
    assert not no_db.exists(), "V1: --check must not create or touch a database"


@pytest.mark.parametrize(
    ("problem", "bad", "field_name", "value"), PROBLEMS, ids=[p[0] for p in PROBLEMS]
)
def test_v1_backfill_check_reports_problem(
    tmp_path: Path, problem: str, bad: dict[str, Any], field_name: str, value: str | None
) -> None:
    no_db = tmp_path / "never.db"
    result = _run_backfill(["--check", str(_problem_file(tmp_path, bad))], no_db)
    assert result.returncode != 0, f"V1: --check passed a {problem} entry: {_out(result)}"
    lines = [ln.strip() for ln in result.stdout.strip().splitlines() if ln.strip()]
    assert lines and lines[-1] == "1 errors", f"V1: last line must be `1 errors`: {_out(result)}"
    problem_lines = lines[:-1]
    assert any(re.search(r"\b2\b", ln) and field_name in ln for ln in problem_lines), (
        f"V1: no problem line names entry 2 and field `{field_name}`: {_out(result)}"
    )
    if value is not None:
        assert value not in result.stdout + result.stderr, (
            f"V1: --check printed a field's value: {_out(result)}"
        )
    assert not no_db.exists(), "V1: --check must not create or touch a database"


def test_v1_backfill_bad_file_writes_nothing(tmp_path: Path, backfill_db: Path) -> None:
    before = _db_state(backfill_db)
    sunday = {"date": "2026-12-06", "answer": "no"}
    result = _run_backfill([str(_problem_file(tmp_path, sunday))], backfill_db)
    assert result.returncode == 1, f"V1: a file with a problem must exit 1: {_out(result)}"
    assert _db_state(backfill_db) == before, "V1: a file with a problem still wrote"

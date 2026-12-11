"""P4 Daily check job (GitHub issue #31, specs/issues.md P4).

Criterion (prd 12 "Week and planner"); each test name carries its ID:

    W3   Unit: a swapped meal and today's meals are unchanged after the daily check.

prd 5.1 step 3: every day at 8 PM except Sunday, the daily check re-plans only tomorrow's
unlocked meals that now break a hard rule or a note. prd 3: a locked meal is a meal for today,
or a meal the household swapped by hand; jobs never change it.

Interface contract: tech-design 6.6 (with 6.3 P1, 6.5 P2, 7.1 F3, 6.1 F5, 8.3 K2, 16.7 E0),
and decisions.md 11 Dec (the `replaced` meal status, migration 007):

    migrations/007_meal_replaced.sql        meals.status gains 'replaced'
    app/planner.py
        new_plan_version(conn, *, job, inputs=None, household_id=1) -> int
        write_slot(conn, day, slot, meals, *, plan_version, reason=None, locked=False,
                   household_id=1) -> None
        week_meals(conn, day, household_id=1) -> tuple[Meal, ...]
        failing_slots(conn, day, *, slots=None, household_id=1) -> dict[str, tuple[str, ...]]
        failing_in(ctx, day, meals, slots) -> dict[str, tuple[str, ...]]
        replan_day(conn, day, slots, *, call=None, swaps=None) -> PlanResult
        store_replan(conn, result, *, job, household_id=1) -> int
    app/daily_check.py
        run(db_path, *, llm=None) -> Outcome(day, failing, replanned, stale, plan_version,
                                             run_id, outcome)
        check(db_path)  (job `daily_check` in jobs.JOBS, module in jobs.JOB_MODULES)
    evals/run.py STEPS["daily_check"]  purpose daily_check, prompt week_plan,
        set file daily_check/evenings.jsonl, metrics fixes_only_what_broke,
        locked_meals_untouched, reasons_true (named after evals/bars.yaml daily_check)

W3 is tested as the whole 6.6 contract it rests on: the job leaves today's and earlier meals,
swapped or locked slots, skipped and changed slots, other days and clean slots untouched, and
the shared slot rewrite (write_slot) keeps keys and marks a dropped side `replaced` (never
deleted), which every reader then skips.

Fixtures: acceptance/fixtures/p4/catalog.json (synthetic, invented dish names; every main item
is a staple, so stock never decides a test). The database is made by booting F1's app and
importing the catalog with F4's script; the week is inserted with SQL in the 4 / 6.6 columns.
The model is faked twice: a plain `call` for replan_day and the eval step, and a fake SDK
client under the real `app.llm.LLM` for the job (no network; H7 fails the run otherwise).

Dates: week Mon 2026-12-14 to Sat 2026-12-19; Sun 2026-12-20. The job runs at Tue 20:00 IST,
so today is Tuesday and the day checked is Wednesday 2026-12-16. A note "no flour" (open from
Tuesday) makes every flour dish break rule 6; flour dishes sit on Tuesday lunch (today), on
Wednesday lunch (the one slot to replan) and on Thursday lunch (another day).
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG = Path(__file__).resolve().parent / "fixtures" / "p4" / "catalog.json"
IMPORT_SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
MIGRATION_007 = REPO_ROOT / "migrations" / "007_meal_replaced.sql"
RUN_PY = REPO_ROOT / "evals" / "run.py"
DB_ENV = "LADLE_DB_PATH"
BASE_URL = "https://testserver"

IST = timezone(timedelta(hours=5, minutes=30))

MON = date(2026, 12, 14)
TUE = date(2026, 12, 15)
WED = date(2026, 12, 16)
THU = date(2026, 12, 17)
FRI = date(2026, 12, 18)
SAT = date(2026, 12, 19)
SUN = date(2026, 12, 20)
NEXT_MON = date(2026, 12, 21)

TUE_8PM = datetime(2026, 12, 15, 20, 0, tzinfo=IST)

STAPLES = ("rice", "lentils", "oil", "flour")
# Mains that pass every rule on Wednesday lunch around the stored week: no flour, and not
# within 3 cook days of another use (Ivu Mash and Jora Kootu are on Saturday, 3 days on).
WED_LUNCH_OK = ("Ivu Mash", "Jora Kootu", "Kepa Rice", "Lomi Dal", "Mura Kanji")
SIDE = "Saru Poriyal"
SIDE_2 = "Tuva Thogayal"

# The stored week, position 0 only (plan version 1, status planned).
WEEK: tuple[tuple[date, str, str], ...] = (
    (MON, "lunch", "Amari Rice"),
    (MON, "dinner", "Bevo Dal"),
    (TUE, "lunch", "Fara Roti"),  # flour, but today: never changed
    (TUE, "dinner", "Cira Kanji"),
    (WED, "lunch", "Fenu Puttu"),  # flour: the slot the check replans
    (WED, "dinner", "Dumo Pongal"),  # clean: unchanged
    (THU, "lunch", "Firo Adai"),  # flour, but another day: unchanged
    (THU, "dinner", "Eli Bowl"),
    (FRI, "lunch", "Gova Stew"),
    (FRI, "dinner", "Hiri Plate"),
    (SAT, "lunch", "Ivu Mash"),
    (SAT, "dinner", "Jora Kootu"),
)

CLEAN_REASON = "Light and quick for a weekday."

# --- imports -----------------------------------------------------------------------------


def _purge_app_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def _import(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"P4: cannot import {name} (tech-design 6.6 interface): {exc!r}")


def _need(module: ModuleType, *names: str) -> None:
    missing = [n for n in names if not hasattr(module, n)]
    if missing:
        pytest.fail(f"P4: {module.__name__} lacks {missing} (tech-design 6.6 interface)")


def _planner() -> ModuleType:
    planner = _import("app.planner")
    _need(
        planner,
        "new_plan_version",
        "write_slot",
        "week_meals",
        "failing_slots",
        "failing_in",
        "replan_day",
        "store_replan",
    )
    return planner


def _daily_check() -> ModuleType:
    module = _import("app.daily_check")
    _need(module, "run", "check", "Outcome")
    return module


# --- database ----------------------------------------------------------------------------


@dataclass
class World:
    db_path: Path
    ids: dict[str, int]  # name_en -> dish id
    clock: ModuleType
    rules: ModuleType
    events: ModuleType
    jobs: ModuleType
    llm: ModuleType

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)


def _boot_app(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a fully migrated database by booting F1's app on it (startup runs migrations)."""
    with monkeypatch.context() as m:
        m.setenv(DB_ENV, str(db_path))
        _purge_app_modules(m)
        try:
            module = importlib.import_module("app.main")
            from fastapi.testclient import TestClient
        except ImportError as exc:
            pytest.fail(f"P4: cannot import app.main to build the fixture database: {exc!r}")
        with TestClient(module.app):
            pass


def _make_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    db_path = tmp_path / "ladle.db"
    _boot_app(db_path, monkeypatch)
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(IMPORT_SCRIPT), str(CATALOG)],
        cwd=REPO_ROOT,
        env=dict(os.environ, **{DB_ENV: str(db_path)}),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"P4 fixture: catalog import failed:\n{result.stdout}"
    conn = sqlite3.connect(db_path)
    try:
        for item in STAPLES:
            conn.execute(
                "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
                " VALUES (?, 'staple', 180, 0, 1)",
                (item,),
            )
        conn.commit()
        ids = {name: i for i, name in conn.execute("SELECT id, name_en FROM dishes")}
    finally:
        conn.close()
    return World(
        db_path=db_path,
        ids=ids,
        clock=_import("app.clock"),
        rules=_import("app.rules"),
        events=_import("app.events"),
        jobs=_import("app.jobs"),
        llm=_import("app.llm"),
    )


def _seed_week(world: World, *, side_on_wed_lunch: bool = False, note: bool = True) -> None:
    """Plan version 1 holding WEEK (plus, optionally, a side on Wed lunch) and the flour note."""
    conn = world.connect()
    try:
        conn.execute(
            "INSERT INTO plans (version, created_at, job, inputs)"
            " VALUES (1, '2026-12-13T15:30:00+00:00', 'week_plan', '{}')"
        )
        for d, s, name in WEEK:
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version,"
                " locked, status, reason) VALUES (?, ?, 0, ?, 1, 1, 0, 'planned', 'synthetic')",
                (d.isoformat(), s, world.ids[name]),
            )
        if side_on_wed_lunch:
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version,"
                " locked, status, reason) VALUES (?, 'lunch', 1, ?, 1, 1, 0, 'planned', NULL)",
                (WED.isoformat(), world.ids[SIDE]),
            )
        if note:
            conn.execute(
                "INSERT INTO notes (text, type, payload, effective_from, expires_on,"
                " created_by_role) VALUES ('synthetic note', 'exclude_item', ?, ?, ?, 'k')",
                (json.dumps({"item": "flour"}), TUE.isoformat(), SUN.isoformat()),
            )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    w = _make_world(tmp_path, monkeypatch)
    _seed_week(w)
    yield w


@pytest.fixture
def world_side(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    """As `world`, plus a side (position 1) on the failing Wednesday lunch."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    w = _make_world(tmp_path, monkeypatch)
    _seed_week(w, side_on_wed_lunch=True)
    yield w


# --- reading the database ----------------------------------------------------------------

MealKey = tuple[str, str, int]


def _meals(conn: sqlite3.Connection) -> dict[MealKey, dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT date, slot, position, dish_id, plan_version, row_version, locked, status,"
            " reason FROM meals ORDER BY date, slot, position"
        ).fetchall()
    finally:
        conn.row_factory = None
    return {(r["date"], r["slot"], r["position"]): dict(r) for r in rows}


def _count(conn: sqlite3.Connection, sql: str, *args: Any) -> int:
    return int(conn.execute(sql, args).fetchone()[0])


def _plan_events(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT payload, device_role FROM events WHERE type = 'plan_generated' ORDER BY server_ts"
    ).fetchall()
    return [dict(json.loads(p), _device_role=role) for p, role in rows]


def _runs(conn: sqlite3.Connection, kind: str = "daily_check") -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, kind, cap_usd, outcome FROM runs WHERE kind = ? ORDER BY id", (kind,)
        ).fetchall()
    finally:
        conn.row_factory = None
    return [dict(r) for r in rows]


def _key(d: date, slot: str, position: int = 0) -> MealKey:
    return (d.isoformat(), slot, position)


def _unchanged_except(
    before: dict[MealKey, dict[str, Any]],
    after: dict[MealKey, dict[str, Any]],
    allowed: Sequence[MealKey],
    label: str,
) -> None:
    for key, row in before.items():
        if key in allowed:
            continue
        assert after.get(key) == row, (
            f"W3: {label}: meal {key} changed: before {row}, after {after.get(key)}"
        )
    extra = [k for k in after if k not in before and k not in allowed]
    assert not extra, f"W3: {label}: meals rows added at {extra}"


# --- running the job ---------------------------------------------------------------------


def _run(world: World, at: datetime, **kwargs: Any) -> Any:
    daily_check = _daily_check()
    with world.clock.frozen(at):
        return daily_check.run(world.db_path, **kwargs)


def _answer(picks: Sequence[tuple[date, str, int, Sequence[int], str]]) -> str:
    return json.dumps(
        {
            "slots": [
                {
                    "date": d.isoformat(),
                    "slot": s,
                    "dish_id": i,
                    "side_ids": list(sides),
                    "reason": why,
                }
                for d, s, i, sides, why in picks
            ]
        }
    )


def _message(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        id="msg_fake",
        type="message",
        role="assistant",
        model="claude-sonnet-5-5",
        content=[SimpleNamespace(type="text", text=text)],
        stop_reason="end_turn",
        stop_sequence=None,
        usage=SimpleNamespace(
            input_tokens=1000,
            output_tokens=100,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )


@dataclass
class FakeMessages:
    text: str
    on_create: Any = None
    created: list[dict[str, Any]] = field(default_factory=list)

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=1000)

    def create(self, **request: Any) -> SimpleNamespace:
        self.created.append(request)
        if self.on_create is not None:
            self.on_create()
        return _message(self.text)


class FakeClient:
    """The two SDK methods tech-design 7.1 names; no network."""

    def __init__(self, text: str, on_create: Any = None) -> None:
        self.messages = FakeMessages(text, on_create)


class FakeCall:
    """A `call` for plan_slots / replan_day / the eval CaseCall: same answer every time."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls = 0

    def __call__(
        self,
        messages: Any,
        tools: Any = None,
        tool_choice: Any = None,
        output_format: Any = None,
    ) -> SimpleNamespace:
        self.calls += 1
        return SimpleNamespace(message=_message(self.text), call_id=self.calls, cost_usd=0.0)


# =========================================================================================
# W3: migration 007 and the replaced status
# =========================================================================================


def test_W3_migration_007_adds_replaced_meal_status(world: World) -> None:
    assert MIGRATION_007.is_file(), (
        "W3: migrations/007_meal_replaced.sql is missing (tech-design 6.6, decisions 11 Dec)"
    )
    conn = world.connect()
    try:
        before = _meals(conn)
        assert len(before) == len(WEEK), "setup: the stored week"
        conn.execute(
            "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version,"
            " locked, status, reason) VALUES (?, 'dinner', 1, ?, 1, 1, 0, 'replaced', NULL)",
            (WED.isoformat(), world.ids[SIDE]),
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version,"
                " locked, status, reason) VALUES (?, 'dinner', 2, ?, 1, 1, 0, 'dropped', NULL)",
                (WED.isoformat(), world.ids[SIDE_2]),
            )
        conn.rollback()
        after = _meals(conn)
        _unchanged_except(before, after, [_key(WED, "dinner", 1)], "migration 007")
    finally:
        conn.close()


# =========================================================================================
# W3: the job, end to end
# =========================================================================================


def test_W3_daily_check_is_a_registered_job(world: World) -> None:
    world.jobs.load_all()
    assert "app.daily_check" in world.jobs.JOB_MODULES, (
        "W3: app.daily_check is not in jobs.JOB_MODULES (tech-design 6.6)"
    )
    assert "daily_check" in world.jobs.JOBS, "W3: job daily_check is not in jobs.JOBS"
    conn = world.connect()
    try:
        before = _meals(conn)
    finally:
        conn.close()

    # jobs.run -> daily_check.check, code only (ANTHROPIC_API_KEY is unset).
    with world.clock.frozen(TUE_8PM):
        world.jobs.run("daily_check", world.db_path)

    conn = world.connect()
    try:
        after = _meals(conn)
        _unchanged_except(before, after, [_key(WED, "lunch")], "jobs.run")
        assert after[_key(WED, "lunch")]["dish_id"] != world.ids["Fenu Puttu"], (
            "W3: the job did not replan Wednesday lunch, which breaks the no-flour note"
        )
        assert len(_runs(conn)) == 1, "W3: one daily_check runs row per check-day run"
        assert _count(conn, "SELECT COUNT(*) FROM llm_calls") == 0, (
            "W3: with no ANTHROPIC_API_KEY the job is code only (no model call)"
        )
    finally:
        conn.close()


def test_W3_replans_only_tomorrows_failing_slot_code_only(world: World) -> None:
    conn = world.connect()
    try:
        before = _meals(conn)
        plans_before = _count(conn, "SELECT COUNT(*) FROM plans")
    finally:
        conn.close()

    out = _run(world, TUE_8PM)

    assert out.day == WED, f"W3: at Tue 20:00 IST the day checked is Wednesday, got {out.day}"
    assert dict(out.failing) == {"lunch": ("excluded_item",)}, (
        f"W3: only Wednesday lunch breaks a rule (rule 6, the note); failing {out.failing}"
    )
    assert tuple(out.replanned) == ("lunch",), f"W3: replanned {out.replanned}"
    assert tuple(out.stale) == (), f"W3: nothing was touched meanwhile; stale {out.stale}"
    assert isinstance(out.plan_version, int) and out.plan_version > 1

    conn = world.connect()
    try:
        after = _meals(conn)
        # Today's meals (Tuesday lunch breaks the note too), earlier days, Wednesday dinner
        # (clean) and Thursday lunch (breaks the note, but not tomorrow) are untouched.
        _unchanged_except(before, after, [_key(WED, "lunch")], "code-only run")
        assert after[_key(TUE, "lunch")]["dish_id"] == world.ids["Fara Roti"], (
            "W3: today's meal was changed"
        )
        new = after[_key(WED, "lunch")]
        assert new["dish_id"] in {world.ids[n] for n in WED_LUNCH_OK}, (
            f"W3: Wednesday lunch should get a main that passes every rule; got {new}"
        )
        assert new["status"] == "planned"
        assert new["plan_version"] == out.plan_version
        assert new["row_version"] == 2, "W3: the slot is rewritten in place (row_version + 1)"
        assert new["reason"], "W3: the replanned main carries a reason"

        assert _count(conn, "SELECT COUNT(*) FROM plans") == plans_before + 1
        job = conn.execute(
            "SELECT job FROM plans WHERE version = ?", (out.plan_version,)
        ).fetchone()
        assert job is not None and job[0] == "daily_check"

        events = _plan_events(conn)
        assert len(events) == 1, f"W3: one plan_generated event per replan, got {len(events)}"
        ev = events[0]
        assert ev["job"] == "daily_check" and ev["plan_version"] == out.plan_version
        assert ev["_device_role"] == "system"
        assert [(s["date"], s["slot"]) for s in ev["slots"]] == [(WED.isoformat(), "lunch")], (
            f"W3: plan_generated logs only the replanned slot; got {ev['slots']}"
        )

        runs = _runs(conn)
        assert len(runs) == 1, f"W3: one daily_check runs row, got {runs}"
        assert runs[0]["id"] == out.run_id
        assert runs[0]["cap_usd"] == 0, "W3: without llm the runs row is inserted with cap 0"
        assert runs[0]["outcome"] == out.outcome
        assert out.outcome.startswith("fallback:") and "filled_by_code" in out.outcome, (
            f"W3: code-only replan is a code fill (6.5); outcome {out.outcome!r}"
        )
        assert _count(conn, "SELECT COUNT(*) FROM llm_calls") == 0
    finally:
        conn.close()

    conn = world.connect()
    try:
        ctx = world.rules.load_context(conn, WED)
    finally:
        conn.close()
    current = [
        world.rules.Meal(
            date=date.fromisoformat(k[0]), slot=k[1], position=k[2], dish_id=r["dish_id"]
        )
        for k, r in after.items()
        if r["status"] not in ("skipped", "replaced") and k[0] >= MON.isoformat()
    ]
    left = [v for v in world.rules.check(current, ctx) if v.date == WED and v.rule != 4]
    assert left == [], f"W3: Wednesday still breaks a rule after the check: {left}"


def test_W3_model_fix_is_stored_with_daily_check_purpose(world: World) -> None:
    kepa = world.ids["Kepa Rice"]
    client = FakeClient(_answer([(WED, "lunch", kepa, [], CLEAN_REASON)]))
    llm = world.llm.LLM(world.db_path, client)
    conn = world.connect()
    try:
        before = _meals(conn)
    finally:
        conn.close()

    out = _run(world, TUE_8PM, llm=llm)

    assert len(client.messages.created) == 1, "W3: the model fixed the slot in one call"
    assert tuple(out.replanned) == ("lunch",)
    assert out.outcome == "ok", f"W3: the model fixed every slot, so outcome ok; {out.outcome!r}"
    conn = world.connect()
    try:
        after = _meals(conn)
        _unchanged_except(before, after, [_key(WED, "lunch")], "model run")
        assert after[_key(WED, "lunch")]["dish_id"] == kepa
        assert after[_key(WED, "lunch")]["reason"] == CLEAN_REASON
        calls = conn.execute("SELECT run_id, purpose, prompt_name FROM llm_calls").fetchall()
        assert calls == [(out.run_id, "daily_check", "week_plan")], (
            f"W3: the model is reached through llm.call(purpose=daily_check, prompt=week_plan,"
            f" run_id=<the run>); llm_calls {calls}"
        )
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["id"] == out.run_id, f"W3: runs {runs}"
        assert runs[0]["cap_usd"] == pytest.approx(0.10), "W3: llm.start_run('daily_check')"
        assert runs[0]["outcome"] == "ok"
    finally:
        conn.close()


@pytest.mark.parametrize("how", ["locked_flag", "swap_event"])
def test_W3_swapped_slot_is_unchanged(world: World, how: str) -> None:
    fenu = world.ids["Fenu Puttu"]
    conn = world.connect()
    try:
        if how == "locked_flag":
            conn.execute(
                "UPDATE meals SET locked = 1 WHERE date = ? AND slot = 'lunch'", (WED.isoformat(),)
            )
        else:
            with world.clock.frozen(datetime(2026, 12, 15, 9, 0, tzinfo=IST)):
                world.events.record(
                    conn,
                    {
                        "event_id": str(uuid.uuid4()),
                        "type": "meal_swapped",
                        "device_role": "household",
                        "app_version": "0.0.0-test",
                        "device_ts": "2026-12-15T09:00:00+05:30",
                        "payload": {
                            "date": WED.isoformat(),
                            "slot": "lunch",
                            "from_dish": world.ids["Kepa Rice"],
                            "to_dish": fenu,
                            "offered_rank": 1,
                            "via": "bot",
                        },
                    },
                )
        conn.commit()
        before = _meals(conn)
        plans_before = _count(conn, "SELECT COUNT(*) FROM plans")
    finally:
        conn.close()

    out = _run(world, TUE_8PM)

    assert out.day == WED
    assert dict(out.failing) == {}, (
        f"W3 ({how}): a swapped slot is locked, so it is not replannable; failing {out.failing}"
    )
    assert tuple(out.replanned) == () and out.plan_version is None
    conn = world.connect()
    try:
        _unchanged_except(before, _meals(conn), [], f"swapped slot ({how})")
        assert _count(conn, "SELECT COUNT(*) FROM plans") == plans_before
        assert _plan_events(conn) == []
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["outcome"] == "ok", f"W3: runs {runs}"
    finally:
        conn.close()


@pytest.mark.parametrize("status", ["skipped", "changed"])
def test_W3_skipped_or_changed_slot_is_unchanged(world: World, status: str) -> None:
    conn = world.connect()
    try:
        conn.execute(
            "UPDATE meals SET status = ? WHERE date = ? AND slot = 'lunch'",
            (status, WED.isoformat()),
        )
        conn.commit()
        before = _meals(conn)
    finally:
        conn.close()

    out = _run(world, TUE_8PM)

    assert dict(out.failing) == {}, f"W3: a {status} slot was set by a person; {out.failing}"
    assert out.plan_version is None
    conn = world.connect()
    try:
        _unchanged_except(before, _meals(conn), [], f"{status} slot")
        assert _plan_events(conn) == []
    finally:
        conn.close()


def test_W3_skipped_day_is_not_replanned(world: World) -> None:
    conn = world.connect()
    try:
        conn.execute(
            "INSERT INTO days (date, told_cook, skipped_reason) VALUES (?, NULL, 'eating_out')",
            (WED.isoformat(),),
        )
        conn.commit()
        before = _meals(conn)
    finally:
        conn.close()

    out = _run(world, TUE_8PM)

    assert dict(out.failing) == {}, f"W3: a skipped day gives no failing slot; {out.failing}"
    conn = world.connect()
    try:
        _unchanged_except(before, _meals(conn), [], "skipped day")
        assert _plan_events(conn) == []
    finally:
        conn.close()


def test_W3_nothing_failing_writes_no_plan_and_calls_no_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _make_world(tmp_path, monkeypatch)
    _seed_week(world, note=False)
    client = FakeClient(_answer([]))
    llm = world.llm.LLM(world.db_path, client)
    conn = world.connect()
    try:
        before = _meals(conn)
    finally:
        conn.close()

    out = _run(world, TUE_8PM, llm=llm)

    assert out.day == WED and dict(out.failing) == {}
    assert tuple(out.replanned) == () and out.plan_version is None
    assert out.outcome == "ok"
    assert client.messages.created == [], "W3: nothing failing means no model call"
    conn = world.connect()
    try:
        _unchanged_except(before, _meals(conn), [], "clean day")
        assert _count(conn, "SELECT COUNT(*) FROM plans") == 1, "W3: no new plan version"
        assert _plan_events(conn) == []
        assert _count(conn, "SELECT COUNT(*) FROM llm_calls") == 0
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["id"] == out.run_id and runs[0]["outcome"] == "ok", (
            f"W3: every check-day run writes one runs row; got {runs}"
        )
    finally:
        conn.close()


def test_W3_slot_touched_during_the_model_call_is_stale(world: World) -> None:
    """A person swaps Wednesday lunch while the model is thinking: the replan drops it."""
    kepa = world.ids["Kepa Rice"]
    lomi = world.ids["Lomi Dal"]

    def person_swaps() -> None:
        other = sqlite3.connect(world.db_path, timeout=5)
        try:
            other.execute(
                "UPDATE meals SET dish_id = ?, locked = 1, row_version = row_version + 1"
                " WHERE date = ? AND slot = 'lunch' AND position = 0",
                (lomi, WED.isoformat()),
            )
            other.commit()
        finally:
            other.close()

    client = FakeClient(_answer([(WED, "lunch", kepa, [], CLEAN_REASON)]), person_swaps)
    llm = world.llm.LLM(world.db_path, client)

    out = _run(world, TUE_8PM, llm=llm)

    assert len(client.messages.created) == 1, "setup: the model was called once"
    assert tuple(out.stale) == ("lunch",), f"W3: the touched slot is stale; {out.stale}"
    assert tuple(out.replanned) == (), f"W3: a stale slot is not stored; {out.replanned}"
    conn = world.connect()
    try:
        row = _meals(conn)[_key(WED, "lunch")]
        assert row["dish_id"] == lomi and row["locked"] == 1, (
            f"W3: the person's swap must survive the daily check; row {row}"
        )
        assert _plan_events(conn) == [], "W3: nothing left to store, so no plan_generated"
        assert len(_runs(conn)) == 1, "W3: the run is still recorded"
    finally:
        conn.close()


def test_W3_day_skipped_during_the_model_call_is_stale_and_outcome_ok(world: World) -> None:
    """A person skips Wednesday while the model is thinking: the slot is stale, nothing is
    stored, and because every failing slot went stale the outcome is ok (6.6 steps 3 and 4)."""
    kepa = world.ids["Kepa Rice"]

    def person_skips_the_day() -> None:
        other = sqlite3.connect(world.db_path, timeout=5)
        try:
            other.execute(
                "INSERT INTO days (date, told_cook, skipped_reason) VALUES (?, NULL, 'eating_out')",
                (WED.isoformat(),),
            )
            other.commit()
        finally:
            other.close()

    client = FakeClient(_answer([(WED, "lunch", kepa, [], CLEAN_REASON)]), person_skips_the_day)
    llm = world.llm.LLM(world.db_path, client)
    conn = world.connect()
    try:
        before = _meals(conn)
        plans_before = _count(conn, "SELECT COUNT(*) FROM plans")
    finally:
        conn.close()

    out = _run(world, TUE_8PM, llm=llm)

    assert len(client.messages.created) == 1, "setup: the model was called once"
    assert dict(out.failing) == {"lunch": ("excluded_item",)}, (
        f"W3: step 1 read Wednesday lunch as failing before the skip; failing {out.failing}"
    )
    assert tuple(out.stale) == ("lunch",), (
        f"W3: a slot whose day was skipped during the model call is stale; stale {out.stale}"
    )
    assert tuple(out.replanned) == (), f"W3: a stale slot is not stored; {out.replanned}"
    assert out.plan_version is None, "W3: nothing left to store, so no plan version"
    assert out.outcome == "ok", (
        f"W3: every failing slot went stale (a person's change), so outcome ok; {out.outcome!r}"
    )
    conn = world.connect()
    try:
        _unchanged_except(before, _meals(conn), [], "day skipped during the model call")
        assert _count(conn, "SELECT COUNT(*) FROM plans") == plans_before
        assert _plan_events(conn) == [], "W3: nothing left to store, so no plan_generated"
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["id"] == out.run_id, f"W3: runs {runs}"
        assert runs[0]["outcome"] == "ok", f"W3: runs outcome {runs[0]['outcome']!r}"
    finally:
        conn.close()


def test_W3_week_changed_during_the_model_call_remakes_kept_slot_by_code(world: World) -> None:
    """While the model picks Kepa Rice for Wednesday lunch, a person puts Kepa Rice on
    Thursday dinner (1 cook day on, inside its 3-day gap). Wednesday lunch itself is not
    touched, so it is kept, but the model's pick now breaks rule 3: the job re-makes the slot
    by code fill on the week as it is then (6.6 step 3, 16.5)."""
    kepa = world.ids["Kepa Rice"]

    def person_changes_thursday() -> None:
        other = sqlite3.connect(world.db_path, timeout=5)
        try:
            other.execute(
                "UPDATE meals SET dish_id = ?, status = 'changed', row_version = row_version + 1"
                " WHERE date = ? AND slot = 'dinner' AND position = 0",
                (kepa, THU.isoformat()),
            )
            other.commit()
        finally:
            other.close()

    client = FakeClient(_answer([(WED, "lunch", kepa, [], CLEAN_REASON)]), person_changes_thursday)
    llm = world.llm.LLM(world.db_path, client)
    conn = world.connect()
    try:
        before = _meals(conn)
    finally:
        conn.close()

    out = _run(world, TUE_8PM, llm=llm)

    assert len(client.messages.created) == 1, "setup: the model was called once"
    assert tuple(out.stale) == (), (
        f"W3: Wednesday lunch was not touched, so it is not stale; stale {out.stale}"
    )
    assert tuple(out.replanned) == ("lunch",), f"W3: replanned {out.replanned}"
    assert isinstance(out.plan_version, int) and out.plan_version > 1

    conn = world.connect()
    try:
        after = _meals(conn)
        thu_dinner = after[_key(THU, "dinner")]
        assert thu_dinner["dish_id"] == kepa and thu_dinner["status"] == "changed", (
            f"W3: the person's Thursday change must survive; row {thu_dinner}"
        )
        allowed = [_key(WED, "lunch"), _key(THU, "dinner")]
        _unchanged_except(before, after, allowed, "week changed during the model call")
        new = after[_key(WED, "lunch")]
        assert new["dish_id"] != kepa, (
            "W3: the model's pick (Kepa Rice) now breaks the repeat gap with Thursday dinner;"
            " the kept slot must be re-made by code fill on the week as it is now"
        )
        assert new["status"] == "planned" and new["plan_version"] == out.plan_version
        assert new["row_version"] == 2, "W3: the slot is rewritten in place (row_version + 1)"

        events = _plan_events(conn)
        assert len(events) == 1, f"W3: one plan_generated event, got {len(events)}"
        assert [(s["date"], s["slot"]) for s in events[0]["slots"]] == [(WED.isoformat(), "lunch")]
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["id"] == out.run_id
        assert runs[0]["outcome"] == out.outcome

        ctx = world.rules.load_context(conn, WED)
    finally:
        conn.close()
    current = [
        world.rules.Meal(
            date=date.fromisoformat(k[0]), slot=k[1], position=k[2], dish_id=r["dish_id"]
        )
        for k, r in after.items()
        if r["status"] not in ("skipped", "replaced") and WED.isoformat() <= k[0] <= SUN.isoformat()
    ]
    # Thursday lunch (Firo Adai, flour) breaks the note but is another day: it stays.
    left = [
        v
        for v in world.rules.check(current, ctx)
        if v.rule != 4 and not (v.date == THU and v.slot == "lunch" and v.code == "excluded_item")
    ]
    assert left == [], f"W3: the stored week breaks a rule after the check: {left}"


@pytest.mark.parametrize("note_type", ["exclude_item", "item_out"])
def test_W3_note_added_during_the_model_call_remakes_kept_slot_by_code(
    world: World, note_type: str
) -> None:
    """While the model picks Kepa Rice (main item rice) for Wednesday lunch, a person adds an
    open note against rice from another connection: `exclude_item` (rule 6) or `item_out`
    (rule 2, a staple marked out). No meal, day or swap changed, so the slot is kept and the
    week's state is as step 1 read it, but the model's pick now breaks a rule under a fresh
    `load_context`: the job re-makes the kept slot by code fill on the database as it is now
    and stores that plan (6.6 step 3, 16.5: rules are re-checked in code before a write)."""
    kepa = world.ids["Kepa Rice"]

    def person_adds_a_note() -> None:
        other = sqlite3.connect(world.db_path, timeout=5)
        try:
            other.execute(
                "INSERT INTO notes (text, type, payload, effective_from, expires_on,"
                " created_by_role) VALUES ('synthetic note', ?, ?, ?, ?, 'k')",
                (note_type, json.dumps({"item": "rice"}), TUE.isoformat(), SUN.isoformat()),
            )
            other.commit()
        finally:
            other.close()

    client = FakeClient(_answer([(WED, "lunch", kepa, [], CLEAN_REASON)]), person_adds_a_note)
    llm = world.llm.LLM(world.db_path, client)
    conn = world.connect()
    try:
        before = _meals(conn)
        plans_before = _count(conn, "SELECT COUNT(*) FROM plans")
    finally:
        conn.close()

    out = _run(world, TUE_8PM, llm=llm)

    assert len(client.messages.created) == 1, "setup: the model was called once"
    assert dict(out.failing) == {"lunch": ("excluded_item",)}, (
        f"W3: step 1 read only Wednesday lunch as failing (the flour note); {out.failing}"
    )
    assert tuple(out.stale) == (), (
        f"W3: Wednesday lunch was not touched, so it is not stale; stale {out.stale}"
    )
    assert tuple(out.replanned) == ("lunch",), f"W3: replanned {out.replanned}"
    assert isinstance(out.plan_version, int) and out.plan_version > 1

    conn = world.connect()
    try:
        after = _meals(conn)
        # Only Wednesday lunch may change: Wednesday dinner (Dumo Pongal, rice) now breaks
        # the new note too, but it was not failing at step 1, so the check leaves it.
        _unchanged_except(before, after, [_key(WED, "lunch")], f"{note_type} note added")
        new = after[_key(WED, "lunch")]
        assert new["dish_id"] != kepa, (
            f"W3: the model's pick (Kepa Rice) breaks the {note_type} note on rice added during"
            " the model call; the kept slot must be re-made by code fill under a fresh context"
            f" and that plan stored; got {new}"
        )
        assert new["reason"] != CLEAN_REASON, (
            "W3: the code plan is stored, not the model's reason for a pick it dropped"
        )
        assert new["status"] == "planned" and new["plan_version"] == out.plan_version
        assert new["row_version"] == 2, "W3: the slot is rewritten in place (row_version + 1)"

        assert _count(conn, "SELECT COUNT(*) FROM plans") == plans_before + 1
        events = _plan_events(conn)
        assert len(events) == 1, f"W3: one plan_generated event, got {len(events)}"
        assert [(s["date"], s["slot"]) for s in events[0]["slots"]] == [(WED.isoformat(), "lunch")]
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["id"] == out.run_id
        assert runs[0]["outcome"] == out.outcome
        assert out.outcome.startswith("fallback:") and "filled_by_code" in out.outcome, (
            f"W3: the stored plan is a code fill (6.5); outcome {out.outcome!r}"
        )

        ctx = world.rules.load_context(conn, WED)
    finally:
        conn.close()
    current = [
        world.rules.Meal(
            date=date.fromisoformat(k[0]), slot=k[1], position=k[2], dish_id=r["dish_id"]
        )
        for k, r in after.items()
        if r["status"] not in ("skipped", "replaced") and WED.isoformat() <= k[0] <= SUN.isoformat()
    ]
    # Other slots may break the new note (they were not failing at step 1); judge only
    # Wednesday lunch, and any repeat gap its new dish makes with a later meal.
    left = [
        v
        for v in world.rules.check(current, ctx)
        if v.rule != 4
        and (
            (v.date == WED and v.slot == "lunch")
            or (v.code == "repeat_gap" and v.dish_id == new["dish_id"])
        )
    ]
    assert left == [], (
        f"W3: the stored Wednesday lunch breaks a rule under the {note_type} note: {left}"
    )


@pytest.mark.parametrize(
    ("at", "expected_day"),
    [
        (datetime(2026, 12, 14, 20, 0, tzinfo=IST), TUE),  # Monday checks Tuesday
        (datetime(2026, 12, 18, 20, 0, tzinfo=IST), SAT),  # Friday checks Saturday
        # 00:30 IST Wednesday is still Tuesday in UTC: today is the IST date.
        (datetime(2026, 12, 15, 19, 0, tzinfo=UTC), THU),
    ],
    ids=["monday", "friday", "ist_date"],
)
def test_W3_day_checked_is_tomorrow_in_ist(world: World, at: datetime, expected_day: date) -> None:
    out = _run(world, at)
    assert out.day == expected_day, f"W3: at {at.isoformat()} the day checked is {expected_day}"


@pytest.mark.parametrize(
    "at",
    [datetime(2026, 12, 19, 20, 0, tzinfo=IST), datetime(2026, 12, 20, 20, 0, tzinfo=IST)],
    ids=["saturday", "sunday"],
)
def test_W3_weekend_run_does_nothing(world: World, at: datetime) -> None:
    conn = world.connect()
    try:
        before = _meals(conn)
    finally:
        conn.close()
    out = _run(world, at)
    assert out.day is None, f"W3: Saturday and Sunday runs check nothing; day {out.day}"
    assert out.plan_version is None and out.run_id is None
    conn = world.connect()
    try:
        _unchanged_except(before, _meals(conn), [], "weekend run")
        assert _runs(conn) == [], "W3: a weekend run writes no runs row"
        assert _plan_events(conn) == []
    finally:
        conn.close()


def test_W3_dropped_side_becomes_replaced_not_deleted(world_side: World) -> None:
    world = world_side
    conn = world.connect()
    try:
        before = _meals(conn)
    finally:
        conn.close()

    out = _run(world, TUE_8PM)

    assert tuple(out.replanned) == ("lunch",)
    conn = world.connect()
    try:
        after = _meals(conn)
        _unchanged_except(
            before, after, [_key(WED, "lunch", 0), _key(WED, "lunch", 1)], "side dropped"
        )
        side = after.get(_key(WED, "lunch", 1))
        assert side is not None, "W3: a dropped side is kept, never deleted (section 4)"
        assert side["dish_id"] == world.ids[SIDE]
        assert side["status"] == "replaced", (
            f"W3: code fill gives an untagged main no side, so the old side is replaced; {side}"
        )
        assert side["plan_version"] == out.plan_version and side["row_version"] == 2
        assert after[_key(WED, "lunch", 0)]["status"] == "planned"
        assert after[_key(WED, "lunch", 0)]["row_version"] == 2
    finally:
        conn.close()


# =========================================================================================
# W3: the shared slot rewrite and the planner functions
# =========================================================================================


def test_W3_new_plan_version_inserts_a_plans_row(world: World) -> None:
    planner = _planner()
    conn = world.connect()
    try:
        with world.clock.frozen(TUE_8PM):
            version = planner.new_plan_version(conn, job="daily_check")
        row = conn.execute(
            "SELECT job, inputs, created_at FROM plans WHERE version = ?", (version,)
        ).fetchone()
        assert row is not None and row[0] == "daily_check"
        assert json.loads(row[1]) == {}, "W3: inputs None is stored as {}"
        stamp = datetime.fromisoformat(row[2].replace("Z", "+00:00"))
        assert stamp == TUE_8PM, f"W3: created_at comes from clock.now(); got {row[2]}"
        assert _count(conn, "SELECT COUNT(*) FROM events") == 0, "W3: new_plan_version: no event"
        conn.rollback()
        assert _count(conn, "SELECT COUNT(*) FROM plans") == 1, "W3: it must not commit"
    finally:
        conn.close()


def test_W3_write_slot_rewrites_in_place_and_marks_dropped_rows_replaced(world: World) -> None:
    planner = _planner()
    Meal = world.rules.Meal
    kepa, side, side2 = world.ids["Kepa Rice"], world.ids[SIDE], world.ids[SIDE_2]
    conn = world.connect()
    try:
        before = _meals(conn)
        v2 = planner.new_plan_version(conn, job="test_rewrite")
        planner.write_slot(
            conn,
            WED,
            "dinner",
            [Meal(WED, "dinner", 0, kepa), Meal(WED, "dinner", 1, side)],
            plan_version=v2,
            reason=CLEAN_REASON,
        )
        after = _meals(conn)
        _unchanged_except(
            before, after, [_key(WED, "dinner", 0), _key(WED, "dinner", 1)], "write_slot"
        )
        main = after[_key(WED, "dinner", 0)]
        assert (main["dish_id"], main["plan_version"], main["row_version"]) == (kepa, v2, 2)
        assert (main["status"], main["locked"], main["reason"]) == ("planned", 0, CLEAN_REASON)
        added = after[_key(WED, "dinner", 1)]
        assert (added["dish_id"], added["plan_version"], added["row_version"]) == (side, v2, 1)
        assert (added["status"], added["reason"]) == ("planned", None)
        assert _count(conn, "SELECT COUNT(*) FROM events") == 0, "W3: write_slot writes no event"

        # Drop the side: it is kept as `replaced`, with the plan version that dropped it.
        v3 = planner.new_plan_version(conn, job="test_rewrite")
        planner.write_slot(
            conn, WED, "dinner", [Meal(WED, "dinner", 0, kepa)], plan_version=v3, locked=True
        )
        after = _meals(conn)
        dropped = after[_key(WED, "dinner", 1)]
        assert (dropped["status"], dropped["plan_version"], dropped["row_version"]) == (
            "replaced",
            v3,
            2,
        ), f"W3: a dropped position becomes replaced; {dropped}"
        assert dropped["dish_id"] == side
        main = after[_key(WED, "dinner", 0)]
        assert (main["row_version"], main["locked"], main["plan_version"]) == (3, 1, v3)

        # A new side at that position takes the replaced row's key.
        v4 = planner.new_plan_version(conn, job="test_rewrite")
        planner.write_slot(
            conn,
            WED,
            "dinner",
            [Meal(WED, "dinner", 0, kepa), Meal(WED, "dinner", 1, side2)],
            plan_version=v4,
        )
        retaken = _meals(conn)[_key(WED, "dinner", 1)]
        assert (retaken["dish_id"], retaken["status"], retaken["row_version"]) == (
            side2,
            "planned",
            3,
        ), f"W3: a replaced row's key is taken by the new position; {retaken}"

        conn.rollback()
        _unchanged_except(before, _meals(conn), [], "write_slot rollback")
        assert _count(conn, "SELECT COUNT(*) FROM plans") == 1, "W3: write_slot never commits"
    finally:
        conn.close()


def test_W3_write_slot_refuses_bad_input_and_writes_nothing(world: World) -> None:
    planner = _planner()
    Meal = world.rules.Meal
    kepa, side = world.ids["Kepa Rice"], world.ids[SIDE]
    conn = world.connect()
    try:
        version = planner.new_plan_version(conn, job="test_rewrite")
        conn.commit()
        before = _meals(conn)
        bad: dict[str, tuple[date, str, list[Any]]] = {
            "no current rows": (NEXT_MON, "lunch", [Meal(NEXT_MON, "lunch", 0, kepa)]),
            "empty": (WED, "dinner", []),
            "no position 0": (WED, "dinner", [Meal(WED, "dinner", 1, side)]),
            "repeated position": (
                WED,
                "dinner",
                [Meal(WED, "dinner", 0, kepa), Meal(WED, "dinner", 0, side)],
            ),
            "other date": (WED, "dinner", [Meal(THU, "dinner", 0, kepa)]),
            "other slot": (WED, "dinner", [Meal(WED, "lunch", 0, kepa)]),
        }
        for label, (d, s, meals) in bad.items():
            with pytest.raises(ValueError):
                planner.write_slot(conn, d, s, meals, plan_version=version)
            _unchanged_except(before, _meals(conn), [], f"write_slot refused ({label})")
    finally:
        conn.close()


def test_W3_readers_skip_replaced_rows(world: World) -> None:
    planner = _planner()
    side = world.ids[SIDE]
    conn = world.connect()
    try:
        conn.execute(
            "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version,"
            " locked, status, reason) VALUES (?, 'lunch', 1, ?, 1, 2, 0, 'replaced', NULL)",
            (MON.isoformat(), side),
        )
        conn.execute(
            "UPDATE meals SET status = 'skipped' WHERE date = ? AND slot = 'dinner'",
            (FRI.isoformat(),),
        )
        conn.execute(
            "UPDATE meals SET locked = 1 WHERE date = ? AND slot = 'dinner'", (THU.isoformat(),)
        )
        conn.commit()

        week = planner.week_meals(conn, WED)
        got = {(m.date, m.slot, m.position, m.dish_id, bool(m.locked)) for m in week}
        expected = {
            (d, s, 0, world.ids[n], (d, s) == (THU, "dinner"))
            for d, s, n in WEEK
            if (d, s) != (FRI, "dinner")
        }
        assert got == expected, (
            "W3: week_meals is the week's current, not skipped rows (Mon to Sat), with locked;"
            f" got {sorted(got)}"
        )
        assert planner.week_meals(conn, NEXT_MON) == (), "W3: another week has no meals"

        ctx = world.rules.load_context(conn, WED)
        assert side not in {m.dish_id for m in ctx.history}, (
            "W3: load_context history must skip replaced rows (tech-design 6.6)"
        )
    finally:
        conn.close()


def test_W3_failing_slots_and_failing_in(world: World) -> None:
    planner = _planner()
    conn = world.connect()
    try:
        with world.clock.frozen(TUE_8PM):
            assert planner.failing_slots(conn, WED) == {"lunch": ("excluded_item",)}
            assert planner.failing_slots(conn, WED, slots=("dinner",)) == {}
            assert planner.failing_slots(conn, THU) == {"lunch": ("excluded_item",)}
            ctx = world.rules.load_context(conn, WED)
            meals = planner.week_meals(conn, WED)
        assert planner.failing_in(ctx, WED, meals, ("lunch", "dinner")) == {
            "lunch": ("excluded_item",)
        }
        assert planner.failing_in(ctx, WED, meals, ("dinner",)) == {}, (
            "W3: failing_in judges only the slots it is given"
        )
        assert conn.in_transaction is False and conn.total_changes == 0, (
            "W3: failing_slots reads only"
        )
    finally:
        conn.close()


def test_W3_failing_slots_leaves_out_rule_4(world: World) -> None:
    """A perishable nobody plans to use is a week-level rule: not a failing slot."""
    planner = _planner()
    conn = world.connect()
    try:
        conn.execute("DELETE FROM notes")
        conn.execute(
            "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
            " VALUES ('dewpod', 'veg', 3, 1, 0)"
        )
        conn.execute(
            "INSERT INTO pantry_items (item, qty, unit, bought_on, expires_on, status)"
            " VALUES ('dewpod', 1, 'kg', ?, ?, 'in_stock')",
            (MON.isoformat(), THU.isoformat()),
        )
        conn.commit()
        with world.clock.frozen(TUE_8PM):
            ctx = world.rules.load_context(conn, WED)
            meals = planner.week_meals(conn, WED)
            assert any(v.rule == 4 for v in world.rules.check(list(meals), ctx)), (
                "setup: the unused perishable breaks rule 4"
            )
            assert planner.failing_slots(conn, WED) == {}, "W3: rule 4 is left out"
    finally:
        conn.close()


def test_W3_replan_day_refuses_locked_today_and_person_set_slots(world: World) -> None:
    planner = _planner()
    conn = world.connect()
    try:
        conn.execute(
            "UPDATE meals SET locked = 1 WHERE date = ? AND slot = 'dinner'", (WED.isoformat(),)
        )
        conn.execute(
            "UPDATE meals SET status = 'changed' WHERE date = ? AND slot = 'dinner'",
            (THU.isoformat(),),
        )
        conn.commit()
        before = _meals(conn)
        with world.clock.frozen(TUE_8PM):
            for d, s, why in (
                (TUE, "lunch", "today"),
                (MON, "dinner", "earlier"),
                (WED, "dinner", "locked"),
                (THU, "dinner", "changed"),
                (NEXT_MON, "lunch", "no current rows"),
            ):
                with pytest.raises(ValueError):
                    planner.replan_day(conn, d, [s])
                assert _meals(conn) == before, f"W3: replan_day ({why}) wrote something"
    finally:
        conn.close()


def test_W3_replan_day_refuses_a_slot_on_a_skipped_day(world: World) -> None:
    """A slot on a day with `days.skipped_reason` set is not replannable (6.6)."""
    planner = _planner()
    _need(planner, "replannable")
    conn = world.connect()
    try:
        with world.clock.frozen(TUE_8PM):
            assert planner.replannable(conn, WED, "lunch") is True, (
                "setup: Wednesday lunch is replannable before the day is skipped"
            )
        conn.execute(
            "INSERT INTO days (date, told_cook, skipped_reason) VALUES (?, NULL, 'eating_out')",
            (WED.isoformat(),),
        )
        conn.commit()
        before = _meals(conn)
        changes = conn.total_changes
        with world.clock.frozen(TUE_8PM):
            assert planner.replannable(conn, WED, "lunch") is False, (
                "W3: a slot on a skipped day is not replannable"
            )
            for slots in (["lunch"], ["dinner"], ["lunch", "dinner"]):
                with pytest.raises(ValueError):
                    planner.replan_day(conn, WED, slots)
        assert conn.total_changes == changes and _meals(conn) == before, (
            "W3: replan_day on a skipped day wrote something"
        )
    finally:
        conn.close()


def test_W3_replan_day_reads_only_and_code_fill_is_deterministic(world: World) -> None:
    planner = _planner()
    conn = world.connect()
    try:
        with world.clock.frozen(TUE_8PM):
            first = planner.replan_day(conn, WED, ["lunch"])
            second = planner.replan_day(conn, WED, ["lunch"])
        assert conn.total_changes == 0, "W3: replan_day reads only"
    finally:
        conn.close()
    key = [(m.date, m.slot, m.position, m.dish_id) for m in first.meals]
    assert key == [(m.date, m.slot, m.position, m.dish_id) for m in second.meals], (
        "W3: with call=None the replan is deterministic (B8 renders, then applies)"
    )
    assert {(m.date, m.slot) for m in first.meals} == {(WED, "lunch")}, (
        f"W3: replan_day plans only the slots asked for; meals {key}"
    )
    assert [(sp.date, sp.slot) for sp in first.slots] == [(WED, "lunch")]
    mains = [m.dish_id for m in first.meals if m.position == 0]
    assert len(mains) == 1 and mains[0] in {world.ids[n] for n in WED_LUNCH_OK}, (
        f"W3: the replan picks a main that passes every rule around the locked week; {mains}"
    )


def test_W3_replan_day_passes_the_model_and_the_week_as_locked(world: World) -> None:
    planner = _planner()
    mura = world.ids["Mura Kanji"]
    call = FakeCall(_answer([(WED, "lunch", mura, [], CLEAN_REASON)]))
    conn = world.connect()
    try:
        with world.clock.frozen(TUE_8PM):
            result = planner.replan_day(conn, WED, ["lunch"], call=call)
    finally:
        conn.close()
    assert call.calls == 1, f"W3: replan_day reaches the model through call; {call.calls} calls"
    assert [m.dish_id for m in result.meals if m.position == 0] == [mura]
    assert result.slots[0].reason == CLEAN_REASON and result.slots[0].filled_by_code is False


def test_W3_store_replan_keeps_old_meals_for_an_unfilled_slot(world: World) -> None:
    planner = _planner()
    conn = world.connect()
    try:
        with world.clock.frozen(TUE_8PM):
            real = planner.replan_day(conn, WED, ["lunch"])
        sp = real.slots[0]
        empty_slot = planner.SlotPlan(
            date=sp.date,
            slot=sp.slot,
            chosen=(),
            reason=None,
            candidates=sp.candidates,
            rule_failures=sp.rule_failures,
            retries=sp.retries,
            relaxations=sp.relaxations,
            filled_by_code=sp.filled_by_code,
        )
        unfilled = planner.PlanResult(
            meals=[],
            slots=[empty_slot],
            unfilled=[(WED, "lunch")],
            violations=[],
            fallback=("unfilled",),
            retries=0,
        )
        before = _meals(conn)
        with world.clock.frozen(TUE_8PM):
            version = planner.store_replan(conn, unfilled, job="daily_check")
        _unchanged_except(before, _meals(conn), [], "unfilled slot")
        assert conn.execute("SELECT job FROM plans WHERE version = ?", (version,)).fetchone() == (
            "daily_check",
        )
        events = _plan_events(conn)
        assert len(events) == 1 and events[0]["plan_version"] == version
        assert events[0]["slots"][0]["chosen"] == []
        conn.rollback()
        assert _count(conn, "SELECT COUNT(*) FROM plans") == 1, "W3: store_replan never commits"
        assert _plan_events(conn) == []

        # And a filled result rewrites the slot through write_slot.
        with world.clock.frozen(TUE_8PM):
            version = planner.store_replan(conn, real, job="daily_check")
        row = _meals(conn)[_key(WED, "lunch")]
        assert row["plan_version"] == version and row["row_version"] == 2
        assert row["dish_id"] == real.slots[0].chosen[0]
        inputs = json.loads(
            conn.execute("SELECT inputs FROM plans WHERE version = ?", (version,)).fetchone()[0]
        )
        assert inputs.get("slots") == 1 and "fallback" in inputs, f"W3: plans.inputs {inputs}"
    finally:
        conn.close()


# =========================================================================================
# W3: the kitchen never shows a replaced row
# =========================================================================================


def test_W3_kitchen_week_json_skips_replaced_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    secret = secrets.token_hex(32)
    monkeypatch.setenv("KITCHEN_SECRET", secret)
    monkeypatch.setenv("LADLE_MEDIA_DIR", str(tmp_path / "media"))
    world = _make_world(tmp_path, monkeypatch)
    (tmp_path / "media").mkdir()
    # week.json reads the real clock (K2), so the row goes on the real IST tomorrow.
    tomorrow = (datetime.now(UTC).astimezone(IST) + timedelta(days=1)).date().isoformat()
    main, side, kept = world.ids["Kepa Rice"], world.ids[SIDE], world.ids[SIDE_2]
    conn = world.connect()
    try:
        conn.execute(
            "INSERT INTO plans (version, created_at, job, inputs)"
            " VALUES (1, '2026-12-13T15:30:00+00:00', 'week_plan', '{}')"
        )
        for pos, dish, status in (
            (0, main, "planned"),
            (1, side, "replaced"),
            (2, kept, "planned"),
        ):
            try:
                conn.execute(
                    "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version,"
                    " locked, status, reason) VALUES (?, 'dinner', ?, ?, 1, 1, 0, ?, NULL)",
                    (tomorrow, pos, dish, status),
                )
            except sqlite3.IntegrityError as exc:
                pytest.fail(f"W3: meals.status does not accept 'replaced' (migration 007): {exc}")
        conn.commit()
    finally:
        conn.close()

    with monkeypatch.context() as m:
        m.setenv(DB_ENV, str(world.db_path))
        _purge_app_modules(m)
        module = importlib.import_module("app.main")
        with TestClient(module.app, base_url=BASE_URL, follow_redirects=False) as client:
            assert client.get(f"/k/{secret}").status_code == 303, "setup: pairing"
            response = client.get("/kitchen/week.json")
    assert response.status_code == 200, f"setup: week.json answered {response.status_code}"
    days = {d["date"]: d for d in response.json()["days"]}
    listed = [dish["dish_id"] for dish in days[tomorrow]["dinner"]]
    assert listed == [main, kept], (
        f"W3: week.json must leave out the replaced side (6.6, 8.3); dinner lists {listed}"
    )


# =========================================================================================
# W3: eval step daily_check (16.7)
# =========================================================================================


def _load_runner() -> ModuleType:
    if not RUN_PY.is_file():
        pytest.fail("W3: evals/run.py does not exist (E0)")
    name = f"ladle_p4_run_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, RUN_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _case_data(world: World) -> dict[str, Any]:
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    dishes = [dict(d, id=world.ids[d["name_en"]]) for d in catalog["dishes"]]
    return {
        "monday": MON.isoformat(),
        "day": WED.isoformat(),
        "catalog": {"dishes": dishes},
        "items": [{"item": i, "perishable": False, "always_stocked": True} for i in STAPLES],
        "pantry": [],
        "notes": [
            {
                "id": 1,
                "type": "exclude_item",
                "payload": {"item": "flour"},
                "effective_from": TUE.isoformat(),
                "expires_on": SUN.isoformat(),
            }
        ],
        "history": [],
        "locked": [],
        "stored": [
            {"date": d.isoformat(), "slot": s, "position": 0, "dish_id": world.ids[n]}
            for d, s, n in WEEK
        ],
    }


def test_W3_eval_step_daily_check(world: World) -> None:
    run = _load_runner()
    step = run.STEPS.get("daily_check")
    assert step is not None, "W3: evals/run.py STEPS has no daily_check step (tech-design 6.6)"
    assert step.purpose == "daily_check" and step.prompt == "week_plan"
    assert step.set_file == "daily_check/evenings.jsonl"
    metrics = ("fixes_only_what_broke", "locked_meals_untouched", "reasons_true")
    assert tuple(step.metrics) == metrics, (
        f"W3: the step's metrics are named after evals/bars.yaml daily_check; {step.metrics}"
    )

    case = run.Case(id="c1", held_out=False, data=_case_data(world))
    kepa = world.ids["Kepa Rice"]

    good = FakeCall(_answer([(WED, "lunch", kepa, [], CLEAN_REASON)]))
    scores = step.score_case(case, step.run_case(good, case))
    assert good.calls >= 1, "W3: the step reaches the model through the CaseCall"
    assert dict(scores) == {
        "fixes_only_what_broke": True,
        "locked_meals_untouched": True,
        "reasons_true": True,
    }

    # The pick is kept (it passes every rule) but its reason names another catalog dish.
    false_reason = "Better than Dumo Pongal tonight."
    lying = FakeCall(_answer([(WED, "lunch", kepa, [], false_reason)]))
    scores = step.score_case(case, step.run_case(lying, case))
    assert dict(scores) == {
        "fixes_only_what_broke": True,
        "locked_meals_untouched": True,
        "reasons_true": False,
    }


def test_W3_eval_step_daily_check_locked_slot_is_untouched(world: World) -> None:
    """A case whose Wednesday dinner is locked (6.6: locked meals go in `locked`, and the
    step judges only the day's slots with no locked meal). The failing lunch is fixed and the
    locked dinner is never in the replan's output, even when the model names it too."""
    run = _load_runner()
    step = run.STEPS.get("daily_check")
    assert step is not None, "W3: evals/run.py STEPS has no daily_check step (tech-design 6.6)"

    data = _case_data(world)
    dumo = world.ids["Dumo Pongal"]
    locked = [m for m in data["stored"] if (m["date"], m["slot"]) == (WED.isoformat(), "dinner")]
    assert [m["dish_id"] for m in locked] == [dumo]
    data["stored"] = [m for m in data["stored"] if m not in locked]
    data["locked"] = locked
    case = run.Case(id="c2", held_out=False, data=data)

    kepa = world.ids["Kepa Rice"]
    lomi = world.ids["Lomi Dal"]

    good = FakeCall(_answer([(WED, "lunch", kepa, [], CLEAN_REASON)]))
    scores = dict(step.score_case(case, step.run_case(good, case)))
    assert good.calls >= 1, "W3: the step reaches the model through the CaseCall"
    assert scores == {
        "fixes_only_what_broke": True,
        "locked_meals_untouched": True,
        "reasons_true": True,
    }, f"W3: the failing lunch is fixed around the locked dinner; {scores}"

    # The model also tries to rewrite the locked dinner: a slot with a locked meal is never
    # planned (6.5), so no meal of the locked slot is in the replan's output.
    greedy = FakeCall(
        _answer(
            [
                (WED, "lunch", kepa, [], CLEAN_REASON),
                (WED, "dinner", lomi, [], CLEAN_REASON),
            ]
        )
    )
    scores = dict(step.score_case(case, step.run_case(greedy, case)))
    assert scores.get("locked_meals_untouched") is True, (
        f"W3: a locked slot is never in the replan's output; {scores}"
    )

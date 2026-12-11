"""P3 Week plan job and usual haul (GitHub issue #30, specs/issues.md P3).

Criteria (prd 12 "Week and planner"); each test name carries its ID:

    W10  Unit: Sunday 21:00 with no bill and an empty pantry -> plan made from the usual haul
         list, and one fallback message.  (P3 owns the plan part; the message is P5's, which
         reads the run's `runs.outcome`, so here the outcome must name the cause, `no_bill`.)
    W11  Integration: a confirmed plan_now on an empty week -> 12 slots planned.  (The proposal
         and its Confirm are B9's; P3 owns `week_plan.plan_now`, which B9's Confirm calls.)

prd 5.1 step 2: Sunday 9 PM, the week plan is made from the existing pantry, plus the usual
weekly haul when no bill came in. prd 5.3: model pick, rules re-checked in code.

Interface contract: tech-design 6.8 (with the 6.3 sentence on `load_context(assume_haul=)`,
6.5 P2, 6.6 P4, 7.1 F3, 6.1 F5):

    app/week_plan.py
        target_week(today) -> date
        open_slots(conn) -> list[tuple[date, str]]
        run(db_path, *, llm=None, job="week_plan") -> Outcome(monday, planned, stale,
                                                             plan_version, run_id, outcome, bill)
        plan(db_path)            (job `week_plan` in jobs.JOBS, module in jobs.JOB_MODULES)
        plan_now(db_path, *, llm=None) -> Outcome   (holds jobs.hold("week_plan"))
    app/rules.py
        shop_bill(conn, shop, household_id=1) -> "bill" | "invalid" | "none"
        usual_haul_pantry(conn, shop, household_id=1) -> tuple[PantryItem, ...]
        load_context(conn, start, household_id=1, *, assume_haul=True)
    app/planner.py
        store_week(conn, result, *, job, run_id=None, inputs=None, household_id=1) -> int
    app/jobs.py
        hold(name)   non-blocking context manager, raises JobBusy

W10 and W11 are tested as the 6.8 contract they rest on: which week and slots a run plans,
how the shop bill is read, the assumed haul (in the planning context only, never in
`pantry_items`, and still assumed for the rest of the week until a bill arrives), what a run
writes (plans, meals, plan_generated, runs) and never changes, and the stale and changed-input
rules around the model call.

Fixtures: acceptance/fixtures/p3/catalog.json and usual_haul.json (synthetic, invented dish
and vegetable names). Staples rice, lentils, oil and flour are always in stock; the tracked
vegetables (zorbeet, plumroot, frostleaf, quillpod, mistcorn) are in stock only through the
assumed haul, so a plan that uses them was made from the usual haul. The pantry is empty in
every test. The database is made by booting F1's app and importing both files with F4's
script; items, purchases and meals are inserted with SQL in the section 4 columns. The model
is faked as an SDK client under the real `app.llm.LLM` (no network; H7 fails the run otherwise).

Dates: shop day Sun 2026-12-13; planned week Mon 2026-12-14 to Sat 2026-12-19; the Sunday job
runs at Sun 13 Dec 21:00 IST. Haul expiries (shop + shelf_days): zorbeet Wed 16, plumroot
Fri 18 (both before the next shop, so rule 4 makes the plan use them), frostleaf Wed 23,
quillpod and mistcorn none.
"""

from __future__ import annotations

import importlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p3"
CATALOG = FIXTURES / "catalog.json"
HAUL = FIXTURES / "usual_haul.json"
IMPORT_SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
DB_ENV = "LADLE_DB_PATH"

IST = timezone(timedelta(hours=5, minutes=30))

SAT_BEFORE = date(2026, 12, 12)
SHOP = date(2026, 12, 13)  # Sunday
MON = date(2026, 12, 14)
TUE = date(2026, 12, 15)
WED = date(2026, 12, 16)
THU = date(2026, 12, 17)
FRI = date(2026, 12, 18)
SAT = date(2026, 12, 19)
SUN = date(2026, 12, 20)
NEXT_MON = date(2026, 12, 21)

SUN_9PM = datetime(2026, 12, 13, 21, 0, tzinfo=IST)
SUN_10AM = datetime(2026, 12, 13, 10, 0, tzinfo=IST)
SAT_NOON = datetime(2026, 12, 12, 12, 0, tzinfo=IST)
WED_10AM = datetime(2026, 12, 16, 10, 0, tzinfo=IST)

WEEK_DAYS = (MON, TUE, WED, THU, FRI, SAT)
WEEK_SLOTS = tuple((d, s) for d in WEEK_DAYS for s in ("lunch", "dinner"))

STAPLES = ("rice", "lentils", "oil", "flour")
# Tracked items: (item, perishable, shelf_days). quillpod has no items row at all.
TRACKED = (
    ("zorbeet", 1, 3),
    ("plumroot", 1, 5),
    ("frostleaf", 1, 10),
    ("mistcorn", 0, None),
)
STAPLE_DISHES = (
    "Amari Rice",
    "Bevo Dal",
    "Cira Kanji",
    "Dumo Pongal",
    "Eli Bowl",
    "Gova Stew",
    "Hiri Plate",
    "Ivu Mash",
)
VEG_DISHES = ("Zorbeet Fry", "Plumroot Curry", "Frostleaf Kootu", "Quillpod Stew", "Mistcorn Upma")

CLEAN_REASON = "Light and quick for a weekday."

# A valid model week when the haul is assumed: zorbeet by Wednesday and plumroot by Friday
# (rule 4), no dish within 3 cook days of itself (rule 3).
MODEL_WEEK_HAUL = (
    "Zorbeet Fry",
    "Plumroot Curry",
    "Amari Rice",
    "Bevo Dal",
    "Cira Kanji",
    "Dumo Pongal",
    "Eli Bowl",
    "Gova Stew",
    "Hiri Plate",
    "Ivu Mash",
    "Amari Rice",
    "Bevo Dal",
)
# A valid model week from staples only (a bill came in, the pantry is empty).
MODEL_WEEK_STAPLES = (
    "Amari Rice",
    "Bevo Dal",
    "Cira Kanji",
    "Dumo Pongal",
    "Eli Bowl",
    "Gova Stew",
    "Hiri Plate",
    "Ivu Mash",
    "Amari Rice",
    "Bevo Dal",
    "Cira Kanji",
    "Dumo Pongal",
)


# --- imports -----------------------------------------------------------------------------


def _purge_app_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def _import(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"P3: cannot import {name} (tech-design 6.8 interface): {exc!r}")


def _need(module: ModuleType, *names: str) -> None:
    missing = [n for n in names if not hasattr(module, n)]
    if missing:
        pytest.fail(f"P3: {module.__name__} lacks {missing} (tech-design 6.8 interface)")


def _rules_fn(world: World, name: str) -> Any:
    _need(world.rules, name)
    return getattr(world.rules, name)


def _week_plan() -> ModuleType:
    module = _import("app.week_plan")
    _need(module, "target_week", "open_slots", "run", "plan", "plan_now", "Outcome")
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
    planner: ModuleType

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def name(self, dish_id: int) -> str:
        return {i: n for n, i in self.ids.items()}[dish_id]


def _boot_app(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a fully migrated database by booting F1's app on it (startup runs migrations)."""
    with monkeypatch.context() as m:
        m.setenv(DB_ENV, str(db_path))
        _purge_app_modules(m)
        try:
            module = importlib.import_module("app.main")
            from fastapi.testclient import TestClient
        except ImportError as exc:
            pytest.fail(f"P3: cannot import app.main to build the fixture database: {exc!r}")
        with TestClient(module.app):
            pass


def _make_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    db_path = tmp_path / "ladle.db"
    _boot_app(db_path, monkeypatch)
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(IMPORT_SCRIPT), str(CATALOG), str(HAUL)],
        cwd=REPO_ROOT,
        env=dict(os.environ, **{DB_ENV: str(db_path)}),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"P3 fixture: catalog import failed:\n{result.stdout}"
    conn = sqlite3.connect(db_path)
    try:
        for item in STAPLES:
            conn.execute(
                "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
                " VALUES (?, 'staple', 180, 0, 1)",
                (item,),
            )
        for item, perishable, shelf in TRACKED:
            conn.execute(
                "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
                " VALUES (?, 'vegetable', ?, ?, 0)",
                (item, shelf, perishable),
            )
        conn.commit()
        ids = {name: i for i, name in conn.execute("SELECT id, name_en FROM dishes")}
        assert _count(conn, "SELECT COUNT(*) FROM pantry_items") == 0, "setup: empty pantry"
        assert _count(conn, "SELECT COUNT(*) FROM usual_haul") == 6, "setup: the usual haul"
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
        planner=_import("app.planner"),
    )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    yield _make_world(tmp_path, monkeypatch)


def _count(conn: sqlite3.Connection, sql: str, *args: Any) -> int:
    return int(conn.execute(sql, args).fetchone()[0])


def _add_purchase(
    conn: sqlite3.Connection,
    *,
    state: str,
    purchased_on: date | None,
    source: str = "photo",
    deleted: int = 0,
) -> int:
    cur = conn.execute(
        "INSERT INTO purchases (source, store, purchased_on, total, state, deleted)"
        " VALUES (?, 'Synthetic Mart', ?, 100.0, ?, ?)",
        (source, purchased_on.isoformat() if purchased_on else None, state, deleted),
    )
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _record(world: World, conn: sqlite3.Connection, at: datetime, type_: str, **kw: Any) -> None:
    with world.clock.frozen(at):
        world.events.record(
            conn,
            {
                "event_id": str(uuid.uuid4()),
                "type": type_,
                "device_role": kw.pop("device_role"),
                "app_version": "0.0.0-test",
                "device_ts": at.isoformat(),
                "payload": kw,
            },
        )


def _add_meal(
    conn: sqlite3.Connection,
    d: date,
    slot: str,
    dish_id: int,
    *,
    position: int = 0,
    status: str = "planned",
    locked: int = 0,
    plan_version: int = 1,
) -> None:
    conn.execute(
        "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version, locked,"
        " status, reason) VALUES (?, ?, ?, ?, ?, 1, ?, ?, 'synthetic')",
        (d.isoformat(), slot, position, dish_id, plan_version, locked, status),
    )


def _seed_plan_v1(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO plans (version, created_at, job, inputs)"
        " VALUES (1, '2026-12-06T15:30:00+00:00', 'week_plan', '{}')"
    )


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


def _key(d: date, slot: str, position: int = 0) -> MealKey:
    return (d.isoformat(), slot, position)


def _plan_events(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT payload, device_role FROM events WHERE type = 'plan_generated' ORDER BY server_ts"
    ).fetchall()
    return [dict(json.loads(p), _device_role=role) for p, role in rows]


def _runs(conn: sqlite3.Connection, kind: str = "week_plan") -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, kind, cap_usd, outcome, ended_at FROM runs WHERE kind = ? ORDER BY id",
            (kind,),
        ).fetchall()
    finally:
        conn.row_factory = None
    return [dict(r) for r in rows]


def _plan_row(conn: sqlite3.Connection, version: int) -> tuple[str, dict[str, Any]]:
    row = conn.execute("SELECT job, inputs FROM plans WHERE version = ?", (version,)).fetchone()
    assert row is not None, f"P3: no plans row for version {version}"
    return row[0], json.loads(row[1])


def _current(conn: sqlite3.Connection, world: World) -> list[Any]:
    """The week's current, not skipped meals as rules.Meal."""
    return [
        world.rules.Meal(
            date=date.fromisoformat(k[0]),
            slot=k[1],
            position=k[2],
            dish_id=r["dish_id"],
            locked=bool(r["locked"]),
        )
        for k, r in _meals(conn).items()
        if r["status"] not in ("skipped", "replaced") and MON.isoformat() <= k[0] <= SAT.isoformat()
    ]


def _assert_rules_pass(world: World, label: str) -> None:
    conn = world.connect()
    try:
        ctx = world.rules.load_context(conn, MON)
        meals = _current(conn, world)
    finally:
        conn.close()
    left = world.rules.check(meals, ctx)
    assert left == [], f"{label}: the stored week breaks hard rules: {left}"


def _dishes_by_slot(conn: sqlite3.Connection, world: World) -> dict[tuple[date, str], str]:
    return {
        (date.fromisoformat(k[0]), k[1]): world.name(r["dish_id"])
        for k, r in _meals(conn).items()
        if k[2] == 0 and r["status"] not in ("skipped", "replaced")
    }


def _haul_rows(world: World) -> set[Any]:
    P = world.rules.PantryItem
    return {
        P("zorbeet", "in_stock", SHOP, SHOP + timedelta(days=3)),
        P("plumroot", "in_stock", SHOP, SHOP + timedelta(days=5)),
        P("frostleaf", "in_stock", SHOP, SHOP + timedelta(days=10)),
        P("quillpod", "in_stock", SHOP, None),  # no items row
        P("mistcorn", "in_stock", SHOP, None),  # no shelf_days
    }


# --- the model ---------------------------------------------------------------------------


def _answer(world: World, names: Sequence[str], slots: Sequence[tuple[date, str]]) -> str:
    return json.dumps(
        {
            "slots": [
                {
                    "date": d.isoformat(),
                    "slot": s,
                    "dish_id": world.ids[n],
                    "side_ids": [],
                    "reason": CLEAN_REASON,
                }
                for (d, s), n in zip(slots, names, strict=True)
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
        if self.on_create is not None and len(self.created) == 1:
            self.on_create()
        return _message(self.text)


class FakeClient:
    """The two SDK methods tech-design 7.1 names; no network."""

    def __init__(self, text: str, on_create: Any = None) -> None:
        self.messages = FakeMessages(text, on_create)


def _other_conn(world: World) -> sqlite3.Connection:
    return sqlite3.connect(world.db_path, timeout=5)


# --- running -----------------------------------------------------------------------------


def _run(world: World, at: datetime, **kwargs: Any) -> Any:
    week_plan = _week_plan()
    with world.clock.frozen(at):
        return week_plan.run(world.db_path, **kwargs)


def _plan_now(world: World, at: datetime, **kwargs: Any) -> Any:
    week_plan = _week_plan()
    with world.clock.frozen(at):
        return week_plan.plan_now(world.db_path, **kwargs)


def _codes(outcome: str) -> list[str]:
    assert outcome.startswith("fallback:"), f"expected a fallback outcome, got {outcome!r}"
    return outcome[len("fallback:") :].split(",")


# =========================================================================================
# W10 / W11: which week and which slots
# =========================================================================================


@pytest.mark.parametrize(
    ("today", "monday"),
    [
        (date(2026, 12, 14), MON),  # Monday
        (date(2026, 12, 16), MON),  # Wednesday
        (date(2026, 12, 18), MON),  # Friday
        (date(2026, 12, 19), NEXT_MON),  # Saturday
        (date(2026, 12, 20), NEXT_MON),  # Sunday
        (date(2026, 12, 13), MON),  # the shop Sunday
        (date(2026, 12, 12), MON),  # the Saturday before
    ],
)
def test_W10_target_week_is_the_week_of_the_next_cook_day(today: date, monday: date) -> None:
    week_plan = _week_plan()
    got = week_plan.target_week(today)
    assert got == monday, f"W10: target_week({today:%a %d %b}) is {monday}, got {got}"


def test_W11_open_slots_are_empty_or_replannable_slots_after_today(world: World) -> None:
    week_plan = _week_plan()
    ids = world.ids
    conn = world.connect()
    try:
        _seed_plan_v1(conn)
        _add_meal(conn, MON, "lunch", ids["Amari Rice"])  # planned, unlocked: open
        _add_meal(conn, MON, "dinner", ids["Bevo Dal"], locked=1)  # locked: not open
        _add_meal(conn, TUE, "lunch", ids["Cira Kanji"])  # swapped (event below): not open
        _add_meal(conn, TUE, "dinner", ids["Dumo Pongal"], status="skipped")  # not open
        _add_meal(conn, WED, "lunch", ids["Eli Bowl"], status="changed")  # not open
        _add_meal(conn, WED, "dinner", ids["Gova Stew"], status="replaced")  # empty: open
        conn.execute(
            "INSERT INTO days (date, told_cook, skipped_reason) VALUES (?, NULL, 'eating_out')",
            (THU.isoformat(),),
        )  # Thursday skipped: neither slot open
        _record(
            world,
            conn,
            datetime(2026, 12, 12, 9, 0, tzinfo=IST),
            "meal_swapped",
            device_role="household",
            date=TUE.isoformat(),
            slot="lunch",
            from_dish=ids["Hiri Plate"],
            to_dish=ids["Cira Kanji"],
            offered_rank=1,
            via="bot",
        )
        conn.commit()

        with world.clock.frozen(SUN_10AM):
            got = list(week_plan.open_slots(conn))
        expected = [
            (MON, "lunch"),
            (WED, "dinner"),
            (FRI, "lunch"),
            (FRI, "dinner"),
            (SAT, "lunch"),
            (SAT, "dinner"),
        ]
        assert got == expected, (
            "W11: open_slots on Sunday: empty (none or only replaced rows) or replannable slots"
            f" of the target week, not locked, swapped, skipped, changed or on a skipped day;"
            f" got {got}"
        )

        with world.clock.frozen(WED_10AM):
            got = list(week_plan.open_slots(conn))
        assert got == [(FRI, "lunch"), (FRI, "dinner"), (SAT, "lunch"), (SAT, "dinner")], (
            f"W11: open_slots on Wednesday leaves out today, earlier days and Thursday; got {got}"
        )

        with world.clock.frozen(datetime(2026, 12, 19, 10, 0, tzinfo=IST)):
            got = list(week_plan.open_slots(conn))
        assert got == [
            (NEXT_MON + timedelta(days=i), s) for i in range(6) for s in ("lunch", "dinner")
        ], f"W11: on Saturday the target is the coming week, all 12 empty; got {got}"
    finally:
        conn.close()


# =========================================================================================
# W10: the shop bill and the usual haul
# =========================================================================================


@pytest.mark.parametrize(
    ("purchases", "expected"),
    [
        ([], "none"),
        ([("stored", SHOP)], "none"),
        ([("extracted", SHOP)], "none"),
        ([("invalid", SHOP)], "invalid"),
        ([("valid", SHOP)], "bill"),
        ([("applied", SHOP)], "bill"),
        ([("invalid", SHOP), ("applied", SAT_BEFORE)], "bill"),
        # Window [shop - 1 day, shop + 6 days]: the Saturday before through the planned Sunday.
        ([("applied", SHOP - timedelta(days=1))], "bill"),
        ([("valid", SHOP - timedelta(days=1))], "bill"),
        ([("applied", SHOP - timedelta(days=2))], "none"),
        ([("applied", SHOP - timedelta(days=3))], "none"),  # last week's bill never counts
        ([("applied", SHOP - timedelta(days=6))], "none"),
        ([("applied", SHOP + timedelta(days=6))], "bill"),
        ([("applied", SHOP + timedelta(days=7))], "none"),
        ([("invalid", SHOP - timedelta(days=3))], "none"),
        ([("invalid", SHOP - timedelta(days=1))], "invalid"),
        ([("invalid", SHOP + timedelta(days=7))], "none"),
        ([("applied", SHOP - timedelta(days=3)), ("invalid", SHOP)], "invalid"),
    ],
)
def test_W10_shop_bill_by_state_and_window(
    world: World, purchases: list[tuple[str, date]], expected: str
) -> None:
    conn = world.connect()
    try:
        for state, on in purchases:
            _add_purchase(conn, state=state, purchased_on=on)
        conn.commit()
        got = _rules_fn(world, "shop_bill")(conn, SHOP)
    finally:
        conn.close()
    assert got == expected, f"W10: shop_bill with purchases {purchases} is {expected}, got {got}"


def test_W10_shop_bill_ignores_deleted_and_note_purchases(world: World) -> None:
    conn = world.connect()
    try:
        _add_purchase(conn, state="applied", purchased_on=SHOP, deleted=1)
        _add_purchase(conn, state="applied", purchased_on=SHOP, source="note")
        conn.commit()
        got = _rules_fn(world, "shop_bill")(conn, SHOP)
    finally:
        conn.close()
    assert got == "none", f"W10: a deleted or note purchase is not a shop bill; got {got}"


@pytest.mark.parametrize("state", ["applied", "invalid"])
def test_W10_shop_bill_counts_only_photo_bills(world: World, state: str) -> None:
    """Only `source = 'photo'` (the veg-shop bill sent to the bot, prd 4.3) is the shop's bill;
    a captured quick-commerce order in the window is not, whatever its state."""
    conn = world.connect()
    try:
        _add_purchase(conn, state=state, purchased_on=SHOP, source="capture")
        conn.commit()
        got = _rules_fn(world, "shop_bill")(conn, SHOP)
        assert got == "none", (
            f"W10: a captured order ({state}, dated the shop day) is not the shop's bill; got {got}"
        )
        _add_purchase(conn, state=state, purchased_on=SHOP)
        conn.commit()
        got = _rules_fn(world, "shop_bill")(conn, SHOP)
    finally:
        conn.close()
    expected = "bill" if state == "applied" else "invalid"
    assert got == expected, f"W10: a photo bill ({state}) on the shop day is {expected}; got {got}"


def test_W10_captured_order_does_not_stop_the_assumed_haul(world: World) -> None:
    conn = world.connect()
    try:
        _add_purchase(conn, state="applied", purchased_on=SHOP, source="capture")
        conn.commit()
    finally:
        conn.close()

    out = _run(world, SUN_9PM)

    assert out.bill == "none", f"W10: a captured order is not the shop's bill; {out.bill!r}"
    assert "no_bill" in _codes(out.outcome), f"W10: outcome {out.outcome!r}"
    conn = world.connect()
    try:
        _job, inputs = _plan_row(conn, out.plan_version)
    finally:
        conn.close()
    assert inputs.get("usual_haul") == SHOP.isoformat(), (
        f"W10: with only a captured order the haul is assumed; plans.inputs {inputs}"
    )


def test_W10_shop_bill_dates_an_undated_purchase_by_its_upload_in_ist(world: World) -> None:
    conn = world.connect()
    try:
        # Uploaded 2026-12-11 19:00 UTC = Sat 12 Dec 00:30 IST: inside [shop - 1, shop + 6].
        inside = _add_purchase(conn, state="applied", purchased_on=None)
        _record(
            world,
            conn,
            datetime(2026, 12, 11, 19, 0, tzinfo=UTC),
            "bill_uploaded",
            device_role="household",
            purchase_id=inside,
            size_kb=10,
        )
        conn.commit()
        assert _rules_fn(world, "shop_bill")(conn, SHOP) == "bill", (
            "W10: a purchase with no purchased_on is dated by the IST date of its earliest"
            " bill_uploaded event (Sat 12 Dec IST, inside the window)"
        )
        conn.execute("UPDATE purchases SET deleted = 1 WHERE id = ?", (inside,))
        # Uploaded 2026-12-11 18:00 UTC = Fri 11 Dec 23:30 IST: outside the window.
        outside = _add_purchase(conn, state="applied", purchased_on=None)
        _record(
            world,
            conn,
            datetime(2026, 12, 11, 18, 0, tzinfo=UTC),
            "bill_uploaded",
            device_role="household",
            purchase_id=outside,
            size_kb=10,
        )
        # purchased_on wins over the event: dated 1 Nov although uploaded in the window.
        old = _add_purchase(conn, state="applied", purchased_on=date(2026, 11, 1))
        _record(
            world,
            conn,
            datetime(2026, 12, 13, 18, 0, tzinfo=IST),
            "bill_uploaded",
            device_role="household",
            purchase_id=old,
            size_kb=10,
        )
        conn.commit()
        got = _rules_fn(world, "shop_bill")(conn, SHOP)
    finally:
        conn.close()
    assert got == "none", (
        "W10: an upload on Fri 11 Dec IST is outside the window, and purchased_on dates a"
        f" purchase before any event does; got {got}"
    )


def test_W10_usual_haul_pantry_is_one_assumed_row_per_tracked_haul_item(world: World) -> None:
    conn = world.connect()
    try:
        rows = _rules_fn(world, "usual_haul_pantry")(conn, SHOP)
    finally:
        conn.close()
    assert isinstance(rows, tuple), f"W10: usual_haul_pantry returns a tuple, got {type(rows)}"
    assert len(rows) == 5 and set(rows) == _haul_rows(world), (
        "W10: one PantryItem(item, 'in_stock', shop, shop + shelf_days) per non-staple haul"
        " item (rice is a staple and left out; no items row or no shelf_days -> no expiry);"
        f" got {rows}"
    )


# =========================================================================================
# W10: the Sunday 21:00 job with no bill and an empty pantry
# =========================================================================================


def test_W10_week_plan_is_a_registered_job(world: World) -> None:
    world.jobs.load_all()
    assert "app.week_plan" in world.jobs.JOB_MODULES, (
        "W10: app.week_plan is not in jobs.JOB_MODULES (tech-design 6.8)"
    )
    assert "week_plan" in world.jobs.JOBS, "W10: job week_plan is not in jobs.JOBS"

    # jobs.run -> week_plan.plan, code only (ANTHROPIC_API_KEY is unset).
    with world.clock.frozen(SUN_9PM):
        world.jobs.run("week_plan", world.db_path)

    conn = world.connect()
    try:
        got = sorted(_dishes_by_slot(conn, world))
        assert got == sorted(WEEK_SLOTS), f"W10: the Sunday job plans all 12 slots; got {got}"
        assert len(_runs(conn)) == 1, "W10: one week_plan runs row"
        assert _count(conn, "SELECT COUNT(*) FROM llm_calls") == 0, (
            "W10: with no ANTHROPIC_API_KEY the job is code only (no model call)"
        )
    finally:
        conn.close()


def test_W10_sunday_no_bill_empty_pantry_plans_from_the_usual_haul(world: World) -> None:
    out = _run(world, SUN_9PM)

    assert out.monday == MON, f"W10: the Sunday run plans the coming week; got {out.monday}"
    assert out.bill == "none", f"W10: no bill was sent; bill {out.bill!r}"
    assert tuple(out.planned) == WEEK_SLOTS, f"W10: 12 slots planned in order; {out.planned}"
    assert tuple(out.stale) == ()
    assert isinstance(out.plan_version, int)
    assert sorted(_codes(out.outcome)) == _codes(out.outcome), "W10: codes are sorted"
    assert set(_codes(out.outcome)) == {"filled_by_code", "no_bill"}, (
        "W10: the outcome P5 reads names the cause (no_bill) and the code fill; got"
        f" {out.outcome!r}"
    )

    conn = world.connect()
    try:
        by_slot = _dishes_by_slot(conn, world)
        assert sorted(by_slot) == sorted(WEEK_SLOTS), f"W10: 12 slots stored; got {by_slot}"
        used = {(d, n) for (d, _s), n in by_slot.items()}
        assert any(n == "Zorbeet Fry" and d <= WED for d, n in used), (
            "W10: the plan is made from the usual haul: zorbeet (assumed bought Sunday, gone"
            f" by Wednesday) must be used by Wednesday (rule 4); plan {by_slot}"
        )
        assert any(n == "Plumroot Curry" and d <= FRI for d, n in used), (
            f"W10: plumroot (assumed, gone by Friday) must be used by Friday; plan {by_slot}"
        )
        assert _count(conn, "SELECT COUNT(*) FROM pantry_items") == 0, (
            "W10: the haul is assumed in the planning context only; pantry_items is never written"
        )

        job, inputs = _plan_row(conn, out.plan_version)
        assert job == "week_plan"
        assert inputs.get("monday") == MON.isoformat(), f"W10: plans.inputs {inputs}"
        assert inputs.get("usual_haul") == SHOP.isoformat(), (
            f"W10: plans.inputs.usual_haul is the shop day when the haul was assumed; {inputs}"
        )
        assert inputs.get("run_id") == out.run_id, f"W10: plans.inputs.run_id; {inputs}"
        for k in ("slots", "retries", "fallback"):
            assert k in inputs, f"W10: plans.inputs keeps store_plan's {k!r}; {inputs}"

        meals = _meals(conn)
        for d, s in WEEK_SLOTS:
            row = meals[_key(d, s)]
            assert row["status"] == "planned" and row["plan_version"] == out.plan_version
            assert row["row_version"] == 1 and row["locked"] == 0, f"W10: new row {row}"
            assert row["reason"], f"W10: the main carries a reason; {row}"

        events = _plan_events(conn)
        assert len(events) == 1, f"W10: one plan_generated event per run; got {len(events)}"
        ev = events[0]
        assert ev["job"] == "week_plan" and ev["plan_version"] == out.plan_version
        assert ev["_device_role"] == "system"
        assert [(s["date"], s["slot"]) for s in ev["slots"]] == [
            (d.isoformat(), s) for d, s in WEEK_SLOTS
        ]

        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["id"] == out.run_id, f"W10: runs {runs}"
        assert runs[0]["cap_usd"] == 0, "W10: without llm the runs row has cap 0"
        assert runs[0]["outcome"] == out.outcome and runs[0]["ended_at"], f"W10: {runs}"
        assert _count(conn, "SELECT COUNT(*) FROM llm_calls") == 0
    finally:
        conn.close()

    _assert_rules_pass(world, "W10")


def test_W10_assumed_haul_never_reaches_the_shopping_list_stock(world: World) -> None:
    _run(world, SUN_9PM)
    shopping = _import("app.shopping")
    conn = world.connect()
    try:
        result = shopping.shopping_list(conn, today=MON)
    finally:
        conn.close()
    haul_entries = {e.item for e in result.veg_shop if "usual_haul" in e.reasons}
    assert {"zorbeet", "plumroot", "frostleaf"} <= haul_entries, (
        "W10: the shopping list reads real stock (assume_haul=False), so the assumed haul is"
        f" still listed to buy; usual_haul entries {sorted(haul_entries)}"
    )


def test_W10_with_a_bill_the_haul_is_not_assumed(world: World) -> None:
    conn = world.connect()
    try:
        _add_purchase(conn, state="applied", purchased_on=SHOP)
        conn.commit()
    finally:
        conn.close()

    out = _run(world, SUN_9PM)

    assert out.bill == "bill", f"W10: a saved bill for the shop; bill {out.bill!r}"
    assert tuple(out.planned) == WEEK_SLOTS
    assert "no_bill" not in out.outcome and "invalid_bill" not in out.outcome, out.outcome
    conn = world.connect()
    try:
        by_slot = _dishes_by_slot(conn, world)
        veg = {k: n for k, n in by_slot.items() if n in VEG_DISHES}
        assert veg == {}, (
            "W10: with a bill, real stock wins (the pantry is empty): no haul vegetable is in"
            f" stock, so no vegetable dish is planned; got {veg}"
        )
        _job, inputs = _plan_row(conn, out.plan_version)
        assert "usual_haul" in inputs and inputs["usual_haul"] is None, f"W10: {inputs}"
    finally:
        conn.close()
    _assert_rules_pass(world, "W10 (bill)")


def test_W10_invalid_bill_assumes_the_haul_and_says_invalid_bill(world: World) -> None:
    conn = world.connect()
    try:
        _add_purchase(conn, state="invalid", purchased_on=SHOP)
        conn.commit()
    finally:
        conn.close()

    out = _run(world, SUN_9PM)

    assert out.bill == "invalid"
    codes = _codes(out.outcome)
    assert "invalid_bill" in codes and "no_bill" not in codes, f"W10: outcome {out.outcome!r}"
    conn = world.connect()
    try:
        _job, inputs = _plan_row(conn, out.plan_version)
        assert inputs.get("usual_haul") == SHOP.isoformat(), f"W10: {inputs}"
        assert any(n == "Zorbeet Fry" for n in _dishes_by_slot(conn, world).values()), (
            "W10: an invalid bill is not in the pantry, so the haul is assumed"
        )
    finally:
        conn.close()


def test_W10_model_plan_from_the_haul_is_stored_with_week_plan_purpose(world: World) -> None:
    client = FakeClient(_answer(world, MODEL_WEEK_HAUL, WEEK_SLOTS))
    llm = world.llm.LLM(world.db_path, client)

    out = _run(world, SUN_9PM, llm=llm)

    assert len(client.messages.created) == 1, "W10: a valid model week needs one call"
    assert out.outcome == "fallback:no_bill", (
        f"W10: the model kept every slot; only the assumed haul is a fallback; {out.outcome!r}"
    )
    request = json.dumps(client.messages.created[0], default=str)
    assert "zorbeet" in request and "plumroot" in request, (
        "W10: the model's input holds the assumed haul (its candidates and perishables)"
    )
    conn = world.connect()
    try:
        by_slot = _dishes_by_slot(conn, world)
        assert [by_slot[k] for k in WEEK_SLOTS] == list(MODEL_WEEK_HAUL), f"W10: {by_slot}"
        assert _meals(conn)[_key(MON, "lunch")]["reason"] == CLEAN_REASON
        calls = conn.execute("SELECT run_id, purpose, prompt_name FROM llm_calls").fetchall()
        assert calls == [(out.run_id, "week_plan", "week_plan")], f"W10: llm_calls {calls}"
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["id"] == out.run_id, f"W10: runs {runs}"
        assert runs[0]["cap_usd"] == pytest.approx(0.20), "W10: llm.start_run('week_plan')"
        assert runs[0]["outcome"] == out.outcome and runs[0]["ended_at"]
    finally:
        conn.close()
    _assert_rules_pass(world, "W10 (model)")


# =========================================================================================
# W10: the rest of the week judges rule 2 against the assumed haul (6.3, 6.8)
# =========================================================================================


def test_W10_load_context_assumes_the_haul_for_the_rest_of_the_week(world: World) -> None:
    _run(world, SUN_9PM)
    haul = _haul_rows(world)
    conn = world.connect()
    try:
        for start in (SHOP, MON, WED, SAT):
            pantry = set(world.rules.load_context(conn, start).pantry)
            assert pantry == haul, (
                f"W10: load_context({start}) adds the haul the week was planned on; {pantry}"
            )
            off = world.rules.load_context(conn, start, assume_haul=False).pantry
            assert tuple(off) == (), f"W10: assume_haul=False reads real stock only; {off}"
        nxt = world.rules.load_context(conn, NEXT_MON).pantry
        assert tuple(nxt) == (), f"W10: another week was not planned from the haul; {nxt}"

        # A newer daily_check plans row does not decide; a newer week plan row does.
        conn.execute(
            "INSERT INTO plans (created_at, job, inputs) VALUES (?, 'daily_check', ?)",
            ("2026-12-15T14:30:00+00:00", json.dumps({"monday": MON.isoformat()})),
        )
        conn.commit()
        assert set(world.rules.load_context(conn, WED).pantry) == haul, (
            "W10: only week_plan and plan_now plans rows decide whether the haul is assumed"
        )
        conn.execute(
            "INSERT INTO plans (created_at, job, inputs) VALUES (?, 'plan_now', ?)",
            (
                "2026-12-15T15:30:00+00:00",
                json.dumps({"monday": MON.isoformat(), "usual_haul": None}),
            ),
        )
        conn.commit()
        assert tuple(world.rules.load_context(conn, WED).pantry) == (), (
            "W10: the newest week_plan / plan_now row for the week has usual_haul null"
        )
    finally:
        conn.close()


def test_W10_a_bill_for_the_shop_ends_the_assumed_haul(world: World) -> None:
    _run(world, SUN_9PM)
    conn = world.connect()
    try:
        assert set(world.rules.load_context(conn, WED).pantry) == _haul_rows(world)
        pid = _add_purchase(conn, state="invalid", purchased_on=SHOP)
        conn.commit()
        assert set(world.rules.load_context(conn, WED).pantry) == _haul_rows(world), (
            "W10: an invalid bill is not a bill: the haul is still assumed"
        )
        conn.execute("UPDATE purchases SET state = 'applied' WHERE id = ?", (pid,))
        conn.commit()
        pantry = world.rules.load_context(conn, WED).pantry
    finally:
        conn.close()
    assert tuple(pantry) == (), (
        f"W10: once the shop's bill is applied, real stock wins over the haul; pantry {pantry}"
    )


# =========================================================================================
# W11: plan_now on an empty week
# =========================================================================================


@pytest.mark.parametrize("at", [SUN_10AM, SAT_NOON], ids=["sunday", "saturday"])
def test_W11_plan_now_on_an_empty_week_plans_12_slots(world: World, at: datetime) -> None:
    out = _plan_now(world, at)

    assert out.monday == MON
    assert tuple(out.planned) == WEEK_SLOTS, f"W11: 12 slots planned; got {out.planned}"
    conn = world.connect()
    try:
        meals = _meals(conn)
        current = {k for k, r in meals.items() if k[2] == 0 and r["status"] == "planned"}
        assert current == {_key(d, s) for d, s in WEEK_SLOTS}, (
            f"W11: one main per slot, Monday to Saturday; got {sorted(current)}"
        )
        job, inputs = _plan_row(conn, out.plan_version)
        assert job == "plan_now", f"W11: plans.job tells plan_now from the Sunday job; {job}"
        assert inputs.get("monday") == MON.isoformat()
        events = _plan_events(conn)
        assert len(events) == 1 and events[0]["job"] == "plan_now", f"W11: {events}"
        assert len(events[0]["slots"]) == 12
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["id"] == out.run_id, (
            f"W11: plan_now writes a runs row of kind week_plan; {runs}"
        )
        assert runs[0]["outcome"] == out.outcome
    finally:
        conn.close()
    _assert_rules_pass(world, "W11")


def test_W11_plan_now_with_the_model_and_a_bill(world: World) -> None:
    conn = world.connect()
    try:
        _add_purchase(conn, state="applied", purchased_on=SHOP)
        conn.commit()
    finally:
        conn.close()
    client = FakeClient(_answer(world, MODEL_WEEK_STAPLES, WEEK_SLOTS))
    llm = world.llm.LLM(world.db_path, client)

    out = _plan_now(world, SUN_10AM, llm=llm)

    assert out.bill == "bill"
    assert tuple(out.planned) == WEEK_SLOTS
    assert out.outcome == "ok", f"W11: model kept every slot, bill present; {out.outcome!r}"
    conn = world.connect()
    try:
        by_slot = _dishes_by_slot(conn, world)
        assert [by_slot[k] for k in WEEK_SLOTS] == list(MODEL_WEEK_STAPLES), f"W11: {by_slot}"
        calls = conn.execute("SELECT run_id, purpose, prompt_name FROM llm_calls").fetchall()
        assert calls == [(out.run_id, "week_plan", "week_plan")], f"W11: llm_calls {calls}"
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["cap_usd"] == pytest.approx(0.20), f"W11: {runs}"
        assert runs[0]["outcome"] == "ok"
        assert _plan_row(conn, out.plan_version)[0] == "plan_now"
    finally:
        conn.close()


def test_W11_plan_now_mid_week_plans_only_slots_after_today(world: World) -> None:
    out = _plan_now(world, WED_10AM)

    expected = tuple((d, s) for d in (THU, FRI, SAT) for s in ("lunch", "dinner"))
    assert out.monday == MON
    assert tuple(out.planned) == expected, f"W11: only Thu to Sat; got {out.planned}"
    conn = world.connect()
    try:
        dated = sorted({k[0] for k in _meals(conn)})
        assert dated == [d.isoformat() for d in (THU, FRI, SAT)], (
            f"W11: today and earlier are never planned; meals dated {dated}"
        )
    finally:
        conn.close()


def test_W11_plan_now_is_refused_while_a_week_plan_runs(world: World) -> None:
    week_plan = _week_plan()
    _need(world.jobs, "hold", "JobBusy")
    with world.clock.frozen(SUN_10AM), world.jobs.hold("week_plan"):
        with pytest.raises(world.jobs.JobBusy):
            week_plan.plan_now(world.db_path)
        with pytest.raises(world.jobs.JobBusy):
            world.jobs.run("week_plan", world.db_path)
    conn = world.connect()
    try:
        assert _count(conn, "SELECT COUNT(*) FROM meals") == 0, "W11: JobBusy writes nothing"
        assert _count(conn, "SELECT COUNT(*) FROM plans") == 0
        assert _runs(conn) == [], "W11: JobBusy writes no runs row"
    finally:
        conn.close()

    # The lock is released after plan_now: two in a row both run.
    _plan_now(world, SUN_10AM)
    _plan_now(world, SUN_10AM)
    conn = world.connect()
    try:
        assert len(_runs(conn)) == 2, "W11: plan_now releases the week_plan lock"
    finally:
        conn.close()


def test_W11_plan_now_holds_the_week_plan_lock(world: World) -> None:
    """While plan_now's model call is in flight, a second week plan is refused at once."""
    week_plan = _week_plan()
    busy: list[str] = []

    def second_run() -> None:
        def try_once() -> None:
            try:
                world.jobs.run("week_plan", world.db_path)
            except world.jobs.JobBusy:
                busy.append("busy")

        t = threading.Thread(target=try_once)
        t.start()
        t.join(timeout=30)

    client = FakeClient(_answer(world, MODEL_WEEK_HAUL, WEEK_SLOTS), second_run)
    llm = world.llm.LLM(world.db_path, client)
    with world.clock.frozen(SUN_10AM):
        week_plan.plan_now(world.db_path, llm=llm)
    assert busy == ["busy"], "W11: jobs.run('week_plan') during plan_now must raise JobBusy"


# =========================================================================================
# W10 / W11: reruns and what a run never changes
# =========================================================================================


def test_W11_rerun_replans_only_unlocked_slots_in_place(world: World) -> None:
    first = _run(world, SUN_9PM)
    conn = world.connect()
    try:
        before = _meals(conn)
    finally:
        conn.close()

    second = _plan_now(world, WED_10AM)

    later = tuple((d, s) for d in (THU, FRI, SAT) for s in ("lunch", "dinner"))
    assert tuple(second.planned) == later, f"W11: the rerun replans Thu to Sat; {second.planned}"
    assert second.plan_version != first.plan_version
    conn = world.connect()
    try:
        after = _meals(conn)
        assert set(after) == set(before), (
            "W11: a rerun rewrites slots in place; no rows added or removed"
        )
        for key, row in before.items():
            if key[0] <= WED.isoformat():
                assert after[key] == row, f"W11: {key} (today or earlier) changed: {after[key]}"
            else:
                assert after[key]["row_version"] == 2, f"W11: rewritten in place; {after[key]}"
                assert after[key]["plan_version"] == second.plan_version
        assert len(_plan_events(conn)) == 2
        assert len(_runs(conn)) == 2
        assert _count(conn, "SELECT COUNT(*) FROM pantry_items") == 0
    finally:
        conn.close()
    _assert_rules_pass(world, "W11 (rerun)")


def test_W10_run_never_changes_locked_swapped_skipped_or_changed_slots(world: World) -> None:
    ids = world.ids
    conn = world.connect()
    try:
        _seed_plan_v1(conn)
        _add_meal(conn, MON, "lunch", ids["Amari Rice"], locked=1)
        _add_meal(conn, TUE, "dinner", ids["Bevo Dal"])  # swapped by event
        _add_meal(conn, WED, "lunch", ids["Cira Kanji"], status="skipped")
        _add_meal(conn, THU, "lunch", ids["Dumo Pongal"], status="changed")
        _add_meal(conn, SAT, "dinner", ids["Eli Bowl"], status="replaced")  # empty slot
        conn.execute(
            "INSERT INTO days (date, told_cook, skipped_reason) VALUES (?, NULL, 'guests')",
            (FRI.isoformat(),),
        )
        _record(
            world,
            conn,
            datetime(2026, 12, 12, 9, 0, tzinfo=IST),
            "meal_swapped",
            device_role="household",
            date=TUE.isoformat(),
            slot="dinner",
            from_dish=ids["Hiri Plate"],
            to_dish=ids["Bevo Dal"],
            offered_rank=1,
            via="bot",
        )
        conn.commit()
        before = _meals(conn)
    finally:
        conn.close()

    out = _run(world, SUN_9PM)

    expected = (
        (MON, "dinner"),
        (TUE, "lunch"),
        (WED, "dinner"),
        (THU, "dinner"),
        (SAT, "lunch"),
        (SAT, "dinner"),
    )
    assert tuple(out.planned) == expected, f"W10: planned {out.planned}"
    conn = world.connect()
    try:
        after = _meals(conn)
        for key in (
            _key(MON, "lunch"),
            _key(TUE, "dinner"),
            _key(WED, "lunch"),
            _key(THU, "lunch"),
        ):
            assert after[key] == before[key], f"W10: {key} changed: {after[key]}"
        assert not any(k[0] == FRI.isoformat() for k in after), "W10: skipped Friday planned"
        sat_dinner = after[_key(SAT, "dinner")]
        assert sat_dinner["status"] == "planned" and sat_dinner["plan_version"] == (
            out.plan_version
        ), f"W10: a slot with only a replaced row is empty and gets planned; {sat_dinner}"
        assert _count(conn, "SELECT COUNT(*) FROM pantry_items") == 0
    finally:
        conn.close()
    _assert_rules_pass(world, "W10 (around fixed slots)")


def test_W11_no_open_slot_writes_no_plan_and_calls_no_model(world: World) -> None:
    _run(world, SUN_9PM)
    client = FakeClient(_answer(world, MODEL_WEEK_HAUL, WEEK_SLOTS))
    llm = world.llm.LLM(world.db_path, client)
    conn = world.connect()
    try:
        conn.execute("UPDATE meals SET locked = 1")
        conn.commit()
        before = _meals(conn)
        plans_before = _count(conn, "SELECT COUNT(*) FROM plans")
    finally:
        conn.close()

    out = _plan_now(world, datetime(2026, 12, 13, 21, 30, tzinfo=IST), llm=llm)

    assert tuple(out.planned) == () and out.plan_version is None, f"W11: {out}"
    assert out.outcome == "ok", f"W11: the run planned no slot -> ok; {out.outcome!r}"
    assert client.messages.created == [], "W11: no open slot means no model call"
    conn = world.connect()
    try:
        assert _meals(conn) == before
        assert _count(conn, "SELECT COUNT(*) FROM plans") == plans_before
        assert len(_plan_events(conn)) == 1, "W11: no plan_generated for an empty run"
        runs = _runs(conn)
        assert len(runs) == 2 and runs[-1]["id"] == out.run_id, (
            f"W11: every run writes one runs row; {runs}"
        )
        assert runs[-1]["outcome"] == "ok"
    finally:
        conn.close()


# =========================================================================================
# W10 / W11: changes made while the model is thinking (6.8 step 3, 16.5)
# =========================================================================================


def test_W11_slot_taken_during_the_model_call_is_stale(world: World) -> None:
    zorbeet = world.ids["Zorbeet Fry"]

    def person_locks_monday_lunch() -> None:
        other = _other_conn(world)
        try:
            other.execute(
                "INSERT INTO plans (version, created_at, job, inputs)"
                " VALUES (900, '2026-12-13T05:00:00+00:00', 'swap', '{}')"
            )
            _add_meal(other, MON, "lunch", zorbeet, locked=1, plan_version=900)
            other.commit()
        finally:
            other.close()

    client = FakeClient(_answer(world, MODEL_WEEK_HAUL, WEEK_SLOTS), person_locks_monday_lunch)
    llm = world.llm.LLM(world.db_path, client)

    out = _plan_now(world, SUN_10AM, llm=llm)

    assert len(client.messages.created) >= 1, "setup: the model was called"
    assert tuple(out.stale) == ((MON, "lunch"),), f"W11: the taken slot is stale; {out.stale}"
    assert tuple(out.planned) == WEEK_SLOTS[1:], f"W11: the other 11 slots; {out.planned}"
    conn = world.connect()
    try:
        row = _meals(conn)[_key(MON, "lunch")]
        assert row["plan_version"] == 900 and row["locked"] == 1 and row["row_version"] == 1, (
            f"W11: the person's meal survives the run; {row}"
        )
        ev = _plan_events(conn)
        assert len(ev) == 1 and (MON.isoformat(), "lunch") not in {
            (s["date"], s["slot"]) for s in ev[0]["slots"]
        }, "W11: plan_generated holds only the stored slots"
    finally:
        conn.close()
    _assert_rules_pass(world, "W11 (stale)")


def test_W10_bill_saved_during_the_model_call_remakes_the_plan_by_code(world: World) -> None:
    """The model plans from the haul; meanwhile the shop's bill is applied (the pantry stays
    empty). The input state changed, so the slots are re-made by code from the database as it
    is now: a fresh shop_bill (bill), no haul, so no haul vegetable dish is written."""

    def bill_arrives() -> None:
        other = _other_conn(world)
        try:
            _add_purchase(other, state="applied", purchased_on=SHOP)
            other.commit()
        finally:
            other.close()

    client = FakeClient(_answer(world, MODEL_WEEK_HAUL, WEEK_SLOTS), bill_arrives)
    llm = world.llm.LLM(world.db_path, client)

    out = _run(world, SUN_9PM, llm=llm)

    assert len(client.messages.created) >= 1, "setup: the model was called"
    assert tuple(out.planned) == WEEK_SLOTS
    conn = world.connect()
    try:
        by_slot = _dishes_by_slot(conn, world)
        veg = {k: n for k, n in by_slot.items() if n in VEG_DISHES}
        assert veg == {}, (
            "W10: the model's picks assumed the haul, but a bill arrived before the write; the"
            f" plan must be re-made by code from real stock (empty); got {veg}"
        )
        assert _meals(conn)[_key(MON, "lunch")]["reason"] != CLEAN_REASON, (
            "W10: the code plan is stored, not the model's reasons"
        )
        _job, inputs = _plan_row(conn, out.plan_version)
        assert inputs.get("usual_haul", "missing") is None, (
            f"W10: the stored plan did not assume the haul; plans.inputs {inputs}"
        )
        assert "no_bill" not in out.outcome, (
            f"W10: the stored plan did not assume the haul, so no no_bill; {out.outcome!r}"
        )
        assert _count(conn, "SELECT COUNT(*) FROM pantry_items") == 0
    finally:
        conn.close()
    _assert_rules_pass(world, "W10 (bill during call)")


def test_W10_note_added_during_the_model_call_is_honoured(world: World) -> None:
    """A note excluding a dish the model picked arrives during the call: nothing is written
    from inputs that no longer hold (16.5), so that dish is not stored."""

    def note_arrives() -> None:
        other = _other_conn(world)
        try:
            other.execute(
                "INSERT INTO notes (text, type, payload, effective_from, expires_on,"
                " created_by_role) VALUES ('synthetic note', 'exclude_dish', ?, ?, ?, 'w')",
                (
                    json.dumps({"dish_id": world.ids["Gova Stew"]}),
                    SHOP.isoformat(),
                    SUN.isoformat(),
                ),
            )
            other.commit()
        finally:
            other.close()

    client = FakeClient(_answer(world, MODEL_WEEK_HAUL, WEEK_SLOTS), note_arrives)
    llm = world.llm.LLM(world.db_path, client)

    out = _run(world, SUN_9PM, llm=llm)

    assert tuple(out.planned) == WEEK_SLOTS
    conn = world.connect()
    try:
        names = set(_dishes_by_slot(conn, world).values())
    finally:
        conn.close()
    assert "Gova Stew" not in names, (
        "W10: a dish excluded by a note added during the model call must not be stored"
    )
    _assert_rules_pass(world, "W10 (note during call)")


def test_W11_every_open_slot_stale_is_ok(world: World) -> None:
    """Every open slot is taken by a person during the model call: the run planned no slot,
    so the outcome is `ok` (a person's change needs no fallback message), even though the haul
    was assumed (6.8 step 4)."""

    def person_locks_the_week() -> None:
        other = _other_conn(world)
        try:
            other.execute(
                "INSERT INTO plans (version, created_at, job, inputs)"
                " VALUES (900, '2026-12-13T05:00:00+00:00', 'swap', '{}')"
            )
            for d, s in WEEK_SLOTS:
                _add_meal(other, d, s, world.ids["Amari Rice"], locked=1, plan_version=900)
            other.commit()
        finally:
            other.close()

    client = FakeClient(_answer(world, MODEL_WEEK_HAUL, WEEK_SLOTS), person_locks_the_week)
    llm = world.llm.LLM(world.db_path, client)

    out = _plan_now(world, SUN_10AM, llm=llm)

    assert len(client.messages.created) >= 1, "setup: the model was called"
    assert tuple(out.stale) == WEEK_SLOTS, f"W11: every slot is stale; {out.stale}"
    assert tuple(out.planned) == (), f"W11: nothing planned; {out.planned}"
    assert out.outcome == "ok", (
        f"W11: every open slot went stale, so the run planned no slot -> ok; {out.outcome!r}"
    )
    conn = world.connect()
    try:
        meals = _meals(conn)
        assert all(r["plan_version"] == 900 and r["row_version"] == 1 for r in meals.values()), (
            f"W11: the person's meals survive; {meals}"
        )
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["outcome"] == "ok", f"W11: runs {runs}"
    finally:
        conn.close()


def test_W10_every_slot_unfilled_is_a_fallback_not_ok(world: World) -> None:
    """No active dish: every open slot comes back unfilled, so nothing is stored. The run still
    planned the slots, so its outcome is a fallback naming `unfilled` (and `no_bill`, since the
    haul was assumed), never `ok` (6.8 step 4: over the planned slots, stored or unfilled)."""
    conn = world.connect()
    try:
        conn.execute("UPDATE dishes SET active = 0")
        conn.commit()
    finally:
        conn.close()

    out = _run(world, SUN_9PM)

    assert tuple(out.planned) == (), f"W10: no slot can be stored; {out.planned}"
    assert out.outcome != "ok", f"W10: an all-unfilled run is a fallback; {out.outcome!r}"
    codes = _codes(out.outcome)
    assert "unfilled" in codes and "no_bill" in codes, f"W10: outcome {out.outcome!r}"
    assert codes == sorted(codes), f"W10: codes are sorted; {out.outcome!r}"
    conn = world.connect()
    try:
        assert _count(conn, "SELECT COUNT(*) FROM meals") == 0, "W10: unfilled slots stay empty"
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["outcome"] == out.outcome, f"W10: runs {runs}"
    finally:
        conn.close()


@pytest.mark.parametrize("change", ["history_meal", "swap"])
def test_W10_history_changed_during_the_model_call_remakes_the_plan_by_code(
    world: World, change: str
) -> None:
    """The input state holds the meals from 4 weeks before start to the planned Sunday and the
    meal_swapped count over that span (the history and swaps the plan reads). A change there
    during the model call means the slots are re-made by code (6.8 steps 1 and 3)."""
    conn = world.connect()
    try:
        _seed_plan_v1(conn)
        conn.commit()
    finally:
        conn.close()

    def history_changes() -> None:
        other = _other_conn(world)
        try:
            if change == "history_meal":
                # Sat 12 Dec dinner: 2 days before start, inside the span.
                _add_meal(other, SAT_BEFORE, "dinner", world.ids["Hiri Plate"])
            else:
                at = datetime(2026, 12, 5, 13, 0, tzinfo=IST)  # Sat 5 Dec, inside the span
                _record(
                    world,
                    other,
                    at,
                    "meal_swapped",
                    device_role="household",
                    date=date(2026, 12, 5).isoformat(),
                    slot="lunch",
                    from_dish=world.ids["Ivu Mash"],
                    to_dish=world.ids["Hiri Plate"],
                    offered_rank=1,
                    via="bot",
                )
            other.commit()
        finally:
            other.close()

    client = FakeClient(_answer(world, MODEL_WEEK_HAUL, WEEK_SLOTS), history_changes)
    llm = world.llm.LLM(world.db_path, client)

    out = _run(world, SUN_9PM, llm=llm)

    assert len(client.messages.created) >= 1, "setup: the model was called"
    assert tuple(out.planned) == WEEK_SLOTS, f"W10: {out.planned}"
    conn = world.connect()
    try:
        meals = _meals(conn)
        kept = [k for k in WEEK_SLOTS if meals[_key(*k)]["reason"] == CLEAN_REASON]
    finally:
        conn.close()
    assert kept == [], (
        f"W10: a {change} inside the span changed the input state during the model call, so"
        " the slots are re-made by code, not stored from the model's picks; model reasons"
        f" at {kept}"
    )
    _assert_rules_pass(world, f"W10 ({change} during call)")


def test_W10_meal_outside_the_input_span_keeps_the_model_plan(world: World) -> None:
    """A meal dated 6 weeks before start is outside the input state span (4 weeks before start
    to the planned Sunday), so adding it during the call changes nothing: the model's plan is
    stored."""
    conn = world.connect()
    try:
        _seed_plan_v1(conn)
        conn.commit()
    finally:
        conn.close()

    def old_meal_added() -> None:
        other = _other_conn(world)
        try:
            _add_meal(other, MON - timedelta(weeks=6), "lunch", world.ids["Hiri Plate"])
            other.commit()
        finally:
            other.close()

    client = FakeClient(_answer(world, MODEL_WEEK_HAUL, WEEK_SLOTS), old_meal_added)
    llm = world.llm.LLM(world.db_path, client)

    out = _run(world, SUN_9PM, llm=llm)

    assert out.outcome == "fallback:no_bill", f"W10: the model's week is kept; {out.outcome!r}"
    conn = world.connect()
    try:
        by_slot = _dishes_by_slot(conn, world)
    finally:
        conn.close()
    assert [by_slot[k] for k in WEEK_SLOTS] == list(MODEL_WEEK_HAUL), (
        f"W10: a change outside the input span does not remake the plan; {by_slot}"
    )


def test_W11_plan_now_failure_raises_and_records_job_failed(world: World) -> None:
    """plan_now records a failure as jobs.run does (A1's `job_failed:week_plan`, 11.2) and
    raises it to B9; the next plan_now that ends without one clears the alert."""

    def break_meals_insert() -> None:
        other = _other_conn(world)
        try:
            other.execute(
                "CREATE TRIGGER p3_synthetic_fail BEFORE INSERT ON meals"
                " BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
            )
            other.commit()
        finally:
            other.close()

    client = FakeClient(_answer(world, MODEL_WEEK_HAUL, WEEK_SLOTS), break_meals_insert)
    llm = world.llm.LLM(world.db_path, client)
    week_plan = _week_plan()

    with world.clock.frozen(SUN_10AM), pytest.raises(sqlite3.Error):
        week_plan.plan_now(world.db_path, llm=llm)

    conn = world.connect()
    try:
        rows = conn.execute(
            "SELECT message, cleared_at FROM alerts WHERE kind = 'job_failed:week_plan'"
        ).fetchall()
        assert len(rows) == 1 and rows[0][1] is None, (
            f"W11: a failed plan_now raises the job_failed:week_plan alert; rows {rows}"
        )
        assert "synthetic failure" not in rows[0][0], (
            "W11: the alert message is the job name and error type only (11.2)"
        )
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["outcome"] == "error", f"W11: runs {runs}"
        conn.execute("DROP TRIGGER p3_synthetic_fail")
        conn.commit()
    finally:
        conn.close()

    _plan_now(world, SUN_10AM)

    conn = world.connect()
    try:
        rows = conn.execute(
            "SELECT cleared_at FROM alerts WHERE kind = 'job_failed:week_plan'"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1 and rows[0][0] is not None, (
        f"W11: the next plan_now that ends without an error clears the alert; rows {rows}"
    )


def test_W10_error_in_the_write_ends_the_run_error_and_raises(world: World) -> None:
    """A database error in the write step: nothing is stored, the run ends `error` and the
    error is raised (6.8 step 4). The error is a trigger added during the model call."""

    def break_meals_insert() -> None:
        other = _other_conn(world)
        try:
            other.execute(
                "CREATE TRIGGER p3_synthetic_fail BEFORE INSERT ON meals"
                " BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
            )
            other.commit()
        finally:
            other.close()

    client = FakeClient(_answer(world, MODEL_WEEK_HAUL, WEEK_SLOTS), break_meals_insert)
    llm = world.llm.LLM(world.db_path, client)
    week_plan = _week_plan()

    with world.clock.frozen(SUN_9PM), pytest.raises(sqlite3.Error):
        week_plan.run(world.db_path, llm=llm)

    conn = world.connect()
    try:
        assert _count(conn, "SELECT COUNT(*) FROM meals") == 0, "W10: nothing stored"
        assert _count(conn, "SELECT COUNT(*) FROM plans") == 0, "W10: no plan version"
        assert _plan_events(conn) == []
        runs = _runs(conn)
        assert len(runs) == 1 and runs[0]["outcome"] == "error" and runs[0]["ended_at"], (
            f"W10: the run ends error through llm.end_run; runs {runs}"
        )
    finally:
        conn.close()


# =========================================================================================
# W10: store_week
# =========================================================================================


def test_W10_store_week_creates_empty_slots_and_takes_replaced_keys(world: World) -> None:
    conn = world.connect()
    try:
        _seed_plan_v1(conn)
        _add_meal(conn, MON, "dinner", world.ids["Eli Bowl"], status="replaced")
        conn.commit()
        ctx = world.rules.load_context(conn, MON, assume_haul=False)
        result = world.planner.plan_slots(ctx, [(MON, "lunch"), (MON, "dinner")])
        with world.clock.frozen(SUN_9PM):
            version = world.planner.store_week(
                conn, result, job="week_plan", run_id=None, inputs={"monday": MON.isoformat()}
            )
        conn.commit()
        meals = _meals(conn)
        _job, inputs = _plan_row(conn, version)
        events = _plan_events(conn)
    finally:
        conn.close()
    lunch = meals[_key(MON, "lunch")]
    dinner = meals[_key(MON, "dinner")]
    assert lunch["status"] == "planned" and lunch["plan_version"] == version, f"W10: {lunch}"
    assert lunch["row_version"] == 1, f"W10: an empty slot's row is inserted; {lunch}"
    assert dinner["status"] == "planned" and dinner["plan_version"] == version, (
        f"W10: an only-replaced slot takes the replaced row's key; {dinner}"
    )
    assert inputs.get("monday") == MON.isoformat() and "slots" in inputs, f"W10: {inputs}"
    assert len(events) == 1 and events[0]["job"] == "week_plan"
    assert events[0]["plan_version"] == version

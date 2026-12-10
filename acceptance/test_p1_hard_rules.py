"""P1 Hard rules (GitHub issue #16, specs/issues.md P1; prd 5.2 rules 1 to 7).

Criteria (prd 12, "Week and planner"); each test name carries its criterion ID:

    W1   on a fixture pantry and catalog, the week plan passes all six hard rules across 12
         slots.
    W14  sambar (gap 2) planned Mon and Wed with different sides passes; with the same side
         on both days fails rule 3; a default-gap dish on Mon and Wed fails.
    W4   note "no beans" -> no meal from tomorrow on uses beans.
    W6   perishable expiring Tuesday and used by a catalog dish -> it appears in a Monday or
         Tuesday meal. (Rule 7, `use_soon`, is in P1's title but has no criterion of its own
         here; W16 belongs to P6. Its expiry effect is tested under W6, since a `use_soon`
         note sent on Sunday makes an item expire on Tuesday.)

Interface contract: tech-design 6.3 (added on this issue's branch, commit 4727c8b).

    app/rules.py   pure: no database, no clock, no model; load_context is the only reader.
        cook_days_between(a, b)   cook days d (Mon to Sat) with a < d <= b.
        add_cook_days(d, n)       the nth cook day after d.
        week_slots(monday)        the 12 (date, slot) pairs Mon to Sat, lunch before dinner.
        Dish(id, name_en, slots: frozenset[str], main_items: tuple[str, ...], side: bool,
             repeat_gap_days: int, active: bool)
        Item(item, perishable: bool, always_stocked: bool)
        PantryItem(item, status, bought_on: date | None, expires_on: date | None)
        Note(id, type, payload: dict, effective_from: date | None, expires_on: date | None)
        Meal(date, slot, position, dish_id, locked=False)
        Context(dishes: dict[int, Dish], items: dict[str, Item], pantry: tuple[PantryItem],
                notes: tuple[Note], history: tuple[Meal], next_shop: date)
        load_context(conn, start, household_id=1) -> Context
        check(meals, ctx) -> list[Violation(rule, code, date, slot, position, dish_id, item)]
        candidates(ctx, day, slot, meals, *, side=False) -> list[int]  (ascending ids)
        score(ctx, dish_id, day, meals) -> tuple  (larger is better)
    app/planner.py
        code_plan(ctx, monday, locked=()) -> CodePlan(meals, unfilled)

Violation codes (tech-design 6.3): rule 1 not_in_catalog / inactive, rule 2 not_in_stock (one
per missing item, `item` set), rule 3 repeat_gap (reported on the later meal), rule 4
perishable_unused (date, slot, position and dish None; `item` set), rule 5 wrong_slot, rule 6
excluded_item (`item` set) / excluded_dish. Fields that don't apply are None.

The W1 plan is also checked by an independent reading of prd 5.2 written here in the test
(`_independent_violations`), so W1 can't pass on a `check` that finds nothing.

Fixtures: acceptance/fixtures/p1/ (synthetic: invented dishes and items, no household data).
Dates: the week of Mon 2026-12-14 to Sat 2026-12-19 (2026-12-13 is a Sunday); next shop Sun
2026-12-20. Everything runs in-process on temp files; no network, no model, no Telegram.
"""

from __future__ import annotations

import importlib
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p1"
CATALOG = FIXTURES / "catalog.json"
HOUSEHOLD = FIXTURES / "household.json"
IMPORT_SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
DB_ENV = "LADLE_DB_PATH"

SAT_PREV = date(2026, 12, 12)
SUN = date(2026, 12, 13)
MON = date(2026, 12, 14)
TUE = date(2026, 12, 15)
WED = date(2026, 12, 16)
THU = date(2026, 12, 17)
FRI = date(2026, 12, 18)
SAT = date(2026, 12, 19)
NEXT_SHOP = date(2026, 12, 20)
WEEK = (MON, TUE, WED, THU, FRI, SAT)
SLOTS = ("lunch", "dinner")


# --- imports -----------------------------------------------------------------------------


def _purge_app_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def _import(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"P1: cannot import {name} (tech-design 6.3 interface): {exc!r}")


@pytest.fixture
def rules() -> ModuleType:
    return _import("app.rules")


@pytest.fixture
def planner() -> ModuleType:
    return _import("app.planner")


# --- pure-context builders (W14, W4, W6) -------------------------------------------------


def _dish(
    r: ModuleType,
    dish_id: int,
    name: str,
    items: tuple[str, ...] = ("rice",),
    *,
    slots: tuple[str, ...] = SLOTS,
    side: bool = False,
    gap: int = 3,
    active: bool = True,
) -> Any:
    return r.Dish(
        id=dish_id,
        name_en=name,
        slots=frozenset(slots),
        main_items=tuple(items),
        side=side,
        repeat_gap_days=gap,
        active=active,
    )


def _staple(r: ModuleType, name: str) -> Any:
    return r.Item(item=name, perishable=False, always_stocked=True)


def _veg(r: ModuleType, name: str, *, perishable: bool = True) -> Any:
    return r.Item(item=name, perishable=perishable, always_stocked=False)


def _row(r: ModuleType, item: str, expires_on: date | None, bought_on: date = SAT_PREV) -> Any:
    return r.PantryItem(item=item, status="in_stock", bought_on=bought_on, expires_on=expires_on)


def _note(
    r: ModuleType,
    note_id: int,
    note_type: str,
    payload: dict[str, Any],
    effective_from: date | None,
    expires_on: date | None,
) -> Any:
    return r.Note(
        id=note_id,
        type=note_type,
        payload=payload,
        effective_from=effective_from,
        expires_on=expires_on,
    )


def _ctx(
    r: ModuleType,
    dishes: list[Any],
    items: list[Any],
    pantry: Sequence[Any] = (),
    notes: Sequence[Any] = (),
    history: Sequence[Any] = (),
    next_shop: date = NEXT_SHOP,
) -> Any:
    return r.Context(
        dishes={d.id: d for d in dishes},
        items={i.item: i for i in items},
        pantry=tuple(pantry),
        notes=tuple(notes),
        history=tuple(history),
        next_shop=next_shop,
    )


def _meal(r: ModuleType, day: date, slot: str, dish_id: int, position: int = 0) -> Any:
    return r.Meal(date=day, slot=slot, position=position, dish_id=dish_id)


def _vt(v: Any) -> tuple[Any, ...]:
    """A Violation as a plain tuple, for exact comparison and readable failures."""
    return (v.rule, v.code, v.date, v.slot, v.position, v.dish_id, v.item)


def _vset(violations: list[Any]) -> set[tuple[Any, ...]]:
    return {_vt(v) for v in violations}


STAPLES = ("rice", "lentils", "oil", "flour")


def _staple_dishes(r: ModuleType, count: int = 8) -> list[Any]:
    """Mains 1..count that use only staples, both slots, default gap 3."""
    pairs = [(a, b) for a in STAPLES for b in STAPLES if a < b] + [(s,) for s in STAPLES]
    return [_dish(r, i + 1, f"Staple Dish {i + 1}", pairs[i]) for i in range(count)]


def _staple_week(r: ModuleType) -> list[Any]:
    """A rules-clean week from _staple_dishes (ids 1..8, gap 3), one main per slot."""
    ids = [1, 2, 3, 4, 5, 6, 7, 8, 1, 2, 3, 4]
    slots = [(d, s) for d in WEEK for s in SLOTS]
    return [_meal(r, d, s, i) for (d, s), i in zip(slots, ids, strict=True)]


# --- DB fixture for W1 -------------------------------------------------------------------


@dataclass
class Household:
    db_path: Path
    ids: dict[str, int]  # name_en -> dish id
    data: dict[str, Any]  # household.json


def _boot_app(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a fully migrated database by booting F1's app on it (startup runs migrations)."""
    with monkeypatch.context() as m:
        m.setenv(DB_ENV, str(db_path))
        _purge_app_modules(m)
        try:
            module = importlib.import_module("app.main")
            from fastapi.testclient import TestClient
        except ImportError as exc:
            pytest.fail(f"P1: cannot import app.main to build the fixture database: {exc!r}")
        with TestClient(module.app):
            pass


def _iso(value: str | None) -> str | None:
    return None if value is None else date.fromisoformat(value).isoformat()


@pytest.fixture
def household(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Household]:
    db_path = tmp_path / "ladle.db"
    _boot_app(db_path, monkeypatch)
    env = dict(os.environ, **{DB_ENV: str(db_path)})
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(IMPORT_SCRIPT), str(CATALOG)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"P1 fixture: catalog import failed:\n{result.stdout}"
    data = json.loads(HOUSEHOLD.read_text(encoding="utf-8"))
    conn = sqlite3.connect(db_path)
    try:
        ids = {name: i for i, name in conn.execute("SELECT id, name_en FROM dishes")}
        for it in data["items"]:
            conn.execute(
                "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    it["item"],
                    it["category"],
                    it["shelf_days"],
                    int(it["perishable"]),
                    int(it["always_stocked"]),
                ),
            )
        for p in data["pantry"]:
            conn.execute(
                "INSERT INTO pantry_items (item, qty, unit, bought_on, expires_on, status)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    p["item"],
                    p["qty"],
                    p["unit"],
                    _iso(p["bought_on"]),
                    _iso(p["expires_on"]),
                    p["status"],
                ),
            )
        for n in data["notes"]:
            payload = dict(n["payload"])
            if "dish" in payload:
                payload = {"dish_id": ids[payload.pop("dish")], **payload}
            conn.execute(
                "INSERT INTO notes (text, type, payload, effective_from, expires_on,"
                " created_by_role) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    n["text"],
                    n["type"],
                    json.dumps(payload),
                    _iso(n["effective_from"]),
                    _iso(n["expires_on"]),
                    "household",
                ),
            )
        conn.execute(
            "INSERT INTO plans (version, created_at, job, inputs) VALUES (?, ?, ?, ?)",
            (1, "2026-12-06T15:30:00+00:00", "week_plan", "{}"),
        )
        for h in data["history"]:
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version, locked, status)"
                " VALUES (?, ?, 0, ?, 1, 0, ?)",
                (_iso(h["date"]), h["slot"], ids[h["dish"]], h["status"]),
            )
        conn.commit()
    finally:
        conn.close()
    yield Household(db_path=db_path, ids=ids, data=data)


def _load(rules: ModuleType, household: Household) -> Any:
    conn = sqlite3.connect(household.db_path)
    try:
        return rules.load_context(conn, MON)
    finally:
        conn.close()


# --- independent reading of prd 5.2 (W1 oracle) ------------------------------------------


def _cook_days_between(a: date, b: date) -> int:
    return sum(1 for k in range(1, (b - a).days + 1) if (a + timedelta(days=k)).weekday() != 6)


def _is_open(note: dict[str, Any], day: date) -> bool:
    ef, ex = note["effective_from"], note["expires_on"]
    cancelled = note["payload"].get("cancelled_on")
    return (
        (ef is None or date.fromisoformat(ef) <= day)
        and (ex is None or date.fromisoformat(ex) >= day)
        and (cancelled is None or date.fromisoformat(cancelled) > day)
    )


def _independent_violations(
    meals: list[Any], household: Household, catalog: dict[str, Any]
) -> list[str]:
    """prd 5.2 rules 1 to 6 checked from the raw fixture files, not from app.rules."""
    data = household.data
    by_id = {household.ids[d["name_en"]]: d for d in catalog["dishes"]}
    items = {i["item"]: i for i in data["items"]}
    assert not any(n["type"] == "use_soon" for n in data["notes"]), "oracle has no rule 7"
    notes = data["notes"]

    def in_stock(item: str, day: date) -> bool:
        info = items.get(item)
        marked_out = any(
            n["type"] == "item_out"
            and n["payload"].get("item") == item
            and _is_open(n, day)
            and not any(
                p["item"] == item
                and p["status"] == "in_stock"
                and p["bought_on"] is not None
                and date.fromisoformat(p["bought_on"]) >= date.fromisoformat(n["effective_from"])
                for p in data["pantry"]
            )
            for n in notes
        )
        if marked_out:
            return False
        if info is not None and info["always_stocked"]:
            return True
        return any(
            p["item"] == item
            and p["status"] == "in_stock"
            and (p["expires_on"] is None or date.fromisoformat(p["expires_on"]) >= day)
            for p in data["pantry"]
        )

    problems: list[str] = []
    uses: list[tuple[date, str, int, int]] = [
        (date.fromisoformat(h["date"]), h["slot"], 0, household.ids[h["dish"]])
        for h in data["history"]
        if h["status"] != "skipped"
    ]
    for m in meals:
        where = f"{m.date} {m.slot} pos {m.position} dish {m.dish_id}"
        dish = by_id.get(m.dish_id)
        if dish is None:
            problems.append(f"rule 1 not in catalog: {where}")
            continue
        if not dish.get("active", True):
            problems.append(f"rule 1 inactive: {where}")
        for item in dish["main_items"]:
            if not in_stock(item, m.date):
                problems.append(f"rule 2 {item} not in stock: {where}")
        if m.slot not in dish["slots"]:
            problems.append(f"rule 5 wrong slot: {where}")
        for n in notes:
            if not _is_open(n, m.date):
                continue
            if n["type"] == "exclude_item" and n["payload"].get("item") in dish["main_items"]:
                problems.append(f"rule 6 excluded item: {where}")
            if n["type"] == "exclude_dish" and n["payload"].get("dish") == dish["name_en"]:
                problems.append(f"rule 6 excluded dish: {where}")
        uses.append((m.date, m.slot, m.position, m.dish_id))
    for i, (da, sa, pa, a) in enumerate(uses):
        for db, sb, pb, b in uses[i + 1 :]:
            if a != b or (da, sa, pa) == (db, sb, pb):
                continue
            dish = by_id[a]
            gap = max(dish["repeat_gap_days"], 3) if dish.get("side") else dish["repeat_gap_days"]
            lo, hi = sorted((da, db))
            if _cook_days_between(lo, hi) < gap:
                problems.append(f"rule 3 {dish['name_en']} on {da} {sa} and {db} {sb}")
    first, last = min(m.date for m in meals), max(m.date for m in meals)
    for p in data["pantry"]:
        info = items.get(p["item"])
        if info is None or info["always_stocked"] or not info["perishable"]:
            continue
        if p["expires_on"] is None or not in_stock(p["item"], first):
            continue
        expiry = date.fromisoformat(p["expires_on"])
        if not (first <= expiry <= last and expiry < date.fromisoformat("2026-12-20")):
            continue
        if not any(
            d.get("active", True) and p["item"] in d["main_items"] for d in catalog["dishes"]
        ):
            continue
        if any(
            n["type"] == "exclude_item"
            and n["payload"].get("item") == p["item"]
            and _is_open(n, expiry)
            for n in notes
        ):
            continue
        if not any(
            first <= m.date <= expiry and p["item"] in by_id[m.dish_id]["main_items"]
            for m in meals
            if m.dish_id in by_id
        ):
            problems.append(f"rule 4 {p['item']} (expires {expiry}) unused")
    return problems


# =========================================================================================
# W1: on a fixture pantry and catalog, the week plan passes all six hard rules (12 slots).
# =========================================================================================


def test_W1_load_context_reads_the_fixture_household(
    rules: ModuleType, household: Household
) -> None:
    ctx = _load(rules, household)
    ids = household.ids
    assert set(ctx.dishes) == set(ids.values()), "W1: every dish, active or not, is loaded"
    duskberry = ctx.dishes[ids["Duskberry Bake"]]
    assert duskberry.active is False, "W1: an inactive dish keeps active=False"
    stew = ctx.dishes[ids["Glimmer Onion Stew"]]
    assert stew.slots == frozenset({"lunch", "dinner"})
    assert stew.main_items == ("glimmer onion", "oil")
    assert stew.repeat_gap_days == 2
    assert ctx.dishes[ids["Oil Pickle Side"]].side is True
    assert ctx.dishes[ids["Cloudleaf Curry"]].slots == frozenset({"lunch"})

    assert set(ctx.items) == {i["item"] for i in household.data["items"]}
    assert ctx.items["rice"].always_stocked is True
    assert ctx.items["cloudleaf"].perishable is True
    assert ctx.items["cloudleaf"].always_stocked is False

    assert len(ctx.pantry) == len(household.data["pantry"])
    cloud = [p for p in ctx.pantry if p.item == "cloudleaf"]
    assert len(cloud) == 1 and cloud[0].expires_on == TUE and cloud[0].bought_on == SAT_PREV
    assert cloud[0].status == "in_stock"

    assert len(ctx.notes) == len(household.data["notes"])
    excl = [n for n in ctx.notes if n.type == "exclude_dish"]
    assert len(excl) == 1 and excl[0].payload == {"dish_id": ids["Banned Noodles"]}
    assert excl[0].effective_from == SUN and excl[0].expires_on == NEXT_SHOP

    history = {(m.date, m.slot, m.position, m.dish_id) for m in ctx.history}
    assert history == {
        (FRI - timedelta(days=7), "dinner", 0, ids["Flatbread Plate"]),
        (SAT_PREV, "lunch", 0, ids["Plain Rice Bowl"]),
    }, "W1: history is every meal before start except skipped ones"
    assert ctx.next_shop == NEXT_SHOP, "W1: next_shop is the first Sunday after start"


def test_W1_week_slots_are_twelve_mon_to_sat_lunch_first(rules: ModuleType) -> None:
    expected = [(d, s) for d in WEEK for s in SLOTS]
    assert list(rules.week_slots(MON)) == expected


def test_W1_code_plan_fills_12_slots_and_passes_all_six_rules(
    rules: ModuleType, planner: ModuleType, household: Household
) -> None:
    ctx = _load(rules, household)
    plan = planner.code_plan(ctx, MON)
    assert list(plan.unfilled) == [], f"W1: no slot should be unfilled, got {plan.unfilled!r}"
    meals = list(plan.meals)
    keys = [(m.date, m.slot) for m in meals]
    assert sorted(keys) == sorted((d, s) for d in WEEK for s in SLOTS), (
        f"W1: one meal per slot across the 12 slots Mon to Sat, got {keys!r}"
    )
    assert all(m.position == 0 for m in meals), "W1: code_plan plans one main per slot"
    assert all(not ctx.dishes[m.dish_id].side for m in meals), "W1: no side as a main"

    found = rules.check(meals, ctx)
    assert found == [], f"W1: rules.check found violations: {[_vt(v) for v in found]!r}"

    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    problems = _independent_violations(meals, household, catalog)
    assert problems == [], f"W1: the plan breaks prd 5.2: {problems!r}"


def test_W1_code_plan_keeps_locked_meals(
    rules: ModuleType, planner: ModuleType, household: Household
) -> None:
    ctx = _load(rules, household)
    ids = household.ids
    locked = rules.Meal(
        date=WED, slot="dinner", position=0, dish_id=ids["Herb Lentil Soup"], locked=True
    )
    plan = planner.code_plan(ctx, MON, locked=(locked,))
    wed_dinner = [m for m in plan.meals if (m.date, m.slot, m.position) == (WED, "dinner", 0)]
    assert [m.dish_id for m in wed_dinner] == [ids["Herb Lentil Soup"]], (
        "W1: a locked meal is an input, never replaced"
    )
    assert list(plan.unfilled) == []
    assert rules.check(list(plan.meals), ctx) == []


@pytest.mark.parametrize(
    ("dish_name", "slot", "expected"),
    [
        ("Duskberry Bake", "lunch", {(1, "inactive", None)}),
        ("Frostpea Pulao", "lunch", {(2, "not_in_stock", "frostpea")}),
        ("Sunplum Rice", "lunch", {(2, "not_in_stock", "sunplum")}),
        ("Coconut Flake Rice", "lunch", {(2, "not_in_stock", "coconut flakes")}),
        ("Plain Rice Bowl", "lunch", {(3, "repeat_gap", None)}),
        ("Flatbread Plate", "dinner", {(3, "repeat_gap", None)}),
        ("Herb Lentil Soup", "lunch", {(5, "wrong_slot", None)}),
        ("Moonbean Masala", "dinner", {(6, "excluded_item", "moonbean")}),
        ("Banned Noodles", "lunch", {(6, "excluded_dish", None)}),
        ("Glimmer Onion Stew", "lunch", set()),
        ("Lentil Porridge", "dinner", set()),
    ],
)
def test_W1_check_names_the_rule_a_monday_meal_breaks(
    rules: ModuleType,
    household: Household,
    dish_name: str,
    slot: str,
    expected: set[tuple[Any, ...]],
) -> None:
    """Each failing case breaks exactly one rule on Monday, so `check` must name it and only
    it (history: Plain Rice Bowl on the Saturday before and Flatbread Plate on the Friday
    before count; Lentil Porridge on that Saturday was skipped, so it doesn't count; the
    glimmer onion exclusion was cancelled)."""
    ctx = _load(rules, household)
    dish_id = household.ids[dish_name]
    found = rules.check([_meal(rules, MON, slot, dish_id)], ctx)
    want = {(rule, code, MON, slot, 0, dish_id, item) for rule, code, item in expected}
    assert _vset(found) == want, f"W1: {dish_name} on Monday {slot}"


def test_W1_check_flags_a_dish_not_in_the_catalog(rules: ModuleType, household: Household) -> None:
    ctx = _load(rules, household)
    missing = max(household.ids.values()) + 100
    found = _vset(rules.check([_meal(rules, MON, "lunch", missing)], ctx))
    assert (1, "not_in_catalog", MON, "lunch", 0, missing, None) in found


def test_W1_check_flags_a_perishable_left_unused_before_it_expires(
    rules: ModuleType, household: Household
) -> None:
    """Cloudleaf expires Tuesday; a Mon-Tue plan that never cooks it breaks rule 4."""
    ctx = _load(rules, household)
    ids = household.ids
    meals = [
        _meal(rules, MON, "lunch", ids["Emberroot Rice"]),
        _meal(rules, MON, "dinner", ids["Herb Lentil Soup"]),
        _meal(rules, TUE, "lunch", ids["Rice Flour Pancake"]),
        _meal(rules, TUE, "dinner", ids["Glimmer Onion Stew"]),
    ]
    assert _vset(rules.check(meals, ctx)) == {
        (4, "perishable_unused", None, None, None, None, "cloudleaf")
    }
    meals[2] = _meal(rules, TUE, "lunch", ids["Cloudleaf Curry"])
    assert rules.check(meals, ctx) == [], "W1: cooking cloudleaf on Tuesday clears rule 4"


# =========================================================================================
# W14: sambar (gap 2) Mon and Wed with different sides passes; the same side on both days
# fails rule 3; a default-gap dish on Mon and Wed fails.
# =========================================================================================

SAMBAR, DEFAULT_MAIN, SIDE_A, SIDE_B, SIDE_SHORT = 1, 2, 10, 11, 12


@pytest.fixture
def gap_ctx(rules: ModuleType) -> Any:
    dishes = [
        _dish(rules, SAMBAR, "Sambar", ("lentils", "rice"), gap=2),
        _dish(rules, DEFAULT_MAIN, "Default Main", ("flour", "oil"), gap=3),
        _dish(rules, 3, "Other Main", ("rice", "oil"), gap=3),
        _dish(rules, SIDE_A, "Side A", ("oil",), side=True, gap=3),
        _dish(rules, SIDE_B, "Side B", ("flour",), side=True, gap=3),
        _dish(rules, SIDE_SHORT, "Side Short Gap", ("rice",), side=True, gap=2),
    ]
    return _ctx(rules, dishes, [_staple(rules, s) for s in STAPLES])


def test_W14_cook_days_skip_sunday(rules: ModuleType) -> None:
    assert rules.cook_days_between(MON, WED) == 2
    assert rules.cook_days_between(SAT_PREV, MON) == 1, "Sat -> Mon is 1 cook day"
    assert rules.cook_days_between(WED, WED) == 0
    assert rules.cook_days_between(MON, MON + timedelta(days=7)) == 6
    assert rules.add_cook_days(SAT, 1) == date(2026, 12, 21), "the cook day after Sat is Mon"
    assert rules.add_cook_days(SUN, 2) == TUE
    assert rules.add_cook_days(MON, 2) == WED


def test_W14_sambar_mon_and_wed_with_different_sides_passes(
    rules: ModuleType, gap_ctx: Any
) -> None:
    meals = [
        _meal(rules, MON, "lunch", SAMBAR),
        _meal(rules, MON, "lunch", SIDE_A, position=1),
        _meal(rules, WED, "lunch", SAMBAR),
        _meal(rules, WED, "lunch", SIDE_B, position=1),
    ]
    found = rules.check(meals, gap_ctx)
    assert found == [], f"W14: gap-2 sambar Mon/Wed with two sides passes: {found!r}"


def test_W14_sambar_mon_and_wed_with_the_same_side_fails_rule_3(
    rules: ModuleType, gap_ctx: Any
) -> None:
    meals = [
        _meal(rules, MON, "lunch", SAMBAR),
        _meal(rules, MON, "lunch", SIDE_A, position=1),
        _meal(rules, WED, "dinner", SAMBAR),
        _meal(rules, WED, "dinner", SIDE_A, position=1),
    ]
    assert _vset(rules.check(meals, gap_ctx)) == {
        (3, "repeat_gap", WED, "dinner", 1, SIDE_A, None)
    }, "W14: the repeated side breaks rule 3 on the later meal; sambar itself is fine"


def test_W14_a_side_keeps_the_default_gap_even_if_the_catalog_says_2(
    rules: ModuleType, gap_ctx: Any
) -> None:
    meals = [
        _meal(rules, MON, "lunch", SAMBAR),
        _meal(rules, MON, "lunch", SIDE_SHORT, position=1),
        _meal(rules, WED, "lunch", SAMBAR),
        _meal(rules, WED, "lunch", SIDE_SHORT, position=1),
    ]
    assert _vset(rules.check(meals, gap_ctx)) == {
        (3, "repeat_gap", WED, "lunch", 1, SIDE_SHORT, None)
    }, "W14: sides always keep the default gap of 3 (prd 5.2 rule 3)"


def test_W14_default_gap_dish_mon_and_wed_fails(rules: ModuleType, gap_ctx: Any) -> None:
    meals = [_meal(rules, MON, "dinner", DEFAULT_MAIN), _meal(rules, WED, "lunch", DEFAULT_MAIN)]
    assert _vset(rules.check(meals, gap_ctx)) == {
        (3, "repeat_gap", WED, "lunch", 0, DEFAULT_MAIN, None)
    }
    ok = [_meal(rules, MON, "dinner", DEFAULT_MAIN), _meal(rules, THU, "lunch", DEFAULT_MAIN)]
    assert rules.check(ok, gap_ctx) == [], "W14: Mon -> Thu is 3 cook days, within gap 3"


def test_W14_sambar_on_consecutive_cook_days_or_twice_a_day_fails(
    rules: ModuleType, gap_ctx: Any
) -> None:
    tue = [_meal(rules, MON, "lunch", SAMBAR), _meal(rules, TUE, "lunch", SAMBAR)]
    assert _vset(rules.check(tue, gap_ctx)) == {(3, "repeat_gap", TUE, "lunch", 0, SAMBAR, None)}
    same_day = [_meal(rules, THU, "lunch", SAMBAR), _meal(rules, THU, "dinner", SAMBAR)]
    assert _vset(rules.check(same_day, gap_ctx)) == {
        (3, "repeat_gap", THU, "dinner", 0, SAMBAR, None)
    }, "W14: lunch and dinner on the same day break the gap"


def test_W14_history_counts_across_the_sunday(rules: ModuleType, gap_ctx: Any) -> None:
    ctx = replace(gap_ctx, history=(_meal(rules, SAT_PREV, "dinner", SAMBAR),))
    assert _vset(rules.check([_meal(rules, MON, "lunch", SAMBAR)], ctx)) == {
        (3, "repeat_gap", MON, "lunch", 0, SAMBAR, None)
    }, "W14: Sat -> Mon is 1 cook day, inside sambar's gap of 2"
    assert rules.check([_meal(rules, TUE, "lunch", SAMBAR)], ctx) == []


def test_W14_candidates_apply_the_gap_to_mains_and_sides(rules: ModuleType, gap_ctx: Any) -> None:
    chosen = [
        _meal(rules, MON, "lunch", SAMBAR),
        _meal(rules, MON, "lunch", SIDE_A, position=1),
        _meal(rules, MON, "dinner", DEFAULT_MAIN),
    ]
    tue = rules.candidates(gap_ctx, TUE, "lunch", chosen)
    wed = rules.candidates(gap_ctx, WED, "lunch", chosen)
    assert SAMBAR not in tue and SAMBAR in wed, "W14: gap-2 sambar is back on Wednesday"
    assert DEFAULT_MAIN not in wed, "W14: a default-gap main is not back on Wednesday"
    assert DEFAULT_MAIN in rules.candidates(gap_ctx, THU, "lunch", chosen)
    assert list(wed) == sorted(wed), "candidates are ascending dish ids"
    assert not {SIDE_A, SIDE_B, SIDE_SHORT} & set(wed), "side=False lists mains only"
    sides_wed = rules.candidates(gap_ctx, WED, "lunch", chosen, side=True)
    assert SIDE_A not in sides_wed and SIDE_B in sides_wed, "W14: Wednesday needs another side"
    assert SAMBAR not in sides_wed, "side=True lists sides only"


# =========================================================================================
# W4: note "no beans" -> no meal from tomorrow on uses beans.
# =========================================================================================

BEAN_DISH = 9


def _beans_ctx(
    rules: ModuleType,
    effective_from: date,
    expires_on: date,
    *,
    with_note: bool = True,
    beans_expire: date = SAT,
) -> Any:
    dishes = [*_staple_dishes(rules), _dish(rules, BEAN_DISH, "Bean Curry", ("beans", "rice"))]
    items = [*(_staple(rules, s) for s in STAPLES), _veg(rules, "beans")]
    notes = (
        [_note(rules, 1, "exclude_item", {"item": "beans"}, effective_from, expires_on)]
        if with_note
        else []
    )
    return _ctx(rules, dishes, items, pantry=[_row(rules, "beans", beans_expire)], notes=notes)


def test_W4_no_beans_note_keeps_beans_out_of_the_week_plan(
    rules: ModuleType, planner: ModuleType
) -> None:
    """Note sent Sunday, applying from Monday. Beans are in stock and expire Tuesday, so
    without the note the plan would use them (checked below as the control)."""
    week_note = (MON, MON + timedelta(days=7))
    control_ctx = _beans_ctx(rules, *week_note, with_note=False, beans_expire=TUE)
    control = planner.code_plan(control_ctx, MON)
    assert any(m.dish_id == BEAN_DISH for m in control.meals), (
        "W4 control: without the note, expiring beans are planned"
    )

    ctx = _beans_ctx(rules, *week_note, beans_expire=TUE)
    plan = planner.code_plan(ctx, MON)
    used = [(m.date, m.slot) for m in plan.meals if "beans" in ctx.dishes[m.dish_id].main_items]
    assert used == [], f"W4: no meal from tomorrow on uses beans, got {used!r}"
    assert list(plan.unfilled) == [] and len(plan.meals) == 12
    assert rules.check(list(plan.meals), ctx) == [], (
        "W4: an excluded perishable is not owed a meal (rule 4 yields to the note)"
    )


def test_W4_check_refuses_beans_from_tomorrow_but_not_today(rules: ModuleType) -> None:
    """Today is Wednesday; the note "no beans" applies from Thursday."""
    ctx = _beans_ctx(rules, THU, date(2026, 12, 23))
    today = [_meal(rules, WED, "dinner", BEAN_DISH)]
    assert rules.check(today, ctx) == [], "W4: the note does not reach back to today"
    for day, slot in [(THU, "lunch"), (FRI, "dinner")]:
        found = _vset(rules.check([_meal(rules, day, slot, BEAN_DISH)], ctx))
        assert (6, "excluded_item", day, slot, 0, BEAN_DISH, "beans") in found, (
            f"W4: beans on {day} {slot} must break rule 6"
        )


def test_W4_candidates_drop_bean_dishes_from_tomorrow(rules: ModuleType) -> None:
    ctx = _beans_ctx(rules, THU, date(2026, 12, 23))
    assert BEAN_DISH in rules.candidates(ctx, WED, "lunch", [])
    for day in (THU, FRI):
        for slot in SLOTS:
            assert BEAN_DISH not in rules.candidates(ctx, day, slot, []), (
                f"W4: Bean Curry offered on {day} {slot} despite the note"
            )


def test_W4_note_stops_applying_after_it_expires(rules: ModuleType) -> None:
    ctx = _beans_ctx(rules, MON, WED)
    late = [_meal(rules, THU, "lunch", BEAN_DISH)]
    assert rules.check(late, ctx) == [], "W4: an expired note no longer excludes"


# =========================================================================================
# W6: a perishable expiring Tuesday, used by a catalog dish, appears in a Mon or Tue meal.
# =========================================================================================

LEAF_DISH = 9


def _leaf_ctx(
    rules: ModuleType,
    *,
    leaf_slots: tuple[str, ...] = SLOTS,
    leaf_active: bool = True,
    expires_on: date = TUE,
) -> Any:
    dishes = [
        *_staple_dishes(rules),
        _dish(
            rules,
            LEAF_DISH,
            "Cloudleaf Curry",
            ("cloudleaf", "lentils"),
            slots=leaf_slots,
            active=leaf_active,
        ),
    ]
    items = [*(_staple(rules, s) for s in STAPLES), _veg(rules, "cloudleaf")]
    return _ctx(rules, dishes, items, pantry=[_row(rules, "cloudleaf", expires_on)])


def _uses_on(ctx: Any, meals: Any, item: str, days: tuple[date, ...]) -> list[Any]:
    return [m for m in meals if m.date in days and item in ctx.dishes[m.dish_id].main_items]


@pytest.mark.parametrize("leaf_slots", [SLOTS, ("dinner",), ("lunch",)])
def test_W6_code_plan_uses_a_tuesday_perishable_on_mon_or_tue(
    rules: ModuleType, planner: ModuleType, leaf_slots: tuple[str, ...]
) -> None:
    """The cloudleaf dish has the highest id, so a plain id or recency order would never pick
    it first; only perishable urgency puts it in Monday or Tuesday."""
    ctx = _leaf_ctx(rules, leaf_slots=leaf_slots)
    plan = planner.code_plan(ctx, MON)
    assert _uses_on(ctx, plan.meals, "cloudleaf", (MON, TUE)), (
        f"W6: cloudleaf (expires Tue) must appear Mon or Tue; plan: "
        f"{[(m.date, m.slot, m.dish_id) for m in plan.meals]!r}"
    )
    assert list(plan.unfilled) == []
    assert rules.check(list(plan.meals), ctx) == []


def test_W6_score_ranks_the_expiring_perishable_first(rules: ModuleType) -> None:
    ctx = _leaf_ctx(rules)
    leaf = rules.score(ctx, LEAF_DISH, MON, [])
    for staple_dish in range(1, 9):
        assert leaf > rules.score(ctx, staple_dish, MON, []), (
            f"W6: the cloudleaf dish outranks staple dish {staple_dish} on Monday"
        )


def test_W6_check_flags_a_week_that_skips_the_tuesday_perishable(rules: ModuleType) -> None:
    ctx = _leaf_ctx(rules)
    week = _staple_week(rules)
    assert _vset(rules.check(week, ctx)) == {
        (4, "perishable_unused", None, None, None, None, "cloudleaf")
    }
    week[3] = _meal(rules, TUE, "dinner", LEAF_DISH)  # replaces staple dish 4 on Tue dinner
    assert rules.check(week, ctx) == [], "W6: cloudleaf on Tuesday dinner satisfies rule 4"


def test_W6_rule_4_only_when_an_active_dish_uses_it_and_it_expires_before_the_shop(
    rules: ModuleType,
) -> None:
    week = _staple_week(rules)
    assert rules.check(week, _leaf_ctx(rules, leaf_active=False)) == [], (
        "W6: no active catalog dish uses it, so nothing is owed"
    )
    assert rules.check(week, _leaf_ctx(rules, expires_on=date(2026, 12, 21))) == [], (
        "W6: it expires after the next shop, so nothing is owed this week"
    )


def test_W6_use_soon_note_on_sunday_makes_an_item_expire_tuesday(
    rules: ModuleType, planner: ModuleType
) -> None:
    """Rule 7: a use_soon note on a tracked item moves its expiry to 2 cook days from the
    note (Sun -> Tue), so it is owed a Mon or Tue meal like any Tuesday perishable."""
    late = date(2026, 12, 24)  # after the next shop: owes nothing on its own
    base = _leaf_ctx(rules, expires_on=late)
    week = _staple_week(rules)
    assert rules.check(week, base) == [], "W6 control: a late expiry owes nothing"

    note = _note(rules, 1, "use_soon", {"item": "cloudleaf"}, SUN, SUN + timedelta(days=7))
    ctx = replace(base, notes=(note,))
    assert _vset(rules.check(week, ctx)) == {
        (4, "perishable_unused", None, None, None, None, "cloudleaf")
    }, "W6: after use_soon, cloudleaf expires Tuesday and must be used by then"
    plan = planner.code_plan(ctx, MON)
    assert _uses_on(ctx, plan.meals, "cloudleaf", (MON, TUE)), (
        "W6: the use_soon item appears in a Monday or Tuesday meal"
    )
    assert rules.check(list(plan.meals), ctx) == []

    cancelled = _note(
        rules, 1, "use_soon", {"item": "cloudleaf", "cancelled_on": SUN.isoformat()}, SUN, None
    )
    assert rules.check(week, replace(base, notes=(cancelled,))) == [], (
        "W6: a cancelled use_soon note changes nothing"
    )

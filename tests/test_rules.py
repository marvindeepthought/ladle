"""Builder unit tests for app/rules.py and app/planner.py (P1), beyond acceptance/."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app import planner, rules
from app.rules import Context, Dish, Item, Meal, Note, PantryItem

MON = date(2026, 12, 14)
SUN = MON - timedelta(days=1)


def _ctx(dishes: list[Dish], items: list[Item], pantry=(), notes=(), history=()) -> Context:
    return Context(
        dishes={d.id: d for d in dishes},
        items={i.item: i for i in items},
        pantry=tuple(pantry),
        notes=tuple(notes),
        history=tuple(history),
        next_shop=MON + timedelta(days=6),
    )


def _dish(i: int, items=("rice",), gap=3, side=False, slots=("lunch", "dinner")) -> Dish:
    return Dish(i, f"d{i}", frozenset(slots), tuple(items), side, gap, True)


RICE = Item("rice", False, True)
VEG = Item("gourd", True, False)


@pytest.mark.parametrize(
    ("a", "b", "n"),
    [
        (MON, MON, 0),
        (MON, MON + timedelta(days=2), 2),
        (MON + timedelta(days=5), MON + timedelta(days=7), 1),  # Sat -> Mon
        (SUN, MON + timedelta(days=13), 12),
        (MON + timedelta(days=3), MON, 0),
    ],
)
def test_cook_days_between(a: date, b: date, n: int) -> None:
    assert rules.cook_days_between(a, b) == n


def test_add_cook_days_skips_sunday_and_inverts_counting() -> None:
    sat = MON + timedelta(days=5)
    assert rules.add_cook_days(sat, 2) == MON + timedelta(days=8)
    assert rules.add_cook_days(SUN, 2) == MON + timedelta(days=1)
    assert rules.add_cook_days(MON, 0) == MON
    for n in range(1, 15):
        assert rules.cook_days_between(SUN, rules.add_cook_days(SUN, n)) == n
    with pytest.raises(ValueError):
        rules.add_cook_days(MON, -1)


def test_week_slots_needs_a_monday() -> None:
    assert len(rules.week_slots(MON)) == 12
    with pytest.raises(ValueError):
        rules.week_slots(SUN)


def test_note_open_window_and_cancel() -> None:
    n = Note(1, "exclude_item", {"item": "x", "cancelled_on": "2026-12-16"}, MON, None)
    assert not n.is_open(SUN)
    assert n.is_open(MON + timedelta(days=1))
    assert not n.is_open(MON + timedelta(days=2))
    bad = Note(2, "exclude_dish", {"dish_id": True}, None, None)
    assert bad.dish_id() is None


def test_rule4_uses_latest_row_and_ignores_unused_rows() -> None:
    early = PantryItem("gourd", "in_stock", SUN, MON + timedelta(days=1))
    late = PantryItem("gourd", "in_stock", SUN, MON + timedelta(days=4))
    ctx = _ctx([_dish(1), _dish(2, ("gourd",))], [RICE, VEG], pantry=[early, late])
    owed = rules.owed_perishables(ctx, MON, MON + timedelta(days=5))
    assert owed == {"gourd": MON + timedelta(days=4)}
    used = rules.owed_perishables(
        _ctx([_dish(1), _dish(2, ("gourd",))], [RICE, VEG], pantry=[early]),
        MON,
        MON + timedelta(days=5),
    )
    assert used == {"gourd": MON + timedelta(days=1)}


def test_item_bought_again_clears_item_out() -> None:
    out = Note(1, "item_out", {"item": "rice"}, MON, None)
    ctx = _ctx([_dish(1)], [RICE], notes=[out])
    assert not rules.in_stock(ctx, "rice", MON)
    bought = PantryItem("rice", "in_stock", MON + timedelta(days=1), None)
    ctx2 = _ctx([_dish(1)], [RICE], pantry=[bought], notes=[out])
    assert rules.in_stock(ctx2, "rice", MON + timedelta(days=2))


def test_use_soon_ignores_rows_bought_after_note_and_staples() -> None:
    note = Note(1, "use_soon", {"item": "gourd"}, MON, None)
    old = PantryItem("gourd", "in_stock", SUN, MON + timedelta(days=5))
    new = PantryItem("gourd", "in_stock", MON + timedelta(days=1), MON + timedelta(days=5))
    ctx = _ctx([], [VEG, RICE], pantry=[old, new], notes=[note])
    assert rules.effective_expiry(ctx, old, MON) == MON + timedelta(days=2)
    assert rules.effective_expiry(ctx, new, MON) == MON + timedelta(days=5)
    staple_note = Note(2, "use_soon", {"item": "rice"}, MON, None)
    rice = PantryItem("rice", "in_stock", SUN, None)
    assert rules.effective_expiry(_ctx([], [RICE], [rice], [staple_note]), rice, MON) is None


def test_score_prefers_never_cooked_then_lower_id_in_code_plan() -> None:
    hist = (Meal(MON - timedelta(days=3), "lunch", 0, 1),)
    ctx = _ctx([_dish(1), _dish(2)], [RICE], history=hist)
    assert rules.score(ctx, 2, MON, []) > rules.score(ctx, 1, MON, [])
    plan = planner.code_plan(ctx, MON)
    assert plan.meals[0].dish_id == 2


def test_code_plan_reports_unfilled_slots() -> None:
    ctx = _ctx([_dish(1, slots=("lunch",))], [RICE])
    plan = planner.code_plan(ctx, MON)
    assert (MON, "dinner") in plan.unfilled
    assert rules.check(plan.meals, ctx) == []


def test_code_plan_respects_gap_to_later_locked_meal() -> None:
    locked = (Meal(MON + timedelta(days=1), "lunch", 0, 1, locked=True),)
    ctx = _ctx([_dish(1), _dish(2), _dish(3), _dish(4), _dish(5)], [RICE])
    plan = planner.code_plan(ctx, MON, locked)
    assert locked[0] in plan.meals
    assert rules.check(plan.meals, ctx) == []


def test_use_soon_ends_when_note_expires_or_is_cancelled_and_needs_a_date() -> None:
    old = PantryItem("gourd", "in_stock", SUN, MON + timedelta(days=5))
    wed = MON + timedelta(days=2)

    def exp(note: Note, on: date) -> date | None:
        return rules.effective_expiry(_ctx([], [VEG], [old], [note]), old, on)

    expiring = Note(1, "use_soon", {"item": "gourd"}, MON, MON + timedelta(days=1))
    assert exp(expiring, MON) == wed
    assert exp(expiring, wed) == old.expires_on
    cancelled = Note(2, "use_soon", {"item": "gourd", "cancelled_on": "2026-12-15"}, MON, None)
    assert exp(cancelled, MON) == wed
    assert exp(cancelled, MON + timedelta(days=1)) == old.expires_on
    undated = Note(3, "use_soon", {"item": "gourd"}, None, None)
    assert exp(undated, MON) == old.expires_on


def test_item_out_without_effective_from_stays_out_despite_rows() -> None:
    out = Note(1, "item_out", {"item": "rice"}, None, None)
    rice = PantryItem("rice", "in_stock", MON, None)
    assert not rules.in_stock(_ctx([_dish(1)], [RICE], [rice], [out]), "rice", MON)


def test_as_of_judges_use_soon_on_one_day() -> None:
    from dataclasses import replace

    old = PantryItem("gourd", "in_stock", SUN, MON + timedelta(days=5))
    note = Note(1, "use_soon", {"item": "gourd"}, MON, MON + timedelta(days=1))
    ctx = _ctx([], [VEG], [old], [note])
    fri = MON + timedelta(days=4)
    # Judged per day, the note has expired by Friday, so the old expiry is back.
    assert rules.has_stock_row(ctx, "gourd", fri)
    # Judged as of Monday (plan start or today), the moved expiry (Wednesday) holds all week.
    assert not rules.has_stock_row(replace(ctx, as_of=MON), "gourd", fri)
    assert rules.has_stock_row(replace(ctx, as_of=MON), "gourd", MON + timedelta(days=2))

"""Builder unit tests for the P2 planner (tech-design 6.5), beyond acceptance/."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import db, events, llm, planner, rules
from app.rules import Context, Dish, Item, Meal, PantryItem

MON = date(2026, 12, 14)
TUE = MON + timedelta(days=1)
WED = MON + timedelta(days=2)
NOW = datetime(2026, 12, 13, 15, 30, tzinfo=UTC)

RICE = Item("rice", False, True)
GOURD = Item("gourd", True, False)


def _dish(i: int, items=("rice",), gap=3, side=False, slots=("lunch", "dinner")) -> Dish:
    return Dish(i, f"dish{i}", frozenset(slots), tuple(items), side, gap, True, f"t{i}")


def _ctx(dishes, items=(RICE, GOURD), pantry=(), history=()) -> Context:
    return Context(
        dishes={d.id: d for d in dishes},
        items={i.item: i for i in items},
        pantry=tuple(pantry),
        notes=(),
        history=tuple(history),
        next_shop=MON + timedelta(days=6),
        as_of=MON,
    )


def _message(text: str, stop: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop)


def _answer(entries: list[tuple[date, str, int, list[int], str]]) -> str:
    return json.dumps(
        {
            "slots": [
                {"date": d.isoformat(), "slot": s, "dish_id": m, "side_ids": sides, "reason": r}
                for d, s, m, sides, r in entries
            ]
        }
    )


class Fake:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls: list[list[dict[str, Any]]] = []

    def __call__(self, messages, tools=None, tool_choice=None, output_format=None):
        self.calls.append([dict(m) for m in messages])
        answer = self.answers[min(len(self.calls), len(self.answers)) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return SimpleNamespace(message=_message(answer), call_id=1, cost_usd=0.0)


DISHES = [_dish(i) for i in range(1, 6)] + [_dish(10 + i, side=True) for i in range(1, 4)]
TWO = [(MON, "lunch"), (MON, "dinner")]


def test_valid_answer_keeps_sides_and_needs_one_call() -> None:
    ctx = _ctx(DISHES)
    fake = Fake(_answer([(MON, "lunch", 1, [11, 12], "Good."), (MON, "dinner", 2, [13], "Ok.")]))
    result = planner.plan_slots(ctx, TWO, call=fake)
    assert len(fake.calls) == 1 and result.fallback == () and result.violations == []
    assert [(m.slot, m.position, m.dish_id) for m in result.meals] == [
        ("lunch", 0, 1),
        ("lunch", 1, 11),
        ("lunch", 2, 12),
        ("dinner", 0, 2),
        ("dinner", 1, 13),
    ]
    assert result.slots[0].chosen == (1, 11, 12) and result.slots[0].reason == "Good."
    assert planner.run_outcome(result) == "ok"


@pytest.mark.parametrize(
    "sides",
    [[99], [11, 11], [11, 12, 13], [1]],  # unknown, repeated, too many, a main as a side
)
def test_bad_sides_fail_as_not_a_candidate(sides: list[int]) -> None:
    ctx = _ctx(DISHES)
    bad = _answer([(MON, "lunch", 1, sides, "x"), (MON, "dinner", 2, [], "y")])
    result = planner.plan_slots(ctx, TWO, call=Fake(bad))
    lunch = result.slots[0]
    assert lunch.rule_failures[0] == "not_a_candidate" and lunch.filled_by_code
    assert not result.slots[1].filled_by_code
    assert result.retries == 2


def test_missing_slot_and_unknown_main() -> None:
    ctx = _ctx(DISHES)
    result = planner.plan_slots(ctx, TWO, call=Fake(_answer([(MON, "lunch", 42, [], "x")])))
    assert result.slots[0].rule_failures[0] == "not_a_candidate"
    assert result.slots[1].rule_failures == ("missing_slot",)
    assert all(p.filled_by_code for p in result.slots) and result.violations == []


def test_retry_then_pass_keeps_the_fixed_answer() -> None:
    ctx = _ctx(DISHES)
    first = _answer([(MON, "lunch", 1, [], "a"), (MON, "dinner", 1, [], "b")])
    second = _answer([(MON, "lunch", 1, [], "a"), (MON, "dinner", 2, [], "b")])
    fake = Fake(first, second)
    result = planner.plan_slots(ctx, TWO, call=fake)
    assert len(fake.calls) == 2 and result.retries == 1
    assert result.slots[1].rule_failures == ("repeat_gap",)
    assert not any(p.filled_by_code for p in result.slots)
    assert result.fallback == ()


def test_rule_4_failure_fails_slots_up_to_the_expiry_and_code_fill_uses_the_item() -> None:
    veg = _dish(7, items=("gourd",))
    ctx = _ctx([*DISHES, veg], pantry=[PantryItem("gourd", "in_stock", MON, TUE)])
    slots = [(MON, "lunch"), (MON, "dinner"), (TUE, "lunch"), (TUE, "dinner"), (WED, "lunch")]
    ignores = _answer(
        [(d, s, i, [], "x") for (d, s), i in zip(slots, [1, 2, 3, 4, 5], strict=True)]
    )
    result = planner.plan_slots(ctx, slots, call=Fake(ignores))
    failing = {(p.date, p.slot) for p in result.slots if "perishable_unused" in p.rule_failures}
    assert failing == set(slots[:4])  # Wed is after gourd's expiry
    assert result.violations == []
    assert any(m.dish_id == 7 and m.date <= TUE for m in result.meals)
    wed = result.slots[4]
    assert not wed.filled_by_code and wed.chosen == (5,)


def test_error_after_a_retry_drops_the_earlier_answer() -> None:
    ctx = _ctx(DISHES)
    half = _answer([(MON, "lunch", 1, [], "a"), (MON, "dinner", 1, [], "b")])
    fake = Fake(half, llm.LLMError("boom"))
    result = planner.plan_slots(ctx, TWO, call=fake)
    assert len(fake.calls) == 2
    assert all(p.filled_by_code for p in result.slots)
    assert result.fallback == ("filled_by_code", "model_error")


def test_locked_slots_are_inputs_not_planned() -> None:
    ctx = _ctx(DISHES)
    locked = [Meal(MON, "lunch", 0, 1, locked=True)]
    fake = Fake(_answer([(MON, "dinner", 2, [], "x")]))
    result = planner.plan_slots(ctx, TWO, locked=locked, call=fake)
    assert [(p.date, p.slot) for p in result.slots] == [(MON, "dinner")]
    assert all(m.slot == "dinner" for m in result.meals)
    data = fake.calls[0][0]["content"]
    assert "<plan_data>" in data and '"locked_meals"' in data
    block = json.loads(data.split("<plan_data>\n", 1)[1].split("\n</plan_data>", 1)[0])
    assert [s["slot"] for s in block["slots"]] == ["dinner"]
    # dish 1 is locked at lunch, so it is not a dinner candidate (gap 3)
    assert 1 not in [c["id"] for c in block["slots"][0]["main_candidates"]]


def test_no_model_plans_by_code_and_says_so() -> None:
    result = planner.plan_slots(_ctx(DISHES), TWO)
    assert all(p.filled_by_code and p.retries == 0 for p in result.slots)
    assert planner.run_outcome(result) == "fallback:filled_by_code"


def test_score_value_sorts_like_the_tuple() -> None:
    tuples = [(0, 0, 0), (0, 0, 5), (0, 0, 10_000), (1, -6, 0), (1, -1, 3), (1, 0, 0)]
    values = [planner.score_value(t) for t in tuples]
    assert values == sorted(values) and len(set(values)) == len(values)


def test_code_reason_counts_cook_days_since_last_cooked() -> None:
    ctx = _ctx(DISHES, history=[Meal(MON - timedelta(days=4), "lunch", 0, 1)])  # Thursday
    plan = planner.SlotPlan(MON, "lunch", (1,), None, (), (), 0, (), True)
    assert planner.code_reason(ctx, plan) == "Not cooked for 3 cook days."


def test_clean_reason_refuses_non_text() -> None:
    assert planner.clean_reason(None, _ctx(DISHES), (1,), MON) is None


# --- storing, swaps and the llm.py path ---------------------------------------------------


@pytest.fixture
def conn(tmp_path: Path):
    path = tmp_path / "ladle.db"
    db.migrate(path)
    c = sqlite3.connect(path)
    for i in (1, 2):
        c.execute(
            "INSERT INTO dishes (id, name_en, name_ta, slots, main_items, repeat_gap_days)"
            ' VALUES (?, ?, ?, \'["lunch","dinner"]\', \'["rice"]\', 3)',
            (i, f"dish{i}", f"t{i}"),
        )
    c.commit()
    yield c
    c.close()


def test_store_plan_refuses_a_slot_that_already_has_a_meal(conn: sqlite3.Connection) -> None:
    result = planner.plan_slots(_ctx(DISHES[:2]), TWO)
    planner.store_plan(conn, result, job="week_plan")
    conn.commit()
    with pytest.raises(ValueError, match="already has a stored meal"):
        planner.store_plan(conn, result, job="week_plan")
    assert conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 1


def _swap_event(conn: sqlite3.Connection, day: date) -> None:
    events.record(
        conn,
        {
            "event_id": str(uuid.uuid4()),
            "type": "meal_swapped",
            "device_role": "household",
            "app_version": "0.1.0",
            "device_ts": "2026-12-10T10:00:00+05:30",
            "payload": {
                "date": day.isoformat(),
                "slot": "lunch",
                "from_dish": 1,
                "to_dish": 2,
                "offered_rank": None,
                "via": "bot",
            },
        },
    )


def test_load_swaps_reads_meal_swapped_since_a_date(conn: sqlite3.Connection) -> None:
    _swap_event(conn, MON - timedelta(days=40))
    _swap_event(conn, MON - timedelta(days=3))
    swaps = planner.load_swaps(conn, MON - timedelta(weeks=planner.SWAP_WEEKS))
    assert swaps == [planner.Swap(MON - timedelta(days=3), "lunch", 1, 2)]


class _Messages:
    def __init__(self, text: str) -> None:
        self.text = text
        self.created: list[dict[str, Any]] = []

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=1000)

    def create(self, **request: Any) -> SimpleNamespace:
        self.created.append(request)
        usage = SimpleNamespace(input_tokens=1000, output_tokens=200)
        return SimpleNamespace(
            stop_reason="end_turn",
            usage=usage,
            content=[SimpleNamespace(type="text", text=self.text)],
        )


def test_plan_week_goes_through_llm_call(tmp_path: Path) -> None:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    dishes = [_dish(i) for i in range(1, 9)]
    days = rules.week_slots(MON)
    order = [1, 2, 3, 4, 5, 6, 7, 8, 1, 2, 3, 4]
    text = _answer([(d, s, i, [], "Fine.") for (d, s), i in zip(days, order, strict=True)])
    messages = _Messages(text)
    client = llm.LLM(path, SimpleNamespace(messages=messages), now=lambda: NOW)
    run_id = client.start_run("week_plan")
    result = planner.plan_week(_ctx(dishes), MON, llm=client, run_id=run_id)
    assert result.fallback == () and len(result.meals) == 12
    (request,) = messages.created
    assert request["output_config"]["format"] == dict(planner.OUTPUT_FORMAT)
    assert request["system"] == llm.load_prompt("week_plan").text
    c = sqlite3.connect(path)
    try:
        row = c.execute("SELECT purpose, prompt_name, ok FROM llm_calls").fetchone()
    finally:
        c.close()
    assert row == ("week_plan", "week_plan", 1)


def test_lunch_before_dinner_when_only_dinner_uses_the_due_item() -> None:
    # Review round 1: slot names compared as text put lunch after dinner.
    dinner_only = _dish(7, items=("gourd",), slots=("dinner",))
    ctx = _ctx([*DISHES, dinner_only], pantry=[PantryItem("gourd", "in_stock", MON, MON)])
    result = planner.plan_slots(ctx, TWO)
    assert all(p.relaxations == () for p in result.slots), [p.relaxations for p in result.slots]
    assert result.slots[1].chosen == (7,) and result.fallback == ("filled_by_code",)


def test_plan_week_needs_a_run_id_with_llm(tmp_path: Path) -> None:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    client = llm.LLM(path, SimpleNamespace(messages=_Messages("{}")), now=lambda: NOW)
    with pytest.raises(ValueError, match="run_id"):
        planner.plan_week(_ctx(DISHES), MON, llm=client)


# --- rule 8 (meal composition) ------------------------------------------------------------


def _tagged(i: int, kind: str | None, *, side: bool = False, items=("rice",)) -> Dish:
    base = _dish(i, items=items, side=side)
    if side:
        return Dish(**{**base.__dict__, "side_kind": kind})
    return Dish(**{**base.__dict__, "needs_side": kind})


def test_untagged_main_with_three_sides_breaks_rule_8() -> None:
    ctx = _ctx(
        [
            _dish(1),
            _tagged(11, "veg", side=True),
            _tagged(12, "veg", side=True),
            _tagged(13, "curry", side=True),
        ]
    )
    meals = [Meal(MON, "lunch", 0, 1)] + [Meal(MON, "lunch", p, 10 + p) for p in (1, 2, 3)]
    (v,) = rules.check(meals, ctx)
    assert (v.rule, v.code, v.position, v.dish_id) == (8, "wrong_side", 0, 1)


def test_staple_relaxation_still_pairs_a_tagged_main() -> None:
    # The only main was cooked Saturday (1 cook day): only the staple step lets it in, and
    # it still gets its chutney side.
    ctx = _ctx(
        [_tagged(1, "chutney"), _tagged(11, "chutney", side=True)],
        history=[Meal(MON - timedelta(days=2), "dinner", 0, 1)],
    )
    result = planner.plan_slots(ctx, [(MON, "lunch")])
    (slot,) = result.slots
    assert slot.relaxations == ("drop_rule_4", "shorten_gap", "staple_dish")
    assert slot.chosen == (1, 11) and result.violations == []


def test_migration_006_refuses_an_unknown_side_kind(tmp_path: Path) -> None:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    c = sqlite3.connect(path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(
                "INSERT INTO dishes (name_en, name_ta, slots, main_items, repeat_gap_days,"
                " needs_side) VALUES ('x', 'y', '[\"lunch\"]', '[\"rice\"]', 3, 'pickle')"
            )
    finally:
        c.close()


def test_context_from_case_reads_and_checks_side_tags() -> None:
    dish = {"id": 1, "name_en": "a", "slots": ["lunch"], "main_items": ["rice"]}
    case = {"monday": "2026-12-14", "catalog": {"dishes": [{**dish, "needs_side": "curry"}]}}
    ctx, _, _ = planner.context_from_case(case)
    assert ctx.dishes[1].needs_side == "curry"
    bad = {"monday": "2026-12-14", "catalog": {"dishes": [{**dish, "needs_side": "pickle"}]}}
    with pytest.raises(ValueError, match="side tags"):
        planner.context_from_case(bad)

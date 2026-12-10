"""P2 Planner pick, retries, code fill, relaxations (GitHub issue #25, specs/issues.md P2).

Criteria (prd 12 "Week and planner" and "Bot", tech-design 16.4); each test name carries its ID:

    W2   a fake model that always repeats a dish -> after 2 retries the code fills the slot,
         plan_generated has filled_by_code = true, all hard rules pass.
    W8   a slot with no candidate -> relaxations applied in order, logged, all remaining rules
         pass; more expiring perishables than slots -> fewest-days-left used first.
    G9   a planner reason containing a URL, markup or a dish not in the plan -> stripped or
         replaced by a code reason.

    W17  meal composition (prd 5.2 rule 8): a main tagged needs_side: chutney planned with one
         chutney side passes rule 8; with no side, a veg side, or a chutney plus a second side
         it fails; a tagged main whose side kind has no candidate for the slot is not a
         candidate; code fill gives a tagged main its side.

Interface contract: tech-design 6.5 (added on this issue's branch; numbered 6.4 until the
review round 1 fixes), on top of 6.3 (P1, merged) and 7.1 (F3, merged). W17 adds the
"Sides" item of 6.5 and the needs_side / side_kind catalog fields of 4.1 (migration 006).

    app/planner.py
        plan_slots(ctx, slots, *, locked=(), call=None, swaps=()) -> PlanResult
        PlanResult(meals, slots: list[SlotPlan], unfilled, violations, fallback, retries)
        SlotPlan(date, slot, chosen, reason, candidates, rule_failures, retries,
                 relaxations, filled_by_code)
        store_plan(conn, result, *, job) -> int   (caller's transaction; never commits)
        clean_reason(text, ctx, slot_plan_dishes, day) -> str | None
        code_reason(ctx, slot_plan) -> str
    call: (messages, tools=None, tool_choice=None, output_format=None) -> LLMResult; the
    answer is the first text block, JSON {"slots": [{date, slot, dish_id, side_ids, reason}]}.

The fake model here is a plain callable returning an object shaped like LLMResult (message,
call_id, cost_usd); no SDK, no network. Contexts come from rules.load_context on a database
made by booting F1's app and importing acceptance/fixtures/p2/catalog.json (synthetic,
invented dishes and items), then narrowed per test with dataclasses.replace, so dish ids and
names are the stored ones and store_plan can write meals for them.

Dates: Mon 2026-12-14 to Sat 2026-12-19 (2026-12-13 is a Sunday); next shop Sun 2026-12-20.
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
from datetime import date
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG = Path(__file__).resolve().parent / "fixtures" / "p2" / "catalog.json"
IMPORT_SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
DB_ENV = "LADLE_DB_PATH"

FRI_PREV = date(2026, 12, 11)
SAT_PREV = date(2026, 12, 12)
MON = date(2026, 12, 14)
TUE = date(2026, 12, 15)
WED = date(2026, 12, 16)
THU = date(2026, 12, 17)
SAT = date(2026, 12, 19)

# (item, perishable, always_stocked)
ITEMS = (
    ("rice", False, True),
    ("lentils", False, True),
    ("oil", False, True),
    ("flour", False, True),
    ("glowroot", True, False),
    ("mistleaf", True, False),
    ("ashberry", True, False),
    ("brinefig", True, False),
    ("coldmelon", True, False),
)

STAPLE_BOWLS = (
    "Kelvi Bowl",
    "Marro Plate",
    "Sundu Mix",
    "Teppa Porridge",
    "Vanni Grits",
    "Oru Flatbread",
    "Pazha Kanji",
    "Nilla Dal",
)

RELAXED_REASON = "No dish passed every rule; rules relaxed."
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
        pytest.fail(f"P2: cannot import {name} (tech-design 6.5 interface): {exc!r}")


def _need(module: ModuleType, *names: str) -> None:
    missing = [n for n in names if not hasattr(module, n)]
    if missing:
        pytest.fail(f"P2: {module.__name__} lacks {missing} (tech-design 6.5 interface)")


# --- database and context ----------------------------------------------------------------


@dataclass
class Env:
    db_path: Path
    ids: dict[str, int]  # name_en -> dish id
    rules: ModuleType
    planner: ModuleType
    llm: ModuleType

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def ctx(
        self,
        dishes: Sequence[str],
        *,
        pantry: Sequence[tuple[str, date]] = (),
        history: Sequence[tuple[date, str, str]] = (),
    ) -> Any:
        """load_context on the fixture DB, narrowed to `dishes`, with pantry and history.

        pantry: (item, expires_on), bought SAT_PREV, in stock.
        history: (date, slot, dish name), position 0.
        """
        r = self.rules
        conn = self.connect()
        try:
            base = r.load_context(conn, MON)
        finally:
            conn.close()
        keep = {self.ids[n] for n in dishes}
        return replace(
            base,
            dishes={i: d for i, d in base.dishes.items() if i in keep},
            pantry=tuple(
                r.PantryItem(item=i, status="in_stock", bought_on=SAT_PREV, expires_on=e)
                for i, e in pantry
            ),
            notes=(),
            history=tuple(
                r.Meal(date=d, slot=s, position=0, dish_id=self.ids[n]) for d, s, n in history
            ),
        )


def _boot_app(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a fully migrated database by booting F1's app on it (startup runs migrations)."""
    with monkeypatch.context() as m:
        m.setenv(DB_ENV, str(db_path))
        _purge_app_modules(m)
        try:
            module = importlib.import_module("app.main")
            from fastapi.testclient import TestClient
        except ImportError as exc:
            pytest.fail(f"P2: cannot import app.main to build the fixture database: {exc!r}")
        with TestClient(module.app):
            pass


def _make_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog: Path) -> Env:
    db_path = tmp_path / "ladle.db"
    _boot_app(db_path, monkeypatch)
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(IMPORT_SCRIPT), str(catalog)],
        cwd=REPO_ROOT,
        env=dict(os.environ, **{DB_ENV: str(db_path)}),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"P2 fixture: catalog import failed:\n{result.stdout}"
    conn = sqlite3.connect(db_path)
    try:
        for item, perishable, staple in ITEMS:
            conn.execute(
                "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
                " VALUES (?, ?, ?, ?, ?)",
                (item, "staple" if staple else "veg", 180 if staple else 5, perishable, staple),
            )
        conn.commit()
        ids = {name: i for i, name in conn.execute("SELECT id, name_en FROM dishes")}
    finally:
        conn.close()
    rules = _import("app.rules")
    planner = _import("app.planner")
    llm = _import("app.llm")
    _need(planner, "plan_slots", "store_plan", "clean_reason", "code_reason")
    return Env(db_path=db_path, ids=ids, rules=rules, planner=planner, llm=llm)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    yield _make_env(tmp_path, monkeypatch, CATALOG)


# --- fake model --------------------------------------------------------------------------


def _answer(picks: Sequence[tuple[date, str, int, str]]) -> str:
    return json.dumps(
        {
            "slots": [
                {"date": d.isoformat(), "slot": s, "dish_id": i, "side_ids": [], "reason": why}
                for d, s, i, why in picks
            ]
        }
    )


def _result(text: str, stop_reason: str = "end_turn") -> SimpleNamespace:
    message = SimpleNamespace(
        id="msg_fake",
        type="message",
        role="assistant",
        model="claude-sonnet-5-5",
        content=[SimpleNamespace(type="text", text=text)],
        stop_reason=stop_reason,
        usage=SimpleNamespace(
            input_tokens=100,
            output_tokens=50,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )
    return SimpleNamespace(message=message, call_id=1, cost_usd=0.0)


class FakeModel:
    """A `call` for plan_slots: returns the same answer every time (or raises)."""

    def __init__(self, text: str = "", *, stop_reason: str = "end_turn", raises: Any = None):
        self.text = text
        self.stop_reason = stop_reason
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        messages: Any,
        tools: Any = None,
        tool_choice: Any = None,
        output_format: Any = None,
    ) -> SimpleNamespace:
        self.calls.append(
            {
                "messages": json.loads(json.dumps(list(messages), default=_jsonable)),
                "output_format": output_format,
            }
        )
        if self.raises is not None:
            raise self.raises
        return _result(self.text, self.stop_reason)


def _jsonable(obj: Any) -> Any:
    if hasattr(obj, "__dict__"):
        return vars(obj)
    return str(obj)


def _bare(cls: type[BaseException]) -> BaseException:
    """An instance of an llm.py exception without guessing its constructor."""
    return cls.__new__(cls)


# --- helpers -----------------------------------------------------------------------------


def _week(rules: ModuleType) -> list[tuple[date, str]]:
    return [(d, s) for d, s in rules.week_slots(MON)]


def _slot(result: Any, day: date, slot: str) -> Any:
    found = [sp for sp in result.slots if sp.date == day and sp.slot == slot]
    assert len(found) == 1, f"P2: PlanResult.slots must hold exactly one SlotPlan for {day} {slot}"
    return found[0]


def _main(result: Any, day: date, slot: str) -> int | None:
    mains = [
        m.dish_id for m in result.meals if m.date == day and m.slot == slot and m.position == 0
    ]
    assert len(mains) <= 1, f"P2: more than one main planned for {day} {slot}"
    return mains[0] if mains else None


def _codes(violations: Sequence[Any]) -> set[tuple[int, str]]:
    return {(v.rule, v.code) for v in violations}


def _events(conn: sqlite3.Connection, type_: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT payload, device_role FROM events WHERE type = ? ORDER BY server_ts", (type_,)
    ).fetchall()
    return [dict(json.loads(p), _device_role=role) for p, role in rows]


def _event_slot(payload: dict[str, Any], day: date, slot: str) -> dict[str, Any]:
    found = [s for s in payload["slots"] if s["date"] == day.isoformat() and s["slot"] == slot]
    assert len(found) == 1, f"P2: plan_generated must log one entry for {day} {slot}"
    return found[0]


# =========================================================================================
# W2: a model that keeps repeating a dish -> 2 retries, then code fills; rules pass
# =========================================================================================


def _repeating_week(env: Env) -> list[tuple[date, str, int, str]]:
    """A clean week of the 8 staple bowls (gap 3), except Tue lunch repeats Mon dinner's dish."""
    order = [0, 1, 2, 3, 4, 5, 6, 7, 0, 1, 2, 3]
    picks = [
        (d, s, env.ids[STAPLE_BOWLS[k]], CLEAN_REASON)
        for (d, s), k in zip(_week(env.rules), order, strict=True)
    ]
    picks[2] = (TUE, "lunch", env.ids[STAPLE_BOWLS[1]], CLEAN_REASON)  # Mon dinner's dish again
    return picks


def test_W2_repeated_dish_gets_two_retries_then_code_fill(env: Env) -> None:
    ctx = env.ctx(STAPLE_BOWLS)
    picks = _repeating_week(env)
    model = FakeModel(_answer(picks))

    result = env.planner.plan_slots(ctx, _week(env.rules), call=model)

    assert len(model.calls) == 3, (
        f"W2: a slot failing every answer gets 2 retries (3 calls); got {len(model.calls)} calls"
    )
    assert result.retries == 2, f"W2: PlanResult.retries should be 2, got {result.retries}"
    assert model.calls[0]["output_format"] is not None, (
        "W2: the model answer is structured output (tech-design 6.5: output_format JSON schema)"
    )
    for n, call in enumerate(model.calls[1:], start=1):
        roles = [m["role"] for m in call["messages"]]
        assert roles == ["user"] + ["assistant", "user"] * n, (
            f"W2: retry {n} must send the earlier answers back as assistant turns, each"
            f" followed by a code-rendered user message; roles were {roles}"
        )
        feedback = json.dumps(call["messages"][-1]["content"])
        assert TUE.isoformat() in feedback and "repeat_gap" in feedback, (
            "W2: the retry message must name the failing slot's date and its rule code"
        )

    tue = _slot(result, TUE, "lunch")
    assert tue.filled_by_code is True, "W2: the slot still failing after 2 retries is code-filled"
    assert tue.retries == 2, (
        f"W2: the failing slot's SlotPlan.retries should be 2, got {tue.retries}"
    )
    assert tue.rule_failures == ("repeat_gap",), (
        f"W2: the failing slot's rule_failures should be ('repeat_gap',), got {tue.rule_failures}"
    )
    repeated = env.ids[STAPLE_BOWLS[1]]
    assert _main(result, TUE, "lunch") not in (None, repeated), (
        "W2: code fill must replace the repeated dish on Tue lunch"
    )
    assert tue.chosen and tue.chosen[0] == _main(result, TUE, "lunch")
    assert tue.reason, "W2: a code-filled slot gets a code reason"

    for d, s, dish, why in picks:
        if (d, s) == (TUE, "lunch"):
            continue
        sp = _slot(result, d, s)
        assert sp.filled_by_code is False, f"W2: {d} {s} passed, so it keeps the model's pick"
        assert _main(result, d, s) == dish, f"W2: {d} {s} should keep the model's dish {dish}"
        assert sp.reason == why, f"W2: {d} {s} should keep the model's clean reason"

    assert result.violations == [], f"W2: all hard rules pass; got {result.violations}"
    assert env.rules.check(list(result.meals), ctx) == [], "W2: rules.check finds a violation"
    assert len({(m.date, m.slot) for m in result.meals if m.position == 0}) == 12
    assert "filled_by_code" in result.fallback, f"W2: fallback {result.fallback}"
    assert result.unfilled == []


def test_W2_plan_generated_logs_filled_by_code(env: Env) -> None:
    ctx = env.ctx(STAPLE_BOWLS)
    result = env.planner.plan_slots(
        ctx, _week(env.rules), call=FakeModel(_answer(_repeating_week(env)))
    )

    conn = env.connect()
    try:
        env.planner.store_plan(conn, result, job="week_plan")
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 0, (
            "W2: store_plan runs in the caller's transaction and must not commit"
        )
        assert _events(conn, "plan_generated") == []

        version = env.planner.store_plan(conn, result, job="week_plan")
        conn.commit()

        row = conn.execute("SELECT job, inputs FROM plans WHERE version = ?", (version,)).fetchone()
        assert row is not None and row[0] == "week_plan"
        inputs = json.loads(row[1])
        assert inputs["slots"] == 12 and inputs["retries"] == 2, f"W2: plans.inputs {inputs}"
        assert "filled_by_code" in inputs["fallback"], f"W2: plans.inputs {inputs}"

        meals = conn.execute(
            "SELECT date, slot, dish_id, status, reason FROM meals"
            " WHERE plan_version = ? AND position = 0",
            (version,),
        ).fetchall()
        assert len(meals) == 12, f"W2: 12 planned mains stored, got {len(meals)}"
        assert all(m[3] == "planned" and m[4] for m in meals)

        events = _events(conn, "plan_generated")
        assert len(events) == 1, f"W2: one plan_generated event, got {len(events)}"
        payload = events[0]
        assert payload["_device_role"] == "system"
        assert len(payload["slots"]) == 12
        tue = _event_slot(payload, TUE, "lunch")
        assert tue["filled_by_code"] is True, "W2: plan_generated has filled_by_code = true"
        assert tue["retries"] == 2 and tue["rule_failures"] == ["repeat_gap"], tue
        others = [
            s for s in payload["slots"] if (s["date"], s["slot"]) != (TUE.isoformat(), "lunch")
        ]
        assert all(s["filled_by_code"] is False for s in others)
        assert all(
            {"dish_id", "score"} <= set(c) for s in payload["slots"] for c in s["candidates"]
        ), "W2: plan_generated candidates are {dish_id, score}"
    finally:
        conn.close()


def test_W2_unreadable_answers_get_two_retries_then_code_fills_every_slot(env: Env) -> None:
    ctx = env.ctx(STAPLE_BOWLS)
    model = FakeModel("Sure! Here is a lovely plan for your week.")

    result = env.planner.plan_slots(ctx, _week(env.rules), call=model)

    assert len(model.calls) == 3, f"W2: unreadable answers get 2 retries; got {len(model.calls)}"
    assert all(sp.filled_by_code for sp in result.slots), "W2: every slot is code-filled"
    assert all("bad_output" in sp.rule_failures for sp in result.slots)
    assert result.violations == [] and env.rules.check(list(result.meals), ctx) == []
    assert len([m for m in result.meals if m.position == 0]) == 12


def test_W2_refusal_counts_as_unreadable(env: Env) -> None:
    ctx = env.ctx(STAPLE_BOWLS)
    model = FakeModel(_answer(_repeating_week(env)), stop_reason="refusal")

    result = env.planner.plan_slots(ctx, _week(env.rules), call=model)

    assert len(model.calls) == 3, "W2: a refusal is unreadable and gets the same 2 retries"
    assert all(sp.filled_by_code for sp in result.slots)
    assert env.rules.check(list(result.meals), ctx) == []


@pytest.mark.parametrize(
    ("exc_name", "code"), [("CapExceeded", "cap"), ("LLMError", "model_error")]
)
def test_W2_cap_or_model_error_stops_the_model_and_code_fills(
    env: Env, exc_name: str, code: str
) -> None:
    _need(env.llm, exc_name)
    ctx = env.ctx(STAPLE_BOWLS)
    model = FakeModel(raises=_bare(getattr(env.llm, exc_name)))

    result = env.planner.plan_slots(ctx, _week(env.rules), call=model)

    assert len(model.calls) == 1, f"W2: {exc_name} stops the model at once (no retry)"
    assert all(sp.filled_by_code for sp in result.slots)
    assert code in result.fallback and "filled_by_code" in result.fallback, result.fallback
    assert env.planner.run_outcome(result).startswith("fallback:")
    assert env.rules.check(list(result.meals), ctx) == []
    assert len([m for m in result.meals if m.position == 0]) == 12


# =========================================================================================
# W8: no candidate -> relaxations in order, logged; fewest days left first
# =========================================================================================

MON_LUNCH = [(MON, "lunch")]


def _only_rules(violations: Sequence[Any], allowed: set[tuple[int, str]]) -> None:
    extra = _codes(violations) - allowed
    assert not extra, f"W8: rules that were not relaxed must still pass; found {extra}"


def test_W8_drop_rule_4_when_due_item_has_no_dish_in_slot(env: Env) -> None:
    # glowroot expires Monday; its only dish is dinner-only, so Mon lunch has no option
    # using it. Relaxation 1 drops the due-item restriction; nothing else is needed.
    ctx = env.ctx(["Kelvi Bowl", "Glowroot Fry"], pantry=[("glowroot", MON)])

    result = env.planner.plan_slots(ctx, MON_LUNCH)

    sp = _slot(result, MON, "lunch")
    assert sp.relaxations == ("drop_rule_4",), f"W8: relaxations {sp.relaxations}"
    assert sp.chosen == (env.ids["Kelvi Bowl"],)
    assert sp.filled_by_code is True and sp.reason == RELAXED_REASON, sp.reason
    assert result.violations == [], "W8: a logged relaxation waives rule 4 for that item"
    _only_rules(env.rules.check(list(result.meals), ctx), {(4, "perishable_unused")})
    assert "relaxation" in result.fallback, result.fallback


def test_W8_shorten_gap_after_drop_rule_4(env: Env) -> None:
    # Kelvi Bowl (gap 3) was cooked Fri: 2 cook days before Mon. It passes only at gap 2.
    ctx = env.ctx(
        ["Kelvi Bowl", "Glowroot Fry"],
        pantry=[("glowroot", MON)],
        history=[(FRI_PREV, "dinner", "Kelvi Bowl")],
    )

    result = env.planner.plan_slots(ctx, MON_LUNCH)

    sp = _slot(result, MON, "lunch")
    assert sp.relaxations == ("drop_rule_4", "shorten_gap"), f"W8: relaxations {sp.relaxations}"
    assert sp.chosen == (env.ids["Kelvi Bowl"],)
    assert env.rules.cook_days_between(FRI_PREV, MON) >= 2, "shortened gap is never below 2"
    assert result.violations == []
    _only_rules(
        env.rules.check(list(result.meals), ctx), {(4, "perishable_unused"), (3, "repeat_gap")}
    )


def _all_three_ctx(env: Env) -> Any:
    # Kelvi Bowl and Mistleaf Kootu were both cooked Sat: 1 cook day before Mon, under even
    # the shortened gap of 2. Only the staple-dish step lets Kelvi Bowl (all staples) in;
    # Mistleaf Kootu uses a tracked item, so it never qualifies.
    return env.ctx(
        ["Kelvi Bowl", "Glowroot Fry", "Mistleaf Kootu"],
        pantry=[("glowroot", MON), ("mistleaf", SAT)],
        history=[(SAT_PREV, "lunch", "Kelvi Bowl"), (SAT_PREV, "dinner", "Mistleaf Kootu")],
    )


def test_W8_staple_dish_after_shorten_gap(env: Env) -> None:
    ctx = _all_three_ctx(env)

    result = env.planner.plan_slots(ctx, MON_LUNCH)

    sp = _slot(result, MON, "lunch")
    assert sp.relaxations == ("drop_rule_4", "shorten_gap", "staple_dish"), (
        f"W8: relaxations must be applied and logged in order; got {sp.relaxations}"
    )
    assert sp.chosen == (env.ids["Kelvi Bowl"],), "W8: only an all-staple dish qualifies"
    assert sp.filled_by_code is True and sp.reason == RELAXED_REASON
    assert result.violations == []
    _only_rules(
        env.rules.check(list(result.meals), ctx), {(4, "perishable_unused"), (3, "repeat_gap")}
    )


def test_W8_relaxations_are_logged_in_plan_generated(env: Env) -> None:
    result = env.planner.plan_slots(_all_three_ctx(env), MON_LUNCH)

    conn = env.connect()
    try:
        version = env.planner.store_plan(conn, result, job="week_plan")
        conn.commit()
        events = _events(conn, "plan_generated")
        assert len(events) == 1
        logged = _event_slot(events[0], MON, "lunch")
        assert logged["relaxations"] == ["drop_rule_4", "shorten_gap", "staple_dish"], logged
        assert logged["filled_by_code"] is True
        inputs = json.loads(
            conn.execute("SELECT inputs FROM plans WHERE version = ?", (version,)).fetchone()[0]
        )
        assert "relaxation" in inputs["fallback"], inputs
    finally:
        conn.close()


def test_W8_slot_with_nothing_left_is_unfilled(env: Env) -> None:
    # The only lunch dish needs mistleaf, which is not in stock; no staple dish exists;
    # glowroot is due Monday but its only dish is dinner-only, so every step is tried.
    ctx = env.ctx(["Mistleaf Kootu", "Glowroot Fry"], pantry=[("glowroot", MON)])

    result = env.planner.plan_slots(ctx, MON_LUNCH)

    sp = _slot(result, MON, "lunch")
    assert sp.relaxations == ("drop_rule_4", "shorten_gap", "staple_dish"), sp.relaxations
    assert sp.chosen == () and sp.reason is None
    assert result.unfilled == [(MON, "lunch")] and result.meals == []
    assert "unfilled" in result.fallback, result.fallback


def test_W8_more_expiring_perishables_than_slots_fewest_days_left_first(env: Env) -> None:
    # Three perishables, two slots. Dish ids run Ashberry < Brinefig < Coldmelon, while
    # expiry runs brinefig (Tue) < ashberry (Wed) < coldmelon (Thu), so lowest-id ties
    # can't pass for fewest days left.
    ctx = env.ctx(
        ["Kelvi Bowl", "Ashberry Curry", "Brinefig Stew", "Coldmelon Poriyal"],
        pantry=[("ashberry", WED), ("brinefig", TUE), ("coldmelon", THU)],
    )
    assert env.ids["Ashberry Curry"] < env.ids["Brinefig Stew"] < env.ids["Coldmelon Poriyal"]

    result = env.planner.plan_slots(ctx, [(MON, "lunch"), (MON, "dinner")])

    assert _main(result, MON, "lunch") == env.ids["Brinefig Stew"], (
        "W8: the perishable with the fewest days left (brinefig, Tue) is used first"
    )
    assert _main(result, MON, "dinner") == env.ids["Ashberry Curry"], (
        "W8: then the next fewest (ashberry, Wed); coldmelon (Thu) waits"
    )
    assert result.violations == [] and env.rules.check(list(result.meals), ctx) == []


# =========================================================================================
# G9: model reasons with a URL, markup or another dish -> replaced by a code reason
# =========================================================================================


def _g9_ctx(env: Env) -> Any:
    return env.ctx(
        [*STAPLE_BOWLS, "Glowroot Fry"],
        pantry=[("glowroot", TUE)],
    )


@pytest.mark.parametrize(
    "text",
    [
        "Recipe at https://example.com/recipe",
        "See www.example.com for the method",
        "Method on example.com/kanji today",
        "<b>Fresh</b> and quick",
        "**Fresh** and quick",
        "Fresh `and` quick",
        "Fresh_and quick",
        "Fresh [and] quick",
        "# Fresh and quick",
        "Fresh | quick",
        "Fresh {and} quick",
        "",
        "   ",
        "x" * 201,
    ],
)
def test_G9_reason_with_url_or_markup_or_bad_length_is_refused(env: Env, text: str) -> None:
    ctx = _g9_ctx(env)
    assert env.planner.clean_reason(text, ctx, (env.ids["Kelvi Bowl"],), MON) is None, (
        f"G9: clean_reason must refuse {text[:40]!r}"
    )


def test_G9_reason_naming_a_dish_not_in_the_slot_is_refused(env: Env) -> None:
    ctx = _g9_ctx(env)
    chosen = (env.ids["Kelvi Bowl"],)
    clean = env.planner.clean_reason
    assert clean("Lighter than marro plate tonight.", ctx, chosen, MON) is None, (
        "G9: another catalog dish's English name, any case, is refused"
    )
    assert clean("Lighter than மாரோ தட்டு tonight.", ctx, chosen, MON) is None, (
        "G9: another catalog dish's Tamil name is refused"
    )
    assert clean("Uses mistleaf while fresh.", ctx, chosen, MON) is None, (
        "G9: an item neither in stock nor in the slot's dishes is refused"
    )
    assert (
        clean("Kelvi Bowl is light tonight.", ctx, chosen, MON) == "Kelvi Bowl is light tonight."
    ), "G9: naming the slot's own dish is fine"
    assert clean("Uses glowroot while fresh.", ctx, chosen, MON) == "Uses glowroot while fresh.", (
        "G9: an item in stock on the day may be named"
    )
    assert clean("A vanilla dalliance of a meal.", ctx, chosen, MON) is not None, (
        "G9: dish names match whole words only ('Nilla Dal' is not in 'vanilla dalliance')"
    )


def test_G9_reason_is_cleaned_and_capped(env: Env) -> None:
    ctx = _g9_ctx(env)
    chosen = (env.ids["Kelvi Bowl"],)
    clean = env.planner.clean_reason
    assert clean("Light\x07 and  quick \n for a\x00 weekday.", ctx, chosen, MON) == CLEAN_REASON
    assert clean("y" * 200, ctx, chosen, MON) == "y" * 200, "G9: 200 characters is allowed"


def test_G9_bad_model_reasons_are_replaced_by_code_reasons(env: Env) -> None:
    ctx = _g9_ctx(env)
    ids = env.ids
    picks = [
        (MON, "lunch", ids["Kelvi Bowl"], "Recipe at https://example.com/kelvi"),
        (MON, "dinner", ids["Glowroot Fry"], "<script>x</script> **use it**"),
        (TUE, "lunch", ids["Marro Plate"], "Better than Sundu Mix today."),
        (TUE, "dinner", ids["Sundu Mix"], CLEAN_REASON),
    ]
    slots = [(d, s) for d, s, _, _ in picks]
    model = FakeModel(_answer(picks))

    result = env.planner.plan_slots(ctx, slots, call=model)

    assert len(model.calls) == 1, "G9: a valid plan needs no retry; reasons are not rules"
    for d, s, dish, _ in picks:
        sp = _slot(result, d, s)
        assert sp.filled_by_code is False and _main(result, d, s) == dish, (
            f"G9: {d} {s}: a bad reason replaces the reason, not the model's dish"
        )
    assert _slot(result, MON, "lunch").reason == "Not cooked recently."
    assert _slot(result, MON, "dinner").reason == "Uses glowroot before it goes off."
    assert _slot(result, TUE, "lunch").reason == "Not cooked recently."
    assert _slot(result, TUE, "dinner").reason == CLEAN_REASON, "G9: a clean reason is kept"
    for sp in result.slots:
        if sp.reason != CLEAN_REASON:
            assert sp.reason == env.planner.code_reason(ctx, sp)

    conn = env.connect()
    try:
        version = env.planner.store_plan(conn, result, job="week_plan")
        conn.commit()
        stored = dict(
            ((d, s), r)
            for d, s, r in conn.execute(
                "SELECT date, slot, reason FROM meals WHERE plan_version = ? AND position = 0",
                (version,),
            )
        )
        logged = _events(conn, "plan_generated")[0]
    finally:
        conn.close()
    for d, s, _, _ in picks:
        sp = _slot(result, d, s)
        assert stored[(d.isoformat(), s)] == sp.reason, "G9: meals.reason holds the kept reason"
        assert _event_slot(logged, d, s)["reason"] == sp.reason
    assert not any("example.com" in (r or "") or "<" in (r or "") for r in stored.values())


# =========================================================================================
# W17: meal composition (prd 5.2 rule 8): a tagged main gets exactly one side of its kind
# =========================================================================================

SIDES_CATALOG = Path(__file__).resolve().parent / "fixtures" / "p2" / "catalog_sides.json"
OLD_DAY = date(2026, 11, 30)  # a Monday, well past every repeat gap before MON

# fixtures/p2/catalog_sides.json (synthetic):
#   mains:  Ravo Cakes (needs chutney), Lunu Rotti (needs curry), Sera Mash (untagged)
#   sides:  Pelu Chutney, Amba Chutney, Glow Chutney (glowroot) - chutney;
#           Dorai Poriyal - veg; Kova Curry - curry, dinner only


@pytest.fixture
def senv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    """The P2 environment with the side-tagged catalog (needs_side / side_kind, migration 006)."""
    yield _make_env(tmp_path, monkeypatch, SIDES_CATALOG)


def _sides_ctx(
    env: Env,
    dishes: Sequence[str],
    *,
    pantry: Sequence[tuple[str, date]] = (),
    history: Sequence[tuple[date, str, int, str]] = (),
) -> Any:
    """Like Env.ctx, but history carries a position: (date, slot, position, dish name)."""
    ctx = env.ctx(dishes, pantry=pantry)
    return replace(
        ctx,
        history=tuple(
            env.rules.Meal(date=d, slot=s, position=p, dish_id=env.ids[n]) for d, s, p, n in history
        ),
    )


def _composed(env: Env, day: date, slot: str, main: str, *sides: str) -> list[Any]:
    meal = env.rules.Meal
    return [meal(date=day, slot=slot, position=0, dish_id=env.ids[main])] + [
        meal(date=day, slot=slot, position=k, dish_id=env.ids[s])
        for k, s in enumerate(sides, start=1)
    ]


def _sides_of(result: Any, day: date, slot: str) -> list[int]:
    return [
        m.dish_id
        for m in sorted(result.meals, key=lambda m: m.position)
        if m.date == day and m.slot == slot and m.position > 0
    ]


def test_W17_load_context_reads_side_tags(senv: Env) -> None:
    ctx = senv.ctx(["Ravo Cakes", "Sera Mash", "Pelu Chutney", "Dorai Poriyal"])
    ravo = ctx.dishes[senv.ids["Ravo Cakes"]]
    assert getattr(ravo, "needs_side", None) == "chutney", (
        "W17: rules.Dish.needs_side must hold the catalog's needs_side (tech-design 6.5 Sides)"
    )
    assert getattr(ravo, "side_kind", "unset") is None
    assert getattr(ctx.dishes[senv.ids["Sera Mash"]], "needs_side", "unset") is None
    assert getattr(ctx.dishes[senv.ids["Pelu Chutney"]], "side_kind", None) == "chutney"
    assert getattr(ctx.dishes[senv.ids["Dorai Poriyal"]], "side_kind", None) == "veg"


def test_W17_tagged_main_with_one_side_of_its_kind_passes_rule_8(senv: Env) -> None:
    ctx = senv.ctx(["Ravo Cakes", "Pelu Chutney"])
    meals = _composed(senv, MON, "lunch", "Ravo Cakes", "Pelu Chutney")
    assert senv.rules.check(meals, ctx) == [], (
        "W17: a chutney-tagged main with one chutney side passes every rule"
    )


@pytest.mark.parametrize(
    ("sides", "codes"),
    [
        ((), {"missing_side"}),
        # tech-design 6.5 names missing_side "when it has no side of that kind" and wrong_side
        # "when it has a side of another kind": a lone veg side fits both words, so either
        # code is accepted; that it is exactly one rule 8 violation on the main is not open.
        (("Dorai Poriyal",), {"missing_side", "wrong_side"}),
        (("Pelu Chutney", "Amba Chutney"), {"wrong_side"}),
        (("Pelu Chutney", "Dorai Poriyal"), {"wrong_side"}),
    ],
    ids=["no_side", "veg_side", "two_chutneys", "chutney_plus_veg"],
)
def test_W17_tagged_main_without_exactly_one_side_of_its_kind_fails_rule_8(
    senv: Env, sides: tuple[str, ...], codes: set[str]
) -> None:
    ctx = senv.ctx(["Ravo Cakes", "Pelu Chutney", "Amba Chutney", "Dorai Poriyal"])
    meals = _composed(senv, MON, "lunch", "Ravo Cakes", *sides)

    violations = senv.rules.check(meals, ctx)

    assert len(violations) == 1, (
        f"W17: Ravo Cakes (needs chutney) with sides {sides} must break rule 8 once, on the"
        f" main, and nothing else; got {violations}"
    )
    v = violations[0]
    assert v.rule == 8 and v.code in codes, f"W17: expected rule 8 {sorted(codes)}, got {v}"
    assert (v.date, v.slot, v.position, v.dish_id) == (
        MON,
        "lunch",
        0,
        senv.ids["Ravo Cakes"],
    ), f"W17: the rule 8 violation is reported on the main; got {v}"


def test_W17_untagged_main_keeps_up_to_two_sides(senv: Env) -> None:
    ctx = senv.ctx(["Sera Mash", "Pelu Chutney", "Dorai Poriyal"])
    rules = senv.rules
    assert rules.check(_composed(senv, MON, "lunch", "Sera Mash"), ctx) == []
    assert (
        rules.check(
            _composed(senv, MON, "lunch", "Sera Mash", "Pelu Chutney", "Dorai Poriyal"), ctx
        )
        == []
    ), "W17: an untagged main keeps the older shape, up to 2 sides of any kind"


def test_W17_tagged_main_is_a_candidate_only_when_its_side_kind_is(senv: Env) -> None:
    ctx = senv.ctx(["Ravo Cakes", "Lunu Rotti", "Sera Mash", "Pelu Chutney", "Kova Curry"])
    ids = senv.ids
    lunch = senv.rules.candidates(ctx, MON, "lunch", [])
    dinner = senv.rules.candidates(ctx, MON, "dinner", [])
    assert ids["Lunu Rotti"] not in lunch, (
        "W17: Lunu Rotti needs a curry side; the only curry side is dinner-only, so it is not"
        " a lunch candidate"
    )
    assert ids["Ravo Cakes"] in lunch and ids["Sera Mash"] in lunch
    assert ids["Lunu Rotti"] in dinner, "W17: at dinner its curry side is a candidate"


@pytest.mark.parametrize("why", ["no_side_of_kind", "side_not_in_stock", "side_repeat_gap"])
def test_W17_tagged_main_whose_side_has_no_candidate_is_not_a_candidate(
    senv: Env, why: str
) -> None:
    if why == "no_side_of_kind":
        ctx = _sides_ctx(senv, ["Ravo Cakes", "Sera Mash", "Dorai Poriyal"])
    elif why == "side_not_in_stock":  # Glow Chutney needs glowroot; none in the pantry
        ctx = _sides_ctx(senv, ["Ravo Cakes", "Sera Mash", "Glow Chutney"])
    else:  # Pelu Chutney was a side on Sat: 1 cook day, under the side gap of 3
        ctx = _sides_ctx(
            senv,
            ["Ravo Cakes", "Sera Mash", "Pelu Chutney"],
            history=[(SAT_PREV, "dinner", 0, "Sera Mash"), (SAT_PREV, "dinner", 1, "Pelu Chutney")],
        )
        assert senv.ids["Pelu Chutney"] not in senv.rules.candidates(
            ctx, MON, "lunch", [], side=True
        )

    mains = senv.rules.candidates(ctx, MON, "lunch", [])

    assert senv.ids["Ravo Cakes"] not in mains, (
        f"W17 ({why}): no chutney side is a side candidate for Mon lunch, so the"
        " chutney-tagged main is not a candidate"
    )


def test_W17_code_fill_gives_a_tagged_main_its_side_ties_to_lower_id(senv: Env) -> None:
    ctx = senv.ctx(["Ravo Cakes", "Pelu Chutney", "Amba Chutney", "Dorai Poriyal"])
    ids = senv.ids
    assert ids["Pelu Chutney"] < ids["Amba Chutney"]

    result = senv.planner.plan_slots(ctx, [(MON, "lunch")])

    assert _main(result, MON, "lunch") == ids["Ravo Cakes"]
    assert _sides_of(result, MON, "lunch") == [ids["Pelu Chutney"]], (
        "W17: code fill gives a tagged main exactly one side of its kind, the top-scoring one;"
        " two never-cooked chutneys tie, so the lower id"
    )
    sp = _slot(result, MON, "lunch")
    assert sp.chosen == (ids["Ravo Cakes"], ids["Pelu Chutney"]), sp.chosen
    assert sp.filled_by_code is True
    assert result.violations == [] and senv.rules.check(list(result.meals), ctx) == []


def test_W17_code_fill_side_is_the_top_scoring_of_its_kind(senv: Env) -> None:
    # Pelu Chutney (lower id) was cooked 2 weeks ago; Amba Chutney never was, so it ranks first.
    ctx = _sides_ctx(
        senv,
        ["Ravo Cakes", "Sera Mash", "Pelu Chutney", "Amba Chutney"],
        history=[(OLD_DAY, "lunch", 0, "Sera Mash"), (OLD_DAY, "lunch", 1, "Pelu Chutney")],
    )
    ids = senv.ids
    # Make Ravo Cakes the only main so the test is about the side.
    ctx = replace(ctx, dishes={i: d for i, d in ctx.dishes.items() if i != ids["Sera Mash"]})

    result = senv.planner.plan_slots(ctx, [(MON, "lunch")])

    assert _sides_of(result, MON, "lunch") == [ids["Amba Chutney"]], (
        "W17: code fill picks the top-scoring side of the main's kind (never cooked ranks first)"
    )
    assert senv.rules.check(list(result.meals), ctx) == []


def test_W17_code_fill_gives_an_untagged_main_no_side(senv: Env) -> None:
    ctx = senv.ctx(["Sera Mash", "Pelu Chutney", "Dorai Poriyal"])

    result = senv.planner.plan_slots(ctx, [(MON, "lunch")])

    assert _main(result, MON, "lunch") == senv.ids["Sera Mash"]
    assert _sides_of(result, MON, "lunch") == [], "W17: an untagged main gets no side"


def _sides_answer(picks: Sequence[tuple[date, str, int, list[int], str]]) -> str:
    return json.dumps(
        {
            "slots": [
                {"date": d.isoformat(), "slot": s, "dish_id": i, "side_ids": sides, "reason": why}
                for d, s, i, sides, why in picks
            ]
        }
    )


def test_W17_model_pick_with_its_side_is_kept_and_stored(senv: Env) -> None:
    ctx = senv.ctx(["Ravo Cakes", "Sera Mash", "Pelu Chutney", "Amba Chutney", "Dorai Poriyal"])
    ids = senv.ids
    model = FakeModel(
        _sides_answer([(MON, "lunch", ids["Ravo Cakes"], [ids["Amba Chutney"]], CLEAN_REASON)])
    )

    result = senv.planner.plan_slots(ctx, [(MON, "lunch")], call=model)

    sent = json.dumps(model.calls[0]["messages"], ensure_ascii=False)
    assert "needs_side" in sent and "side_kind" in sent, (
        "W17: the model input shows needs_side and side_kind (tech-design 6.5 Sides)"
    )
    assert len(model.calls) == 1, "W17: a correct pairing passes; no retry"
    sp = _slot(result, MON, "lunch")
    assert sp.filled_by_code is False
    assert _sides_of(result, MON, "lunch") == [ids["Amba Chutney"]], "W17: the model's side kept"

    conn = senv.connect()
    try:
        version = senv.planner.store_plan(conn, result, job="week_plan")
        conn.commit()
        stored = conn.execute(
            "SELECT position, dish_id FROM meals WHERE plan_version = ? ORDER BY position",
            (version,),
        ).fetchall()
    finally:
        conn.close()
    assert stored == [(0, ids["Ravo Cakes"]), (1, ids["Amba Chutney"])], (
        f"W17: the side is stored as position 1; got {stored}"
    )


@pytest.mark.parametrize("bad", ["no_side", "veg_side"])
def test_W17_model_pick_without_its_side_fails_rule_8_then_code_fills_with_side(
    senv: Env, bad: str
) -> None:
    ctx = senv.ctx(["Ravo Cakes", "Pelu Chutney", "Dorai Poriyal"])
    ids = senv.ids
    sides = [] if bad == "no_side" else [ids["Dorai Poriyal"]]
    model = FakeModel(_sides_answer([(MON, "lunch", ids["Ravo Cakes"], sides, CLEAN_REASON)]))

    result = senv.planner.plan_slots(ctx, [(MON, "lunch")], call=model)

    assert len(model.calls) == 3, (
        f"W17: a wrong pairing fails the slot like any rule (2 retries); got {len(model.calls)}"
    )
    sp = _slot(result, MON, "lunch")
    assert set(sp.rule_failures) & {"missing_side", "wrong_side"}, (
        f"W17: the slot's rule_failures carry the rule 8 code; got {sp.rule_failures}"
    )
    assert sp.filled_by_code is True
    assert _main(result, MON, "lunch") == ids["Ravo Cakes"]
    assert _sides_of(result, MON, "lunch") == [ids["Pelu Chutney"]], (
        "W17: code fill gives the tagged main its chutney side"
    )
    assert result.violations == [] and senv.rules.check(list(result.meals), ctx) == []


@pytest.mark.parametrize(
    ("dish", "ok"),
    [
        ({"needs_side": "chutney"}, True),
        ({"side": True, "side_kind": "veg"}, True),
        ({"needs_side": None}, True),
        ({"side": True, "needs_side": "chutney"}, False),
        ({"side_kind": "veg"}, False),
        ({"needs_side": "pickle"}, False),
        ({"side": True, "side_kind": "sauce"}, False),
    ],
    ids=[
        "main_tagged",
        "side_tagged",
        "main_null",
        "needs_side_on_side",
        "side_kind_on_main",
        "bad_needs_side",
        "bad_side_kind",
    ],
)
def test_W17_catalog_check_accepts_side_tags(
    tmp_path: Path, dish: dict[str, Any], ok: bool
) -> None:
    base = {
        "name_en": "Test Dish",
        "name_ta": "சோதனை",
        "slots": ["lunch"],
        "main_items": ["flour"],
        "repeat_gap_days": 3,
    }
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"dishes": [dict(base, **dish)]}), encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(IMPORT_SCRIPT), "--check", str(path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    last = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
    if ok:
        assert result.returncode == 0 and last == "0 errors", (
            f"W17: tech-design 4.1 accepts {dish}; got exit {result.returncode}, {last!r}"
        )
    else:
        assert result.returncode != 0 and last != "0 errors", (
            f"W17: tech-design 4.1 refuses {dish}; got exit {result.returncode}, {last!r}"
        )

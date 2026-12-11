"""Builder unit tests for B8 (tech-design 8.8) beyond the acceptance tests: refusals, texts,
the savepoint preview writing nothing, the event fields, the reason never stored, the replanned
and unfilled unskip texts, and the default spec registration. No network, no model."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from app import clock, db
from app.bot import meal_skip
from app.bot import proposals as bot_proposals

NOW = datetime(2026, 12, 15, 4, 30, tzinfo=UTC)  # Tue 15 Dec, 10:00 IST
WED = date(2026, 12, 16)
LUNCH = {"date": WED, "slot": "lunch"}

DISHES = [
    (1, "Alpha Kootu", '["alpha"]', 0),
    (2, "Beta Rasam", '["beta"]', 0),
    (3, "Gamma Poriyal", '["gamma"]', 1),
]


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    c = db.connect(path)
    with clock.frozen(NOW):
        c.execute("BEGIN")
        for dish_id, name, items, side in DISHES:
            c.execute(
                "INSERT INTO dishes (id, name_en, name_ta, slots, main_items, side) "
                "VALUES (?, ?, 'x', '[\"lunch\", \"dinner\"]', ?, ?)",
                (dish_id, name, items, side),
            )
            c.execute(
                "INSERT INTO items (item, category, perishable, always_stocked) "
                "VALUES (?, 'veg', 0, 1)",
                (json.loads(items)[0],),
            )
        c.execute(
            "INSERT INTO plans (version, created_at, job) VALUES (1, ?, 'week_plan')",
            (NOW.isoformat(),),
        )
        for slot, dish in (("lunch", 1), ("dinner", 2)):
            c.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version) "
                "VALUES (?, ?, 0, ?, 1)",
                (WED.isoformat(), slot, dish),
            )
        c.execute(
            "INSERT INTO meals (date, slot, position, dish_id, plan_version) "
            "VALUES (?, 'lunch', 1, 3, 1)",
            (WED.isoformat(),),
        )
        c.execute("COMMIT")
        yield c
    c.close()


def rows(c: sqlite3.Connection, slot: str = "lunch") -> list[tuple[Any, ...]]:
    return c.execute(
        "SELECT position, dish_id, status, row_version FROM meals WHERE date = ? AND slot = ? "
        "ORDER BY position",
        (WED.isoformat(), slot),
    ).fetchall()


def events(c: sqlite3.Connection, type_: str) -> list[dict[str, Any]]:
    return [
        json.loads(p)
        for (p,) in c.execute("SELECT payload FROM events WHERE type = ? ORDER BY rowid", (type_,))
    ]


def apply(c: sqlite3.Connection, fn: Any, fields: dict[str, Any], role: str = "k") -> None:
    c.execute("BEGIN IMMEDIATE")
    fn(c, fields, role)
    c.execute("COMMIT")


def test_default_specs_hold_b3_and_b8() -> None:
    actions = [s.action for s in bot_proposals.default_specs()]
    assert actions[:3] == [s.action for s in bot_proposals.B3_SPECS]
    assert {"skip_meal", "unskip_meal"} <= set(actions)
    assert all(s.kind == "meal" for s in meal_skip.SPECS)


def test_skip_texts_refusals_and_apply(conn: sqlite3.Connection) -> None:
    assert meal_skip.render_skip(conn, LUNCH) == (
        "Skip Wednesday 16 Dec lunch?",
        "Skipped Wednesday 16 Dec lunch.",
    )
    assert meal_skip.check_skip(conn, LUNCH) is None
    assert meal_skip.check_skip(conn, {"date": date(2026, 12, 17), "slot": "lunch"}) == (
        "Nothing is planned for Thursday 17 Dec lunch."
    )
    apply(conn, meal_skip.apply_skip, {**LUNCH, "reason": "eating out at a friend's"})
    assert [(p, s, v) for p, _, s, v in rows(conn)] == [(0, "skipped", 2), (1, "skipped", 2)]
    assert [s for _, _, s, _ in rows(conn, "dinner")] == ["planned"]
    (ev,) = events(conn, "meal_status_set")
    assert ev.pop("actual_dish", None) is None
    assert ev == {
        "date": "2026-12-16",
        "slot": "lunch",
        "status": "skipped",
        "changed_by": "k",
        "previous_status": "planned",
        "via": "bot",
    }
    # The reason is stored nowhere (prd 8.6): not in events, not in meals or days.
    dump = json.dumps([list(r) for r in conn.execute("SELECT * FROM events")])
    dump += json.dumps([list(r) for r in conn.execute("SELECT * FROM meals")])
    dump += json.dumps([list(r) for r in conn.execute("SELECT * FROM days")])
    assert "friend" not in dump
    assert meal_skip.check_skip(conn, LUNCH) == "Wednesday 16 Dec lunch is already skipped."


def test_skip_and_unskip_refuse_a_skipped_day(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO days (date, skipped_reason) VALUES (?, 'away')", (WED.isoformat(),))
    assert meal_skip.check_skip(conn, LUNCH) == "Wednesday 16 Dec is already skipped."
    assert meal_skip.check_unskip(conn, LUNCH) == (
        "Wednesday 16 Dec is skipped. Unskip the day first."
    )


def test_unskip_refuses_a_slot_that_is_not_skipped(conn: sqlite3.Connection) -> None:
    assert meal_skip.check_unskip(conn, LUNCH) == "Wednesday 16 Dec lunch isn't skipped."


def test_unskip_restores_and_preview_writes_nothing(conn: sqlite3.Connection) -> None:
    with clock.frozen(NOW):
        apply(conn, meal_skip.apply_skip, LUNCH)
        assert meal_skip.check_unskip(conn, LUNCH) is None
        before = rows(conn)
        n_events = conn.execute("SELECT count(*) FROM events").fetchone()[0]
        assert meal_skip.render_unskip(conn, LUNCH) == (
            "Unskip Wednesday 16 Dec lunch?",
            "Unskipped Wednesday 16 Dec lunch.",
        )
        assert rows(conn) == before, "the preview must roll back"
        assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == n_events
        assert not conn.in_transaction
        apply(conn, meal_skip.apply_unskip, LUNCH, role="w")
    assert [(p, d, s, v) for p, d, s, v in rows(conn)] == [
        (0, 1, "planned", 3),
        (1, 3, "planned", 3),
    ]
    last = events(conn, "meal_status_set")[-1]
    assert (last["status"], last["previous_status"], last["changed_by"]) == (
        "planned",
        "skipped",
        "w",
    )
    assert events(conn, "plan_generated") == [], "no rule broken: no replan"


class _Meal:
    def __init__(self, d: date, slot: str, position: int, dish_id: int) -> None:
        self.date, self.slot, self.position, self.dish_id = d, slot, position, dish_id


class _Result:
    def __init__(self, meals: list[_Meal]) -> None:
        self.meals = meals


def _fake_planner(monkeypatch: pytest.MonkeyPatch, new_main: int | None, stored: list[Any]) -> None:
    from app import planner

    monkeypatch.setattr(planner, "failing_slots", lambda c, d, slots=None: {"lunch": ("x",)})
    meals = [] if new_main is None else [_Meal(WED, "lunch", 0, new_main)]
    monkeypatch.setattr(planner, "replan_day", lambda c, d, s: _Result(meals))
    monkeypatch.setattr(planner, "store_replan", lambda c, r, *, job: stored.append((r, job)) or 2)


def test_unskip_texts_for_a_replan(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored: list[Any] = []
    _fake_planner(monkeypatch, 2, stored)
    apply(conn, meal_skip.apply_skip, LUNCH)
    assert meal_skip.render_unskip(conn, LUNCH) == (
        "Unskip Wednesday 16 Dec lunch? Alpha Kootu with Gamma Poriyal no longer fits the rules, "
        "so it becomes Beta Rasam.",
        "Unskipped Wednesday 16 Dec lunch: Beta Rasam instead of Alpha Kootu with Gamma Poriyal.",
    )
    apply(conn, meal_skip.apply_unskip, LUNCH)
    assert [job for _, job in stored] == ["unskip_meal"]


def test_unskip_texts_when_no_dish_passes(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored: list[Any] = []
    _fake_planner(monkeypatch, None, stored)
    apply(conn, meal_skip.apply_skip, LUNCH)
    assert meal_skip.render_unskip(conn, LUNCH)[1] == (
        "Unskipped Wednesday 16 Dec lunch. No dish passes every rule, so it kept its dishes."
    )
    apply(conn, meal_skip.apply_unskip, LUNCH)
    assert len(stored) == 1, "store_replan keeps the old meals and logs the unfilled slot"


def test_replaced_rows_are_never_touched(conn: sqlite3.Connection) -> None:
    """A side a replan dropped (status `replaced`, P4 migration 007) stays as it is (8.8)."""
    conn.execute(
        "UPDATE meals SET status = 'replaced' WHERE date = ? AND slot = 'lunch' AND position = 1",
        (WED.isoformat(),),
    )
    with clock.frozen(NOW):
        apply(conn, meal_skip.apply_skip, LUNCH)
        assert rows(conn) == [(0, 1, "skipped", 2), (1, 3, "replaced", 1)]
        apply(conn, meal_skip.apply_unskip, LUNCH)
    assert rows(conn) == [(0, 1, "planned", 3), (1, 3, "replaced", 1)]


def test_unskip_text_names_every_dish_when_only_a_side_breaks_a_rule(
    conn: sqlite3.Connection,
) -> None:
    """Real planner (P4, code fill): an excluded side is replanned away, and the texts name the
    slot's whole dish list, so the proposal says exactly what changes (review round 1)."""
    with clock.frozen(NOW):
        apply(conn, meal_skip.apply_skip, LUNCH)
        conn.execute(
            "INSERT INTO notes (text, type, payload, effective_from, created_by_role) "
            "VALUES ('synthetic', 'exclude_item', '{\"item\": \"gamma\"}', '2026-12-15', 'k')"
        )
        text, done = meal_skip.render_unskip(conn, LUNCH)
        assert text == (
            "Unskip Wednesday 16 Dec lunch? Alpha Kootu with Gamma Poriyal no longer fits the "
            "rules, so it becomes Alpha Kootu."
        )
        assert done == (
            "Unskipped Wednesday 16 Dec lunch: Alpha Kootu instead of Alpha Kootu with "
            "Gamma Poriyal."
        )
        apply(conn, meal_skip.apply_unskip, LUNCH)
    assert [(p, d, s) for p, d, s, _ in rows(conn)] == [(0, 1, "planned"), (1, 3, "replaced")]
    (plan,) = events(conn, "plan_generated")
    assert plan["job"] == "unskip_meal"

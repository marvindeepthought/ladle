"""Unit tests for F4: the data-model migration's rules and app/seed.py.

Temp files only, synthetic values, no network. The acceptance tests in
acceptance/test_f4_data_model.py cover the criterion; these pin the details around it.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app import db, seed

DISH: dict[str, Any] = {
    "name_en": "Test Stew",
    "name_ta": "சோதனை",
    "slots": ["lunch"],
    "main_items": ["testbean"],
    "repeat_gap_days": 3,
}


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "t.db"
    db.migrate(path)
    c = db.connect(path)
    yield c
    c.close()


def _file(tmp_path: Path, name: str, data: Any) -> Path:
    p = tmp_path / name
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def _dish_id(conn: sqlite3.Connection) -> int:
    conn.execute(
        "INSERT INTO dishes (name_en, name_ta, slots, main_items) "
        "VALUES ('A', 'அ', '[\"lunch\"]', '[\"x\"]')"
    )
    return int(conn.execute("SELECT id FROM dishes WHERE name_en = 'A'").fetchone()[0])


# --- migration rules ----------------------------------------------------------------------


@pytest.mark.parametrize("table", ["plans", "capture_runs", "bot_messages"])
def test_append_only_tables_refuse_update_and_delete(conn: sqlite3.Connection, table: str) -> None:
    inserts = {
        "plans": "INSERT INTO plans (version, created_at, job) VALUES (1, 't', 'week_plan')",
        "capture_runs": "INSERT INTO capture_runs (account_label, started_at) VALUES ('a', 't')",
        "bot_messages": "INSERT INTO bot_messages (update_id, role) VALUES (1, 'admin')",
    }
    conn.execute(inserts[table])
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(f"UPDATE {table} SET household_id = household_id")  # noqa: S608
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(f"DELETE FROM {table}")  # noqa: S608


def test_fallback_notices_are_append_only(conn: sqlite3.Connection) -> None:
    # No household_id column here (a notice is per job run), so update a real column.
    conn.execute("INSERT INTO fallback_notices (run_id, reasons) VALUES (2, '[]')")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE fallback_notices SET sent_at = 't'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM fallback_notices")


def test_meal_row_version_defaults_to_1_and_slot_is_checked(conn: sqlite3.Connection) -> None:
    dish = _dish_id(conn)
    conn.execute("INSERT INTO plans (version, created_at, job) VALUES (1, 't', 'week_plan')")
    conn.execute(
        "INSERT INTO meals (date, slot, dish_id, plan_version) "
        "VALUES ('2026-12-14', 'lunch', ?, 1)",
        (dish,),
    )
    row = conn.execute("SELECT row_version, status, position, locked FROM meals").fetchone()
    assert row == (1, "planned", 0, 0)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO meals (date, slot, dish_id, plan_version) "
            "VALUES ('2026-12-14', 'breakfast', ?, 1)",
            (dish,),
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE meals SET row_version = NULL")


def test_meal_needs_a_known_dish_and_plan(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO meals (date, slot, dish_id, plan_version) "
            "VALUES ('2026-12-14', 'lunch', 999, 999)"
        )


def test_proposal_outcome_and_id_are_checked(conn: sqlite3.Connection) -> None:
    base = (
        "INSERT INTO proposals (id, role, chat_ref, action, created_at, expires_at, outcome) "
        "VALUES (?, 'admin', 'c', 'swap_meal', 't', 't', ?)"
    )
    conn.execute(base, ("a" * 22, None))
    conn.execute(base, ("b" * 22, "stale"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(base, ("c" * 22, "approved"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(base, ("short", None))


def test_one_open_alert_per_kind(conn: sqlite3.Connection) -> None:
    add = "INSERT INTO alerts (kind, message, raised_at, cleared_at) VALUES ('k', 'm', 't', ?)"
    conn.execute(add, ("t",))
    conn.execute(add, (None,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(add, (None,))


def test_bot_offset_holds_one_row(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO bot_offset (id, last_update_id) VALUES (1, 5)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO bot_offset (id, last_update_id) VALUES (2, 6)")


def test_purchase_state_is_checked(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO purchases (source) VALUES ('photo')")
    assert conn.execute("SELECT state FROM purchases").fetchone() == ("stored",)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE purchases SET state = 'done'")


# --- seed checks --------------------------------------------------------------------------


def test_check_reports_unknown_field(tmp_path: Path) -> None:
    p = _file(tmp_path, "c.json", {"dishes": [{**DISH, "repeat_gap": 2}]})
    parsed = seed.check_files([p])
    assert len(parsed.errors) == 1
    assert "unknown field repeat_gap" in parsed.errors[0]


@pytest.mark.parametrize("gap", [True, 0, 1.0, "2", None])
def test_check_rejects_gap_that_is_not_a_whole_number(tmp_path: Path, gap: Any) -> None:
    p = _file(tmp_path, "c.json", {"dishes": [{**DISH, "repeat_gap_days": gap}]})
    assert seed.check_files([p]).errors


@pytest.mark.parametrize("qty", [True, 0, -1, "1", None, float("inf"), float("nan")])
def test_check_rejects_bad_qty(tmp_path: Path, qty: Any) -> None:
    p = _file(tmp_path, "h.json", {"usual_haul": [{"item": "x", "qty": qty, "unit": "kg"}]})
    assert seed.check_files([p]).errors


def test_check_never_prints_values(tmp_path: Path) -> None:
    secretish = "value-that-must-not-appear"
    p = _file(tmp_path, "c.json", {"dishes": [{**DISH, "slots": [secretish]}]})
    errors = seed.check_files([p]).errors
    assert errors and not any(secretish in e for e in errors)


def test_two_haul_files_are_refused(tmp_path: Path) -> None:
    h = {"usual_haul": [{"item": "x", "qty": 1, "unit": "kg"}]}
    errors = seed.check_files([_file(tmp_path, "a.json", h), _file(tmp_path, "b.json", h)]).errors
    assert errors == [f"{tmp_path / 'b.json'}: more than one usual_haul file given"]


def test_file_with_both_kinds_is_refused(tmp_path: Path) -> None:
    p = _file(tmp_path, "c.json", {"dishes": [DISH], "usual_haul": []})
    assert seed.check_files([p]).errors


def test_missing_file_is_an_error_not_a_crash(tmp_path: Path) -> None:
    errors = seed.check_files([tmp_path / "nope.json"]).errors
    assert len(errors) == 1 and "cannot read file" in errors[0]


# --- seed writes --------------------------------------------------------------------------


def test_write_refuses_unchecked_data(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="failed its check"):
        seed.write(conn, seed.Parsed(errors=["x"]))


def test_same_name_in_two_catalog_files_later_file_wins(tmp_path: Path) -> None:
    a = _file(tmp_path, "a.json", {"dishes": [DISH]})
    b = _file(tmp_path, "b.json", {"dishes": [{**DISH, "repeat_gap_days": 5}]})
    path = tmp_path / "t.db"
    assert seed.import_files(path, [a, b]).errors == []
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT name_en, repeat_gap_days FROM dishes").fetchall() == [
            ("Test Stew", 5)
        ]


def test_catalog_only_import_leaves_usual_haul_alone(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    haul = _file(tmp_path, "h.json", {"usual_haul": [{"item": "x", "qty": 1, "unit": "kg"}]})
    seed.import_files(path, [haul])
    seed.import_files(path, [_file(tmp_path, "c.json", {"dishes": [DISH]})])
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT item FROM usual_haul").fetchall() == [("x",)]


def test_failed_write_rolls_back(conn: sqlite3.Connection) -> None:
    parsed = seed.Parsed(
        dishes=[seed.Dish("Ok", "சரி", ["lunch"], ["x"], 3)],
        haul=[seed.HaulEntry("x", -1.0, "kg")],  # bypasses the check; the table's CHECK fires
    )
    with pytest.raises(sqlite3.IntegrityError):
        seed.write(conn, parsed)
    assert conn.execute("SELECT COUNT(*) FROM dishes").fetchone() == (0,)
    assert not conn.in_transaction


def test_names_differing_only_in_outer_spaces_are_duplicates(tmp_path: Path) -> None:
    p = _file(tmp_path, "c.json", {"dishes": [DISH, {**DISH, "name_en": "Test Stew "}]})
    errors = seed.check_files([p]).errors
    assert len(errors) == 1 and "entry 2 (Test Stew): name_en repeats" in errors[0]


def test_infinity_in_json_text_is_not_a_quantity(tmp_path: Path) -> None:
    p = tmp_path / "h.json"
    p.write_text('{"usual_haul": [{"item": "x", "qty": Infinity, "unit": "kg"}]}', "utf-8")
    assert seed.check_files([p]).errors


def test_repeated_haul_item_is_refused(tmp_path: Path) -> None:
    entry = {"item": "x", "qty": 1, "unit": "kg"}
    p = _file(tmp_path, "h.json", {"usual_haul": [entry, {**entry, "item": " x"}]})
    errors = seed.check_files([p]).errors
    assert len(errors) == 1 and "entry 2: item repeats" in errors[0]


# --- items file (F6) ----------------------------------------------------------------------

ITEM: dict[str, Any] = {"item": "testbean", "shelf_days": 3, "perishable": True}


def test_item_names_trimmed_and_repeats_compare_trimmed(tmp_path: Path) -> None:
    p = _file(tmp_path, "i.json", {"items": [ITEM, {"item": " testbean "}]})
    errors = seed.check_files([p]).errors
    assert errors == [f"{p}: entry 2: item repeats an earlier entry in this file"]


def test_items_in_two_files_later_file_wins(tmp_path: Path) -> None:
    a = _file(tmp_path, "a.json", {"items": [ITEM]})
    b = _file(tmp_path, "b.json", {"items": [{**ITEM, "shelf_days": 9}]})
    path = tmp_path / "t.db"
    assert seed.import_files(path, [a, b]).errors == []
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT item, shelf_days FROM items").fetchall() == [("testbean", 9)]


def test_reference_check_skipped_when_items_file_is_broken(tmp_path: Path) -> None:
    """A broken items file gives its own problems only, not one per dish that names it."""
    items = _file(tmp_path, "i.json", {"items": [{"item": "other", "shelf_days": -1}]})
    cat = _file(tmp_path, "c.json", {"dishes": [DISH]})
    errors = seed.check_files([cat, items]).errors
    assert errors == [
        f"{items}: entry 1: shelf_days invalid (must be a whole number, 0 to 3650, or null)"
    ]
    not_list = _file(tmp_path, "n.json", {"items": {}})
    assert seed.check_files([cat, not_list]).errors == [f"{not_list}: items must be a list"]


def test_reference_check_uses_stored_and_run_items(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    assert seed.import_files(path, [_file(tmp_path, "i.json", {"items": [ITEM]})]).errors == []
    two = {**DISH, "main_items": ["testbean", "newleaf"]}
    cat = _file(tmp_path, "c.json", {"dishes": [two]})
    errors = seed.import_files(path, [cat]).errors
    assert errors == [
        f"{cat}: entry 1 (Test Stew): main_items invalid (names an item not in items)"
    ]
    more = _file(tmp_path, "m.json", {"items": [{"item": "newleaf"}]})
    assert seed.import_files(path, [cat, more]).errors == []


def test_category_and_flags_stored(tmp_path: Path) -> None:
    p = _file(
        tmp_path,
        "i.json",
        {"items": [{"item": "salt", "category": " staples ", "always_stocked": True}]},
    )
    path = tmp_path / "t.db"
    assert seed.import_files(path, [p]).errors == []
    with sqlite3.connect(path) as c:
        row = c.execute("SELECT category, shelf_days, perishable, always_stocked FROM items")
        assert row.fetchall() == [("staples", None, 0, 1)]


def test_huge_shelf_days_is_invalid(tmp_path: Path) -> None:
    p = _file(tmp_path, "i.json", {"items": [{"item": "x", "shelf_days": 10**20}]})
    assert seed.check_files([p]).errors == [
        f"{p}: entry 1: shelf_days invalid (must be a whole number, 0 to 3650, or null)"
    ]

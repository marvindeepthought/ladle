"""Builder unit tests for S1 edge cases beyond acceptance (tech-design 4.2)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path

import pytest

from app import clock, db, rules, shopping, spend


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "t.db"
    db.migrate(path)
    c = sqlite3.connect(path)
    try:
        yield c
    finally:
        c.close()


def test_bad_month_is_refused(conn: sqlite3.Connection) -> None:
    for month in ("2026-13", "2026-1", "Dec 2026", "2026-12-01"):
        with pytest.raises(ValueError):
            spend.spend_totals(conn, month, "category")


def test_january_reply_shows_december_of_last_year(conn: sqlite3.Connection) -> None:
    with clock.frozen(datetime.fromisoformat("2027-01-05T10:00:00+05:30")):
        text = spend.spend_reply(conn)
    assert "Spend Jan 2027 by category" in text
    assert "Spend Dec 2026 by category" in text


def test_null_price_line_counts_as_zero(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO purchases (id, source, store, purchased_on, total, state)"
        " VALUES (1, 'veg_bill', 'Store A', '2026-12-02', 10, 'applied')"
    )
    conn.executemany(
        "INSERT INTO purchase_lines (purchase_id, raw_name, price, category)"
        " VALUES (1, ?, ?, 'veg')",
        [("a", 10.0), ("b", None)],
    )
    assert spend.spend_totals(conn, "2026-12", "category") == {"veg": 10.0}


def test_haul_qty_shown_for_plan_only_entry(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO dishes (id, name_en, name_ta, slots, main_items)"
        " VALUES (1, 'Dish 1', 'D1', '[\"lunch\"]', '[\"okra\"]')"
    )
    conn.execute("INSERT INTO plans (version, created_at, job) VALUES (1, '2026-12-13', 'test')")
    conn.execute(
        "INSERT INTO meals (date, slot, dish_id, plan_version) VALUES ('2026-12-17', 'lunch', 1, 1)"
    )
    conn.execute("INSERT INTO usual_haul (item, qty, unit) VALUES ('okra', 0.25, 'kg')")
    conn.execute(
        "INSERT INTO pantry_items (item, bought_on, expires_on, status)"
        " VALUES ('okra', '2026-12-13', '2026-12-15', 'in_stock')"
    )
    result = shopping.shopping_list(conn, today=date(2026, 12, 14))
    assert result.veg_shop == [shopping.ShoppingEntry("okra", ("plan",), 0.25, "kg")]
    assert "- okra 0.25 kg" in shopping.shopping_reply(conn, today=date(2026, 12, 14))


def test_bad_note_payload_is_skipped(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT INTO notes (text, type, payload, created_by_role) VALUES ('x', 'item_out', ?, 'k')",
        [("[]",), ('{"item": 3}',), ('{"item": ""}',)],
    )
    assert shopping.shopping_reply(conn, today=date(2026, 12, 14)) == shopping.NOTHING


def test_add_cook_days_skips_sunday() -> None:
    # The shopping list uses P1's rules.add_cook_days (one definition).
    assert rules.add_cook_days(date(2026, 12, 11), 2) == date(2026, 12, 14)  # Fri -> Mon
    assert rules.add_cook_days(date(2026, 12, 14), 2) == date(2026, 12, 16)  # Mon -> Wed


def _plan_tomato_on(conn: sqlite3.Connection, day: str) -> None:
    conn.execute(
        "INSERT INTO dishes (id, name_en, name_ta, slots, main_items)"
        " VALUES (1, 'Dish 1', 'D1', '[\"lunch\"]', '[\"tomato\"]')"
    )
    conn.execute("INSERT INTO plans (version, created_at, job) VALUES (1, '2026-12-13', 'test')")
    conn.execute(
        "INSERT INTO meals (date, slot, dish_id, plan_version) VALUES (?, 'lunch', 1, 1)", (day,)
    )
    conn.execute(
        "INSERT INTO pantry_items (item, bought_on, expires_on, status)"
        " VALUES ('tomato', '2026-12-08', '2026-12-30', 'in_stock')"
    )


def test_use_soon_note_moves_expiry_earlier(conn: sqlite3.Connection) -> None:
    _plan_tomato_on(conn, "2026-12-18")
    conn.execute(
        "INSERT INTO notes (text, type, payload, effective_from, created_by_role)"
        " VALUES ('x', 'use_soon', '{\"item\": \"tomato\"}', '2026-12-14', 'k')"
    )
    # Mon 14 Dec + 2 cook days = Wed 16 Dec, before the Fri 18 Dec meal.
    result = shopping.shopping_list(conn, today=date(2026, 12, 14))
    assert [e.item for e in result.veg_shop] == ["tomato"]


def test_cancelled_or_staple_use_soon_changes_nothing(conn: sqlite3.Connection) -> None:
    _plan_tomato_on(conn, "2026-12-18")
    conn.execute(
        "INSERT INTO notes (text, type, payload, effective_from, created_by_role)"
        ' VALUES (\'x\', \'use_soon\', \'{"item": "tomato", "cancelled_on": "2026-12-14"}\','
        " '2026-12-14', 'k')"
    )
    assert shopping.shopping_reply(conn, today=date(2026, 12, 14)) == shopping.NOTHING
    conn.execute("INSERT INTO items (item, always_stocked) VALUES ('tomato', 1)")
    conn.execute(
        "INSERT INTO notes (text, type, payload, effective_from, created_by_role)"
        " VALUES ('x', 'use_soon', '{\"item\": \"tomato\"}', '2026-12-14', 'k')"
    )
    assert shopping.shopping_reply(conn, today=date(2026, 12, 14)) == shopping.NOTHING


def test_expired_use_soon_note_changes_nothing(conn: sqlite3.Connection) -> None:
    _plan_tomato_on(conn, "2026-12-18")
    conn.execute(
        "INSERT INTO notes (text, type, payload, effective_from, expires_on, created_by_role)"
        " VALUES ('x', 'use_soon', '{\"item\": \"tomato\"}', '2026-12-01', '2026-12-02', 'k')"
    )
    assert shopping.shopping_reply(conn, today=date(2026, 12, 14)) == shopping.NOTHING

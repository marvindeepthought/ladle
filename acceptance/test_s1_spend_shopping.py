"""S1 Spend and shopping list (GitHub issue #20, specs/issues.md S1).

Criteria (specs/prd.md 12 and the issue row in specs/issues.md):

    S1            monthly totals by category and by store equal the sum of the fixture lines;
                  an empty month gives "No bills yet".
    S1 shopping   fixture pantry and next week's plan -> the list holds every tracked item the
                  plan needs that is missing or expiring, and no staple. The usual-haul and
                  item_out parts of tech-design 4.2 are checked too.

Specs read: prd 4.4 (spend replies), 5.2 rule 2 (staples are always stocked), 5.8 (shopping
list), 12 (S1); tech-design 4 (data model) and 4.2 (the S1 interface contract):

    app/spend.py     spend_totals(conn, month, group_by, source=None) -> dict[str, float]
                     spend_reply(conn, month=None, group_by="category", source=None) -> str
    app/shopping.py  shopping_list(conn, today=None) -> ShoppingList
                     ShoppingList.veg_shop / .quick_commerce: list[ShoppingEntry]
                     ShoppingEntry(item, reasons, qty, unit)
                     shopping_reply(conn, today=None) -> str

Both modules read the date through app.clock (F5); the default-date tests freeze it with
`clock.frozen`, every other test passes the month or `today` explicitly.

Each test builds a fresh temp SQLite file, applies migrations/*.sql in order and inserts
synthetic rows with SQL. Stores are "Store A" to "Store D", items are ordinary vegetables and
staples, dishes are "Dish 1" and so on: no household data. No network, no model call.
"""

from __future__ import annotations

import importlib
import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = REPO_ROOT / "migrations"


# --- helpers ---------------------------------------------------------------------------


def _import(name: str, what: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"S1: cannot import {name} ({what}, tech-design 4.2): {exc!r}")


def _spend() -> ModuleType:
    return _import("app.spend", "spend totals and reply")


def _shopping() -> ModuleType:
    return _import("app.shopping", "shopping list")


def _clock() -> ModuleType:
    return _import("app.clock", "the fake clock, F5")


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A fresh database with every migration applied, in file-name order."""
    files = sorted(MIGRATIONS.glob("*.sql"))
    assert files, "no migrations found"
    db = sqlite3.connect(tmp_path / "s1.db")
    for path in files:
        db.executescript(path.read_text(encoding="utf-8"))
    db.commit()
    try:
        yield db
    finally:
        db.close()


def _dump(conn: sqlite3.Connection) -> list[str]:
    return list(conn.iterdump())


def _lines(text: str) -> list[str]:
    """Non-blank lines with trailing spaces removed (blank separators are not specified)."""
    return [line.rstrip() for line in text.splitlines() if line.strip()]


# --- spend fixture ---------------------------------------------------------------------

# (id, source, store, purchased_on, state, deleted)
PURCHASES: list[tuple[int, str, str | None, str | None, str, int]] = [
    # Counted in Dec 2026.
    (1, "veg_bill", "Store A", "2026-12-06", "valid", 0),
    (2, "blinkit", "Store B", "2026-12-09", "applied", 0),
    (3, "instamart", "Store C", "2026-12-03", "valid", 0),
    (4, "note", None, "2026-12-11", "applied", 0),  # no store -> "unknown"
    (12, "note", "", "2026-12-12", "valid", 0),  # empty store -> "unknown"
    # Counted in Nov 2026 only.
    (7, "blinkit", "Store B", "2026-11-29", "valid", 0),
    # Never counted in Dec 2026.
    (5, "veg_bill", "Store A", "2026-12-07", "invalid", 0),
    (6, "veg_bill", "Store A", "2026-12-08", "valid", 1),  # deleted
    (8, "blinkit", "Store B", "2026-12-10", "stored", 0),
    (9, "instamart", "Store C", "2026-12-10", "extracted", 0),
    (10, "veg_bill", "Store A", None, "valid", 0),  # no date: in no month
    (11, "veg_bill", "Store D", "2027-01-02", "valid", 0),  # next month
]

# (purchase_id, raw_name, item, price, category)
LINES: list[tuple[int, str, str, float, str | None]] = [
    (1, "TOMATO LOCAL", "tomato", 40.00, "veg"),
    (1, "OKRA", "okra", 35.50, "veg"),
    (1, "BANANA ROBUSTA", "banana", 24.00, "fruit"),
    (2, "MILK 1L", "milk", 56.00, "dairy"),
    (2, "CARROT 500G", "carrot", 30.00, "veg"),
    (2, "SPINACH BUNCH", "spinach", 13.50, None),  # no category -> "other"
    (3, "CURD 400G", "curd", 45.00, "dairy"),
    (3, "APPLE 1KG", "apple", 120.25, "fruit"),
    (3, "CARRY BAG", "bag", 9.50, ""),  # empty category -> "other"
    (4, "coriander", "coriander", 10.00, "veg"),
    (12, "ginger", "ginger", 5.25, "veg"),
    (7, "TOMATO LOCAL", "tomato", 77.00, "veg"),
    # Lines of uncounted purchases: large, so any leak is obvious.
    (5, "ONION", "onion", 1000.00, "veg"),
    (6, "ONION", "onion", 2000.00, "veg"),
    (8, "PANEER", "paneer", 4000.00, "dairy"),
    (9, "GRAPES", "grapes", 8000.00, "fruit"),
    (10, "BEANS", "beans", 16000.00, "veg"),
    (11, "CABBAGE", "cabbage", 32000.00, "veg"),
]

COUNTED_STATES = {"valid", "applied"}


def _insert_spend(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT INTO purchases (id, source, store, purchased_on, state, deleted)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        PURCHASES,
    )
    conn.executemany(
        "INSERT INTO purchase_lines (purchase_id, raw_name, item, qty, unit, price, category)"
        " VALUES (?, ?, ?, 1, 'pc', ?, ?)",
        LINES,
    )
    conn.commit()


def _expected_totals(month: str, group_by: str, source: str | None = None) -> dict[str, float]:
    """Sum of the fixture lines, worked out in Python from the lists above."""
    by_id = {p[0]: p for p in PURCHASES}
    sums: dict[str, float] = defaultdict(float)
    for purchase_id, _raw, _item, price, category in LINES:
        _id, src, store, purchased_on, state, deleted = by_id[purchase_id]
        if deleted or state not in COUNTED_STATES or purchased_on is None:
            continue
        if purchased_on[:7] != month or (source is not None and src != source):
            continue
        key = (category or "other") if group_by == "category" else (store or "unknown")
        sums[key] += price
    return {k: round(v, 2) for k, v in sums.items()}


def _ordered(totals: dict[str, float]) -> list[str]:
    return [k for k, _ in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))]


# --- S1: spend -------------------------------------------------------------------------


def test_s1_totals_by_category_and_store_equal_sum_of_fixture_lines(
    conn: sqlite3.Connection,
) -> None:
    spend = _spend()
    _insert_spend(conn)

    by_category = spend.spend_totals(conn, "2026-12", "category")
    by_store = spend.spend_totals(conn, "2026-12", "store")

    expected_category = _expected_totals("2026-12", "category")
    expected_store = _expected_totals("2026-12", "store")
    # The fixture, worked out by hand: a guard on the Python sum above.
    assert expected_category == {"fruit": 144.25, "veg": 120.75, "dairy": 101.00, "other": 23.00}
    assert expected_store == {
        "Store C": 174.75,
        "Store A": 99.50,
        "Store B": 99.50,
        "unknown": 15.25,
    }

    assert by_category == expected_category, (
        "S1: totals by category must equal the sum of the counted fixture lines "
        "(valid/applied, not deleted, purchased in the month; empty category -> 'other')"
    )
    assert by_store == expected_store, (
        "S1: totals by store must equal the sum of the counted fixture lines "
        "(empty or missing store -> 'unknown')"
    )
    assert round(sum(by_category.values()), 2) == round(sum(by_store.values()), 2) == 389.00

    # Ordered by amount, largest first, then by name (Store A and Store B tie).
    assert list(by_category) == _ordered(expected_category)
    assert list(by_store) == ["Store C", "Store A", "Store B", "unknown"]


def test_s1_uncounted_purchases_are_left_out(conn: sqlite3.Connection) -> None:
    """Invalid, stored, extracted, deleted, undated and other-month purchases never count."""
    spend = _spend()
    _insert_spend(conn)

    december = spend.spend_totals(conn, "2026-12", "store")
    assert "Store D" not in december, "S1: a January purchase leaked into December"
    for amount in december.values():
        assert amount < 1000, f"S1: an uncounted purchase leaked into December: {december}"

    assert spend.spend_totals(conn, "2026-11", "category") == {"veg": 77.00}
    assert spend.spend_totals(conn, "2026-11", "store") == {"Store B": 77.00}
    assert spend.spend_totals(conn, "2027-01", "store") == {"Store D": 32000.00}


def test_s1_source_filter_and_bad_group_by(conn: sqlite3.Connection) -> None:
    spend = _spend()
    _insert_spend(conn)

    for source in ("veg_bill", "blinkit", "instamart", "note"):
        for group_by in ("category", "store"):
            assert spend.spend_totals(conn, "2026-12", group_by, source=source) == (
                _expected_totals("2026-12", group_by, source)
            ), f"S1: source={source!r} group_by={group_by!r}"
    # The stored blinkit purchase (id 8) stays out even when filtering by its source.
    assert spend.spend_totals(conn, "2026-12", "store", source="blinkit") == {"Store B": 99.50}

    with pytest.raises(ValueError):
        spend.spend_totals(conn, "2026-12", "item")


def test_s1_reply_for_a_month(conn: sqlite3.Connection) -> None:
    spend = _spend()
    _insert_spend(conn)
    before = _dump(conn)

    reply = spend.spend_reply(conn, month="2026-12")
    assert _lines(reply) == [
        "Spend Dec 2026 by category",
        "fruit  ₹144.25",
        "veg  ₹120.75",
        "dairy  ₹101.00",
        "other  ₹23.00",
        "Total  ₹389.00",
        "Sources: blinkit, instamart, note, veg_bill",
    ], reply

    by_store = spend.spend_reply(conn, month="2026-12", group_by="store", source="blinkit")
    assert _lines(by_store) == [
        "Spend Dec 2026 by store (blinkit)",
        "Store B  ₹99.50",
        "Total  ₹99.50",
        "Sources: blinkit",
    ], by_store

    assert _dump(conn) == before, "S1: spend is read-only (tech-design 4.2)"


def _sources(line: str) -> list[str]:
    assert line.startswith("Sources: "), line
    return [s.strip() for s in line.removeprefix("Sources: ").split(",")]


def test_s1_reply_defaults_to_this_month_and_last_month_in_ist(
    conn: sqlite3.Connection,
) -> None:
    """00:30 IST on 1 Dec is still 30 Nov in UTC: the months must come from IST."""
    spend = _spend()
    clock = _clock()
    _insert_spend(conn)

    with clock.frozen(datetime(2026, 11, 30, 19, 0, tzinfo=UTC)):
        reply = spend.spend_reply(conn)
    lines = _lines(reply)
    assert lines[0] == "Spend Dec 2026 by category", reply
    nov = lines.index("Spend Nov 2026 by category")
    assert lines[1:nov][-2] == "Total  ₹389.00", reply
    assert _sources(lines[nov - 1]) == ["blinkit", "instamart", "note", "veg_bill"]
    assert lines[nov:] == [
        "Spend Nov 2026 by category",
        "veg  ₹77.00",
        "Total  ₹77.00",
        "Sources: blinkit",
    ], reply


def test_s1_empty_month_gives_no_bills_yet(conn: sqlite3.Connection) -> None:
    spend = _spend()
    clock = _clock()

    # No purchases at all.
    assert spend.spend_totals(conn, "2026-12", "category") == {}
    assert spend.spend_totals(conn, "2026-12", "store") == {}
    assert _lines(spend.spend_reply(conn, month="2026-12")) == [
        "Spend Dec 2026 by category",
        "No bills yet",
    ]

    # Only uncounted purchases in the month: still empty.
    _insert_spend(conn)
    assert spend.spend_totals(conn, "2026-10", "category") == {}
    conn.execute(
        "INSERT INTO purchases (id, source, store, purchased_on, state, deleted)"
        " VALUES (20, 'veg_bill', 'Store A', '2026-10-04', 'invalid', 0),"
        " (21, 'veg_bill', 'Store A', '2026-10-05', 'valid', 1)"
    )
    conn.execute(
        "INSERT INTO purchase_lines (purchase_id, raw_name, item, price, category)"
        " VALUES (20, 'OKRA', 'okra', 30, 'veg'), (21, 'OKRA', 'okra', 30, 'veg')"
    )
    conn.commit()
    assert spend.spend_totals(conn, "2026-10", "category") == {}
    assert _lines(spend.spend_reply(conn, month="2026-10", group_by="store")) == [
        "Spend Oct 2026 by store",
        "No bills yet",
    ]

    # Default months with nothing in either.
    with clock.frozen(datetime(2027, 3, 10, 6, 0, tzinfo=UTC)):
        reply = spend.spend_reply(conn)
    assert _lines(reply) == [
        "Spend Mar 2027 by category",
        "No bills yet",
        "Spend Feb 2027 by category",
        "No bills yet",
    ], reply


# --- shopping fixture ------------------------------------------------------------------

TODAY = date(2026, 12, 14)  # a Monday; the window is 14 to 20 Dec

TRACKED = ["tomato", "onion", "okra", "carrot", "brinjal", "beans", "banana", "spinach", "cucumber"]
STAPLES = ["rice", "toor dal", "oil", "salt", "mustard seeds", "tea", "sugar"]

# id -> main_items. "ash gourd" is deliberately not in `items`: it counts as tracked.
DISHES: dict[int, list[str]] = {
    1: ["okra", "oil", "salt"],
    2: ["tomato", "rice", "onion"],
    3: ["carrot", "mustard seeds"],
    4: ["brinjal", "toor dal"],
    5: ["ash gourd", "toor dal"],
    6: ["beans"],
    7: ["cucumber", "salt"],
}

# (date, slot, position, dish_id, status)
MEALS: list[tuple[str, str, int, int, str]] = [
    ("2026-12-13", "lunch", 0, 6, "planned"),  # yesterday: outside the window
    ("2026-12-14", "lunch", 0, 1, "planned"),  # okra: none in the pantry
    ("2026-12-15", "lunch", 0, 6, "skipped"),  # beans, but skipped
    ("2026-12-16", "dinner", 0, 2, "changed"),  # tomato in stock; onion used up
    ("2026-12-17", "lunch", 0, 4, "planned"),
    ("2026-12-17", "lunch", 1, 3, "planned"),  # side: carrot expires 15 Dec
    ("2026-12-18", "dinner", 0, 4, "planned"),  # brinjal expires 18 Dec: still in stock
    ("2026-12-19", "dinner", 0, 7, "planned"),  # cucumber, no expiry
    ("2026-12-20", "lunch", 0, 2, "planned"),
    ("2026-12-20", "lunch", 1, 5, "planned"),  # side on the last day: ash gourd
    ("2026-12-21", "lunch", 0, 6, "planned"),  # beans: outside the window
]

# (item, bought_on, expires_on, status)
PANTRY: list[tuple[str, str | None, str | None, str]] = [
    ("tomato", "2026-12-13", "2026-12-30", "in_stock"),
    ("onion", "2026-12-06", "2026-12-30", "used"),
    ("carrot", "2026-12-08", "2026-12-15", "in_stock"),
    ("brinjal", "2026-12-13", "2026-12-18", "in_stock"),
    ("cucumber", "2026-12-13", None, "in_stock"),
    ("banana", "2026-12-06", "2026-12-13", "in_stock"),  # expired yesterday
    ("oil", "2026-12-10", None, "in_stock"),  # bought before its note
    ("salt", "2026-12-12", None, "in_stock"),  # bought after its note: clears it
    ("tea", "2026-12-14", None, "in_stock"),  # note has no effective_from: not cleared
]

# (item, qty, unit)
HAUL: list[tuple[str, float, str]] = [
    ("tomato", 1.0, "kg"),  # in stock today
    ("onion", 2.0, "kg"),
    ("banana", 6.0, "pcs"),
    ("spinach", 0.5, "kg"),
    ("rice", 5.0, "kg"),  # staple: never listed by the haul
]

# (type, payload, effective_from, expires_on)
NOTES: list[tuple[str, dict[str, Any], str | None, str | None]] = [
    ("item_out", {"item": "oil"}, "2026-12-12", None),  # open
    ("item_out", {"item": "salt"}, "2026-12-11", None),  # cleared by a later purchase
    ("item_out", {"item": "toor dal"}, "2026-12-01", "2026-12-13"),  # expired
    ("item_out", {"item": "rice", "cancelled_on": "2026-12-13"}, None, None),  # cancelled
    ("item_out", {"item": "mustard seeds"}, "2026-12-15", None),  # not yet in effect
    ("item_out", {"item": "okra"}, None, None),  # open, tracked item
    ("item_out", {"item": "tea"}, None, None),  # open; never cleared by a purchase
    ("item_out", {"item": "sugar", "cancelled_on": "2026-12-20"}, None, None),  # still open
    ("exclude_item", {"item": "cucumber"}, None, None),  # not an item_out note
]


def _insert_items(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
        " VALUES (?, ?, ?, ?, ?)",
        [(i, "veg", 5, 1, 0) for i in TRACKED] + [(i, "staple", None, 0, 1) for i in STAPLES],
    )


def _insert_shopping(conn: sqlite3.Connection) -> None:
    _insert_items(conn)
    conn.executemany(
        "INSERT INTO dishes (id, name_en, name_ta, slots, main_items, side)"
        ' VALUES (?, ?, ?, \'["lunch", "dinner"]\', ?, ?)',
        [
            (i, f"Dish {i}", f"Dish {i} ta", json.dumps(items), int(i in (3, 5)))
            for i, items in DISHES.items()
        ],
    )
    conn.execute(
        "INSERT INTO plans (version, created_at, job, inputs)"
        " VALUES (1, '2026-12-13T15:30:00+00:00', 'week_plan', '{}')"
    )
    conn.executemany(
        "INSERT INTO meals (date, slot, position, dish_id, plan_version, status)"
        " VALUES (?, ?, ?, ?, 1, ?)",
        MEALS,
    )
    conn.executemany(
        "INSERT INTO pantry_items (item, qty, unit, bought_on, expires_on, status)"
        " VALUES (?, 1, 'kg', ?, ?, ?)",
        PANTRY,
    )
    conn.executemany("INSERT INTO usual_haul (item, qty, unit) VALUES (?, ?, ?)", HAUL)
    conn.executemany(
        "INSERT INTO notes (text, type, payload, effective_from, expires_on, created_by_role)"
        " VALUES ('synthetic note', ?, ?, ?, ?, 'k')",
        [(t, json.dumps(p), f, e) for t, p, f, e in NOTES],
    )
    conn.commit()


Row = tuple[str, tuple[str, ...], float | None, str | None]


def _rows(entries: Any) -> list[Row]:
    return [(e.item, tuple(e.reasons), e.qty, e.unit) for e in entries]


EXPECTED_VEG: list[Row] = [
    ("ash gourd", ("plan",), None, None),
    ("banana", ("usual_haul",), 6.0, "pcs"),
    ("carrot", ("plan",), None, None),
    ("okra", ("marked_out", "plan"), None, None),
    ("onion", ("plan", "usual_haul"), 2.0, "kg"),
    ("spinach", ("usual_haul",), 0.5, "kg"),
]
EXPECTED_QUICK: list[Row] = [
    ("oil", ("marked_out",), None, None),
    ("sugar", ("marked_out",), None, None),
    ("tea", ("marked_out",), None, None),
]


# --- S1 shopping list ------------------------------------------------------------------


def test_s1_shopping_lists_every_tracked_item_the_plan_needs_missing_or_expiring(
    conn: sqlite3.Connection,
) -> None:
    shopping = _shopping()
    _insert_shopping(conn)

    result = shopping.shopping_list(conn, today=TODAY)
    plan_items = {
        e.item for e in list(result.veg_shop) + list(result.quick_commerce) if "plan" in e.reasons
    }
    assert plan_items == {"okra", "onion", "carrot", "ash gourd"}, (
        "S1: the plan needs okra (none), onion (used up), carrot (expires before its meal) and "
        "ash gourd (not in items, so tracked; side on the window's last day). Tomato, brinjal "
        "and cucumber are in stock on their meal dates; beans are only needed by a skipped meal "
        f"or outside today..today+6. Got {sorted(plan_items)}"
    )


def test_s1_shopping_lists_no_staple_from_plan_or_haul(conn: sqlite3.Connection) -> None:
    shopping = _shopping()
    _insert_shopping(conn)

    result = shopping.shopping_list(conn, today=TODAY)
    everything = list(result.veg_shop) + list(result.quick_commerce)
    for entry in everything:
        if entry.item in STAPLES:
            assert tuple(entry.reasons) == ("marked_out",), (
                f"S1: staple {entry.item!r} listed for {entry.reasons}; staples are always "
                "stocked (prd 5.2 rule 2) and appear only when a note marks them out"
            )
    listed = {e.item for e in everything}
    for staple in ("rice", "toor dal", "salt", "mustard seeds"):
        assert staple not in listed, f"S1: staple {staple!r} must not be on the list"
    assert all(e.item not in STAPLES for e in result.veg_shop)


def test_s1_shopping_full_list_with_haul_and_item_out_notes(conn: sqlite3.Connection) -> None:
    shopping = _shopping()
    _insert_shopping(conn)
    before = _dump(conn)

    result = shopping.shopping_list(conn, today=TODAY)
    assert _rows(result.veg_shop) == EXPECTED_VEG
    assert _rows(result.quick_commerce) == EXPECTED_QUICK
    assert _dump(conn) == before, "S1: the shopping list is read-only (tech-design 4.2)"


def test_s1_shopping_reply_text(conn: sqlite3.Connection) -> None:
    shopping = _shopping()
    _insert_shopping(conn)

    reply = shopping.shopping_reply(conn, today=TODAY)
    assert _lines(reply) == [
        "Shopping list",
        "Veg shop",
        "- ash gourd",
        "- banana 6 pcs",
        "- carrot",
        "- okra (marked out)",
        "- onion 2 kg",
        "- spinach 0.5 kg",
        "Quick commerce",
        "- oil (marked out)",
        "- sugar (marked out)",
        "- tea (marked out)",
    ], reply


def test_s1_shopping_empty_list_and_empty_block(conn: sqlite3.Connection) -> None:
    shopping = _shopping()
    _insert_items(conn)
    conn.commit()

    empty = shopping.shopping_list(conn, today=TODAY)
    assert list(empty.veg_shop) == [] and list(empty.quick_commerce) == []
    assert shopping.shopping_reply(conn, today=TODAY).strip() == "Nothing to buy"

    # Only a staple marked out: the Veg shop block is left out.
    conn.execute(
        "INSERT INTO notes (text, type, payload, effective_from, expires_on, created_by_role)"
        " VALUES ('synthetic note', 'item_out', '{\"item\": \"oil\"}', '2026-12-13', NULL, 'k')"
    )
    conn.commit()
    assert _lines(shopping.shopping_reply(conn, today=TODAY)) == [
        "Shopping list",
        "Quick commerce",
        "- oil (marked out)",
    ]


def test_s1_shopping_defaults_to_today_in_ist(conn: sqlite3.Connection) -> None:
    """00:30 IST on 14 Dec is still 13 Dec in UTC: the window must start on 14 Dec."""
    shopping = _shopping()
    clock = _clock()
    _insert_shopping(conn)

    with clock.frozen(datetime(2026, 12, 13, 19, 0, tzinfo=UTC)):
        result = shopping.shopping_list(conn)
        reply = shopping.shopping_reply(conn)
    assert _rows(result.veg_shop) == EXPECTED_VEG
    assert _rows(result.quick_commerce) == EXPECTED_QUICK
    assert reply == shopping.shopping_reply(conn, today=TODAY)

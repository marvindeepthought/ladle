"""Builder unit tests for app/notes.py (P6): the edges the acceptance tests leave open."""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import db, notes

WED = date(2026, 12, 16)
ITEMS = ["carrot", "beans", "rice", "tomato"]
DISHES = {1: "Lentil Soup", 2: "Beans Rice"}


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    c = sqlite3.connect(path)
    c.executemany(
        "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
        " VALUES (?, ?, ?, ?, ?)",
        [("carrot", "vegetable", 10, 1, 0), ("rice", "staple", None, 0, 1)],
    )
    return c


def _call(output: Any, stop: str = "end_turn") -> Any:
    def call(messages: Any, output_format: Any = None) -> Any:
        text = output if isinstance(output, str) else json.dumps(output)
        content = [SimpleNamespace(type="text", text=text)]
        return SimpleNamespace(message=SimpleNamespace(content=content, stop_reason=stop))

    return call


def _out(**fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "type": "other",
        "item": "",
        "dish": "",
        "date": "",
        "unit": "",
        "qty": 0,
        "price": 0,
        "kind": "",
    }
    return {**base, **fields}


def _kw(text: str) -> notes.ParsedNote:
    return notes.keyword_parse(text, WED, items=ITEMS, dishes=DISHES)


@pytest.mark.parametrize(
    ("text", "kind", "field", "value"),
    [
        ("bought 2 kg carrots for 80 rupees", "item_bought", "qty", 2.0),
        ("got tomatoes 1 kg rs 40", "item_bought", "price", 40.0),
        ("bought carrots", "other", "item", None),  # no qty or price
        ("carrots are finished", "item_out", "item", "carrot"),
        ("use up the tomatoes", "use_soon", "item", "tomato"),
        ("skip beans rice on friday", "exclude_dish", "date", date(2026, 12, 18)),
        ("no beans till today", "exclude_item", "date", WED),
        ("fast on wednesday", "event", "date", WED),  # the weekday is today
        ("guests soon", "other", "date", None),  # an event needs a day
        ("no thanks", "other", "item", None),  # exclude with nothing named
        ("piano lessons", "other", "item", None),  # 'no' only as a whole word
    ],
)
def test_keyword_parse_edges(text: str, kind: str, field: str, value: Any) -> None:
    got = _kw(text)
    assert got.type == kind and got.source == "keyword"
    assert getattr(got, field) == value


def test_parse_note_resolves_item_case_and_drops_bad_numbers() -> None:
    got = notes.parse_note(
        _call(_out(type="item_out", item=" CARROT ", qty=float("nan"))),
        "t",
        WED,
        items=ITEMS,
        dishes=DISHES,
    )
    assert (got.type, got.item, got.qty) == ("item_out", "carrot", None)


def test_parse_note_non_object_json_is_other() -> None:
    got = notes.parse_note(_call("[1, 2]"), "t", WED, items=ITEMS, dishes=DISHES)
    assert got.type == "other" and got.source == "model"


def test_parse_note_keeps_unit_and_caps_it() -> None:
    got = notes.parse_note(
        _call(_out(type="item_bought", item="carrot", qty=1, price=30, unit="x" * 40)),
        "t",
        WED,
        items=ITEMS,
        dishes=DISHES,
    )
    assert got.type == "item_bought" and got.unit == "x" * notes.UNIT_MAX


def test_check_note_bool_numbers_are_refused(conn: sqlite3.Connection) -> None:
    with pytest.raises(notes.NoteRefused) as exc:
        notes.check_note(
            conn, notes.ParsedNote("item_bought", item="carrot", qty=True, price=5), today=WED
        )
    assert exc.value.code == "bad_qty"
    with pytest.raises(notes.NoteRefused) as exc:
        notes.check_note(conn, notes.ParsedNote("exclude_dish", dish_id=True), today=WED)  # type: ignore[arg-type]
    assert exc.value.code == "unknown_dish"


def test_item_bought_with_no_unit_stores_null_unit(conn: sqlite3.Connection) -> None:
    added = notes.add_note(
        conn,
        notes.ParsedNote("item_bought", item="carrot", qty=2, price=50, unit="  "),
        text="t",
        role="k",
        today=WED,
    )
    payload = json.loads(
        conn.execute("SELECT payload FROM notes WHERE id = ?", (added.note_id,)).fetchone()[0]
    )
    assert payload["unit"] is None and added.pantry_rows == 1


def test_open_notes_ignores_a_bad_payload(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO notes (text, type, payload, effective_from, expires_on, created_by_role)"
        " VALUES ('t', 'other', '[]', '2026-12-16', '2026-12-22', 'k')"
    )
    got = notes.open_notes(conn, on=WED)
    assert len(got) == 1 and got[0].payload == {}


def test_refusal_reasons_are_code_text() -> None:
    for code, reason in notes.REFUSALS.items():
        err = notes.NoteRefused(code)
        assert err.code == code and err.reason == reason and reason[-1] in ".?"


def test_keyword_bought_without_a_quantity_is_other() -> None:
    assert _kw("bought carrots for rs 80").type == "other"


def test_parse_note_drops_a_non_catalog_item() -> None:
    got = notes.parse_note(
        _call(_out(type="exclude_item", item="dragonfruit")), "t", WED, items=ITEMS, dishes=DISHES
    )
    assert got.type == "other" and got.item is None


def test_a_bought_note_cannot_be_cancelled(conn: sqlite3.Connection) -> None:
    added = notes.add_note(
        conn,
        notes.ParsedNote("item_bought", item="carrot", qty=1, price=20),
        text="t",
        role="k",
        today=WED,
    )
    with pytest.raises(notes.NoteRefused) as exc:
        notes.cancel_note(conn, added.note_id, role="k", today=WED)
    assert exc.value.code == "bought"


def test_bought_ends_out_notes_ignoring_case(conn: sqlite3.Connection) -> None:
    out = notes.add_note(
        conn, notes.ParsedNote("item_out", item="Dragonfruit"), text="t", role="k", today=WED
    )
    added = notes.add_note(
        conn,
        notes.ParsedNote("item_bought", item="dragonfruit", qty=1, price=90),
        text="t",
        role="w",
        today=WED,
    )
    assert added.cancelled == (out.note_id,)

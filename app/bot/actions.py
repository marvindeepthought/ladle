"""Bot actions: the fixed list and the check on what the model chose (issue B2; tech-design 8.2).

The model turns one message into one action from `ACTIONS` (prd 5.7) through the strict
`choose_action` tool. Its answer is untrusted: `validate` checks the action name, that only the
action's own fields are set, types and enums, the date window and every reference (dish, note,
bill) before anything acts on it, and raises `Rejected` with a reason code otherwise. It only
reads the database. Later issues add the proposal and apply steps (B3 onwards).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from types import MappingProxyType
from typing import Any, Literal

MAX_STRING = 200  # characters after trimming (8.2 References)

# Every field the tool takes, in schema order, with its JSON type for the strict schema.
FIELD_TYPES: Mapping[str, str] = MappingProxyType(
    {
        "from_date": "string",
        "to_date": "string",
        "month": "string",
        "group_by": "string",
        "source": "string",
        "date": "string",
        "slot": "string",
        "dish": "string",
        "preference": "string",
        "reason": "string",
        "status": "string",
        "actual_dish": "string",
        "note_type": "string",
        "item": "string",
        "qty": "number",
        "price": "number",
        "note_id": "integer",
        "answer": "string",
        "bill_id": "integer",
        "line": "integer",
        "field": "string",
        "value": "string",
        "question": "string",
    }
)

ENUMS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "slot": ("lunch", "dinner"),
        "group_by": ("category", "store"),
        "status": ("changed", "skipped"),
        "answer": ("yes", "no"),
        "field": ("item", "qty", "price"),
        "note_type": (
            "exclude_item",
            "exclude_dish",
            "item_out",
            "item_bought",
            "use_soon",
            "event",
            "other",
        ),
    }
)

DATE_FIELDS = frozenset({"from_date", "to_date", "date"})

# The date windows of 8.2. `ahead`: today to today + 7; `past`: window start to today;
# `span`: window start to today + 7.
Window = Literal["ahead", "past", "span"]


@dataclass(frozen=True)
class ActionSpec:
    name: str
    kind: Literal["read", "write", "none"]
    required: frozenset[str] = frozenset()
    optional: frozenset[str] = frozenset()
    window: Window | None = None
    no_sunday: bool = False

    @property
    def fields(self) -> frozenset[str]:
        return self.required | self.optional


def _spec(
    name: str,
    kind: Literal["read", "write", "none"],
    required: tuple[str, ...] = (),
    optional: tuple[str, ...] = (),
    window: Window | None = None,
    no_sunday: bool = False,
) -> ActionSpec:
    return ActionSpec(name, kind, frozenset(required), frozenset(optional), window, no_sunday)


# prd 5.7, each pair split, plus help, out_of_scope and unclear (tech-design 8.2 table).
ACTIONS: Mapping[str, ActionSpec] = MappingProxyType(
    {
        s.name: s
        for s in (
            _spec("show_plan", "read", ("from_date", "to_date"), window="span"),
            _spec("show_shopping_list", "read"),
            _spec("show_notes", "read"),
            _spec("admin_summary", "read"),
            _spec("show_spend", "read", ("month", "group_by"), ("source",)),
            _spec(
                "swap_meal",
                "write",
                ("date", "slot"),
                ("dish", "preference"),
                window="ahead",
                no_sunday=True,
            ),
            _spec("skip_day", "write", ("date",), ("reason",), "ahead", True),
            _spec("unskip_day", "write", ("date",), ("reason",), "ahead", True),
            _spec("skip_meal", "write", ("date", "slot"), ("reason",), "ahead", True),
            _spec("unskip_meal", "write", ("date", "slot"), ("reason",), "ahead", True),
            _spec(
                "set_meal_status",
                "write",
                ("date", "slot", "status"),
                ("actual_dish",),
                window="past",
                no_sunday=True,
            ),
            _spec(
                "add_note",
                "write",
                ("note_type",),
                ("item", "dish", "date", "qty", "price"),
                window="ahead",
            ),
            _spec("cancel_note", "write", ("note_id",)),
            _spec("told_cook", "write", ("date", "answer"), window="past", no_sunday=True),
            _spec("correct_bill_line", "write", ("bill_id", "line", "field", "value")),
            _spec("plan_now", "write"),
            _spec("bill_save_anyway", "write", ("bill_id",)),
            _spec("bill_discard", "write", ("bill_id",)),
            _spec("help", "none"),
            _spec("out_of_scope", "none"),
            _spec("unclear", "none", ("question",)),
        )
    }
)

# add_note's per-type needs (8.2 table).
NOTE_NEEDS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "exclude_dish": ("dish",),
        "exclude_item": ("item",),
        "item_out": ("item",),
        "use_soon": ("item",),
        "item_bought": ("item", "qty", "price"),
        "event": ("date",),
    }
)

Reason = Literal[
    "no_tool_call", "max_tokens", "refusal", "unknown_action", "bad_fields", "date_window",
    "unknown_ref",
]  # fmt: skip


class Rejected(ValueError):
    """The model's choice failed a check. `reason` is a code, never text from the message."""

    def __init__(self, reason: Reason, field: str | None = None) -> None:
        super().__init__(reason)
        self.reason: Reason = reason
        # The choose_action field that failed, or "keys" for a wrong key set (8.2, E1 tuning).
        # Only the eval's case codes read it; code, logs and events use `reason`.
        self.field: str | None = field


@dataclass(frozen=True)
class Choice:
    """A validated action. Dates are `date`s, dish names are dish ids (`dish`, `actual_dish`),
    strings are trimmed, and every field the action doesn't set is left out."""

    action: str
    fields: Mapping[str, Any] = field(default_factory=dict)

    @property
    def kind(self) -> str:
        return ACTIONS[self.action].kind


_MONTH = re.compile(r"^\d{4}-\d{2}$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def is_cook_day(d: date) -> bool:
    return d.weekday() != 6  # Monday to Saturday


def window_start(today: date) -> date:
    """The 7th cook day before today (8.2 Date window)."""
    d, n = today, 0
    while n < 7:
        d -= timedelta(days=1)
        if is_cook_day(d):
            n += 1
    return d


def open_notes(conn: sqlite3.Connection, today: date) -> list[tuple[int, str, str]]:
    """(id, type, text) of notes open on `today` (wave 3 shared terms: effective_from NULL or
    <= today, expires_on NULL or >= today, no payload.cancelled_on <= today)."""
    day = today.isoformat()
    out: list[tuple[int, str, str]] = []
    for note_id, kind, text, payload, effective, expires in conn.execute(
        "SELECT id, type, text, payload, effective_from, expires_on FROM notes ORDER BY id"
    ):
        if effective is not None and str(effective)[:10] > day:
            continue
        if expires is not None and str(expires)[:10] < day:
            continue
        try:
            data = json.loads(payload) if payload else {}
        except ValueError:
            data = {}
        cancelled = data.get("cancelled_on") if isinstance(data, dict) else None
        if isinstance(cancelled, str) and cancelled[:10] <= day:
            continue
        out.append((int(note_id), str(kind), str(text)))
    return out


def _string(value: Any, *, capped: bool = True) -> str | None:
    if not isinstance(value, str):
        raise Rejected("bad_fields")
    text: str = value.strip()
    if not text:
        return None
    if capped and len(text) > MAX_STRING:
        raise Rejected("bad_fields")
    return text


def _clean(name: str, value: Any) -> Any:
    """Type-check one non-null field; returns None for "" or 0 (the schema's "not set")."""
    kind = FIELD_TYPES[name]
    if kind == "string":
        # The clarify question is cleaned and cut by intent.py instead (8.2 step 4).
        return _string(value, capped=name != "question")
    if kind == "integer":
        if type(value) is not int:
            raise Rejected("bad_fields")
        return None if value == 0 else int(value)  # 0 is "not set" (no nullable unions)
    # number
    if type(value) not in (int, float) or value != value or value in (float("inf"), -float("inf")):
        raise Rejected("bad_fields")
    return None if value == 0 else float(value)  # 0 is "not set" (no nullable unions)


def _parse_date(value: str) -> date:
    if not _ISO_DATE.fullmatch(value):
        raise Rejected("bad_fields")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise Rejected("bad_fields") from None


def in_window(spec: ActionSpec, d: date, today: date) -> bool:
    """Whether `d` is in the action's date window for `today` (8.2 Date window)."""
    start, end = window_start(today), today + timedelta(days=7)
    if spec.window == "ahead":
        ok = today <= d <= end
    elif spec.window == "past":
        ok = start <= d <= today
    else:
        ok = start <= d <= end
    return ok and not (spec.no_sunday and not is_cook_day(d))


def _month_ok(month: str, today: date) -> bool:
    if not _MONTH.fullmatch(month):
        raise Rejected("bad_fields")
    year, mon = int(month[:4]), int(month[5:])
    if not 1 <= mon <= 12:
        raise Rejected("bad_fields")
    back = (today.year - year) * 12 + (today.month - mon)
    return 0 <= back <= 11


def _dish_id(conn: sqlite3.Connection, name: str) -> int:
    row = conn.execute(
        "SELECT id FROM dishes WHERE active = 1 AND lower(trim(name_en)) = lower(?)",
        (name.strip(),),
    ).fetchone()
    if row is None:
        raise Rejected("unknown_ref")
    return int(row[0])


def validate(conn: sqlite3.Connection, raw: Any, *, today: date) -> Choice:
    """Check one `choose_action` input (tech-design 8.2 Validation). Never writes."""
    if not isinstance(raw, Mapping):
        raise Rejected("unknown_action")
    name = raw.get("action")
    if isinstance(name, str):
        name = name.strip().lower()  # strict mode doesn't guarantee enum casing (docs)
    if not isinstance(name, str) or name not in ACTIONS:
        raise Rejected("unknown_action")
    spec = ACTIONS[name]
    if set(raw) != {"action", *FIELD_TYPES}:
        raise Rejected("bad_fields", "keys")  # an extra key, or a key the strict schema requires

    values: dict[str, Any] = {}
    for key in FIELD_TYPES:
        value = raw[key]
        if value is None:
            continue
        try:
            cleaned = _clean(key, value)  # "" and 0 mean "not set", like null
        except Rejected as exc:
            raise Rejected(exc.reason, key) from None
        if cleaned is None:
            continue
        if key not in spec.fields:
            raise Rejected("bad_fields", key)  # a field this action doesn't take
        values[key] = cleaned
    for key in spec.required:
        if key not in values:
            raise Rejected("bad_fields", key)
    for key, allowed in ENUMS.items():
        if key in values:
            values[key] = values[key].lower()  # strict mode doesn't guarantee enum casing
            if values[key] not in allowed:
                raise Rejected("bad_fields", key)
    if name == "add_note":
        for key in NOTE_NEEDS.get(values["note_type"], ()):
            if key not in values:
                raise Rejected("bad_fields", key)
    if "line" in values and values["line"] < 1:
        raise Rejected("bad_fields", "line")
    for key in ("qty", "price"):
        if key in values and values[key] < 0:
            raise Rejected("bad_fields", key)

    # Dates: format first (bad_fields), then the window (date_window).
    for key in sorted(DATE_FIELDS & set(values)):
        try:
            values[key] = _parse_date(values[key])
        except Rejected as exc:
            raise Rejected(exc.reason, key) from None
    for key in sorted(DATE_FIELDS & set(values)):
        if not in_window(spec, values[key], today):
            raise Rejected("date_window", key)
    if name == "show_plan" and values["from_date"] > values["to_date"]:
        raise Rejected("date_window", "to_date")
    if "month" in values:
        try:
            month_ok = _month_ok(values["month"], today)
        except Rejected as exc:
            raise Rejected(exc.reason, "month") from None
        if not month_ok:
            raise Rejected("date_window", "month")

    # References.
    for key in ("dish", "actual_dish"):
        if key in values:
            try:
                values[key] = _dish_id(conn, values[key])
            except Rejected as exc:
                raise Rejected(exc.reason, key) from None
    if "note_id" in values and values["note_id"] not in {n[0] for n in open_notes(conn, today)}:
        raise Rejected("unknown_ref", "note_id")
    if "bill_id" in values:
        row = conn.execute(
            "SELECT 1 FROM purchases WHERE id = ? AND deleted = 0", (values["bill_id"],)
        ).fetchone()
        if row is None:
            raise Rejected("unknown_ref", "bill_id")
        if "line" in values:
            (count,) = conn.execute(
                "SELECT count(*) FROM purchase_lines WHERE purchase_id = ?", (values["bill_id"],)
            ).fetchone()
            if values["line"] > count:
                raise Rejected("unknown_ref", "line")
    return Choice(name, MappingProxyType(values))


# ----------------------------------------------------------------------------- phrases

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def day_phrase(d: date, today: date) -> str:
    """`today`, `tomorrow`, the weekday name for today + 2 to today + 6, else `Fri 18 Dec`."""
    gap = (d - today).days
    if gap == 0:
        return "today"
    if gap == 1:
        return "tomorrow"
    if 2 <= gap <= 6:
        return _WEEKDAYS[d.weekday()]
    return f"{_WEEKDAYS[d.weekday()][:3]} {d.day} {d.strftime('%b')}"


def follow_up_phrase(choice: Choice, today: date) -> str:
    """What the follow-up question asks for (G6), written from validated fields only."""
    f = choice.fields
    day = day_phrase(f["date"], today) if "date" in f else ""
    slot = f.get("slot", "")
    phrases = {
        "skip_day": f"skip {day}",
        "unskip_day": f"unskip {day}",
        "skip_meal": f"skip {day} {slot}",
        "unskip_meal": f"unskip {day} {slot}",
        "swap_meal": f"change {day} {slot}",
        "set_meal_status": f"mark {day} {slot} as {f.get('status', '')}",
        "told_cook": f"record the cook answer for {day}",
        "show_plan": "show the plan",
        "show_shopping_list": "show the shopping list",
        "show_spend": "show the spend",
        "show_notes": "show the notes",
        "admin_summary": "show the admin summary",
        "add_note": "add that note",
        "cancel_note": "cancel that note",
        "correct_bill_line": "correct that bill line",
        "plan_now": "plan now",
        "bill_save_anyway": "save that bill",
        "bill_discard": "discard that bill",
    }
    return phrases.get(choice.action, "do the other thing").strip()

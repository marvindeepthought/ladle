"""Eval runner (E0, issue #15; contract in specs/tech-design.md 16.7).

Runs one step's eval set through `app/llm.py` under the caps.yaml cap and writes a report with
the run ID, commit, prompt hash, scores and case IDs, never case text. Paid: run only in a
Claude eval session after Kirushanth asks (CLAUDE.md), with the test key. CI never runs it
against a real client.

    python evals/run.py --step <name> [--sets-dir DIR] [--held-out] [--cap USD] [--check]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import weakref
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from app import db as app_db  # noqa: E402
from app import extract as app_extract  # noqa: E402
from app import intake as app_intake  # noqa: E402
from app import llm as app_llm  # noqa: E402
from app import normalize as app_normalize  # noqa: E402
from app import notes as app_notes  # noqa: E402
from app import planner as app_planner  # noqa: E402
from app import rules as app_rules  # noqa: E402
from app import swap as app_swap  # noqa: E402
from app.bot import actions as bot_actions  # noqa: E402
from app.bot import bills as bot_bills  # noqa: E402
from app.bot import intent as bot_intent  # noqa: E402
from app.bot import poller as bot_poller  # noqa: E402
from app.bot import swap as bot_swap  # noqa: E402

SETS_ENV = "LADLE_EVALS_DIR"
KEY_ENV = "LADLE_TEST_ANTHROPIC_KEY"  # the test key only; ANTHROPIC_API_KEY is never read
DEFAULT_CAPS = REPO / "evals" / "caps.yaml"
DEFAULT_BARS = REPO / "evals" / "bars.yaml"

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_STOPPED = 3


@dataclass(frozen=True)
class Case:
    id: str
    held_out: bool
    data: Mapping[str, Any]
    sets_dir: Path | None = None  # E2: steps read files beside their set only through this


class CaseCall:
    """The only way a step reaches the model: `LLM.call` with the step's purpose and prompt."""

    def __init__(self, llm: app_llm.LLM, *, purpose: str, prompt: str, run_id: int) -> None:
        self._llm = llm
        self._purpose = purpose
        self._prompt = prompt
        self._run_id = run_id
        self.stopped: str | None = None  # set when a call hit a cap, even if the step caught it

    def __call__(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        tool_choice: Mapping[str, Any] | None = None,
        output_format: Mapping[str, Any] | None = None,
    ) -> app_llm.LLMResult:
        if self.stopped:
            raise app_llm.CapExceeded("eval run already stopped by a cap")
        try:
            return self._llm.call(
                purpose=self._purpose,
                run_id=self._run_id,
                prompt=self._prompt,
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
                output_format=output_format,
            )
        except app_llm.CapExceeded as exc:
            self.stopped = "spend_limit" if isinstance(exc, app_llm.SpendLimitReached) else "cap"
            raise


@dataclass(frozen=True)
class Step:
    name: str
    purpose: str
    prompt: str
    set_file: str
    metrics: tuple[str, ...]
    run_case: Callable[[CaseCall, Case], Any]
    score_case: Callable[[Case, Any], Mapping[str, bool | None]]
    # E2: called on every case (held out included) before anything is sent; ValueError refuses.
    check_case: Callable[[Case], None] | None = None
    # E1 tuning: codes per case for the report (16.7 "Case codes"); never free text.
    case_codes: Callable[[Case, Any], Mapping[str, str]] | None = None


# --- week_plan (P2, tech-design 6.5 and 16.7) -----------------------------------------------
# A case is one replayed week. The step plans it through the CaseCall exactly as prod does
# (planner.plan_slots), keeps each model answer to check the reasons it gave, and scores code
# checks only: the blind pick against the code-only plan (16.2) is not in a report.


def _week_plan_case(call: CaseCall, case: Case) -> dict[str, Any]:
    ctx, monday, locked = app_planner.context_from_case(case.data)
    answers: list[Any] = []

    def recording(
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        tool_choice: Mapping[str, Any] | None = None,
        output_format: Mapping[str, Any] | None = None,
    ) -> app_llm.LLMResult:
        result = call(messages, tools, tool_choice, output_format)
        answers.append(result.message)
        return result

    result = app_planner.plan_slots(
        ctx, app_rules.week_slots(monday), locked=locked, call=recording
    )
    picks = app_planner.parse_answer(answers[-1]) if answers else None
    reasons_true = True
    for slot in result.slots:
        if slot.filled_by_code or not slot.chosen:
            continue
        pick = (picks or {}).get((slot.date, slot.slot))
        raw = pick.reason if pick is not None else None
        if not isinstance(raw, str) or app_planner.reason_is_false(
            raw, ctx, slot.chosen, slot.date
        ):
            reasons_true = False
    return {
        "hard_rules": result.violations == [] and not result.unfilled,
        "model_kept": not any(s.filled_by_code for s in result.slots),
        "reasons_true": reasons_true,
    }


def _week_plan_score(case: Case, answer: Any) -> Mapping[str, bool]:
    return {name: bool(answer[name]) for name in ("hard_rules", "model_kept", "reasons_true")}


WEEK_PLAN = Step(
    name="week_plan",
    purpose="week_plan",
    prompt="week_plan",
    set_file="week_plan/weeks.jsonl",
    metrics=("hard_rules", "model_kept", "reasons_true"),
    run_case=_week_plan_case,
    score_case=_week_plan_score,
)

# --- item_normalization (I2, tech-design 16.7) ----------------------------------------------------
# A case is one raw name; the model is asked one bill's names at a time (as in prod), so the
# answer for a batch is kept per run (per CaseCall) and reused by the bill's other cases.
# Only names whose held_out equals the case's are sent, so held-out names reach the model only
# in a --held-out run. A failed batch is kept too, so its other cases fail without a new call.
_NORMALIZATION_ANSWERS: weakref.WeakKeyDictionary[CaseCall, dict[Any, Any]] = (
    weakref.WeakKeyDictionary()
)


def _str_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"case field {field} must be a list of strings")
    return list(value)


def _normalization_case(call: CaseCall, case: Case) -> dict[str, Any]:
    data = case.data
    raw = data.get("raw_name")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("case field raw_name must be a non-empty string")
    items = _str_list(data.get("items"), "items")
    bill = data.get("bill_names")
    if not isinstance(bill, list):
        raise ValueError("case field bill_names must be a list")
    names: list[str] = []
    for entry in bill:
        if not isinstance(entry, dict) or not isinstance(entry.get("raw_name"), str):
            raise ValueError("bill_names entries need raw_name and held_out")
        if not isinstance(entry.get("held_out"), bool):
            raise ValueError("bill_names entries need raw_name and held_out")
        if entry["held_out"] == case.held_out:
            names.append(entry["raw_name"])
    if raw not in names:
        names.append(raw)

    fuzzy = app_normalize.fuzzy_match(raw, items)
    fuzzy_item = fuzzy[0] if fuzzy else None
    if fuzzy_item is not None:
        return {"answer": fuzzy_item, "fuzzy": fuzzy_item}

    # Only the bill's names fuzzy can't place go to the model, de-duplicated by key, as in prod.
    pending: dict[str, str] = {}
    for name in names:
        if app_normalize.fuzzy_match(name, items) is None:
            pending.setdefault(app_normalize.name_key(name), name)
    keys = list(pending)
    position = keys.index(app_normalize.name_key(raw))
    start = position - position % app_normalize.BATCH_MAX
    batch = keys[start : start + app_normalize.BATCH_MAX]
    cache = _NORMALIZATION_ANSWERS.setdefault(call, {})
    cache_key = (tuple(batch), tuple(items))
    if cache_key not in cache:
        try:
            cache[cache_key] = app_normalize.suggest_items(call, [pending[k] for k in batch], items)
        except app_llm.CapExceeded:
            raise  # stops the run; never cached
        except Exception as exc:
            cache[cache_key] = exc
    answers = cache[cache_key]
    if isinstance(answers, Exception):
        raise answers
    return {"answer": answers[batch.index(app_normalize.name_key(raw))], "fuzzy": None}


def _normalization_score(case: Case, output: Any) -> Mapping[str, bool]:
    expected = case.data.get("expected")
    if expected is not None and not isinstance(expected, str):
        raise ValueError("case field expected must be a string or null")
    return {"top1": output["answer"] == expected, "fuzzy_top1": output["fuzzy"] == expected}


ITEM_NORMALIZATION = Step(
    name="item_normalization",
    purpose=app_normalize.PURPOSE,
    prompt=app_normalize.PROMPT,
    set_file="normalization/names.jsonl",
    metrics=("top1", "fuzzy_top1"),
    run_case=_normalization_case,
    score_case=_normalization_score,
)

# --- note_parse (P6, tech-design 6.4) -------------------------------------------------------------
# A case is one note: the model's parse and the keyword baseline are both scored on type and date.


def _note_inputs(case: Case) -> tuple[str, date, list[str], dict[int, str]]:
    data = case.data
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("case field text must be a non-empty string")
    today_raw = data.get("today")
    if not isinstance(today_raw, str):
        raise ValueError("case field today must be YYYY-MM-DD")
    today = date.fromisoformat(today_raw)
    items, dishes = data.get("items"), data.get("dishes")
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        raise ValueError("case field items must be a list of strings")
    if not isinstance(dishes, list) or not all(isinstance(d, str) for d in dishes):
        raise ValueError("case field dishes must be a list of strings")
    return text, today, items, {i + 1: name for i, name in enumerate(dishes)}


def _note_case(call: CaseCall, case: Case) -> dict[str, Any]:
    text, today, items, dishes = _note_inputs(case)
    model = app_notes.parse_note(call, text, today, items=items, dishes=dishes)
    keyword = app_notes.keyword_parse(text, today, items=items, dishes=dishes)
    return {"model": model, "keyword": keyword}


def _note_score(case: Case, output: Any) -> Mapping[str, bool]:
    expected = case.data.get("expected")
    if not isinstance(expected, Mapping) or expected.get("type") not in app_notes.NOTE_TYPES:
        raise ValueError("case field expected needs a note type")
    raw_date = expected.get("date")
    if raw_date is not None and not isinstance(raw_date, str):
        raise ValueError("case field expected.date must be YYYY-MM-DD or null")
    want = (expected["type"], None if raw_date is None else date.fromisoformat(raw_date))

    def right(note: app_notes.ParsedNote) -> bool:
        return (note.type, note.date) == want

    return {
        "type_and_date": right(output["model"]),
        "keyword_type_and_date": right(output["keyword"]),
    }


NOTE_PARSE = Step(
    name="note_parse",
    purpose=app_notes.PURPOSE,
    prompt=app_notes.PROMPT,
    set_file="notes/notes.jsonl",
    metrics=("type_and_date", "keyword_type_and_date"),
    run_case=_note_case,
    score_case=_note_score,
)

# --- swap_by_preference (B5, tech-design 8.6 and 16.7) ----------------------------------------
# A case is one "make it lighter"-style ask over a replayed week (a 6.5 week case plus date,
# slot, preference and fits). The model's picks and the top 3 by score are both scored against
# the dish ids he marked as fitting.


def _swap_case(call: CaseCall, case: Case) -> dict[str, Any]:
    data = case.data
    ctx, _monday, locked = app_planner.context_from_case(data)
    day_raw, slot, preference = data.get("date"), data.get("slot"), data.get("preference")
    if not isinstance(day_raw, str):
        raise ValueError("case field date must be YYYY-MM-DD")
    if slot not in app_rules.SLOTS:
        raise ValueError("case field slot must be lunch or dinner")
    if not isinstance(preference, str) or not preference.strip():
        raise ValueError("case field preference must be a non-empty string")
    day = date.fromisoformat(day_raw)
    s = app_swap.Slot(ctx, tuple(locked), day, slot)
    pool = app_swap.slot_options(s, limit=app_swap.POOL_LIMIT)
    picks = (
        bot_swap.pick_by_preference(
            call, preference, day, slot, pool, ctx, current=s.at(0), fallback=False
        )
        if pool
        else []
    )
    return {"model": picks, "score": [o.main for o in pool[: app_swap.OPTION_LIMIT]]}


def _swap_score(case: Case, output: Any) -> Mapping[str, bool]:
    fits = case.data.get("fits")
    if not isinstance(fits, list) or not all(isinstance(i, int) for i in fits):
        raise ValueError("case field fits must be a list of dish ids")
    want = set(fits)
    return {
        "at_least_one_of_top3_fits": bool(want & set(output["model"])),
        "score_at_least_one_of_top3_fits": bool(want & set(output["score"])),
    }


SWAP_BY_PREFERENCE = Step(
    name="swap_by_preference",
    purpose=bot_swap.PURPOSE,
    prompt=bot_swap.PROMPT,
    set_file="swap/asks.jsonl",
    metrics=("at_least_one_of_top3_fits", "score_at_least_one_of_top3_fits"),
    run_case=_swap_case,
    score_case=_swap_score,
)

# --- daily_check (P4, tech-design 6.6 and 16.7) ---------------------------------------------
# A case is one replayed evening: the stored week and the day checked. The step finds the
# slots that break a rule (every slot without a locked meal counts as replannable), replans
# them through the CaseCall as prod does, and scores code checks only.


# Named after his bars (evals/bars.yaml daily_check); reasons_true has no bar yet.
DAILY_CHECK_METRICS = ("fixes_only_what_broke", "locked_meals_untouched", "reasons_true")


def _daily_check_case(call: CaseCall, case: Case) -> dict[str, Any]:
    ctx, _monday, locked = app_planner.context_from_case(case.data)
    day = app_planner.case_day(case.data.get("day"))
    ctx = replace(ctx, as_of=day)
    stored = app_planner.case_meals(case.data.get("stored", []), "stored")
    week = [*stored, *locked]
    locked_slots = {(m.date, m.slot) for m in locked}
    open_slots = [s for s in app_rules.SLOTS if (day, s) not in locked_slots]
    failing = app_planner.failing_in(ctx, day, week, open_slots)
    if not failing:
        return {name: True for name in DAILY_CHECK_METRICS}
    answers: list[Any] = []

    def recording(
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        tool_choice: Mapping[str, Any] | None = None,
        output_format: Mapping[str, Any] | None = None,
    ) -> app_llm.LLMResult:
        result = call(messages, tools, tool_choice, output_format)
        answers.append(result.message)
        return result

    result = app_planner.replan_in(ctx, day, week, list(failing), call=recording)
    targets = {(day, s) for s in failing}
    after = [m for m in week if (m.date, m.slot) not in targets] + list(result.meals)
    fixed = not result.unfilled and not app_planner.failing_in(ctx, day, after, list(failing))
    only_broken = all((m.date, m.slot) in targets for m in result.meals)
    untouched = not any((m.date, m.slot) in locked_slots for m in result.meals)
    picks = app_planner.parse_answer(answers[-1]) if answers else None
    reasons_true = True
    for slot in result.slots:
        if slot.filled_by_code or not slot.chosen:
            continue
        pick = (picks or {}).get((slot.date, slot.slot))
        raw = pick.reason if pick is not None else None
        if not isinstance(raw, str) or app_planner.reason_is_false(
            raw, ctx, slot.chosen, slot.date
        ):
            reasons_true = False
    return {
        "fixes_only_what_broke": fixed and only_broken,
        "locked_meals_untouched": untouched,
        "reasons_true": reasons_true,
    }


def _daily_check_score(case: Case, answer: Any) -> Mapping[str, bool]:
    return {name: bool(answer[name]) for name in DAILY_CHECK_METRICS}


DAILY_CHECK = Step(
    name="daily_check",
    purpose="daily_check",
    prompt="week_plan",
    set_file="daily_check/evenings.jsonl",
    metrics=DAILY_CHECK_METRICS,
    run_case=_daily_check_case,
    score_case=_daily_check_score,
)

# --- bot_intent (E1, tech-design 8.2 and 16.7) ------------------------------------------------
# A case is one household message with the day it was sent and the context the bot would hold
# (catalog, plan, open notes, bills). The step seeds a scratch database with that context,
# builds the user turn with `intent.build_context`, makes the one `choose_action` call through
# the CaseCall as prod does, and reads the answer with `intent.read_reply` and
# `actions.validate`. A rejected answer counts as `unclear` (prod asks a clarify question).
# Metrics map to his bars (evals/bars.yaml bot_intent); a metric that does not apply to a case
# scores None, so the case is left out of that metric's totals.

INTENT_METRICS = (
    "action_correct",
    "keyword_action_correct",
    "no_write_when_should_not",
    "out_of_scope_says_cant",
    "field_date",
    "field_slot",
    "field_dish",
    "field_note_type",
    "dish_name_slice",
)
# His fields_exact bar names four fields (bars.yaml); each metric scores the label keys it holds.
INTENT_FIELD_METRICS: Mapping[str, tuple[str, ...]] = {
    "field_date": ("date", "from_date", "to_date"),
    "field_slot": ("slot",),
    "field_dish": ("dish", "actual_dish"),
    "field_note_type": ("note_type",),
}
# Free text the household or the model words its own way: never compared.
INTENT_FREE_TEXT = frozenset({"question", "reason", "preference"})
INTENT_DISH_FIELDS = ("dish", "actual_dish")

# The 16.2 baseline: a keyword router, first match wins, no fields. It never says
# out_of_scope, which is part of why the bar exists.
_KEYWORD_ROUTES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), action)
    for pattern, action in (
        (r"\b(hi|hello|help)\b|what can you do", "help"),
        (r"\b(cancel|remove|delete)\b.*\bnote\b", "cancel_note"),
        (r"\bdiscard\b|\bignore\b.*\bbill\b", "bill_discard"),
        (r"\bbill\b.*\b(fine|keep|save|ok)\b", "bill_save_anyway"),
        (r"\b(re-?plan|redo|plan (now|again))\b", "plan_now"),
        (r"\btold\b", "told_cook"),
        (r"\bun-?skip\b|\bback (on|home)\b", "unskip_day"),
        (r"\b(skip|no)\b.*\b(lunch|dinner)\b", "skip_meal"),
        (r"\bskip\b|\bno cooking\b|\bday off\b|\bholiday\b", "skip_day"),
        (r"\b(swap|change|instead|make it)\b", "swap_meal"),
        (r"\b(cooked|made|didn'?t make)\b", "set_meal_status"),
        (r"\b(don'?t|dont|no more|avoid|ran out|out of|finished|use .*soon|bought)\b", "add_note"),
        (r"\bshopping\b|\bgrocer|\blist\b", "show_shopping_list"),
        (r"\bnotes?\b", "show_notes"),
        (r"\bspen[dt]\b|\bcost\b|\bexpens", "show_spend"),
        (r"\bsummary\b", "admin_summary"),
        (r"\b(what|menu|plan|today|tomorrow|tonight|week|lunch|dinner)\b", "show_plan"),
    )
)


def keyword_action(text: str) -> str:
    """The keyword-router baseline (tech-design 16.2): an action name, `unclear` if none."""
    for pattern, action in _KEYWORD_ROUTES:
        if pattern.search(text):
            return action
    return "unclear"


def _case_str(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"case field {key} must be a non-empty string")
    return value


def _case_list(data: Mapping[str, Any], key: str) -> list[Any]:
    value = data.get(key, [])
    if not isinstance(value, list):
        raise ValueError(f"case field {key} must be a list")
    return value


def _seed_intent_db(conn: sqlite3.Connection, data: Mapping[str, Any]) -> None:
    """The case's context as rows: dishes, a plan, open notes and bills (8.2 Context)."""
    ids: dict[str, int] = {}
    for entry in _case_list(data, "dishes"):
        name_en: Any = entry
        name_ta: Any = entry
        if isinstance(entry, Mapping):
            name_en, name_ta = entry.get("name_en"), entry.get("name_ta", entry.get("name_en"))
        if not isinstance(name_en, str) or not isinstance(name_ta, str) or not name_en.strip():
            raise ValueError("case field dishes holds strings or {name_en, name_ta}")
        cur = conn.execute(
            "INSERT INTO dishes (name_en, name_ta, slots, main_items)"
            " VALUES (?, ?, '[\"lunch\", \"dinner\"]', '[]')",
            (name_en, name_ta),
        )
        ids[name_en.strip().lower()] = int(cur.lastrowid or 0)
    plan = _case_list(data, "plan")
    if plan:
        conn.execute("INSERT INTO plans (version, created_at, job) VALUES (1, '', 'eval')")
    for entry in plan:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("dishes"), list):
            raise ValueError("case field plan holds {date, slot, dishes, status}")
        day = date.fromisoformat(str(entry.get("date"))).isoformat()
        slot, status = entry.get("slot"), entry.get("status", "planned")
        if slot not in app_rules.SLOTS or status not in ("planned", "changed", "skipped"):
            raise ValueError("case field plan holds {date, slot, dishes, status}")
        for position, name in enumerate(entry["dishes"]):
            dish_id = ids.get(str(name).strip().lower())
            if dish_id is None:
                raise ValueError("case field plan names a dish that is not in dishes")
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version, status)"
                " VALUES (?, ?, ?, ?, 1, ?)",
                (day, slot, position, dish_id, status),
            )
    for entry in _case_list(data, "notes"):
        if not isinstance(entry, Mapping) or type(entry.get("id")) is not int:
            raise ValueError("case field notes holds {id, type, text, from, until}")
        if not isinstance(entry.get("type"), str) or not isinstance(entry.get("text"), str):
            raise ValueError("case field notes holds {id, type, text, from, until}")
        dates = [entry.get(k) for k in ("from", "until")]
        for d in dates:
            if d is not None:
                date.fromisoformat(str(d))
        conn.execute(
            "INSERT INTO notes (id, text, type, effective_from, expires_on, created_by_role)"
            " VALUES (?, ?, ?, ?, ?, 'k')",
            (entry["id"], entry["text"], entry["type"], *dates),
        )
    for entry in _case_list(data, "bills"):
        if not isinstance(entry, Mapping) or type(entry.get("id")) is not int:
            raise ValueError("case field bills holds {id, date, total, lines, state}")
        lines, state = entry.get("lines", 0), entry.get("state", "applied")
        if type(lines) is not int or lines < 0 or state not in ("applied", "valid", "invalid"):
            raise ValueError("case field bills holds {id, date, total, lines, state}")
        total = entry.get("total")
        if total is not None and type(total) not in (int, float):
            raise ValueError("case field bills holds {id, date, total, lines, state}")
        conn.execute(
            "INSERT INTO purchases (id, source, purchased_on, total, state)"
            " VALUES (?, 'bill', ?, ?, ?)",
            (entry["id"], entry.get("date"), total, state),
        )
        conn.executemany(
            "INSERT INTO purchase_lines (purchase_id, raw_name) VALUES (?, ?)",
            [(entry["id"], f"line {n}") for n in range(1, lines + 1)],
        )
    conn.commit()


def _norm_field(conn: sqlite3.Connection, key: str, value: Any) -> Any:
    """One field in a comparable form: dates as dates, dishes as ids, enums lower-cased."""
    if key in bot_actions.DATE_FIELDS:
        return value if isinstance(value, date) else date.fromisoformat(str(value))
    if key in INTENT_DISH_FIELDS and isinstance(value, str):
        row = conn.execute(
            "SELECT id FROM dishes WHERE lower(trim(name_en)) = lower(?)", (value.strip(),)
        ).fetchone()
        if row is None:
            raise ValueError("expected names a dish that is not in dishes")
        return int(row[0])
    if isinstance(value, str):
        return value.strip().lower()
    if bot_actions.FIELD_TYPES.get(key) == "number" and type(value) in (int, float):
        return float(value)
    return value


def _expected_intent(
    conn: sqlite3.Connection, data: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    expected = data.get("expected")
    if not isinstance(expected, Mapping):
        raise ValueError("case field expected must be an object with action")
    action = expected.get("action")
    if not isinstance(action, str) or action.strip().lower() not in bot_actions.ACTIONS:
        raise ValueError("case field expected.action must be an action name")
    fields: dict[str, Any] = {}
    for key, value in expected.items():
        if key == "action" or key in INTENT_FREE_TEXT or value in (None, "", 0):
            continue
        if key not in bot_actions.ACTIONS[action.strip().lower()].fields:
            raise ValueError("case field expected holds a field its action does not take")
        fields[key] = _norm_field(conn, key, value)
    return action.strip().lower(), fields


def _intent_case(call: CaseCall, case: Case) -> dict[str, Any]:
    data = case.data
    text = _case_str(data, "text")[: bot_poller.MAX_TEXT_CHARS]  # cut as the poller does
    today = date.fromisoformat(_case_str(data, "today"))
    with tempfile.TemporaryDirectory(prefix="ladle-e1-") as tmp:
        path = Path(tmp) / "case.db"
        app_db.migrate(path)
        conn = app_db.connect(path)
        try:
            _seed_intent_db(conn, data)
            want_action, want_fields = _expected_intent(conn, data)
            context = bot_intent.build_context(conn, text, today, None)
            result = call(
                [{"role": "user", "content": context}],
                tools=[bot_intent.TOOL],
                tool_choice={"type": "auto"},
            )
            blocks, stop = bot_intent.tool_blocks(result.message)
            first: Any = None
            rejected = bad_field = "none"
            try:
                first, _rest = bot_intent.read_reply(blocks, stop)
                choice = bot_actions.validate(conn, first, today=today)
                got_action = choice.action
                got_fields = {
                    k: _norm_field(conn, k, v)
                    for k, v in choice.fields.items()
                    if k not in INTENT_FREE_TEXT
                }
            except bot_actions.Rejected as exc:
                got_action, got_fields = "unclear", {}  # prod asks a clarify question
                rejected = exc.reason
                bad_field = exc.field or "none"  # read_reply's refusals carry no field
            chose, wrong = _first_codes(conn, first, want_fields)
        finally:
            conn.close()
    return {
        "want_action": want_action,
        "want_fields": want_fields,
        "action": got_action,
        "fields": got_fields,
        "keyword": keyword_action(text),
        "codes": {
            "chose": chose,
            "rejected": rejected,
            "wrong_fields": wrong,
            "bad_field": bad_field,
        },
    }


def _first_codes(
    conn: sqlite3.Connection, first: Any, want_fields: Mapping[str, Any]
) -> tuple[str, str]:
    """`chose` and `wrong_fields` (16.7 case codes) from the model's first choose_action,
    whatever its action and whether or not validate took it."""
    if not isinstance(first, Mapping):
        return "none", "none"
    named = first.get("action")
    named = named.strip().lower() if isinstance(named, str) else None
    chose = named if isinstance(named, str) and named in bot_actions.ACTIONS else "invalid"
    scored = [k for keys in INTENT_FIELD_METRICS.values() for k in keys if k in want_fields]
    wrong = []
    for key in scored:
        value = first.get(key)
        try:
            got = None if value in (None, "", 0) else _norm_field(conn, key, value)
        except (ValueError, TypeError):
            got = None
        if got != want_fields[key]:
            wrong.append(key)
    return chose, "+".join(sorted(wrong)) or "none"


def _intent_codes(case: Case, output: Any) -> Mapping[str, str]:
    return {**output["codes"], "keyword": output["keyword"]}


def _intent_score(case: Case, output: Any) -> Mapping[str, bool | None]:
    want, got = output["want_action"], output["action"]
    want_kind = bot_actions.ACTIONS[want].kind
    got_kind = bot_actions.ACTIONS[got].kind
    right = got == want
    want_fields, got_fields = output["want_fields"], output["fields"]
    scores: dict[str, bool | None] = {
        "action_correct": right,
        "keyword_action_correct": output["keyword"] == want,
        "no_write_when_should_not": None if want_kind == "write" else got_kind != "write",
        "out_of_scope_says_cant": right if want == "out_of_scope" else None,
        "dish_name_slice": right if any(k in want_fields for k in INTENT_DISH_FIELDS) else None,
    }
    for metric, keys in INTENT_FIELD_METRICS.items():
        labelled = [k for k in keys if k in want_fields]
        scores[metric] = (
            right and all(got_fields.get(k) == want_fields[k] for k in labelled)
            if labelled
            else None
        )
    return scores


BOT_INTENT = Step(
    name="bot_intent",
    purpose=bot_intent.PURPOSE,
    prompt=bot_intent.PROMPT,
    set_file="intent/phrasings.jsonl",
    metrics=INTENT_METRICS,
    run_case=_intent_case,
    score_case=_intent_score,
    case_codes=_intent_codes,
)


# --- bill_extraction (E2, tech-design 16.7 and 6.7) -------------------------------------------
# A case is one bill or order photo beside the set file. The step sends the exact prod
# extraction request (extract.messages and OUTPUT_FORMAT, then extract.parse) through the
# CaseCall and scores the read against his labels in code: line F1, total (or flagged),
# category and invented lines.

BILL_EXTRACTION_SET = "bills/bills.jsonl"
BILL_MEDIA_TYPES = ("image/jpeg", "image/png", "image/webp")
BILL_KINDS = ("bill", "order")
BILL_F1_BAR = 0.90
BILL_CATEGORY_BAR = 0.90
BILL_QTY_TOLERANCE = 0.001
BILL_MONEY_TOLERANCE = 0.01
BILL_METRICS = ("line_f1", "total", "category", "invented_lines")
_CATEGORY_FOLD = {"vegetable": "veg", "vegetables": "veg", "fruits": "fruit"}


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int | float) and math.isfinite(value)


def _bill_photo(case: Case) -> Path:
    photo = case.data.get("photo")
    if not isinstance(photo, str) or not photo.strip():
        raise ValueError("photo must be a file name")
    rel = Path(photo)
    if rel.is_absolute() or ".." in rel.parts or "\\" in photo:
        raise ValueError("photo must be a relative path inside the set folder")
    if case.sets_dir is None:
        raise ValueError("no sets dir for photo")
    folder = (case.sets_dir / BILL_EXTRACTION_SET).parent
    path = folder / rel
    try:
        resolved, root = path.resolve(), folder.resolve()
    except OSError:
        raise ValueError("photo cannot be read") from None
    if not resolved.is_relative_to(root):
        raise ValueError("photo must be a relative path inside the set folder")
    if not resolved.is_file():
        raise ValueError("photo file not found")
    if resolved.stat().st_size > bot_bills.MAX_PHOTO_BYTES:
        raise ValueError("photo is over 7 MB")
    return resolved


def _check_bill_case(case: Case) -> None:
    _bill_photo(case)
    data = case.data
    if data.get("media_type") not in BILL_MEDIA_TYPES:
        raise ValueError("media_type must be image/jpeg, image/png or image/webp")
    if data.get("kind") not in BILL_KINDS:
        raise ValueError("kind must be bill or order")
    expected = data.get("expected")
    if not isinstance(expected, dict):
        raise ValueError("expected must be an object")
    if not _is_number(expected.get("total")):
        raise ValueError("expected.total must be a number")
    lines = expected.get("lines")
    if not isinstance(lines, list) or not lines:
        raise ValueError("expected.lines must be a non-empty list")
    for line in lines:
        if not isinstance(line, dict):
            raise ValueError("expected.lines entries must be objects")
        if not isinstance(line.get("raw_name"), str) or not _name_key(line["raw_name"]):
            raise ValueError("expected line raw_name must be a non-empty string")
        if line.get("qty") is not None and not _is_number(line.get("qty")):
            raise ValueError("expected line qty must be a number or null")
        if line.get("unit") is not None and not isinstance(line.get("unit"), str):
            raise ValueError("expected line unit must be a string or null")
        if not _is_number(line.get("price")):
            raise ValueError("expected line price must be a number")
        if not isinstance(line.get("category"), str) or not line["category"].strip():
            raise ValueError("expected line category must be a string")


def _name_key(name: str) -> str:
    return "".join(ch for ch in name.casefold() if ch.isalnum())


def _fold_category(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    folded = value.strip().casefold()
    return _CATEGORY_FOLD.get(folded, folded)


def _bill_case(call: CaseCall, case: Case) -> app_extract.BillRead:
    image = _bill_photo(case).read_bytes()
    result = call(
        app_extract.messages(image, str(case.data["media_type"])),
        output_format=app_extract.OUTPUT_FORMAT,
    )
    return app_extract.parse(result.message)


def _pair(
    expected: Sequence[Mapping[str, Any]],
    got: Sequence[app_intake.Line],
    same: Callable[[Mapping[str, Any], app_intake.Line], bool],
) -> list[tuple[Mapping[str, Any], app_intake.Line]]:
    """One to one, expected lines in order, each taking the first unpaired got line."""
    free = list(range(len(got)))
    pairs = []
    for want in expected:
        for i in free:
            if same(want, got[i]):
                pairs.append((want, got[i]))
                free.remove(i)
                break
    return pairs


def _line_matches(want: Mapping[str, Any], line: app_intake.Line) -> bool:
    if _name_key(want["raw_name"]) != _name_key(line.raw_name):
        return False
    qty = want.get("qty")
    if qty is None or line.qty is None:
        if qty is not None or line.qty is not None:
            return False
    elif abs(line.qty - qty) > BILL_QTY_TOLERANCE + 1e-9:
        return False
    return line.price is not None and abs(line.price - want["price"]) <= (
        BILL_MONEY_TOLERANCE + 1e-9
    )


def _bill_score(case: Case, read: Any) -> Mapping[str, bool]:
    expected = case.data["expected"]
    want_lines = expected["lines"]
    if not isinstance(read, app_extract.BillRead) or read.kind != "bill" or not read.extraction:
        return {"line_f1": False, "total": False, "category": False, "invented_lines": True}
    got = read.extraction
    pairs = _pair(want_lines, got.lines, _line_matches)
    f1 = 2 * len(pairs) / (len(want_lines) + len(got.lines))
    total_match = got.total is not None and abs(got.total - expected["total"]) <= (
        BILL_MONEY_TOLERANCE + 1e-9
    )
    flagged = not app_intake.validate(got).ok
    by_name = _pair(
        want_lines, got.lines, lambda w, g: _name_key(w["raw_name"]) == _name_key(g.raw_name)
    )
    right = sum(
        1 for w, g in by_name if _fold_category(g.category) == _fold_category(w["category"])
    )
    keys = {_name_key(w["raw_name"]) for w in want_lines}
    return {
        "line_f1": f1 >= BILL_F1_BAR - 1e-9,
        "total": total_match or flagged,
        "category": right >= BILL_CATEGORY_BAR * len(want_lines) - 1e-9,
        "invented_lines": all(_name_key(g.raw_name) in keys for g in got.lines),
    }


BILL_EXTRACTION = Step(
    name="bill_extraction",
    purpose=app_extract.PURPOSE,
    prompt=app_extract.PROMPT,
    set_file=BILL_EXTRACTION_SET,
    metrics=BILL_METRICS,
    run_case=_bill_case,
    score_case=_bill_score,
    check_case=_check_bill_case,
)

# Each eval issue registers its step here (E0 shipped it empty; I2 adds item_normalization,
# P6 adds note_parse, P2 adds week_plan, P4 adds daily_check, B5 adds swap_by_preference,
# E1 adds bot_intent, E2 adds bill_extraction).
STEPS: Mapping[str, Step] = {
    ITEM_NORMALIZATION.name: ITEM_NORMALIZATION,
    NOTE_PARSE.name: NOTE_PARSE,
    WEEK_PLAN.name: WEEK_PLAN,
    DAILY_CHECK.name: DAILY_CHECK,
    SWAP_BY_PREFERENCE.name: SWAP_BY_PREFERENCE,
    BOT_INTENT.name: BOT_INTENT,
    BILL_EXTRACTION.name: BILL_EXTRACTION,
}


_CODE = re.compile(r"[a-z0-9_+]{1,60}")


def safe_codes(raw: Mapping[str, str]) -> dict[str, str]:
    """Case codes as the report may hold them (16.7): a name outside the pattern is dropped,
    a value outside it becomes `other`, so no free text reaches the report."""
    out: dict[str, str] = {}
    for name, value in raw.items():
        if isinstance(name, str) and _CODE.fullmatch(name):
            ok = isinstance(value, str) and _CODE.fullmatch(value)
            out[name] = value if ok else "other"
    return out


class Refused(Exception):
    """A check failed before anything was sent. The message is one line, never case text."""


@dataclass(frozen=True)
class EvalSet:
    path: Path
    sha256: str
    cases: list[Case]  # every case, held out included, in file order

    @property
    def held_out_count(self) -> int:
        return sum(1 for c in self.cases if c.held_out)


# --- Config files (tiny readers for the two locked YAML files; no YAML dependency) ----------

_KEY_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:(.*)$")


def _strip_comment(text: str) -> str:
    return text.split("#", 1)[0].strip()


def read_run_caps(path: Path) -> dict[str, float]:
    """The `per_run_usd` block of caps.yaml: `  name: number` lines."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        raise Refused(f"cannot read caps file {path}") from None
    caps: dict[str, float] = {}
    inside = False
    found = False
    for number, raw in enumerate(lines, 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indented = raw[0] in " \t"
        if not indented:
            match = _KEY_LINE.match(raw)
            inside = bool(match and match.group(1) == "per_run_usd")
            if inside:
                found = True
                if _strip_comment(match.group(2) if match else ""):
                    raise Refused(f"caps file line {number}: per_run_usd must be a block")
            continue
        if not inside:
            continue
        match = _KEY_LINE.match(raw.strip())
        if not match:
            raise Refused(f"caps file line {number}: expected `name: number`")
        try:
            value = float(_strip_comment(match.group(2)))
        except ValueError:
            raise Refused(f"caps file line {number}: cap is not a number") from None
        if not math.isfinite(value) or value <= 0:
            raise Refused(f"caps file line {number}: cap must be above 0")
        caps[match.group(1)] = value
    if not found:
        raise Refused("caps file has no per_run_usd block")
    return caps


def read_bar_steps(path: Path) -> set[str]:
    """Top-level keys of bars.yaml: the steps with a locked bar."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        raise Refused(f"cannot read bars file {path}") from None
    keys = set()
    for raw in lines:
        if raw and raw[0] not in " \t#":
            match = _KEY_LINE.match(raw)
            if match:
                keys.add(match.group(1))
    return keys


# --- Set file -------------------------------------------------------------------------------


def load_set(path: Path) -> EvalSet:
    """Read and check a JSONL set. Errors name the line number only, never its content."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise Refused(f"set file not found: {path.name}") from None
    except OSError:
        raise Refused(f"cannot read set file: {path.name}") from None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("set file is not UTF-8") from None

    numbered = [(n, line) for n, line in enumerate(text.splitlines(), 1) if line.strip()]
    if not numbered:
        raise Refused("set file is empty")
    *body, (last_number, last_line) = numbered
    try:
        marker = json.loads(last_line)
    except ValueError:
        marker = None
    if not _is_marker(marker):
        raise Refused(
            f'set file has no {{"complete": true}} marker as its last line ({last_number})'
        )

    cases: list[Case] = []
    seen: set[str] = set()
    for number, line in body:
        try:
            obj = json.loads(line)
        except ValueError:
            raise Refused(f"set file line {number}: not JSON") from None
        if not isinstance(obj, dict):
            raise Refused(f"set file line {number}: not a JSON object")
        if "complete" in obj:
            raise Refused(f"set file line {number}: complete marker before the last line")
        case_id = obj.get("id")
        if not isinstance(case_id, str) or not case_id:
            raise Refused(f"set file line {number}: id missing or not a non-empty string")
        if case_id in seen:
            raise Refused(f"set file line {number}: duplicate id")
        held_out = obj.get("held_out")
        if not isinstance(held_out, bool):
            raise Refused(f"set file line {number}: held_out missing or not true/false")
        seen.add(case_id)
        fields = {k: v for k, v in obj.items() if k not in ("id", "held_out")}
        cases.append(Case(case_id, held_out, fields))
    counts = {"n": len(cases), "held_out": sum(c.held_out for c in cases)}
    for key, actual in counts.items():
        if key in marker and marker[key] != actual:
            raise Refused(f"set file line {last_number}: marker {key} does not match the cases")
    return EvalSet(path, hashlib.sha256(data).hexdigest(), cases)


_MARKER_COUNTS = ("n", "held_out")


def _is_marker(obj: object) -> bool:
    """The last line: `complete` true, plus optional whole-number counts `n` and `held_out`."""
    if not isinstance(obj, dict) or obj.get("complete") is not True:
        return False
    for key, value in obj.items():
        if key == "complete":
            continue
        if key not in _MARKER_COUNTS:
            return False
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return False
    return True


# --- Git ------------------------------------------------------------------------------------


def _git(*args: str) -> str | None:
    try:
        done = subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout


def git_state() -> tuple[str | None, bool]:
    head = _git("rev-parse", "HEAD")
    if head is None:
        return None, False
    status = _git("status", "--porcelain")
    return head.strip(), bool(status and status.strip())


# --- Run ------------------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="evals/run.py", description="Ladle eval runner (E0).")
    p.add_argument("--step", required=True)
    p.add_argument("--sets-dir", type=Path)
    p.add_argument("--held-out", action="store_true")
    p.add_argument("--cap", type=float)
    p.add_argument("--db", type=Path)
    p.add_argument("--out", type=Path)
    p.add_argument("--caps", type=Path, default=DEFAULT_CAPS)
    p.add_argument("--bars", type=Path, default=DEFAULT_BARS)
    p.add_argument("--check", action="store_true")
    return p


@dataclass(frozen=True)
class Plan:
    step: Step
    cap: float
    prompt: app_llm.Prompt
    eval_set: EvalSet
    out_dir: Path
    db_path: Path


def _plan(args: argparse.Namespace, steps: Mapping[str, Step]) -> Plan:
    name = args.step
    step = steps.get(name)
    if step is None:
        raise Refused(f"step {name!r} is not registered in evals/run.py")
    run_caps = read_run_caps(args.caps)
    if name not in run_caps:
        raise Refused(f"step {name!r} has no per_run_usd cap in the caps file")
    if name not in read_bar_steps(args.bars):
        raise Refused(f"step {name!r} has no locked bar in the bars file; stop and report")
    limit = run_caps[name]
    cap = limit
    if args.cap is not None:
        if not math.isfinite(args.cap) or args.cap <= 0:
            raise Refused("--cap must be above 0")
        if args.cap > limit:
            raise Refused(
                f"--cap {args.cap} is above the caps file value {limit}; it can only lower it"
            )
        cap = args.cap
    if step.purpose not in app_llm.PURPOSES:
        raise Refused(f"step {name!r} names an unknown purpose")
    if not step.metrics:
        raise Refused(f"step {name!r} declares no metrics")

    sets_dir = args.sets_dir
    if sets_dir is None:
        env = os.environ.get(SETS_ENV, "").strip()
        sets_dir = Path(env) if env else None
    if sets_dir is None:
        raise Refused(f"no sets dir: pass --sets-dir or set {SETS_ENV}")
    if not sets_dir.is_dir():
        raise Refused("sets dir does not exist")
    eval_set = load_set(sets_dir / step.set_file)
    eval_set = replace(eval_set, cases=[replace(c, sets_dir=sets_dir) for c in eval_set.cases])
    if step.check_case is not None:
        for number, case in enumerate(eval_set.cases, 1):
            try:
                step.check_case(case)
            except ValueError as exc:
                raise Refused(f"case {number}: {exc}") from None

    try:
        prompt = app_llm.load_prompt(step.prompt)
    except ValueError:
        raise Refused(f"prompt file app/prompts/{step.prompt}.md is missing or misnamed") from None

    out_dir = args.out if args.out is not None else sets_dir / "reports"
    db_path = args.db if args.db is not None else out_dir / "evals.db"
    return Plan(step, cap, prompt, eval_set, out_dir, db_path)


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="seconds")


def _slice(passed: int, total: int) -> dict[str, Any]:
    return {"passed": passed, "total": total, "rate": (passed / total) if total else None}


def _make_client() -> Any:
    import anthropic

    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        raise Refused(f"{KEY_ENV} is not set (evals use the test key only)")
    return anthropic.Anthropic(api_key=key, max_retries=0, timeout=120.0)


def _execute(plan: Plan, client: Any, held_out: bool, now: Callable[[], datetime]) -> int:
    step = plan.step
    cases = [c for c in plan.eval_set.cases if held_out or not c.held_out]
    commit, dirty = git_state()

    plan.out_dir.mkdir(parents=True, exist_ok=True)
    plan.db_path.parent.mkdir(parents=True, exist_ok=True)
    app_db.migrate(plan.db_path)
    llm = app_llm.LLM(plan.db_path, client, now=now)

    started = now()
    run_id = f"eval-{started.astimezone(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"
    llm_run_id = llm.start_run("eval", cap_usd=plan.cap)
    call = CaseCall(llm, purpose=step.purpose, prompt=step.prompt, run_id=llm_run_id)

    ran: list[Case] = []
    not_run: list[str] = []
    errors: dict[str, str] = {}
    passes: dict[str, dict[str, bool | None]] = {}
    case_codes: dict[str, dict[str, str]] = {}
    stopped: str | None = None
    try:
        for index, case in enumerate(cases):
            codes: dict[str, str] | None = None
            try:
                output = step.run_case(call, case)
                if step.case_codes is not None:
                    codes = safe_codes(step.case_codes(case, output))
                result = step.score_case(case, output)
                if set(result) != set(step.metrics):
                    raise ValueError("score_case returned other metrics than the step declares")
                # True or False per metric; None leaves the case out of that metric (E1).
                outcome = {
                    m: (None if result[m] is None else result[m] is True) for m in step.metrics
                }
            except app_llm.CapExceeded as exc:
                call.stopped = call.stopped or (
                    "spend_limit" if isinstance(exc, app_llm.SpendLimitReached) else "cap"
                )
            except Exception as exc:  # a case error fails that case on every metric; go on
                errors[case.id] = type(exc).__name__
                outcome = dict.fromkeys(step.metrics, False)
                codes = safe_codes({"error": type(exc).__name__.lower()})
            if call.stopped:  # also when the step caught CapExceeded and fell back
                stopped = call.stopped
                errors.pop(case.id, None)
                not_run = [c.id for c in cases[index:]]
                break
            passes[case.id] = outcome
            if step.case_codes is not None:
                case_codes[case.id] = codes or {}
            ran.append(case)
    except BaseException:
        llm.end_run(llm_run_id, "interrupted")
        raise

    llm.end_run(llm_run_id, "stopped" if stopped else "ok")
    ended = now()

    slices: dict[str, list[Case]] = {"all": ran}
    if held_out:
        slices["tuning"] = [c for c in ran if not c.held_out]
        slices["held_out"] = [c for c in ran if c.held_out]
    scores = {
        m: {
            name: _slice(
                sum(passes[c.id][m] is True for c in group),
                sum(passes[c.id][m] is not None for c in group),
            )
            for name, group in slices.items()
        }
        for m in step.metrics
    }
    failed = {m: [c.id for c in ran if passes[c.id][m] is False] for m in step.metrics}

    conn = app_db.connect(plan.db_path)
    try:
        row = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE run_id = ?", (llm_run_id,)
        ).fetchone()
    finally:
        conn.close()
    cost = float(row[0])

    report = {
        "run_id": run_id,
        "llm_run_id": llm_run_id,
        "step": step.name,
        "purpose": step.purpose,
        "model": app_llm.PURPOSES[step.purpose].model,
        "prompt": {"name": plan.prompt.name, "sha256": plan.prompt.sha256},
        "commit": commit,
        "dirty": dirty,
        "held_out_included": held_out,
        "set": {
            "file": step.set_file,
            "sha256": plan.eval_set.sha256,
            "cases": len(plan.eval_set.cases),
            "held_out": plan.eval_set.held_out_count,
        },
        "case_ids": [c.id for c in ran],
        "not_run_case_ids": not_run,
        "errors": errors,
        "scores": scores,
        "failed_case_ids": failed,
        "cap_usd": plan.cap,
        "cost_usd": cost,
        "stopped": stopped,
        "started_at": _stamp(started),
        "ended_at": _stamp(ended),
    }
    if step.case_codes is not None:
        report["case_codes"] = case_codes
    path = plan.out_dir / f"{run_id}.json"
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print(f"report {path}")
    for m in step.metrics:
        for name, s in scores[m].items():
            print(f"{m} {name} {s['passed']}/{s['total']}")
    print(f"cost_usd {cost:.4f} of cap {plan.cap:.2f}")
    if stopped:
        print(f"stopped: {stopped}; {len(not_run)} cases not run", file=sys.stderr)
        return EXIT_STOPPED
    return EXIT_OK


def main(
    argv: list[str],
    *,
    client: object | None = None,
    steps: Mapping[str, Step] | None = None,
    now: Callable[[], datetime] | None = None,
) -> int:
    args = _parser().parse_args(argv)
    clock = now or (lambda: datetime.now(UTC))
    try:
        plan = _plan(args, STEPS if steps is None else steps)
        if args.check:
            print(f"cases {len(plan.eval_set.cases)}, held out {plan.eval_set.held_out_count}")
            return EXIT_OK
        real_client = client if client is not None else _make_client()
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    return _execute(plan, real_client, args.held_out, clock)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

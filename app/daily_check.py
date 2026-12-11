"""The daily check job (P4, issue #31; contract in specs/tech-design.md 6.6).

prd 5.1 step 3: at 20:00 IST Monday to Friday, re-plan only tomorrow's unlocked meals that now
break a hard rule or a note. Finding and replanning the slots is `app.planner` (shared with
B5 and B8); this module schedules it around the model call and records the run.

The model is called with no write transaction held, because `llm.py` logs every call on its
own connection; the write then re-checks each slot and drops one a person touched meanwhile.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from app import clock, db, jobs, planner, rules
from app import llm as app_llm

JOB_NAME = "daily_check"
PURPOSE = "daily_check"
PROMPT = "week_plan"  # the week-plan prompt: the same task, for fewer slots (6.6)
CHECK_WEEKDAYS = frozenset({0, 1, 2, 3, 4})  # Monday to Friday: checks Tuesday to Saturday


@dataclass(frozen=True)
class Outcome:
    day: date | None
    failing: dict[str, tuple[str, ...]] = field(default_factory=dict)
    replanned: tuple[str, ...] = ()
    stale: tuple[str, ...] = ()
    plan_version: int | None = None
    run_id: int | None = None
    outcome: str | None = None


def _versions(conn: sqlite3.Connection, day: date, slot: str) -> int:
    (total,) = conn.execute(
        "SELECT coalesce(sum(row_version), 0) FROM meals"
        " WHERE household_id = 1 AND date = ? AND slot = ? AND status != ?",
        (day.isoformat(), slot, planner.REPLACED),
    ).fetchone()
    return int(total)


def _week_state(conn: sqlite3.Connection, day: date) -> tuple[Any, ...]:
    """Everything a replan of `day` depends on in the stored week: its meals and skipped days.

    Compared before the model call and inside the write, so a change anywhere in the week
    meanwhile (a swap of another day, a skip) is seen and the replan is re-made (6.6 step 3).
    """
    monday = day - timedelta(days=day.weekday())
    span = (monday.isoformat(), (monday + timedelta(days=6)).isoformat())
    meals = tuple(
        conn.execute(
            "SELECT date, slot, position, dish_id, status, locked, row_version FROM meals"
            " WHERE household_id = 1 AND date >= ? AND date <= ? ORDER BY date, slot, position",
            span,
        )
    )
    days = tuple(
        conn.execute(
            "SELECT date, skipped_reason FROM days WHERE household_id = 1 AND date >= ?"
            " AND date <= ? ORDER BY date",
            span,
        )
    )
    swaps = conn.execute(
        "SELECT COUNT(*) FROM events WHERE type = 'meal_swapped'"
        " AND json_extract(payload, '$.date') >= ? AND json_extract(payload, '$.date') <= ?",
        span,
    ).fetchone()
    return meals, days, tuple(swaps)


def _picks_now_fail(
    conn: sqlite3.Connection, day: date, result: planner.PlanResult, keep: set[str]
) -> bool:
    """Do the kept picks break a rule against the database as it is now (16.5)?

    Catches what `_week_state` can't see: a note, pantry row or dish changed meanwhile.
    """
    ctx = rules.load_context(conn, day)
    others = [m for m in planner.week_meals(conn, day) if not (m.date == day and m.slot in keep)]
    picks = [m for m in result.meals if m.date == day and m.slot in keep]
    return bool(planner.failing_in(ctx, day, [*others, *picks], sorted(keep)))


def _model_call(llm: app_llm.LLM, run_id: int) -> planner.ModelCall:
    def call(
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        tool_choice: Mapping[str, Any] | None = None,
        output_format: Mapping[str, Any] | None = None,
    ) -> Any:
        return llm.call(
            purpose=PURPOSE,
            prompt=PROMPT,
            run_id=run_id,
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            output_format=output_format,
        )

    return call


def _only(result: planner.PlanResult, keep: set[str]) -> planner.PlanResult:
    """`result` cut down to the slots in `keep` (the fallback codes recomputed for them)."""
    slots = [s for s in result.slots if s.slot in keep]
    unfilled = [k for k in result.unfilled if k[1] in keep]
    codes = set(result.fallback) & {"cap", "model_error"}
    if any(s.filled_by_code for s in slots):
        codes.add("filled_by_code")
    if any(s.relaxations for s in slots):
        codes.add("relaxation")
    if unfilled:
        codes.add("unfilled")
    if not slots:
        codes = set()
    return replace(
        result,
        meals=[m for m in result.meals if m.slot in keep],
        slots=slots,
        unfilled=unfilled,
        fallback=tuple(sorted(codes)),
    )


def run(db_path: Path, *, llm: app_llm.LLM | None = None) -> Outcome:
    """One daily check at `clock.now()`; see tech-design 6.6 for every step."""
    today = clock.now_ist().date()
    if today.weekday() not in CHECK_WEEKDAYS:
        return Outcome(day=None)
    day = today + timedelta(days=1)

    run_id = llm.start_run(JOB_NAME) if llm is not None else None
    outcome = "ok"
    try:
        conn = db.connect(db_path)
        try:
            # 1. Read, with no transaction held.
            failing = planner.failing_slots(conn, day)
            seen = {slot: _versions(conn, day, slot) for slot in failing}
            week_before = _week_state(conn, day)
            result: planner.PlanResult | None = None
            if failing:
                # 2. Plan (the model call, if any, happens here).
                call = _model_call(llm, run_id) if llm is not None and run_id is not None else None
                result = planner.replan_day(conn, day, list(failing), call=call)
                if conn.in_transaction:  # pragma: no cover - replan_day reads only
                    conn.execute("ROLLBACK")

            # 3. Write.
            stale: list[str] = []
            replanned: tuple[str, ...] = ()
            version: int | None = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                if llm is None:
                    # The runs row first, so the stored plan can name it (P5, 6.9); its
                    # outcome is set below, before the same commit.
                    stamp = clock.now().isoformat(timespec="seconds")
                    cursor = conn.execute(
                        "INSERT INTO runs (kind, started_at, ended_at, cap_usd, outcome)"
                        " VALUES (?, ?, ?, 0, NULL)",
                        (JOB_NAME, stamp, stamp),
                    )
                    run_id = cursor.lastrowid
                if result is not None:
                    keep = set()
                    for slot in failing:
                        if _versions(conn, day, slot) != seen[slot] or not planner.replannable(
                            conn, day, slot
                        ):
                            stale.append(slot)
                        else:
                            keep.add(slot)
                    if keep and (
                        _week_state(conn, day) != week_before
                        or _picks_now_fail(conn, day, result, keep)
                    ):
                        # Something else in the week changed during the model call, so the
                        # model's picks may now break a rule: re-make the kept slots by code
                        # fill on the week as it is now (deterministic, no model call).
                        result = planner.replan_day(
                            conn, day, [s for s in rules.SLOTS if s in keep]
                        )
                    if keep:
                        result = _only(result, keep)
                        version = planner.store_replan(conn, result, job=JOB_NAME, run_id=run_id)
                        replanned = tuple(s for s in rules.SLOTS if s in keep)
                        outcome = planner.run_outcome(result)
                if llm is None:
                    conn.execute("UPDATE runs SET outcome = ? WHERE id = ?", (outcome, run_id))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
    except BaseException:
        if llm is not None and run_id is not None:
            llm.end_run(run_id, "error")
        raise
    if llm is not None and run_id is not None:
        llm.end_run(run_id, outcome)
    return Outcome(
        day=day,
        failing=dict(failing),
        replanned=replanned,
        stale=tuple(s for s in rules.SLOTS if s in stale),
        plan_version=version,
        run_id=run_id,
        outcome=outcome,
    )


def check(db_path: Path) -> None:
    """Job `daily_check`: code only unless `ANTHROPIC_API_KEY` is set (as `app.main`)."""
    model = (
        app_llm.LLM(db_path, app_llm.make_client()) if os.environ.get("ANTHROPIC_API_KEY") else None
    )
    run(db_path, llm=model)


jobs.JOBS[JOB_NAME] = check

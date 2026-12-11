"""The week plan job and plan_now (P3, issue #30; contract in specs/tech-design.md 6.8).

prd 5.1 step 2: on Sunday at 21:00 IST the week plan plans Monday to Saturday. With no bill
for the shop (or only one that failed its check) it plans from the existing pantry plus the
usual weekly haul, assumed bought on the shop day (`rules.usual_haul_pantry`); the assumed
rows live only in the planning context, never in `pantry_items`. The pick is P2's
`planner.plan_slots`; storing is `planner.store_week`, which fills empty slots and rewrites
replannable ones, so a rerun replans only unlocked slots (section 6).

As in P4, the model is called with no write transaction held (`llm.py` logs on its own
connection); the write then drops any slot a person touched meanwhile and, when anything else
the plan read has changed, re-makes the rest by code from the database as it is now.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from app import clock, db, jobs, planner, rules
from app import llm as app_llm

JOB_NAME = "week_plan"
PLAN_NOW = "plan_now"
JOBS_STORED = (JOB_NAME, PLAN_NOW)  # plans.job values (rules.PLAN_JOBS reads the same two)
PURPOSE = "week_plan"
PROMPT = "week_plan"
RUN_KIND = "week_plan"  # runs.kind for both jobs (llm.RUN_CAPS)

SlotKey = tuple[date, str]


@dataclass(frozen=True)
class Outcome:
    monday: date
    planned: tuple[SlotKey, ...] = ()
    stale: tuple[SlotKey, ...] = ()
    plan_version: int | None = None
    run_id: int | None = None
    outcome: str = "ok"
    bill: str = "none"


# --- which week and which slots -----------------------------------------------------------


def target_week(today: date) -> date:
    """The Monday of the week of the next cook day after `today`."""
    return rules.planned_monday(today + timedelta(days=1))


def _has_current_rows(conn: sqlite3.Connection, day: date, slot: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM meals WHERE household_id = 1 AND date = ? AND slot = ? AND status != ?"
        " LIMIT 1",
        (day.isoformat(), slot, planner.REPLACED),
    ).fetchone()
    return row is not None


def _day_skipped(conn: sqlite3.Connection, day: date) -> bool:
    row = conn.execute(
        "SELECT 1 FROM days WHERE household_id = 1 AND date = ? AND skipped_reason IS NOT NULL",
        (day.isoformat(),),
    ).fetchone()
    return row is not None


def open_slots(conn: sqlite3.Connection) -> list[SlotKey]:
    """Slots a run plans now: after today, in the target week, on a day not skipped, and
    empty or `planner.replannable` (reads only)."""
    today = clock.now_ist().date()
    out: list[SlotKey] = []
    for day, slot in rules.week_slots(target_week(today)):
        if day <= today or _day_skipped(conn, day):
            continue
        if not _has_current_rows(conn, day, slot) or planner.replannable(conn, day, slot):
            out.append((day, slot))
    return out


# --- what the plan read ---------------------------------------------------------------------


def _fingerprint(conn: sqlite3.Connection, key: SlotKey) -> int:
    (total,) = conn.execute(
        "SELECT coalesce(sum(row_version), 0) FROM meals"
        " WHERE household_id = 1 AND date = ? AND slot = ? AND status != ?",
        (key[0].isoformat(), key[1], planner.REPLACED),
    ).fetchone()
    return int(total)


_STATE_QUERIES = (
    "SELECT id, name_en, slots, main_items, side, repeat_gap_days, active, needs_side,"
    " side_kind FROM dishes ORDER BY id",
    "SELECT item, shelf_days, perishable, always_stocked FROM items ORDER BY item",
    "SELECT id, item, bought_on, expires_on, status FROM pantry_items ORDER BY id",
    "SELECT id, type, payload, effective_from, expires_on FROM notes ORDER BY id",
    "SELECT item, qty, unit FROM usual_haul ORDER BY rowid",
    "SELECT id, source, state, deleted, purchased_on FROM purchases ORDER BY id",
)


def _input_state(conn: sqlite3.Connection, monday: date, start: date) -> tuple[Any, ...]:
    """Everything a week plan reads, compared before the model call and inside the write:
    meals and swaps from 4 weeks before `start` (history, swaps) to the planned Sunday."""
    week = (monday.isoformat(), (monday + timedelta(days=6)).isoformat())
    span = (
        (start - timedelta(weeks=planner.SWAP_WEEKS)).isoformat(),
        (monday + timedelta(days=6)).isoformat(),
    )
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
            week,
        )
    )
    swaps = conn.execute(
        "SELECT COUNT(*) FROM events WHERE type = 'meal_swapped'"
        " AND json_extract(payload, '$.date') >= ? AND json_extract(payload, '$.date') <= ?",
        span,
    ).fetchone()
    tables = tuple(tuple(conn.execute(sql)) for sql in _STATE_QUERIES)
    return meals, days, tuple(swaps), tables


# --- planning ---------------------------------------------------------------------------------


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


def _plan(
    conn: sqlite3.Connection,
    slots: Sequence[SlotKey],
    *,
    monday: date,
    start: date,
    call: planner.ModelCall | None,
) -> tuple[planner.PlanResult, str]:
    """Plan `slots` around the rest of the stored week; returns the result and `shop_bill`."""
    bill = rules.shop_bill(conn, monday - timedelta(days=1))
    ctx = rules.load_context(conn, start, assume_haul=False)
    if bill != "bill":
        haul = rules.usual_haul_pantry(conn, monday - timedelta(days=1))
        ctx = replace(ctx, pantry=ctx.pantry + haul)
    wanted = set(slots)
    locked = [
        m
        for m in planner.week_meals(conn, monday)
        if m.date >= start and (m.date, m.slot) not in wanted
    ]
    swaps = planner.load_swaps(conn, start - timedelta(weeks=planner.SWAP_WEEKS))
    result = planner.plan_slots(ctx, list(slots), locked=locked, call=call, swaps=swaps)
    return result, bill


def _outcome(result: planner.PlanResult, bill: str) -> str:
    if not any(s.chosen for s in result.slots) and not result.unfilled:
        return "ok"
    codes = set(result.fallback)
    if bill == "none":
        codes.add("no_bill")
    elif bill == "invalid":
        codes.add("invalid_bill")
    return "fallback:" + ",".join(sorted(codes)) if codes else "ok"


def _only(result: planner.PlanResult, keep: set[SlotKey]) -> planner.PlanResult:
    """`result` cut down to the slots in `keep`, its fallback codes recomputed for them."""
    slots = [s for s in result.slots if (s.date, s.slot) in keep]
    unfilled = [k for k in result.unfilled if k in keep]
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
        meals=[m for m in result.meals if (m.date, m.slot) in keep],
        slots=slots,
        unfilled=unfilled,
        fallback=tuple(sorted(codes)),
    )


def run(db_path: Path, *, llm: app_llm.LLM | None = None, job: str = JOB_NAME) -> Outcome:
    """One week plan at `clock.now()` (tech-design 6.8). Holds no job lock of its own."""
    if job not in JOBS_STORED:
        raise ValueError(f"unknown week plan job {job!r}")
    today = clock.now_ist().date()
    monday = target_week(today)
    start = today + timedelta(days=1)

    run_id = llm.start_run(RUN_KIND) if llm is not None else None
    outcome = "ok"
    planned: tuple[SlotKey, ...] = ()
    stale: list[SlotKey] = []
    version: int | None = None
    bill = "none"
    llm_run = run_id is not None
    try:
        conn = db.connect(db_path)
        try:
            # 1. Read, with no transaction held.
            slots = open_slots(conn)
            seen = {key: _fingerprint(conn, key) for key in slots}
            state_before = _input_state(conn, monday, start)
            result: planner.PlanResult | None = None
            if slots:
                # 2. Plan (the model call, if any, happens here).
                call = _model_call(llm, run_id) if llm is not None and run_id is not None else None
                result, bill = _plan(conn, slots, monday=monday, start=start, call=call)
            else:
                bill = rules.shop_bill(conn, monday - timedelta(days=1))
            if conn.in_transaction:  # pragma: no cover - planning reads only
                conn.execute("ROLLBACK")

            # 3. Write.
            conn.execute("BEGIN IMMEDIATE")
            try:
                if run_id is None:  # no model: the run's row is written here (as P4)
                    cursor = conn.execute(
                        "INSERT INTO runs (kind, started_at, cap_usd) VALUES (?, ?, 0)",
                        (RUN_KIND, clock.now().isoformat(timespec="seconds")),
                    )
                    run_id = cursor.lastrowid
                    llm_run = False
                else:
                    llm_run = True
                if result is not None:
                    still = set(open_slots(conn))
                    keep: set[SlotKey] = set()
                    for key in slots:
                        if key not in still or _fingerprint(conn, key) != seen[key]:
                            stale.append(key)
                        else:
                            keep.add(key)
                    if keep and _input_state(conn, monday, start) != state_before:
                        # Something the plan read changed during the model call: re-make the
                        # kept slots by code fill on the database as it is now (16.5).
                        result, bill = _plan(
                            conn,
                            [k for k in slots if k in keep],
                            monday=monday,
                            start=start,
                            call=None,
                        )
                    if keep:
                        result = _only(result, keep)
                        assumed = bill != "bill"  # the haul was added to the context
                        version = planner.store_week(
                            conn,
                            result,
                            job=job,
                            run_id=run_id,
                            inputs={
                                "monday": monday.isoformat(),
                                "usual_haul": (
                                    (monday - timedelta(days=1)).isoformat() if assumed else None
                                ),
                            },
                        )
                        planned = tuple((s.date, s.slot) for s in result.slots if s.chosen)
                        outcome = _outcome(result, bill)
                conn.execute(
                    "UPDATE runs SET ended_at = ?, outcome = ? WHERE id = ?",
                    (clock.now().isoformat(timespec="seconds"), outcome, run_id),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                if not llm_run:
                    run_id = None  # its row was rolled back with the rest
                raise
        finally:
            conn.close()
    except BaseException:
        if llm is not None and run_id is not None:
            llm.end_run(run_id, "error")
        raise
    return Outcome(
        monday=monday,
        planned=planned,
        stale=tuple(k for k in rules.week_slots(monday) if k in stale),
        plan_version=version,
        run_id=run_id,
        outcome=outcome,
        bill=bill,
    )


def _llm_from_env(db_path: Path) -> app_llm.LLM | None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    return app_llm.LLM(db_path, app_llm.make_client())


def plan(db_path: Path) -> None:
    """Job `week_plan`: code only unless `ANTHROPIC_API_KEY` is set (as P4's `check`)."""
    run(db_path, llm=_llm_from_env(db_path))


def plan_now(db_path: Path, *, llm: app_llm.LLM | None = None) -> Outcome:
    """B9's plan_now after its Confirm: the week plan under the `week_plan` job lock.

    Raises `jobs.JobBusy` at once, writing nothing, while a week plan is running.
    """
    with jobs.hold(JOB_NAME):
        try:
            outcome = run(db_path, llm=llm, job=PLAN_NOW)
        except Exception as exc:
            jobs.record_result(JOB_NAME, db_path, exc)  # A1's job_failed:week_plan, as jobs.run
            raise
        jobs.record_result(JOB_NAME, db_path, None)
        return outcome


# setdefault: importing the module (jobs.load_all in replay) never replaces a job already
# registered under the name, such as a test's stand-in.
jobs.JOBS.setdefault(JOB_NAME, plan)

"""Dry-run kit (D1 to D7, issues #46 to #52; tech-design 6.11; runbook specs/dry-runs.md).

    python -m app.dryrun status
    python -m app.dryrun clock set <ISO time with offset> | clock step <N>m|<N>h|<N>d | clock show
    python -m app.dryrun seed <file>...
    python -m app.dryrun job <name> [--force model_error]
    python -m app.dryrun clips
    python -m app.dryrun preload-spend <usd>
    python -m app.dryrun fingerprint
    python -m app.dryrun restore-check [--key K]
    python -m app.dryrun check D1|...|D7 --since <ISO time with offset>

Off unless LADLE_DRY_RUN=1: every command but `status` and `check` then exits 2 and writes
nothing. Works on LADLE_DB_PATH. The fake clock is `app.clock`'s dry-run offset, kept in
`dryrun.json` next to the database; it ticks with real time and only moves forward.

Exit codes: 0 done (for `check`, every automatic line passed); 1 failed (for `check`, a line
failed); 2 usage, or the switch is off. Output is counts, codes, dates and IDs only, never
dish names, bill or message text, or Telegram IDs (prd 8.6).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from app import clock

SECRET_NAMES = ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "BOT_USERS", "KITCHEN_SECRET")
FORCES = ("model_error",)
# A closed local port: a model call made through it fails to connect, and nothing leaves the
# machine (6.11 `--force model_error`).
CLOSED_PORT_URL = "http://127.0.0.1:9"
PRELOAD = "dryrun_preload"
RUNS = ("D1", "D2", "D3", "D4", "D5", "D6", "D7")
_STEP = re.compile(r"^([1-9][0-9]{0,5})([mhd])$")
_STEP_UNITS = {"m": timedelta(minutes=1), "h": timedelta(hours=1), "d": timedelta(days=1)}


class UsageError(Exception):
    """Bad arguments, or the switch is off: exit 2, nothing written."""


class Failed(Exception):
    """The command ran and failed: exit 1."""


def _out(line: str) -> None:
    print(line, flush=True)


def _switch_on() -> bool:
    return os.environ.get(clock.DRY_RUN_ENV) == "1"


def _require_switch() -> None:
    if not _switch_on():
        raise UsageError("LADLE_DRY_RUN is not 1: the dry-run kit is off; nothing done")


def _db_path() -> Path:
    raw = os.environ.get("LADLE_DB_PATH", "").strip()
    if not raw:
        raise UsageError("LADLE_DB_PATH is not set")
    return Path(raw)


def _connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        if not path.is_file():
            raise Failed("no database at LADLE_DB_PATH")
        return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    return sqlite3.connect(path)


def _stamp(at: datetime) -> str:
    """F3's stored time format: UTC, milliseconds, +00:00 (compares as text)."""
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _parse_time(value: str, what: str) -> datetime:
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        raise UsageError(f"{what}: not an ISO 8601 time") from None
    if at.tzinfo is None or at.utcoffset() is None:
        raise UsageError(f"{what}: needs a UTC offset, such as 2026-12-14T14:59:00+05:30")
    return at.astimezone(UTC)


def _ist(at: datetime) -> str:
    return at.astimezone(clock.IST).strftime("%Y-%m-%d %H:%M:%S IST (%a)")


# --------------------------------------------------------------------------- clock


def _state_path() -> Path:
    path = clock.dry_run_state_path()
    if path is None:  # the switch was checked; LADLE_DB_PATH must be missing
        raise UsageError("LADLE_DB_PATH is not set")
    return path


def _write_offset(seconds: float) -> None:
    path = _state_path()
    tmp = path.with_name(path.name + ".tmp")
    # Full precision: rounding down would put the clock a moment before the time asked for.
    tmp.write_text(json.dumps({"offset_s": seconds}), encoding="utf-8")
    os.replace(tmp, path)


def _set_fake(target: datetime) -> datetime:
    real = clock.real_now()
    current = real + clock.dry_run_offset()
    if target < current - timedelta(seconds=1):
        raise Failed(
            f"refused: {_ist(target)} is before the current fake time {_ist(current)}; "
            "the clock only moves forward (start again from a fresh database)"
        )
    offset = (target - real).total_seconds()
    if offset < 0:
        raise Failed("refused: the fake time can't be before the real time")
    _write_offset(offset)
    return target


def cmd_clock(args: argparse.Namespace) -> int:
    _require_switch()
    if args.action == "show":
        _state_path()
        offset = clock.dry_run_offset().total_seconds()
        _out(f"fake time {_ist(clock.now())}; offset {offset:.0f} s")
        return 0
    if args.action == "set":
        if args.value is None:
            raise UsageError("clock set needs a time")
        target = _parse_time(args.value, "clock set")
        now = _set_fake(target)
    else:
        if args.value is None:
            raise UsageError("clock step needs an amount such as 30m, 2h or 1d")
        match = _STEP.match(args.value)
        if match is None:
            raise UsageError("clock step: use <N>m, <N>h or <N>d with N above 0")
        delta = int(match.group(1)) * _STEP_UNITS[match.group(2)]
        now = _set_fake(clock.now() + delta)
    _out(f"fake time {_ist(now)}")
    return 0


# --------------------------------------------------------------------------- status


def cmd_status(args: argparse.Namespace) -> int:
    on = _switch_on()
    _out(f"dry run: {'on' if on else 'off'}")
    real = clock.real_now()
    _out(f"real time {_ist(real)}")
    if on:
        offset = clock.dry_run_offset()
        _out(f"fake time {_ist(real + offset)}; offset {offset.total_seconds():.0f} s")
    for name in SECRET_NAMES:
        _out(f"{name}: {'set' if os.environ.get(name, '').strip() else 'not set'}")
    spent = sitting_spend()
    if spent is not None:
        _out(f"model spend {spent:.4f} USD (this database, preload left out)")
    month = fake_month_spend()
    if month is not None:
        _out(f"month spend {month:.4f} USD (fake month, preload included)")
    return 0


def _fake_month_bounds() -> tuple[datetime, datetime]:
    """The IST calendar month holding the fake time: what `llm.py` counts against its
    month cap, and where `preload-spend` dates its row."""
    start = clock.now_ist().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    return start, end


def _read_sum(sql: str, params: tuple[object, ...]) -> float | None:
    raw = os.environ.get("LADLE_DB_PATH", "").strip()
    if not raw or not Path(raw).is_file():
        return None
    try:
        with contextlib.closing(_connect(Path(raw), readonly=True)) as conn:
            row = conn.execute(sql, params).fetchone()
    except sqlite3.Error:
        return None
    return float(row[0])


def fake_month_spend() -> float | None:
    """Every `llm_calls` cost in the fake month, preload included: the month total the
    cap sees, read before `preload-spend` (D4 step 4). None without a database."""
    start, end = _fake_month_bounds()
    return _read_sum(
        "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE created_at >= ? AND created_at < ?",
        (_stamp(start), _stamp(end)),
    )


def sitting_spend() -> float | None:
    """Model spend logged in this database: every `llm_calls` cost except the
    `preload-spend` rows. The dry-run cap (decisions.md 12 Dec) is per sitting, so a
    database thrown away mid-sitting must have its figure noted and added (runbook).
    A call refused by a cap costs 0; one that failed after it was sent is logged at its
    worst-case estimate (F3), so it counts. None without a database."""
    return _read_sum(
        "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE purpose != ?", (PRELOAD,)
    )


# --------------------------------------------------------------------------- seed, job, clips


def cmd_seed(args: argparse.Namespace) -> int:
    _require_switch()
    from app import db, seed

    paths = [Path(p) for p in args.files]
    missing = [p for p in paths if not p.is_file()]
    if missing:
        raise UsageError(f"{len(missing)} seed files not found")
    path = _db_path()
    db.migrate(path)
    parsed = seed.import_files(path, paths)
    if parsed.errors:  # count only: problem lines name dishes
        raise Failed(f"{len(parsed.errors)} errors in seed files; nothing imported")
    _out(f"seed: imported {len(paths)} files")
    return 0


def cmd_job(args: argparse.Namespace) -> int:
    _require_switch()
    from app import jobs

    jobs.load_all()
    if args.name not in jobs.JOBS:
        raise UsageError(f"unknown job {args.name!r} (known: {', '.join(sorted(jobs.JOBS))})")
    if args.force is not None and args.force not in FORCES:
        raise UsageError(f"--force takes only {', '.join(FORCES)}")
    if args.force == "model_error":
        os.environ["ANTHROPIC_BASE_URL"] = CLOSED_PORT_URL
        if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
            # The jobs plan by code alone without a key; a placeholder makes them try the
            # model, which then fails at the closed port. Never a real key, never sent out.
            os.environ["ANTHROPIC_API_KEY"] = "dry-run-forced-model-error"
    path = _db_path()
    _out(f"job {args.name} at {_ist(clock.now())}")
    try:
        jobs.run(args.name, path)
    except jobs.JobBusy:
        raise Failed(f"job {args.name} is already running") from None
    except Exception as exc:  # the message may hold household data: type only
        raise Failed(f"job {args.name} failed: {type(exc).__name__}") from None
    with contextlib.closing(_connect(path)) as conn:
        row = conn.execute(
            "SELECT id, outcome FROM runs WHERE kind = ? ORDER BY id DESC LIMIT 1", (args.name,)
        ).fetchone()
    if row is not None:
        _out(f"run {row[0]} outcome {row[1]}")
    _out(f"job {args.name} done")
    return 0


def cmd_clips(args: argparse.Namespace) -> int:
    _require_switch()
    from app import db, kitchen, tts

    path = _db_path()
    db.migrate(path)
    media = kitchen.media_dir()
    with contextlib.closing(_connect(path)) as conn:
        ids = [int(r[0]) for r in conn.execute("SELECT id FROM dishes WHERE active = 1")]
        need = [d for d in ids if not tts._has_playable_chosen(conn, media, d)]
        if not need:
            _out("clips: made 0, every active dish has a playable clip")
            return 0
        result = tts.make_clips(
            conn, media, tts.PROVIDERS["silent"](), ["dry"], dish_ids=need, max_new=len(need)
        )
        # A clip only plays once chosen (8.3): choose the new silent one where none is.
        for dish in need:
            if tts._has_playable_chosen(conn, media, dish):
                continue
            row = conn.execute(
                "SELECT id FROM audio_clips WHERE dish_id = ? AND provider = 'silent'"
                " ORDER BY id LIMIT 1",
                (dish,),
            ).fetchone()
            if row is not None:
                tts.choose_clip(conn, int(row[0]))
    _out(f"clips: made {result.made}, failed {result.failed}")
    return 0 if result.failed == 0 else 1


# --------------------------------------------------------------------------- spend


def cmd_preload(args: argparse.Namespace) -> int:
    _require_switch()
    from app import db, llm

    try:
        amount = float(args.usd)
    except ValueError:
        raise UsageError("preload-spend: not a number") from None
    if not math.isfinite(amount) or amount <= 0:
        raise UsageError("preload-spend: needs an amount above 0")
    if amount > llm.MONTH_CAP_USD:
        raise UsageError(f"preload-spend: above the month cap (${llm.MONTH_CAP_USD:g})")
    path = _db_path()
    db.migrate(path)
    month_start, _ = _fake_month_bounds()
    at = _stamp(month_start)
    with contextlib.closing(_connect(path)) as conn, conn:
        run_id = conn.execute(
            "INSERT INTO runs (kind, started_at, ended_at, cap_usd, spent_usd, outcome)"
            " VALUES ('test', ?, ?, ?, ?, ?)",
            (at, at, amount, amount, PRELOAD),
        ).lastrowid
        conn.execute(
            "INSERT INTO llm_calls (run_id, purpose, model, prompt_name, prompt_sha256,"
            " cost_usd, est_cost_usd, ok, error, created_at)"
            " VALUES (?, ?, 'none', 'none', 'none', ?, ?, 1, NULL, ?)",
            (run_id, PRELOAD, amount, amount, at),
        )
    _out(f"preload-spend: ${amount:.4f} dated {month_start.date().isoformat()} (run {run_id})")
    return 0


# --------------------------------------------------------------------------- fingerprint


def fingerprint(conn: sqlite3.Connection, today: date) -> tuple[str, int]:
    """SHA-256 over current meals from yesterday on (6.11), and how many rows it covers."""
    rows = conn.execute(
        "SELECT date, slot, position, dish_id, status FROM meals"
        " WHERE date >= ? AND status != 'replaced' ORDER BY date, slot, position",
        ((today - timedelta(days=1)).isoformat(),),
    ).fetchall()
    digest = hashlib.sha256()
    for row in rows:
        digest.update(("|".join(str(v) for v in row) + "\n").encode())
    return digest.hexdigest(), len(rows)


def cmd_fingerprint(args: argparse.Namespace) -> int:
    _require_switch()
    with contextlib.closing(_connect(_db_path(), readonly=True)) as conn:
        digest, count = fingerprint(conn, clock.now_ist().date())
    _out(f"fingerprint {digest} meals {count}")
    return 0


def restore_check(key: str | None) -> tuple[bool, list[str]]:
    from app import backup, db

    lines: list[str] = []
    today = clock.now_ist().date()
    with contextlib.closing(_connect(_db_path(), readonly=True)) as conn:
        live, live_count = fingerprint(conn, today)
    lines.append(f"live     {live} meals {live_count}")
    try:
        store = backup.store_from_env()
    except backup.BackupConfigError as exc:
        raise Failed(f"no backup store: {exc}") from None
    work = Path(tempfile.mkdtemp(prefix="ladle-restore-check-"))
    try:
        target = work / "ladle.db"
        try:
            used = backup.restore(store, target, key)
        except Exception as exc:  # noqa: BLE001 (type only)
            raise Failed(f"restore failed: {type(exc).__name__}") from None
        db.migrate(target)
        with contextlib.closing(_connect(target, readonly=True)) as conn:
            restored, count = fingerprint(conn, today)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    lines.append(f"restored {restored} meals {count} (backup {used})")
    return restored == live, lines


def cmd_restore_check(args: argparse.Namespace) -> int:
    _require_switch()
    same, lines = restore_check(args.key)
    for line in lines:
        _out(line)
    _out("restore-check: " + ("same week plan" if same else "DIFFERENT week plan"))
    return 0 if same else 1


# --------------------------------------------------------------------------- checks


@dataclass
class Report:
    lines: list[tuple[bool, str]] = field(default_factory=list)

    def add(self, ok: bool, text: str) -> None:
        self.lines.append((ok, text))

    @property
    def ok(self) -> bool:
        return bool(self.lines) and all(ok for ok, _ in self.lines)


@dataclass(frozen=True)
class Ev:
    type: str
    payload: dict[str, Any]
    device_role: str
    at: datetime


def _events(conn: sqlite3.Connection, since: datetime, types: Sequence[str]) -> list[Ev]:
    marks = ",".join("?" for _ in types)
    out = []
    for etype, payload, role, server_ts in conn.execute(
        f"SELECT type, payload, device_role, server_ts FROM events WHERE type IN ({marks})"  # noqa: S608
        " ORDER BY server_ts, rowid",
        tuple(types),
    ):
        at = _parse_ts(server_ts)
        if at is None or at < since:
            continue
        out.append(Ev(str(etype), json.loads(payload), str(role), at))
    return out


@dataclass(frozen=True)
class Run:
    id: int
    kind: str
    started: datetime
    ended: datetime | None
    spent: float
    outcome: str | None

    @property
    def codes(self) -> list[str]:
        if self.outcome and self.outcome.startswith("fallback:"):
            return [c for c in self.outcome.removeprefix("fallback:").split(",") if c]
        return []


def _runs(
    conn: sqlite3.Connection, since: datetime, kinds: Sequence[str] | None = None
) -> list[Run]:
    out = []
    for rid, kind, started, ended, spent, outcome in conn.execute(
        "SELECT id, kind, started_at, ended_at, spent_usd, outcome FROM runs ORDER BY id"
    ):
        at = _parse_ts(started)
        if at is None or at < since or (kinds is not None and kind not in kinds):
            continue
        out.append(Run(int(rid), str(kind), at, _parse_ts(ended), float(spent), outcome))
    return out


def _users() -> list[Any]:
    raw = os.environ.get("BOT_USERS", "").strip()
    if not raw:
        return []
    from app.bot import poller

    try:
        return list(poller.load_users(raw).values())
    except ValueError:
        return []


def _pushes(evs: Sequence[Ev], kind: str) -> list[Ev]:
    return [e for e in evs if e.type == "bot_push" and e.payload.get("kind") == kind]


def check_d1(conn: sqlite3.Connection, since: datetime, r: Report) -> None:
    evs = _events(conn, since, ("meal_shown", "heartbeat", "audio_play", "client_error"))
    kitchen = [e for e in evs if e.device_role == "kitchen" or e.type == "client_error"]
    shown = [e for e in kitchen if e.type == "meal_shown"]
    by_date: dict[str, set[str]] = {}
    for e in shown:
        by_date.setdefault(str(e.payload.get("date")), set()).add(str(e.payload.get("slot")))
    both = sorted(d for d, slots in by_date.items() if {"lunch", "dinner"} <= slots)
    r.add(bool(both), f"lunch and dinner shown on one cook date: {len(both)} dates")
    cached = sum(1 for e in shown if e.payload.get("from_cache") is True)
    r.add(cached >= 1, f"meal_shown from the cache: {cached}")
    offline = sum(1 for e in kitchen if e.type == "heartbeat" and e.payload.get("online") is False)
    r.add(offline >= 1, f"heartbeats offline: {offline}")
    plays = sum(1 for e in kitchen if e.type == "audio_play")
    r.add(plays >= 1, f"audio plays: {plays}")
    errors = sum(1 for e in evs if e.type == "client_error")
    r.add(errors == 0, f"client errors: {errors}")


CHANGE_TYPES = ("meal_swapped", "meal_status_set", "note_added", "note_cancelled")
# The proposal actions that write each change event (8.4, 8.6, 8.8, 8.9).
CHANGE_ACTIONS: dict[str, frozenset[str]] = {
    "meal_swapped": frozenset({"swap_meal"}),
    "meal_status_set": frozenset({"skip_meal", "unskip_meal", "set_meal_status"}),
    "note_added": frozenset({"add_note"}),
    "note_cancelled": frozenset({"cancel_note"}),
}


def _proposals(conn: sqlite3.Connection, since: datetime) -> list[dict[str, Any]]:
    out = []
    for pid, role, action, touched, version, outcome, decided in conn.execute(
        "SELECT id, role, action, touched_row, row_version, outcome, decided_at FROM proposals"
    ):
        at = _parse_ts(decided)
        if at is None or at < since:
            continue
        out.append(
            {
                "id": pid,
                "role": role,
                "action": action,
                "touched": touched,
                "version": version,
                "outcome": outcome,
                "at": at,
            }
        )
    return out


def check_d2(conn: sqlite3.Connection, since: datetime, r: Report) -> None:
    evs = _events(conn, since, (*CHANGE_TYPES, "bot_push"))
    changes = [
        e
        for e in evs
        if e.type in CHANGE_TYPES and (e.type != "meal_status_set" or e.payload.get("via") == "bot")
    ]
    props = _proposals(conn, since)
    confirmed = [p for p in props if p["outcome"] == "confirmed"]
    unmatched = 0
    for etype, actions in CHANGE_ACTIONS.items():
        n_changes = sum(1 for e in changes if e.type == etype)
        n_confirmed = sum(1 for p in confirmed if p["action"] in actions)
        unmatched += max(0, n_changes - n_confirmed)
    r.add(
        unmatched == 0,
        f"changes {len(changes)}, confirmed proposals {len(confirmed)}, changes with no"
        f" confirmed proposal of their kind {unmatched} (no change without Confirm)",
    )
    stale = sum(1 for p in props if p["outcome"] == "stale")
    r.add(stale >= 1, f"stale proposals (second Confirm of the same meal): {stale}")
    seen: dict[tuple[Any, Any], int] = {}
    for p in confirmed:
        if p["action"] == "swap_meal" and p["touched"] is not None:
            key = (p["touched"], p["version"])
            seen[key] = seen.get(key, 0) + 1
    doubles = sum(1 for n in seen.values() if n > 1)
    r.add(doubles == 0, f"slots with two confirmed swaps of one row_version: {doubles}")
    users = _users()
    others = max(len(users) - 1, 0) if users else 1
    mirrors = sum(1 for e in _pushes(evs, "mirror") if e.payload.get("delivered") is True)
    expected = len(confirmed) * others
    r.add(
        mirrors >= expected and bool(confirmed),
        f"delivered mirror lines {mirrors}, expected {expected}",
    )


def _sunday_on_or_after(day: date) -> date:
    return day + timedelta(days=(6 - day.weekday()) % 7)


def d3_breaks(
    violations: Sequence[Any],
    relaxed: set[tuple[str, str]],
    dropped_rule_4: set[date],
    owed: dict[str, date],
) -> list[Any]:
    """D3's hard-rule breaks: violations outside the relaxed slots. A rule-4 break names an
    item, not a slot, so it is excused when the plan logged `drop_rule_4` on a slot on or
    before that item's expiry (prd 5.3 step 5: more perishables than slots)."""
    out = []
    for v in violations:
        if v.rule == 4 and v.item is not None:
            expiry = owed.get(v.item)
            if expiry is not None and any(d <= expiry for d in dropped_rule_4):
                continue
            out.append(v)
        elif v.date is None or v.slot is None or (v.date.isoformat(), str(v.slot)) not in relaxed:
            out.append(v)
    return out


def check_d3(conn: sqlite3.Connection, since: datetime, r: Report) -> None:
    from app import planner, rules

    evs = _events(conn, since, ("bill_uploaded", "intake_extracted", "plan_generated"))
    uploaded = [int(e.payload["purchase_id"]) for e in evs if e.type == "bill_uploaded"]
    photo = []
    for pid in uploaded:
        row = conn.execute(
            "SELECT state, deleted FROM purchases WHERE id = ? AND source = 'photo'", (pid,)
        ).fetchone()
        if row is not None and not row[1]:
            photo.append((pid, str(row[0])))
    applied = [pid for pid, state in photo if state == "applied"]
    extracted = {
        int(e.payload["purchase_id"]): e.payload for e in evs if e.type == "intake_extracted"
    }
    good = [p for p in applied if extracted.get(p, {}).get("total_ok") is True]
    lines = [int(extracted[p].get("lines", 0)) for p in good]
    r.add(
        bool(good),
        f"bot-photo bills {len(photo)}, applied with total_ok {len(good)}, lines {lines}",
    )
    sunday = _sunday_on_or_after(since.astimezone(clock.IST).date())
    nine = datetime(sunday.year, sunday.month, sunday.day, 21, tzinfo=clock.IST)
    week_runs = [
        run
        for run in _runs(conn, since, ("week_plan",))
        if run.ended is not None
        and (run.outcome == "ok" or (run.outcome or "").startswith("fallback:"))
    ]
    on_time = [run for run in week_runs if run.started >= nine]
    stored = [
        run
        for run in on_time
        if conn.execute(
            "SELECT 1 FROM plans WHERE json_extract(inputs, '$.run_id') = ?", (run.id,)
        ).fetchone()
    ]
    early = [run for run in week_runs if run.started < nine]
    r.add(
        bool(stored) and not early,
        f"week_plan runs from {sunday.isoformat()} 21:00 IST with a plan: {len(stored)};"
        f" before it: {len(early)}",
    )
    monday = sunday + timedelta(days=1)
    relaxed: set[tuple[str, str]] = set()
    dropped_rule_4: set[date] = set()
    for e in evs:
        if e.type != "plan_generated":
            continue
        for slot in e.payload.get("slots", []):
            if slot.get("relaxations"):
                relaxed.add((str(slot.get("date")), str(slot.get("slot"))))
            if "drop_rule_4" in (slot.get("relaxations") or []):
                dropped_rule_4.add(date.fromisoformat(str(slot.get("date"))))
    ctx = rules.load_context(conn, monday)
    meals = planner.week_meals(conn, monday)
    seen = {(m.date, m.slot, m.position) for m in ctx.history}
    fresh = [m for m in meals if (m.date, m.slot, m.position) not in seen]
    owed = (
        rules.owed_perishables(ctx, min(m.date for m in fresh), max(m.date for m in fresh))
        if fresh
        else {}
    )
    broken = d3_breaks(rules.check(fresh, ctx), relaxed, dropped_rule_4, owed)
    codes = sorted({f"rule {v.rule} {v.code}" for v in broken})
    r.add(not broken, f"hard-rule breaks outside relaxed slots: {len(broken)} {codes}")
    lunch = conn.execute(
        "SELECT COUNT(*) FROM meals WHERE date = ? AND slot = 'lunch'"
        " AND status NOT IN ('skipped', 'replaced')",
        (monday.isoformat(),),
    ).fetchone()[0]
    r.add(lunch >= 1, f"Monday {monday.isoformat()} lunch dishes: {lunch}")


def check_d4(conn: sqlite3.Connection, since: datetime, r: Report) -> None:
    from app.bot import notify

    runs = [
        run
        for run in _runs(conn, since, notify.FALLBACK_KINDS)
        if run.codes and run.ended is not None
    ]
    for code in ("no_bill", "model_error", "cap"):
        n = sum(1 for run in runs if code in run.codes)
        r.add(n >= 1, f"runs with {code}: {n}")
    relaxed = sum(
        1 for run in runs if any(c not in notify.RUN_CODES and c != "unfilled" for c in run.codes)
    )
    r.add(relaxed >= 1, f"runs with a relaxed rule or code fill: {relaxed}")
    evs = _events(conn, since, ("bot_push",))
    pushes: dict[int, list[Ev]] = {}
    for e in _pushes(evs, "fallback"):
        if e.payload.get("job_run_id") is not None:
            pushes.setdefault(int(e.payload["job_run_id"]), []).append(e)
    users = _users()
    roles = {u.role for u in users} if users else {"k", "w"}
    missing = one_sided = quiet_breaks = repeats = 0
    for run in runs:
        row = conn.execute(
            "SELECT sent_at FROM fallback_notices WHERE run_id = ?", (run.id,)
        ).fetchone()
        if row is None:
            missing += 1
            continue
        sent = _parse_ts(row[0])
        if sent is None:
            continue
        got = {
            str(e.payload.get("user_role"))
            for e in pushes.get(run.id, [])
            if e.payload.get("delivered")
        }
        if not roles <= got:
            one_sided += 1
        if run.kind not in notify.QUIET_EXEMPT and notify.in_quiet_hours(sent):
            quiet_breaks += 1
        if run.kind in notify.CONSECUTIVE_KINDS:
            now_causes = set(notify.causes(conn, run.id))
            if now_causes and now_causes <= notify._previous_causes(conn, run.id, run.kind):
                repeats += 1
    r.add(missing == 0, f"fallback runs with no notice row: {missing} of {len(runs)}")
    r.add(one_sided == 0, f"sent notices missing a user: {one_sided}")
    r.add(quiet_breaks == 0, f"notices sent in quiet hours (not week_plan): {quiet_breaks}")
    r.add(repeats == 0, f"repeated causes sent instead of quiet: {repeats}")


def check_d5(conn: sqlite3.Connection, since: datetime, r: Report) -> None:
    from app import cost_line

    runs = [run for run in _runs(conn, datetime.min.replace(tzinfo=UTC)) if run.spent > 0]
    mismatched = 0
    for run in runs:
        (total,) = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE run_id = ?", (run.id,)
        ).fetchone()
        if not math.isclose(float(total), run.spent, abs_tol=1e-6):
            mismatched += 1
    r.add(mismatched == 0, f"runs whose spent_usd is not the sum of their calls: {mismatched}")
    calls = []
    for cid, ok, cost, error, created in conn.execute(
        "SELECT id, ok, cost_usd, error, created_at FROM llm_calls ORDER BY created_at, id"
    ):
        at = _parse_ts(created)
        if at is not None:
            calls.append((int(cid), bool(ok), float(cost), error, at))
    zero = sum(1 for _, ok, cost, _, at in calls if ok and cost <= 0 and at >= since)
    r.add(zero == 0, f"ok calls with no cost: {zero}")
    refusals = [c for c in calls if not c[1] and c[3] == "cap_month" and c[4] >= since]
    r.add(bool(refusals), f"calls refused by the month cap before sending: {len(refusals)}")
    # A smaller call may still fit after a refusal (each call is judged by its own worst
    # case), so the invariant is the month total: ok calls never take it past the cap.
    from app import llm

    months = {c[4].astimezone(clock.IST).strftime("%Y-%m") for c in calls if c[4] >= since}
    over = 0
    for month in sorted(months):
        total = 0.0
        for c in calls:
            if c[1] and c[4].astimezone(clock.IST).strftime("%Y-%m") == month:
                total += c[2]
                if total > llm.MONTH_CAP_USD + 1e-9:
                    over += 1
                    break
    r.add(over == 0, f"months whose ok calls passed the ${llm.MONTH_CAP_USD:g} cap: {over}")
    cut = sum(1 for run in _runs(conn, since, ("week_plan", "daily_check")) if "cap" in run.codes)
    r.add(cut >= 1, f"week_plan or daily_check runs cut to code by the cap: {cut}")
    lines = _runs(conn, since, ("cost_weekly",))
    adds_up = 0
    for run in lines:
        slot = _cost_slot(run.started)
        fig = cost_line.figures(conn, slot)
        start, end = _stamp(slot - timedelta(days=7)), _stamp(slot)
        (direct,) = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls"
            " WHERE created_at >= ? AND created_at < ?",
            (start, end),
        ).fetchone()
        if math.isclose(fig.week_usd, float(direct), abs_tol=1e-6) and math.isclose(
            sum(fig.by_group.values()), fig.week_usd, abs_tol=1e-6
        ):
            adds_up += 1
    r.add(
        bool(lines) and adds_up == len(lines),
        f"weekly cost lines {len(lines)}, adding up {adds_up}",
    )


def _cost_slot(at: datetime) -> datetime:
    """The Sunday 21:30 IST at or before `at` (7.3's slot)."""
    local = at.astimezone(clock.IST)
    day = local.date() - timedelta(days=(local.weekday() + 1) % 7)
    slot = datetime(day.year, day.month, day.day, 21, 30, tzinfo=clock.IST)
    if slot > local:
        slot -= timedelta(days=7)
    return slot.astimezone(UTC)


def check_d6(conn: sqlite3.Connection, since: datetime, r: Report) -> None:
    if not _switch_on():
        # A restore reads the backup store; after go-live that is the prod bucket (a gate).
        r.add(False, "check D6 restores a backup, so it needs LADLE_DRY_RUN=1")
        return
    try:
        same, lines = restore_check(None)
    except Failed as exc:
        r.add(False, str(exc))
        return
    for line in lines:
        r.add(True, line)
    r.add(same, "same week plan after restore" if same else "week plan differs after restore")


def check_d7(conn: sqlite3.Connection, since: datetime, r: Report) -> None:
    evs = _events(conn, since, ("bot_push", "told_cook_answered"))
    asked: dict[str, int] = {}
    for run in _runs(conn, since, ("told_cook_question",)):
        asked[run.started.astimezone(clock.IST).date().isoformat()] = run.id
    users = _users()
    roles = {u.role for u in users if u.told_cook} if users else {"k", "w"}
    reached = 0
    for run_id in asked.values():
        got = {
            str(e.payload.get("user_role"))
            for e in _pushes(evs, "told_cook_question")
            if e.payload.get("job_run_id") == run_id and e.payload.get("delivered") is True
        }
        if roles <= got:
            reached += 1
    r.add(
        bool(asked) and reached == len(asked),
        f"asked dates {len(asked)}, reached everyone {reached}",
    )
    answers: dict[str, list[Ev]] = {}
    for e in evs:
        if e.type == "told_cook_answered":
            answers.setdefault(str(e.payload.get("date")), []).append(e)
    first_ok = changed_ok = kept_ok = 0
    for day, said in answers.items():
        first = said[0]
        if first.payload.get("via") == "button" and first.payload.get("previous_answer") is None:
            first_ok += 1
        later = [
            e
            for e in said[1:]
            if e.payload.get("via") == "typed" and e.payload.get("previous_answer") is not None
        ]
        if later:
            changed_ok += 1
            row = conn.execute("SELECT told_cook FROM days WHERE date = ?", (day,)).fetchone()
            if row is not None and row[0] == said[-1].payload.get("answer"):
                kept_ok += 1
    r.add(first_ok >= 1, f"first answers by button: {first_ok}")
    r.add(changed_ok >= 1, f"answers changed by a typed answer the next day: {changed_ok}")
    r.add(kept_ok >= 1 and kept_ok == changed_ok, f"changes kept in days.told_cook: {kept_ok}")
    unanswered = [d for d in asked if d not in answers]
    counted = 0
    for day in unanswered:
        row = conn.execute(
            "SELECT counted, followed FROM v_followed_days WHERE date = ?", (day,)
        ).fetchone()
        if row is not None and row[0] == 1 and row[1] == 0:
            counted += 1
    r.add(
        bool(unanswered) and counted == len(unanswered),
        f"asked dates with no answer {len(unanswered)}, counted as not followed {counted}",
    )


CHECKS: dict[str, Callable[[sqlite3.Connection, datetime, Report], None]] = {
    "D1": check_d1,
    "D2": check_d2,
    "D3": check_d3,
    "D4": check_d4,
    "D5": check_d5,
    "D6": check_d6,
    "D7": check_d7,
}


def cmd_check(args: argparse.Namespace) -> int:
    run = args.run.upper()
    if run not in CHECKS:
        raise UsageError(f"check: one of {', '.join(RUNS)}")
    since = _parse_time(args.since, "--since")
    report = Report()
    with contextlib.closing(_connect(_db_path(), readonly=True)) as conn:
        CHECKS[run](conn, since, report)
    for ok, text in report.lines:
        _out(f"{'PASS' if ok else 'FAIL'} {run} {text}")
    _out(f"{run}: {'every automatic line passed' if report.ok else 'a line FAILED'}")
    return 0 if report.ok else 1


# --------------------------------------------------------------------------- main


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # exit 2 without echoing values
        self.print_usage(sys.stderr)
        print(f"dryrun: {message}", file=sys.stderr)
        raise SystemExit(2)


def _parser() -> argparse.ArgumentParser:
    p = _Parser(prog="python -m app.dryrun", description=(__doc__ or "").split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True, parser_class=_Parser)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    c = sub.add_parser("clock")
    c.add_argument("action", choices=("set", "step", "show"))
    c.add_argument("value", nargs="?")
    c.set_defaults(fn=cmd_clock)
    s = sub.add_parser("seed")
    s.add_argument("files", nargs="+")
    s.set_defaults(fn=cmd_seed)
    j = sub.add_parser("job")
    j.add_argument("name")
    j.add_argument("--force")
    j.set_defaults(fn=cmd_job)
    sub.add_parser("clips").set_defaults(fn=cmd_clips)
    pre = sub.add_parser("preload-spend")
    pre.add_argument("usd")
    pre.set_defaults(fn=cmd_preload)
    sub.add_parser("fingerprint").set_defaults(fn=cmd_fingerprint)
    rc = sub.add_parser("restore-check")
    rc.add_argument("--key")
    rc.set_defaults(fn=cmd_restore_check)
    ch = sub.add_parser("check")
    ch.add_argument("run")
    ch.add_argument("--since", required=True)
    ch.set_defaults(fn=cmd_check)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return int(args.fn(args))
    except UsageError as exc:
        print(f"dryrun: {exc}", file=sys.stderr)
        return 2
    except Failed as exc:
        _out(f"dryrun: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

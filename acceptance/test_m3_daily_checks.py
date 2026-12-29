"""M3 Daily checks and the weekly Health section (GitHub issue #137): M3.1 to M3.6.

Criteria (the issue's own IDs):
    M3.1  at the first alert check at or after 03:30 IST the daily checks run once and store one
          row per day; nothing is sent; a missing day is a finding; a check that raises stops
          neither the alert job nor the other checks.
    M3.2  each check gives its finding at its threshold and none just inside it.
    M3.3  the Sunday 21:30 message is the cost line plus the Health section: a word per day,
          "needs action" re-checked at send time, bugs, vitals; two lines in a clean week; under
          the length limit; the cost line still goes out when the Health part fails.
    M3.4  four new alerts, to admins only, once raised and once cleared.
    M3.5  alerts that go only to admins don't count toward the push budget.
    M3.6  every finding (and new alert) has a runbook line.

Interface contract: tech-design 11.6 (`app.health`: `CHECKS`, `evaluate`, `after_alerts`,
`Finding`, `text`, `weekly_section`, `read_memory`, `read_disk`, `DATES`;
`app.backup.last_bytes`), 11.2 (alerts), 11.4 (errors), 6.9 (push budget), 7.3 (cost line), 6.10
(`job_slots`), 6.8 (`rules.shop_bill`), 5.1 (`v_kitchen_uptime`).

How it works: `World` fills a migrated temp database with a healthy household up to a chosen
time (first plan Sun 3 Jan 2027 21:00 IST), for which `evaluate` must give no finding at all.
Each case changes one thing and names the exact findings expected, so a spurious finding fails
it too. Rows in append-only tables are changed with their triggers lifted (test only).

Test-author choices where the contract is open (stated so a reviewer can check them):
- `job_slots` times are written in the form the real scheduler writes them (one real tick is
  made to learn it); all other times are ISO 8601 UTC with milliseconds, as F2 and F3 write.
- A code listed with no parameters has empty `params`. `spend_high`'s `usd` may be the spend or
  the projection (not said), so only its being a number is checked, and the amounts tried stay
  clear of the line under either reading of "share of the month gone".
- `health.DATES` may be a mapping or a sequence of pairs or objects with `name` and `date`; the
  day exactly 14 days after an entry is not tested. Other tests empty it.
- `backup.last_bytes` is a module attribute holding the size (an int), None when unknown.
- Exactly-equal times are avoided unless the contract names them (24 hours, 7 days, 42 quarter
  hours, 15 MB, 70 %, 10 minutes, half the size).
- Section lines are compared without blank lines between them.
- A question sent under 3 hours ago is only checked not to make `answers_none`; whether it
  counts in `asked` is not said.
- In the minimal row after two crashes (11.6 "When"), the `check` and `mark` of the `check_failed`
  finding are not said clearly, so they are not checked.

Not checked here: that each finding text really ends with the first thing to do (only a reader
can judge it; the runbook test asks for a line with two parts), and the real `/proc/meminfo` and
disk readings beyond their type.

Changed by M4 on purpose (tech-design 11.7): the two checks `regressions` and `github` in the
order, the `Bugs:` line's third part (no GitHub part here, since these tests aren't on Fly), and
`send_links` on the fake client.

Every Telegram and model call goes to a fake; no network. All data is synthetic.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.util
import inspect
import json
import re
import sqlite3
import sys
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, ClassVar

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
I4 = Path(__file__).resolve().parent / "fixtures" / "i4"
IST = timezone(timedelta(hours=5, minutes=30))
QUARTER = timedelta(minutes=15)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
WEEK = timedelta(days=7)

K_USER, K_CHAT = 6_310_001, 6_310_001
W_USER, W_CHAT = 6_310_002, 6_320_002
USERS_RAW = json.dumps(
    [
        {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True, "told_cook": False},
        {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False, "told_cook": True},
    ]
)

# Stands for household text (dish, store, message). It must never be stored or sent by M3.
MARKER = "m3-marker-quillpod"


def ist(day: int, h: int = 0, mi: int = 0, s: int = 0) -> datetime:
    """A time in January 2027, IST. 3, 10 and 17 are Sundays."""
    return datetime(2027, 1, day, h, mi, s, tzinfo=IST)


START = ist(3, 21)  # the first plan
NOW = ist(14, 3, 31)  # Thursday, just after the daily run is due
SLOT = ist(17, 21, 30)  # the Sunday message
CLEAN_DAYS = "M ok, T ok, W ok, T ok, F ok, S ok, S ok"

# Every code in the 11.6 table, and the new alert kinds (11.2).
CODES = (
    "job_down job_recovered app_down question_down question_recovered sunday_down"
    " sunday_recovered kitchen_never kitchen_silent kitchen_patchy answers_none answers_some"
    " bot_idle bill_none bill_missed model_down model_recovered spend_high bill_stuck"
    " proposal_stuck backup_old backup_small memory_low crashed disk_full media_missing"
    " setting_on machine_size clock_off error_new error_stopped date_due day_missing alert_open"
    " check_failed"
).split()
NEW_ALERTS = ("kitchen_never", "kitchen_failing", "bot_failing", "no_backup")
CHECK_ORDER = (
    "jobs messages kitchen answers use bills model spend stuck backups memory disk media"
    " settings clock errors regressions github dates days alerts"
).split()


def _ms(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


def _parse(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _import(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"M3: cannot import {name} (tech-design 11.6): {exc!r}")


class M3Failure(Exception):
    """A synthetic failure; its text must never be stored or sent."""

    def __init__(self) -> None:
        super().__init__(MARKER)


class AnyNumber:
    def __eq__(self, other: object) -> bool:
        return isinstance(other, int | float) and not isinstance(other, bool)

    def __repr__(self) -> str:
        return "<any number>"


@dataclass
class FakeTelegram:
    sends: list[tuple[int, str]] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)

    async def send_message(self, chat_id: int, text: str) -> None:
        self.sends.append((chat_id, text))

    async def send_links(self, chat_id: int, text: str, links: Any) -> None:
        """M4 (tech-design 8.1): the text with one (label, url) button per row."""
        self.sends.append((chat_id, text))
        self.links += [(label, url) for label, url in links]


# --------------------------------------------------------------------------- the world


class World:
    """A healthy household from START to `now`; tests then break one thing."""

    def __init__(self, tmp_path: Path, mp: pytest.MonkeyPatch, now: datetime = NOW) -> None:
        self.mp, self.now = mp, now
        for name in (
            "TELEGRAM_BOT_TOKEN BOT_USERS ANTHROPIC_API_KEY LADLE_RESTORE LADLE_MEDIA_DIR"
            " LADLE_DRY_RUN LADLE_BACKUP_DIR FLY_APP_NAME FLY_VM_MEMORY_MB FLY_IMAGE_REF"
        ).split():
            mp.delenv(name, raising=False)
        self.db_path = tmp_path / "ladle.db"
        self.media = tmp_path / "media"
        mp.setenv("LADLE_DB_PATH", str(self.db_path))
        self.clock = _import("app.clock")
        self.errors = _import("app.errors")
        self.jobs = _import("app.jobs")
        self.alerts = _import("app.alerts")
        self.backup = _import("app.backup")
        self.health = _import("app.health")
        self.jobs.load_all()
        self.memory: tuple[int, int] | None = (100, 224)
        self.disk: float | None = 40.0
        mp.setattr(self.health, "read_memory", lambda: self.memory)
        mp.setattr(self.health, "read_disk", lambda db_path: self.disk)
        mp.setattr(self.health, "DATES", type(self.health.DATES)())
        mp.setattr(self.backup, "last_bytes", None)
        self._build()

    # Healthy databases by `now`, built once per test process and copied for each test.
    _built: ClassVar[dict[datetime, tuple[sqlite3.Connection, str, str]]] = {}

    def _build(self) -> None:
        if self.now not in self._built:
            _import("app.db").migrate(self.db_path)
            self._learn_slot_format()
            self._seed()
            self.fill(START - 4 * HOUR, self.now)
            keep = sqlite3.connect(":memory:", check_same_thread=False)
            with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
                conn.backup(keep)
            self._built[self.now] = (keep, self.slot_spec, self.claim_spec)
            return
        keep, self.slot_spec, self.claim_spec = self._built[self.now]
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            keep.backup(conn)
        _import("app.db").migrate(self.db_path)  # nothing pending; sets the file up as the app does

    # --- writing

    def many(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executemany(sql, rows)

    def sql(self, sql: str, *args: Any) -> int:
        """One statement, with the append-only triggers lifted; returns the rows changed."""
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            triggers = conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
            ).fetchall()
            for name, _ in triggers:
                conn.execute(f'DROP TRIGGER "{name}"')
            changed = conn.execute(sql, args).rowcount
            for _, text in triggers:
                conn.execute(text)
        return changed

    def run_ddl(self, sql: str) -> None:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(sql)

    def must(self, sql: str, *args: Any) -> None:
        assert self.sql(sql, *args) > 0, f"M3 fixture: nothing changed by {sql}"

    def rows(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute(sql, args)]

    def _learn_slot_format(self) -> None:
        sched = _import("app.scheduler").Scheduler(self.db_path, run_job=lambda *a, **k: None)
        with self.clock.frozen(START):
            sched.tick()
        row = self.rows("SELECT * FROM job_slots WHERE job = 'alerts'")[0]
        self.slot_spec = self._spec(row["slot_at"])
        self.claim_spec = self._spec(row["claimed_at"])
        self.sql("DELETE FROM job_slots")

    @staticmethod
    def _spec(sample: str) -> str:
        for spec in ("seconds", "milliseconds", "microseconds", "minutes"):
            if _parse(sample).astimezone(UTC).isoformat(timespec=spec) == sample:
                return spec
        pytest.fail(f"M3 fixture: unknown job_slots time format {sample!r}")

    def slot_at(self, due: datetime) -> str:
        return due.astimezone(UTC).isoformat(timespec=self.slot_spec)

    def claim_at(self, at: datetime) -> str:
        return at.astimezone(UTC).isoformat(timespec=self.claim_spec)

    def _seed(self) -> None:
        self.sql(
            "INSERT INTO dishes (id, name_en, name_ta, slots, main_items)"
            " VALUES (1, ?, ?, '[\"lunch\",\"dinner\"]', '[]')",
            MARKER,
            MARKER,
        )
        self.sql(
            "INSERT INTO plans (version, created_at, job) VALUES (1, ?, 'week_plan')", _ms(START)
        )
        meals = []
        for n in range(27):
            d = date(2027, 1, 4) + n * DAY
            if d.weekday() != 6:
                meals += [(d.isoformat(), slot) for slot in ("lunch", "dinner")]
        self.many(
            "INSERT INTO meals (date, slot, dish_id, plan_version) VALUES (?, ?, 1, 1)", meals
        )
        self.sql(
            "INSERT INTO boots (started_at, release, after_crash) VALUES (?, 'local', 0)",
            _ms(START - HOUR),
        )

    def fill(self, after: datetime, until: datetime) -> None:
        """Healthy rows for everything that happens in (after, until]."""

        def due(at: datetime) -> bool:
            return after < at <= until

        # A slot that was still running when the last fill stopped has ended well since.
        self.sql("UPDATE job_slots SET ended_at = claimed_at, outcome = 'ok' WHERE outcome IS NULL")
        slots, events, runs, slot_rows = [], [], [], []
        at = START
        while at <= until:
            slots += [(job, at) for job in ("bill_auto_apply", "alerts") if due(at)]
            at += QUARTER
        day = START.date()
        while day <= until.astimezone(IST).date():
            midnight = datetime.combine(day, time(), IST)
            t = lambda h, m=0, s=0, base=midnight: base + timedelta(hours=h, minutes=m, seconds=s)  # noqa: E731
            sunday, iso = day.weekday() == 6, day.isoformat()
            if due(t(3)):
                slots.append(("backup", t(3)))
            if due(t(20)) and day.weekday() < 5:
                slots.append(("daily_check", t(20)))
            if due(t(21)) and sunday:
                slots.append(("week_plan", t(21)))
            if due(t(3, 35)) and iso not in self.day_rows():
                self.health_row(day)
            if due(t(10)):
                self.model_run(t(10))
                self.said(t(10))
            if sunday:
                if due(t(18)):
                    self.bill(t(18), purchased_on=iso)
                if due(t(21, 31)):
                    runs.append(("cost_weekly", t(21, 31)))
            else:
                beats = [t(8, 1) + n * QUARTER for n in range(52)]
                events += [self._beat(b, b) for b in beats if due(b)]
                if due(t(20, 0, 30)):
                    runs.append(("told_cook_question", t(20, 0, 30)))
                if due(t(20, 30)):
                    self.sql(
                        "INSERT INTO days (date, told_cook) VALUES (?, 'yes')"
                        " ON CONFLICT DO UPDATE SET told_cook = 'yes'",
                        iso,
                    )
                    answer = {"date": iso, "answer": "yes", "via": "button"}
                    events.append(self._event("told_cook_answered", t(20, 30), answer))
            day += DAY
        for job, slot in slots:
            ended = slot + timedelta(minutes=1 if job in ("backup", "week_plan") else 0, seconds=9)
            done = ended <= until
            slot_rows.append(
                (
                    job,
                    self.slot_at(slot),
                    self.claim_at(min(slot + timedelta(seconds=2), until)),
                    self.claim_at(ended) if done else None,
                    "ok" if done else None,
                )
            )
        self.many(
            "INSERT INTO job_slots (job, slot_at, claimed_at, ended_at, outcome)"
            " VALUES (?, ?, ?, ?, ?)",
            slot_rows,
        )
        self._store_events(events)
        self.many(
            "INSERT INTO runs (kind, started_at, ended_at, cap_usd, outcome)"
            " VALUES (?, ?, ?, 0, 'sent')",
            [(kind, _ms(at), _ms(at)) for kind, at in runs],
        )

    def _event(
        self,
        etype: str,
        at: datetime,
        payload: dict[str, Any],
        *,
        device_ts: datetime | None = None,
    ) -> tuple[Any, ...]:
        role = {"heartbeat": "kitchen", "bill_uploaded": "household"}.get(etype, "household")
        sent = _ms(device_ts or at)
        return (str(uuid.uuid4()), etype, json.dumps(payload), role, sent, _ms(at))

    def _beat(self, server: datetime, device: datetime) -> tuple[Any, ...]:
        return self._event(
            "heartbeat", server, {"cache_age_s": 60, "online": True}, device_ts=device
        )

    def _store_events(self, rows: list[tuple[Any, ...]]) -> None:
        self.many(
            "INSERT INTO events (event_id, type, payload, device_role, app_version, device_ts,"
            " server_ts) VALUES (?, ?, ?, ?, '0.0.0-test', ?, ?)",
            rows,
        )

    def event(self, etype: str, at: datetime, payload: dict[str, Any]) -> None:
        self._store_events([self._event(etype, at, payload)])

    def beat(self, server: datetime, device: datetime | None = None) -> None:
        self._store_events([self._beat(server, device or server)])

    def said(self, at: datetime) -> None:
        self.sql(
            "INSERT INTO bot_messages (role, text, sent_at, received_at) VALUES ('w', ?, ?, ?)",
            MARKER,
            _ms(at),
            _ms(at),
        )

    def bill(
        self,
        at: datetime,
        *,
        purchased_on: str | None = None,
        state: str = "applied",
        deleted: int = 0,
    ) -> None:
        self.sql(
            "INSERT INTO purchases (source, store, purchased_on, total, state, deleted)"
            " VALUES ('photo', ?, ?, 100, ?, ?)",
            MARKER,
            purchased_on,
            state,
            deleted,
        )
        pid = self.rows("SELECT MAX(id) AS id FROM purchases")[0]["id"]
        self.event("bill_uploaded", at, {"purchase_id": pid, "size_kb": 10})

    def model_run(
        self,
        at: datetime,
        calls: tuple[str, ...] = ("ok",),
        *,
        kind: str = "bot_message",
        cost: float = 0.001,
    ) -> None:
        """One run whose calls ended as listed: `ok` or the call's `error` code."""
        self.sql(
            "INSERT INTO runs (kind, started_at, ended_at, cap_usd, spent_usd, outcome)"
            " VALUES (?, ?, ?, 1, 0, 'ok')",
            kind,
            _ms(at),
            _ms(at + timedelta(seconds=30)),
        )
        run = self.rows("SELECT MAX(id) AS id FROM runs")[0]["id"]
        for n, result in enumerate(calls):
            self.sql(
                "INSERT INTO llm_calls (run_id, purpose, model, prompt_name, prompt_sha256,"
                " cost_usd, est_cost_usd, ok, error, created_at)"
                " VALUES (?, 'bot_intent', 'test', 'test', 'test', ?, 0, ?, ?, ?)",
                run,
                0 if result.startswith("cap_") else cost,
                int(result == "ok"),
                None if result == "ok" else result,
                _ms(at + timedelta(seconds=n + 1)),
            )

    def health_row(self, day: date, verdict: str = "ok", **vitals: Any) -> None:
        values = {
            "memory_free_mb": 100,
            "memory_min_mb": 100,
            "disk_pct": 40.0,
            "crashes_7d": 0,
            "backups_ok_7d": 7,
            "backups_due_7d": 7,
            "backup_bytes": 1_000_000,
        } | vitals
        self.sql(
            "INSERT OR REPLACE INTO health_days (date, verdict, findings, vitals, created_at)"
            " VALUES (?, ?, '[]', ?, ?)",
            day.isoformat(),
            verdict,
            json.dumps(values),
            _ms(datetime.combine(day, time(3, 30, 20), IST)),
        )

    def error(self, area: str, *ats: datetime) -> None:
        for at in ats:
            with self.clock.frozen(at):
                self.errors.capture(M3Failure(), area)
                assert self.errors.flush(self.db_path) == 1

    def open_alert(self, kind: str, at: datetime | None = None) -> None:
        self.sql(
            "INSERT INTO alerts (kind, message, raised_at) VALUES (?, 'Synthetic', ?)",
            kind,
            _ms(at or self.now - 2 * HOUR),
        )

    def slot(self, job: str, due: datetime, outcome: str | None, **cols: Any) -> None:
        """Change a stored slot's outcome (NULL also reopens it)."""
        values = {"outcome": outcome} | ({} if outcome else {"ended_at": None}) | cols
        sets = ", ".join(f"{c} = ?" for c in values)
        self.must(
            f"UPDATE job_slots SET {sets} WHERE job = ? AND slot_at = ?",  # noqa: S608
            *values.values(),
            job,
            self.slot_at(due),
        )

    def unanswer(self, *days: int) -> None:
        for d in days:
            self.must("UPDATE days SET told_cook = NULL WHERE date = ?", f"2027-01-{d:02d}")

    def unask(self, *days: int) -> None:
        for d in days:
            self.must(
                "DELETE FROM runs WHERE kind = 'told_cook_question' AND started_at = ?",
                _ms(ist(d, 20, 0, 30)),
            )

    def no_beats(self, start: datetime, end: datetime) -> None:
        self.must(
            "DELETE FROM events WHERE type = 'heartbeat' AND server_ts >= ? AND server_ts < ?",
            _ms(start),
            _ms(end),
        )

    # --- running

    def findings(self, window: timedelta = DAY, now: datetime | None = None) -> list[Any]:
        at = (now or self.now).astimezone(UTC)
        with self.clock.frozen(at):
            return list(self.health.evaluate(self.db_path, at, at - window))

    def codes(self, window: timedelta = DAY) -> set[str]:
        return {f.code for f in self.findings(window)}

    def alert_job(self, at: datetime) -> None:
        with self.clock.frozen(at):
            self.jobs.run("alerts", self.db_path)

    def open_kinds(self) -> set[str]:
        return {r["kind"] for r in self.rows("SELECT kind FROM alerts WHERE cleared_at IS NULL")}

    def day_rows(self) -> dict[str, dict[str, Any]]:
        return {r["date"]: r for r in self.rows("SELECT * FROM health_days")}

    def day_row(self, day: str = "2027-01-14") -> dict[str, Any]:
        rows = self.day_rows()
        assert day in rows, f"M3.1: no health_days row for {day}; have {sorted(rows)}"
        row = rows[day]
        return row | {"findings": json.loads(row["findings"]), "vitals": json.loads(row["vitals"])}

    def users(self) -> Any:
        return _import("app.bot.poller").load_users(USERS_RAW)

    def send_alerts(self, at: datetime) -> list[tuple[int, str]]:
        client = FakeTelegram()
        with self.clock.frozen(at):
            asyncio.run(self.alerts.send_pending(self.db_path, client, self.users()))
        return client.sends

    def sunday(self, at: datetime | None = None) -> str:
        """The Sunday message, sent once, to the admin."""
        client = FakeTelegram()
        with self.clock.frozen(at or self.now):
            sent = asyncio.run(
                _import("app.cost_line").send_due(self.db_path, client, self.users())
            )
        assert sent == 1 and [c for c, _ in client.sends] == [K_CHAT], (
            f"M3.3: one message, to the admin only; got {client.sends}"
        )
        self.links = client.links  # the draft-issue buttons (M4)
        return client.sends[0][1]

    def cost_text(self, slot: datetime = SLOT) -> str:
        cost_line = _import("app.cost_line")
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            return str(cost_line.render(cost_line.figures(conn, slot)))

    def section(self, at: datetime | None = None) -> list[str]:
        """The Health section's lines in the Sunday message."""
        head, _, rest = self.sunday(at).partition("\n\n")
        assert head == self.cost_text(), f"M3.3: the message starts with the cost line: {head}"
        return [line for line in rest.splitlines() if line.strip()]


@pytest.fixture(autouse=True)
def app_modules_as_before() -> Iterator[None]:
    """Each test loads the app afresh; the modules another test file holds are put back."""

    def loaded() -> dict[str, ModuleType]:
        return {n: m for n, m in sys.modules.items() if n == "app" or n.startswith("app.")}

    before = loaded()
    for name in before:
        del sys.modules[name]
    yield
    for name in loaded():
        del sys.modules[name]
    sys.modules.update(before)


Make = Callable[..., World]


@pytest.fixture
def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Make:
    return lambda now=NOW: World(tmp_path, monkeypatch, now)


def _as_tuple(finding: Any) -> tuple[Any, ...]:
    return finding.check, finding.code, finding.level, finding.mark, dict(finding.params)


# =========================================================================== M3.1 the daily run


def test_M3_1_the_first_alert_check_from_0330_stores_one_row_and_sends_nothing(make: Make) -> None:
    w = make(ist(14, 3, 15))
    events = len(w.rows("SELECT 1 FROM events"))
    w.alert_job(ist(14, 3, 15))
    assert "2027-01-14" not in w.day_rows(), "M3.1: nothing runs before 03:30 IST"

    w.fill(ist(14, 3, 15), ist(14, 3, 30))
    w.alert_job(ist(14, 3, 30))
    row = w.day_row()  # 13 Jan in UTC: the date is the IST one
    assert (row["verdict"], row["findings"]) == ("ok", [])
    assert _parse(row["created_at"]) == ist(14, 3, 30)
    assert row["vitals"] == {
        "memory_free_mb": 100,
        "memory_min_mb": 100,
        "disk_pct": 40.0,
        "crashes_7d": 0,
        "backups_ok_7d": 7,
        "backups_due_7d": 7,
        "backup_bytes": None,
    }

    # Once a day, whatever happens later that day.
    w.disk = 95.0
    w.fill(ist(14, 3, 30), ist(14, 9, 0))
    before = w.day_rows()
    w.alert_job(ist(14, 3, 45))
    w.alert_job(ist(14, 9, 0))
    assert w.day_rows() == before, "M3.1: one run and one row per day"

    assert w.send_alerts(ist(14, 9, 1)) == [], "M3.1: the daily checks send nothing"
    assert w.rows("SELECT * FROM alerts") == []
    types = {r["type"] for r in w.rows("SELECT type FROM events")}
    assert types == {"heartbeat", "told_cook_answered", "bill_uploaded"}, "M3.1: no event"
    assert len(w.rows("SELECT 1 FROM events")) >= events


def test_M3_1_the_app_was_off_at_0330_so_the_next_check_does_the_run(make: Make) -> None:
    w = make(ist(14, 3, 16))
    w.alert_job(ist(14, 7, 45))
    row = w.day_row()
    codes = [f["code"] for f in row["findings"]]
    assert "app_down" in codes, f"M3.1: 03:30 to 07:30 had no alert slot; got {codes}"
    assert row["verdict"] == "glitch"


@pytest.mark.parametrize(
    ("breaks", "verdict"),
    [
        (("kitchen",), "ok"),  # an action finding with no mark: Ladle itself worked
        (("slot",), "glitch"),
        (("slot", "disk"), "fault"),
    ],
)
def test_M3_1_the_row_holds_the_findings_and_the_worst_mark(
    make: Make, breaks: tuple[str, ...], verdict: str
) -> None:
    w = make()
    if "kitchen" in breaks:
        w.no_beats(ist(13), ist(14))
    if "slot" in breaks:
        w.slot("alerts", ist(13, 12), "error:ValueError")
    if "disk" in breaks:
        w.disk = 91.0
    want = [
        dict(zip(("check", "code", "level", "mark", "params"), _as_tuple(f), strict=True))
        for f in w.findings()
    ]
    assert len(want) == len(breaks)
    w.alert_job(NOW)
    row = w.day_row()
    assert row["verdict"] == verdict
    assert row["findings"] == want


def test_M3_1_a_run_that_could_not_be_stored_is_tried_again(make: Make) -> None:
    w = make()
    # A real alert condition, to see that the alerts are committed all the same.
    w.must("DELETE FROM events WHERE type = 'heartbeat'")
    w.run_ddl(
        "CREATE TRIGGER m3_full BEFORE INSERT ON health_days"
        " BEGIN SELECT RAISE(ABORT, 'synthetic'); END"
    )
    w.alert_job(NOW)
    assert "2027-01-14" not in w.day_rows()
    assert w.open_kinds() == {"kitchen_never"}, (
        "M3.1: a daily run that fails doesn't stop or fail the alert job"
    )
    w.run_ddl("DROP TRIGGER m3_full")
    w.fill(NOW, ist(14, 3, 45))
    w.sql("DELETE FROM health_days WHERE date = '2027-01-14'")  # the fill's own row
    w.alert_job(ist(14, 3, 45))
    assert w.day_row()["verdict"] == "ok"


def test_M3_1_a_check_that_raises_is_a_finding_and_stops_nothing(make: Make) -> None:
    w = make()

    def broken(ctx: Any) -> list[Any]:
        raise M3Failure

    w.mp.setitem(w.health.CHECKS, "jobs", broken)  # the first check
    w.sql(
        "INSERT INTO boots (started_at, release, after_crash) VALUES (?, 'x', 1)", _ms(NOW - HOUR)
    )
    w.must("DELETE FROM events WHERE type = 'heartbeat'")
    w.alert_job(NOW)

    row = w.day_row()
    by_code = {f["code"]: f for f in row["findings"]}
    assert set(by_code) == {"check_failed", "kitchen_never", "crashed"}, "M3.1: the others ran"
    failed = by_code["check_failed"]
    assert (failed["level"], failed["mark"]) == ("action", "glitch")
    assert failed["params"] == {"name": "jobs", "error": "M3Failure"}
    assert MARKER not in json.dumps(row), "M3.1: never the error's text"
    assert w.open_kinds() == {"kitchen_never"}, "M3.1: the alert job went on"


def test_M3_1_memory_is_the_lowest_sample_since_the_last_daily_run(make: Make) -> None:
    w = make(ist(14, 1, 50))
    for at, free in ((ist(14, 2), 60), (ist(14, 2, 15), 14), (ist(14, 3, 30), 80)):
        w.memory = (free, 224)
        w.alert_job(at)
    row = w.day_row()
    assert (row["vitals"]["memory_min_mb"], row["vitals"]["memory_free_mb"]) == (14, 80)
    assert {"check": "memory", "code": "memory_low", "level": "recovered", "mark": "glitch",
            "params": {"mb": 14}} in row["findings"]  # fmt: skip
    w.memory = (90, 224)
    w.alert_job(ist(15, 3, 30))
    assert w.day_row("2027-01-15")["vitals"]["memory_min_mb"] == 90, "M3.1: a new day starts"


def test_M3_1_unknown_readings_are_null_and_no_finding(make: Make) -> None:
    w = make()
    w.memory = w.disk = None
    w.alert_job(NOW)
    row = w.day_row()
    assert row["findings"] == []
    assert [row["vitals"][k] for k in ("memory_free_mb", "memory_min_mb", "disk_pct")] == [None] * 3


def test_M3_1_the_real_readings_have_the_contract_shape(tmp_path: Path) -> None:
    health = _import("app.health")
    memory, disk = health.read_memory(), health.read_disk(tmp_path / "ladle.db")
    if memory is not None:
        free, total = memory
        assert isinstance(free, int) and isinstance(total, int) and 0 <= free <= total
    assert disk is None or 0 <= disk <= 100


def test_M3_1_nothing_stored_or_sent_holds_household_text_or_ids(make: Make) -> None:
    w = make(SLOT)
    w.disk = 91.0
    w.bill(SLOT - 2 * HOUR, state="extracted")
    w.no_beats(ist(16), ist(17))
    w.sql("INSERT INTO dishes (id, name_en, name_ta, slots, main_items, photo_path)"
          " VALUES (2, ?, 'x', '[]', '[]', ?)", MARKER + "2", MARKER + ".jpg")  # fmt: skip
    w.sql("INSERT INTO meals (date, slot, position, dish_id, plan_version)"
          " VALUES ('2027-01-18', 'lunch', 1, 2, 1)")  # fmt: skip
    w.error("app.zz", SLOT - HOUR)
    w.sql("DELETE FROM health_days WHERE date = '2027-01-17'")
    w.alert_job(SLOT)
    stored = json.dumps(w.day_row("2027-01-17"))
    message = w.sunday()
    for code in ("disk_full", "bill_stuck", "kitchen_silent", "media_missing", "error_new"):
        assert code in stored
    for private in (MARKER, str(K_CHAT), str(W_CHAT), str(W_USER)):
        assert private not in stored and private not in message
        assert private not in json.dumps(w.links)


# =========================================================================== M3.2 each check


@dataclass(frozen=True)
class Case:
    """One change to the healthy world, and exactly the findings it gives."""

    setup: Callable[[World], Any]
    want: tuple[tuple[Any, ...], ...] = ()
    now: datetime = NOW
    window: timedelta = DAY


def _all(*steps: Callable[[World], Any]) -> Callable[[World], None]:
    def run(w: World) -> None:
        for step in steps:
            step(w)

    return run


def _nothing(w: World) -> None:
    return None


F, G = "fault", "glitch"
ACT, REC = "action", "recovered"
DAILY = ist(13, 20)  # the newest daily_check slot at NOW


def _plan_now(outcome: str, at: datetime) -> Callable[[World], None]:
    def run(w: World) -> None:
        w.slot("week_plan", ist(10, 21), "error:ValueError")
        w.sql(
            "INSERT INTO runs (kind, started_at, ended_at, cap_usd, outcome)"
            " VALUES ('week_plan', ?, ?, 1, ?)",
            _ms(at),
            _ms(at + timedelta(minutes=1)),
            outcome,
        )

    return run


def _drop_alert_slots(first: datetime, last: datetime) -> Callable[[World], None]:
    return lambda w: w.must(
        "DELETE FROM job_slots WHERE job = 'alerts' AND slot_at >= ? AND slot_at <= ?",
        w.slot_at(first),
        w.slot_at(last),
    )


JOB_DOWN = ("jobs", "job_down", ACT, F, {"job": "daily_check"})
MON_0331 = ist(11, 3, 31)

JOBS = {
    "missed": Case(lambda w: w.slot("daily_check", DAILY, "missed"), (JOB_DOWN,)),
    "interrupted": Case(lambda w: w.slot("daily_check", DAILY, "interrupted"), (JOB_DOWN,)),
    "error": Case(lambda w: w.slot("daily_check", DAILY, "error:ValueError"), (JOB_DOWN,)),
    "busy_is_not_bad": Case(lambda w: w.slot("daily_check", DAILY, "busy")),
    "open_over_an_hour": Case(
        lambda w: w.slot("daily_check", DAILY, None), (JOB_DOWN,), now=ist(13, 21, 2)
    ),
    "open_under_an_hour": Case(lambda w: w.slot("daily_check", DAILY, None), now=ist(13, 20, 58)),
    "bad_before_the_newest": Case(
        _all(
            lambda w: w.slot("alerts", ist(13, 12), "error:ValueError"),
            lambda w: w.slot("alerts", ist(13, 12, 15), "interrupted"),
        ),
        (("jobs", "job_recovered", REC, G, {"job": "alerts", "n": 2}),),
    ),
    "bad_before_the_window": Case(lambda w: w.slot("alerts", ist(13, 3, 15), "missed")),
    "bad_in_the_week": Case(
        lambda w: w.slot("alerts", ist(13, 3, 15), "missed"),
        (("jobs", "job_recovered", REC, G, {"job": "alerts", "n": 1}),),
        window=WEEK,
    ),
    "week_plan_failed": Case(
        lambda w: w.slot("week_plan", ist(10, 21), "error:ValueError"),
        (("jobs", "job_down", ACT, F, {"job": "week_plan"}),),
        now=MON_0331,
    ),
    "week_plan_then_plan_now": Case(
        _plan_now("ok", ist(10, 22)),
        (("jobs", "job_recovered", REC, G, {"job": "week_plan", "n": 1}),),
        now=MON_0331,
    ),
    "week_plan_then_plan_now_by_code": Case(
        _plan_now("fallback:cap", ist(10, 22)),
        (("jobs", "job_recovered", REC, G, {"job": "week_plan", "n": 1}),),
        now=MON_0331,
    ),
    "week_plan_then_plan_now_failed": Case(
        _plan_now("error", ist(10, 22)),
        (("jobs", "job_down", ACT, F, {"job": "week_plan"}),),
        now=MON_0331,
    ),
    "app_down": Case(
        _drop_alert_slots(ist(14, 1), ist(14, 1, 45)),
        (("jobs", "app_down", REC, G, {"minutes": 60}),),
    ),
    "app_down_before_the_window": Case(_drop_alert_slots(ist(13, 2), ist(13, 3, 15))),
    "app_down_before_the_first_slot_ever": Case(_drop_alert_slots(ist(3), ist(13, 15))),
}


def _never(kind: str) -> Callable[[World], None]:
    return lambda w: w.must("DELETE FROM runs WHERE kind = ?", kind)


def _unsent_sunday(day: int) -> Callable[[World], None]:
    return lambda w: w.must(
        "DELETE FROM runs WHERE kind = 'cost_weekly' AND started_at = ?", _ms(ist(day, 21, 31))
    )


def _skip(day: int) -> Callable[[World], None]:
    return lambda w: w.must(
        "UPDATE days SET skipped_reason = 'away' WHERE date = ?", f"2027-01-{day:02d}"
    )


QUESTION_DOWN = ("messages", "question_down", ACT, F, {})
NO_QUESTION_WED = _all(lambda w: w.unask(13), lambda w: w.unanswer(13))

MESSAGES = {
    "no_question": Case(NO_QUESTION_WED, (QUESTION_DOWN,)),
    "no_question_at_2201": Case(NO_QUESTION_WED, (QUESTION_DOWN,), now=ist(13, 22, 1)),
    "no_question_at_2159": Case(NO_QUESTION_WED, now=ist(13, 21, 59)),
    "no_question_but_answered": Case(lambda w: w.unask(13)),
    "no_question_on_a_skipped_day": Case(_all(NO_QUESTION_WED, _skip(13))),
    "no_question_ever": Case(
        _all(_never("told_cook_question"), lambda w: w.must("UPDATE days SET told_cook = NULL"))
    ),
    "earlier_days_without_a_question": Case(
        _all(lambda w: w.unask(11, 12), lambda w: w.unanswer(11, 12)),
        (("messages", "question_recovered", REC, G, {"n": 2}),),
        window=WEEK,
    ),
    "earlier_days_out_of_the_window": Case(
        _all(lambda w: w.unask(11, 12), lambda w: w.unanswer(11, 12))
    ),
    "sunday_closed_unsent": Case(
        _unsent_sunday(10), (("messages", "sunday_down", ACT, F, {}),), now=ist(11, 22, 1)
    ),
    "sunday_still_open": Case(_unsent_sunday(10), now=ist(11, 21, 59)),
    "sunday_never_sent": Case(_never("cost_weekly")),
    "sunday_before_the_newest": Case(
        _unsent_sunday(10),
        (("messages", "sunday_recovered", REC, G, {}),),
        now=ist(17, 21, 30, 30),
        window=WEEK,
    ),
}


def _no_beats(day: int, start: int = 0, end: int = 24) -> Callable[[World], None]:
    return lambda w: w.no_beats(ist(day) + start * HOUR, ist(day) + end * HOUR)


def _covered(day: int, windows: int) -> Callable[[World], None]:
    return lambda w: w.no_beats(ist(day, 8) + windows * QUARTER, ist(day + 1))


NO_SCREEN = _all(lambda w: w.must("DELETE FROM events WHERE type = 'heartbeat'"))
SILENT_WED = ("kitchen", "kitchen_silent", ACT, None, {"date": "2027-01-13"})

KITCHEN = {
    "never_24h": Case(
        NO_SCREEN, (("kitchen", "kitchen_never", ACT, None, {"days": 1}),), now=ist(4, 21)
    ),
    "never_under_24h": Case(NO_SCREEN, now=ist(4, 20, 59)),
    "never_10_days": Case(NO_SCREEN, (("kitchen", "kitchen_never", ACT, None, {"days": 10}),)),
    "silent": Case(_no_beats(13), (SILENT_WED,)),
    "silent_at_2101": Case(_no_beats(13), (SILENT_WED,), now=ist(13, 21, 1)),
    "silent_at_2059": Case(_no_beats(13), now=ist(13, 20, 59)),
    "a_beat_before_8_does_not_help": Case(
        _all(_no_beats(13), lambda w: w.beat(ist(13, 7, 50))), (SILENT_WED,)
    ),
    "silent_on_a_skipped_day": Case(_all(_no_beats(13), _skip(13))),
    "the_first_day_of_the_screen": Case(_all(NO_SCREEN, lambda w: w.beat(ist(13, 7, 50)))),
    "patchy_41_of_52": Case(
        _covered(13, 41), (("kitchen", "kitchen_patchy", REC, None, {"n": 1}),)
    ),
    "patchy_42_of_52": Case(_covered(13, 42)),
    "patchy_before_the_window": Case(_covered(12, 41)),
    "silent_and_patchy_in_the_week": Case(
        _all(_no_beats(13), _covered(12, 41), _covered(11, 10)),
        (SILENT_WED, ("kitchen", "kitchen_patchy", REC, None, {"n": 2})),
        window=WEEK,
    ),
}

ANSWERS = {
    "none_to_the_3_newest": Case(
        lambda w: w.unanswer(11, 12, 13),
        (("answers", "answers_none", ACT, None, {"answered": 3, "asked": 6}),),
    ),
    "none_and_the_newest_is_over_3h_old": Case(
        lambda w: w.unanswer(11, 12, 13),
        (("answers", "answers_none", ACT, None, {"answered": 3, "asked": 6}),),
        now=ist(13, 23, 1),
    ),
    "one_of_the_3_newest_answered": Case(
        lambda w: w.unanswer(12, 13),
        (("answers", "answers_some", REC, None, {"answered": 4, "asked": 6}),),
    ),
    "unanswered_over_a_week_ago": Case(lambda w: w.unanswer(5, 6)),
    "a_day_skipped_since_does_not_count": Case(
        _all(lambda w: w.unanswer(11, 12, 13), _skip(13)),
        (("answers", "answers_some", REC, None, {"answered": 3, "asked": 5}),),
    ),
}

IDLE = ("use", "bot_idle", ACT, None)


def _last_use(*uses: tuple[str, datetime, dict[str, Any]] | datetime) -> Callable[[World], None]:
    def run(w: World) -> None:
        w.must("DELETE FROM bot_messages")
        w.must("DELETE FROM events WHERE type = 'told_cook_answered'")
        for use in uses:
            if isinstance(use, datetime):
                w.said(use)
            else:
                w.event(*use)

    return run


def _proposal(outcome: str) -> dict[str, Any]:
    return {"proposal_id": "p" * 16, "action": "skip_day", "row_version": 1, "outcome": outcome}


OLD = NOW - 9 * DAY
RECENT = NOW - DAY
USES: dict[str, tuple[str, dict[str, Any]]] = {
    "told_cook_answered": (
        "told_cook_answered",
        {"date": "2027-01-12", "answer": "yes", "via": "button"},
    ),
    "a_confirmed_tap": ("bot_proposal", _proposal("confirmed")),
    "a_cancelled_tap": ("bot_proposal", _proposal("cancelled")),
    "a_bill_confirmed": ("intake_confirmed", {"purchase_id": 1, "how": "looks_right"}),
    "a_bill_discarded": ("intake_discarded", {"purchase_id": 1, "how": "discard"}),
    "a_line_corrected": (
        "line_corrected",
        {"purchase_id": 1, "line_id": 1, "field": "qty", "old": 1, "new": 2},
    ),
}
NOT_USES = {
    "an_expired_proposal": ("bot_proposal", _proposal("expired")),
    "a_bill_applied_by_the_job": ("intake_confirmed", {"purchase_id": 1, "how": "auto_24h"}),
}

USE = {
    "7_days": Case(_last_use(NOW - WEEK), ((*IDLE, {"days": 7}),)),
    "under_7_days": Case(_last_use(NOW - WEEK + timedelta(minutes=1))),
    "never_used": Case(_last_use(), ((*IDLE, {"days": 10}),)),
    "no_plan_yet": Case(_all(_last_use(), lambda w: w.must("DELETE FROM plans"))),
    **{n: Case(_last_use(OLD, (e, RECENT, p))) for n, (e, p) in USES.items()},
    **{
        n: Case(_last_use(OLD, (e, RECENT, p)), ((*IDLE, {"days": 9}),))
        for n, (e, p) in NOT_USES.items()
    },
}


def _no_bill(*sundays: int) -> Callable[[World], None]:
    def run(w: World) -> None:
        for d in sundays:
            w.must("UPDATE purchases SET deleted = 1 WHERE purchased_on = ?", f"2027-01-{d:02d}")

    return run


BILL_MISSED = ("bills", "bill_missed", REC, None, {})

BILLS = {
    "the_newest_sunday": Case(_no_bill(10), (BILL_MISSED,)),
    "two_sundays": Case(_no_bill(3, 10), (("bills", "bill_none", ACT, None, {"n": 2}),)),
    "three_sundays": Case(
        _no_bill(3, 10, 17), (("bills", "bill_none", ACT, None, {"n": 3}),), now=ist(17, 21, 1)
    ),
    "an_older_sunday_only": Case(_no_bill(3)),
    "a_bill_that_failed_its_check_is_a_bill": Case(
        lambda w: w.must("UPDATE purchases SET state = 'invalid'")
    ),
    "before_9_pm": Case(_no_bill(17), now=ist(17, 20, 59)),
    "after_9_pm": Case(_no_bill(17), (BILL_MISSED,), now=ist(17, 21, 1)),
}


def _runs(*runs: tuple[datetime, tuple[str, ...]], kind: str = "bot_message") -> Any:
    def run(w: World) -> None:
        for at, calls in runs:
            w.model_run(at, calls, kind=kind)

    return run


BAD, CAP = ("api_error",), ("cap_month",)
MODEL_DOWN = ("model", "model_down", ACT, F, {})

MODEL = {
    "two_failed": Case(_runs((ist(13, 12), BAD), (ist(13, 13), BAD)), (MODEL_DOWN,)),
    "one_failed": Case(
        _runs((ist(13, 12), BAD)), (("model", "model_recovered", REC, G, {"n": 1}),)
    ),
    "failed_then_worked": Case(
        _runs((ist(13, 12), BAD), (ist(13, 13), BAD), (ist(13, 14), ("ok",))),
        (("model", "model_recovered", REC, G, {"n": 2}),),
    ),
    "failed_before_the_window": Case(_runs((ist(12, 23), BAD), (ist(12, 23, 30), BAD))),
    "failed_in_the_week": Case(
        _runs((ist(12, 23), BAD), (ist(12, 23, 30), BAD)),
        (("model", "model_recovered", REC, G, {"n": 2}),),
        window=WEEK,
    ),
    "the_last_call_worked": Case(_runs((ist(13, 12), (*BAD, "ok")), (ist(13, 13), (*BAD, "ok")))),
    "the_last_call_failed": Case(
        _runs((ist(13, 12), ("ok", *BAD)), (ist(13, 13), ("ok", *BAD))), (MODEL_DOWN,)
    ),
    "refused_by_a_cap": Case(
        _runs((ist(13, 12), CAP), (ist(13, 13), ("cap_run",)), (ist(13, 14), ("ok", "cap_run")))
    ),
    "a_capped_run_between_two_failed": Case(
        _runs((ist(13, 12), BAD), (ist(13, 13), CAP), (ist(13, 14), BAD)), (MODEL_DOWN,)
    ),
    "eval_runs": Case(_runs((ist(13, 12), BAD), (ist(13, 13), BAD), kind="eval")),
    "test_runs": Case(_runs((ist(13, 12), BAD), (ist(13, 13), BAD), kind="test")),
}


def _spent(usd: float, at: datetime) -> Callable[[World], None]:
    return lambda w: w.model_run(at, cost=usd)


SPEND_HIGH = ("spend", "spend_high", ACT, None, {"usd": AnyNumber()})

SPEND = {
    # On the 14th at 03:31, 42% of the month is gone: $5.20 heads for $12.26, $4.60 for $10.85.
    "over_80_percent": Case(_spent(5.20, ist(12, 9)), (SPEND_HIGH,)),
    "under_80_percent": Case(_spent(4.60, ist(12, 9))),
    "day_7": Case(_spent(3.0, ist(5, 9)), (SPEND_HIGH,), now=ist(7, 0, 5)),
    "before_day_7": Case(_spent(3.0, ist(5, 9)), now=ist(6, 23, 55)),
}


def _bill_up(ago: timedelta, state: str = "extracted", deleted: int = 0) -> Callable[[World], None]:
    return lambda w: w.bill(w.now - ago, state=state, deleted=deleted)


def _expired(ago: timedelta, outcome: str | None = None) -> Callable[[World], None]:
    def run(w: World) -> None:
        w.sql(
            "INSERT INTO proposals (id, role, chat_ref, action, created_at, expires_at, outcome)"
            " VALUES (?, 'k', 'k', 'skip_day', ?, ?, ?)",
            uuid.uuid4().hex,
            _ms(w.now - ago - HOUR / 2),
            _ms(w.now - ago),
            outcome,
        )

    return run


OVER, UNDER = timedelta(minutes=61), timedelta(minutes=59)
BILL_STUCK = ("stuck", "bill_stuck", ACT, F)

STUCK = {
    "bills_over_an_hour": Case(
        _all(_bill_up(OVER), _bill_up(2 * HOUR, "stored")), ((*BILL_STUCK, {"n": 2}),)
    ),
    "bill_under_an_hour": Case(_bill_up(UNDER)),
    "bill_applied": Case(_bill_up(OVER, "applied")),
    "bill_deleted": Case(_bill_up(OVER, deleted=1)),
    "bill_already_reported": Case(_bill_up(26 * HOUR)),
    "bill_in_the_week": Case(_bill_up(26 * HOUR), ((*BILL_STUCK, {"n": 1}),), window=WEEK),
    "proposal_over_an_hour": Case(_expired(OVER), (("stuck", "proposal_stuck", ACT, F, {"n": 1}),)),
    "proposal_under_an_hour": Case(_expired(UNDER)),
    "proposal_marked_expired": Case(_expired(OVER, "expired")),
}


def _drop_backups(first: datetime) -> Callable[[World], None]:
    return lambda w: w.must(
        "DELETE FROM job_slots WHERE job = 'backup' AND slot_at >= ?", w.slot_at(first)
    )


def _sizes(*sizes: int | None, last: int | None = None) -> Callable[[World], None]:
    """`backup_bytes` of the newest stored days, oldest first, and the size in memory."""

    def run(w: World) -> None:
        for n, size in enumerate(reversed(sizes)):
            w.health_row(date(2027, 1, 13) - n * DAY, backup_bytes=size)
        w.mp.setattr(w.backup, "last_bytes", last)

    return run


BACKUP_SMALL = ("backups", "backup_small", ACT, F, {})

BACKUPS = {
    # The newest good backup ended on the 13th at 03:01:09.
    "26h": Case(
        _drop_backups(ist(14)),
        (("backups", "backup_old", ACT, F, {"hours": 26}),),
        now=ist(14, 5, 2),
    ),
    "under_26h": Case(_drop_backups(ist(14)), now=ist(14, 5, 0)),
    "48h": Case(_drop_backups(ist(13)), (("backups", "backup_old", ACT, F, {"hours": 48}),)),
    "none_ever_26h_after_the_first_was_due": Case(
        lambda w: w.must("UPDATE job_slots SET outcome = 'busy' WHERE job = 'backup'"),
        (("backups", "backup_old", ACT, F, {"hours": 26}),),
        now=ist(5, 5, 1),
    ),
    "none_ever_under_26h": Case(
        lambda w: w.must("UPDATE job_slots SET outcome = 'busy' WHERE job = 'backup'"),
        now=ist(5, 4, 59),
    ),
    "under_half_the_size": Case(_sizes(1_000_000, 499_999), (BACKUP_SMALL,)),
    "half_the_size": Case(_sizes(1_000_000, 500_000)),
    "an_unknown_size_is_passed_over": Case(_sizes(1_000_000, None, 499_999), (BACKUP_SMALL,)),
    "an_old_small_one_has_passed": Case(_sizes(1_000_000, 400_000, 410_000)),
}


def _crash(ago: timedelta) -> Callable[[World], None]:
    return lambda w: w.sql(
        "INSERT INTO boots (started_at, release, after_crash) VALUES (?, 'x', 1)", _ms(w.now - ago)
    )


def _memory(free: int, total: int = 224) -> Callable[[World], None]:
    return lambda w: setattr(w, "memory", (free, total))


def _disk(pct: float | None) -> Callable[[World], None]:
    return lambda w: setattr(w, "disk", pct)


MEMORY = {
    "14_mb": Case(_memory(14), (("memory", "memory_low", REC, G, {"mb": 14}),)),
    "15_mb": Case(_memory(15)),
    "a_stored_low_in_the_week": Case(
        lambda w: w.health_row(date(2027, 1, 12), memory_min_mb=9),
        (("memory", "memory_low", REC, G, {"mb": 9}),),
        window=WEEK,
    ),
    "a_stored_low_before_the_window": Case(
        lambda w: w.health_row(date(2027, 1, 12), memory_min_mb=9)
    ),
    "a_crash_today": Case(_crash(2 * HOUR), (("memory", "crashed", ACT, F, {"n": 1}),)),
    "two_crashes_this_week": Case(
        _all(_crash(3 * DAY), _crash(6 * DAY)), (("memory", "crashed", ACT, None, {"n": 2}),)
    ),
    "a_crash_8_days_ago": Case(_crash(8 * DAY)),
    "disk_over_70": Case(
        _disk(70.4), (("disk", "disk_full", ACT, F, {"pct": pytest.approx(70, abs=1)}),)
    ),
    "disk_70": Case(_disk(70.0)),
    "disk_not_read": Case(_disk(None)),
}


def _dish(
    day: int,
    *,
    photo: str | None = None,
    clip: str | None = None,
    chosen: int = 1,
    status: str = "planned",
) -> Callable[[World], None]:
    def run(w: World) -> None:
        w.sql(
            "INSERT INTO dishes (id, name_en, name_ta, slots, main_items, photo_path)"
            " VALUES (2, 'two', 'two', '[]', '[]', ?)",
            photo,
        )
        w.sql(
            "INSERT INTO meals (date, slot, position, dish_id, plan_version, status)"
            " VALUES (?, 'dinner', 1, 2, 1, ?)",
            f"2027-01-{day:02d}",
            status,
        )
        if clip:
            w.sql(
                "INSERT INTO audio_clips (dish_id, provider, voice, path, chosen)"
                " VALUES (2, 'silent', 'dry', ?, ?)",
                clip,
                chosen,
            )
        for folder, name in (("photos", "there.jpg"), ("audio", "there.mp3")):
            (w.media / folder).mkdir(parents=True, exist_ok=True)
            (w.media / folder / name).write_bytes(b"synthetic")

    return run


MISSING = (("media", "media_missing", ACT, G, {"n": 1}),)

MEDIA = {
    "photo_gone": Case(_dish(14, photo="gone.jpg"), MISSING),
    "clip_gone": Case(_dish(14, photo="there.jpg", clip="gone.mp3"), MISSING),
    "both_gone_is_one_dish": Case(_dish(14, photo="gone.jpg", clip="gone.mp3"), MISSING),
    "outside_the_folder": Case(_dish(14, photo="../audio/there.mp3"), MISSING),
    "all_there": Case(_dish(14, photo="there.jpg", clip="there.mp3")),
    "none_stored": Case(_dish(14)),
    "clip_not_chosen": Case(_dish(14, clip="gone.mp3", chosen=0)),
    "6_days_ahead": Case(_dish(20, photo="gone.jpg"), MISSING),
    "7_days_ahead": Case(_dish(21, photo="gone.jpg")),
    "yesterday": Case(_dish(13, photo="gone.jpg")),
    "skipped": Case(_dish(14, photo="gone.jpg", status="skipped")),
    "replaced": Case(_dish(14, photo="gone.jpg", status="replaced")),
}


def _env(**names: str) -> Callable[[World], None]:
    def run(w: World) -> None:
        for name, value in names.items():
            w.mp.setenv(name, value)

    return run


FLY = _env(FLY_APP_NAME="ladle-test")


def _setting(name: str) -> tuple[Any, ...]:
    return ("settings", "setting_on", ACT, G, {"name": name})


def _size(mb: int) -> tuple[tuple[Any, ...], ...]:
    return (("settings", "machine_size", ACT, None, {"mb": mb}),)


SETTINGS = {
    "clean_on_fly": Case(FLY),
    "dry_run": Case(_all(FLY, _env(LADLE_DRY_RUN="1")), (_setting("LADLE_DRY_RUN"),)),
    "dry_run_0": Case(_all(FLY, _env(LADLE_DRY_RUN="0"))),
    "backup_dir": Case(
        _all(FLY, _env(LADLE_BACKUP_DIR="/nowhere")), (_setting("LADLE_BACKUP_DIR"),)
    ),
    "not_on_fly": Case(_env(LADLE_DRY_RUN="1", LADLE_BACKUP_DIR="/x", FLY_VM_MEMORY_MB="512")),
    "machine_512": Case(_all(FLY, _env(FLY_VM_MEMORY_MB="512")), _size(512)),
    "machine_256": Case(_all(FLY, _env(FLY_VM_MEMORY_MB="256"), _memory(100, 480))),
    "machine_unsaid_257": Case(_all(FLY, _memory(100, 257)), _size(257)),
    "machine_unsaid_256": Case(_all(FLY, _memory(100, 256))),
}


def _clock_off(*minutes: float, beats: int = 52) -> Callable[[World], None]:
    """Wednesday's beats, their device clock ahead by each of `minutes` in turn."""

    def run(w: World) -> None:
        w.no_beats(ist(13), ist(14))
        for n in range(beats):
            at = ist(13, 8, 1) + n * QUARTER
            w.beat(at, at + timedelta(minutes=minutes[n % len(minutes)]))

    return run


def _clock(minutes: int) -> tuple[Any, ...]:
    return ("clock", "clock_off", ACT, G, {"minutes": minutes})


PATCHY = ("kitchen", "kitchen_patchy", REC, None, {"n": 1})

CLOCK = {
    "11_minutes_ahead": Case(_clock_off(11), (_clock(11),)),
    "11_minutes_behind": Case(_clock_off(-11), (_clock(11),)),
    "the_smallest_gap": Case(_clock_off(30, 12, -20), (_clock(12),)),
    "10_minutes": Case(_clock_off(10)),
    "one_beat_is_right": Case(_clock_off(*[11] * 51, 0)),
    "4_beats": Case(_clock_off(11, beats=4), (PATCHY, _clock(11))),
    "3_beats_are_too_few": Case(_clock_off(11, beats=3), (PATCHY,)),
}


def _seen(area: str, *ago: timedelta) -> Callable[[World], None]:
    return lambda w: w.error(area, *[w.now - a for a in ago])


ERRORS = {
    "new_and_still_seen": Case(
        _all(_seen("app.a", 3 * DAY, 2 * HOUR), _seen("app.b", HOUR)),
        (("errors", "error_new", ACT, G, {"n": 2}),),
    ),
    "new_and_stopped": Case(
        _seen("app.a", 3 * DAY, 25 * HOUR), (("errors", "error_stopped", REC, None, {"n": 1}),)
    ),
    "one_of_each": Case(
        _all(_seen("app.a", 3 * DAY), _seen("app.b", 23 * HOUR)),
        (
            ("errors", "error_new", ACT, G, {"n": 1}),
            ("errors", "error_stopped", REC, None, {"n": 1}),
        ),
    ),
    "an_old_one_seen_again": Case(_seen("app.a", 8 * DAY, HOUR)),
}


def _no_row(*days: int) -> Callable[[World], None]:
    def run(w: World) -> None:
        for d in days:
            w.must("DELETE FROM health_days WHERE date = ?", f"2027-01-{d:02d}")

    return run


DAYS = {
    "two_missing": Case(_no_row(8, 12), (("days", "day_missing", REC, None, {"n": 2}),)),
    "7_days_ago": Case(_no_row(7)),
    "before_the_first_row": Case(_no_row(4, 5, 6, 7, 8, 9, 10)),
    "no_row_yet": Case(lambda w: w.must("DELETE FROM health_days")),
}


def _open(*kinds: str) -> Callable[[World], None]:
    def run(w: World) -> None:
        for kind in kinds:
            w.open_alert(kind)

    return run


def _alert(kind: str, mark: str | None) -> tuple[Any, ...]:
    return ("alerts", "alert_open", ACT, mark, {"kind": kind})


FAULT_ALERTS = (
    "no_plan",
    "no_plan_today",
    "spend_limit",
    "bot_loop",
    "kitchen_failing",
    "bot_failing",
)
ALERTS = {
    **{kind: Case(_open(kind), (_alert(kind, F),)) for kind in FAULT_ALERTS},
    **{
        kind: Case(_open(kind), (_alert(kind, None),))
        for kind in ("kitchen_offline", "kitchen_stale", "cost_50", "capture_gap:acct-a")
    },
    "said_by_other_checks": Case(_open("job_failed:backup", "kitchen_never", "no_backup")),
    "offline_while_silent": Case(_all(_open("kitchen_offline"), _no_beats(13)), (SILENT_WED,)),
    "cleared": Case(
        _all(_open("no_plan"), lambda w: w.must("UPDATE alerts SET cleared_at = ?", _ms(NOW)))
    ),
}

CASES = {
    f"{check}-{name}": case
    for check, cases in {
        "healthy": {
            "daily": Case(_nothing),
            "weekly": Case(_nothing, now=SLOT, window=WEEK),
            "first_day": Case(_nothing, now=ist(4, 3, 31)),
        },
        "jobs": JOBS,
        "messages": MESSAGES,
        "kitchen": KITCHEN,
        "answers": ANSWERS,
        "use": USE,
        "bills": BILLS,
        "model": MODEL,
        "spend": SPEND,
        "stuck": STUCK,
        "backups": BACKUPS,
        "memory_disk": MEMORY,
        "media": MEDIA,
        "settings": SETTINGS,
        "clock": CLOCK,
        "errors": ERRORS,
        "days": DAYS,
        "alerts": ALERTS,
    }.items()
    for name, case in cases.items()
}


@pytest.mark.parametrize("name", list(CASES))
def test_M3_2_each_check_at_and_just_inside_its_threshold(make: Make, name: str) -> None:
    case = CASES[name]
    w = make(case.now)
    case.setup(w)
    got = [_as_tuple(f) for f in w.findings(case.window)]

    def key(row: tuple[Any, ...]) -> tuple[str, str]:
        return row[0], row[1]

    assert sorted(got, key=key) == sorted(case.want, key=key), f"M3.2 {name}"


def test_M3_2_a_question_sent_under_3_hours_ago_is_not_unanswered_yet(make: Make) -> None:
    w = make(ist(13, 22, 59))
    w.unanswer(11, 12, 13)  # Saturday the 9th is answered
    assert "answers_none" not in w.codes()


def _dates(health: ModuleType) -> list[tuple[str, date]]:
    entries = health.DATES
    pairs = entries.items() if hasattr(entries, "items") else entries
    out = []
    for entry in pairs:
        name, day = (entry.name, entry.date) if hasattr(entry, "name") else tuple(entry)[:2]
        out.append((str(name), day if isinstance(day, date) else date.fromisoformat(str(day))))
    return out


def test_M3_2_a_date_is_due_from_14_days_before(make: Make) -> None:
    w = make()
    monkey = _import("importlib")
    fresh = monkey.util.module_from_spec(w.health.__spec__)  # the real DATES, not the emptied one
    w.mp.setitem(sys.modules, "m3_fresh_health", fresh)
    w.health.__spec__.loader.exec_module(fresh)
    entries = _dates(fresh)
    assert entries, "M3.2: health.DATES has the dates to watch"
    w.mp.setattr(w.health, "DATES", fresh.DATES)
    for name, day in entries:
        for offset, due in ((-15, False), (-14, True), (0, True), (13, True), (15, False)):
            now = datetime.combine(day + offset * DAY, time(3, 31), IST).astimezone(UTC)
            with w.clock.frozen(now):
                found = [f for f in w.health.evaluate(w.db_path, now, now - DAY)
                         if f.code == "date_due" and f.params["name"] == name]  # fmt: skip
            assert len(found) == int(due), f"M3.2: {name} at {offset} days"
            for f in found:
                assert _as_tuple(f)[:4] == ("dates", "date_due", ACT, None)
                assert f.params["date"] == day.isoformat()


def test_M3_2_the_checks_are_in_the_contract_order(make: Make) -> None:
    names = list(make().health.CHECKS)
    assert [n for n in names if n in CHECK_ORDER] == CHECK_ORDER


def test_M3_2_the_backup_job_leaves_its_size_for_the_daily_run(make: Make, tmp_path: Path) -> None:
    w = make()
    store = tmp_path / "store"
    store.mkdir()
    w.mp.setenv("LADLE_BACKUP_DIR", str(store))
    with w.clock.frozen(ist(14, 3)):
        w.jobs.run("backup", w.db_path)
    (archive,) = store.glob("ladle-*.tar.gz")
    assert w.backup.last_bytes == archive.stat().st_size
    w.mp.setattr(w.backup, "last_bytes", 499_999)  # yesterday's was 1,000,000
    w.alert_job(NOW)
    row = w.day_row()
    assert row["vitals"]["backup_bytes"] == 499_999
    assert [f["code"] for f in row["findings"]] == ["backup_small"]


def test_M3_2_evaluate_only_reads(make: Make) -> None:
    w = make()
    w.no_beats(ist(13), ist(14))
    tables = [r["name"] for r in w.rows("SELECT name FROM sqlite_master WHERE type = 'table'")]

    def dump() -> dict[str, Any]:
        return {t: w.rows(f'SELECT * FROM "{t}"') for t in tables}  # noqa: S608

    before = dump()
    assert w.findings(WEEK)
    assert dump() == before


# =========================================================================== M3.3 the message


def test_M3_3_a_clean_week_is_the_cost_line_and_two_lines(make: Make) -> None:
    w = make(SLOT)
    assert w.sunday() == f"{w.cost_text()}\n\nHealth: running fine\n{CLEAN_DAYS}"


def test_M3_3_a_monday_catch_up_shows_the_same_seven_dates(make: Make) -> None:
    w = make(ist(18, 8))
    _unsent_sunday(17)(w)
    w.health_row(date(2027, 1, 18), "glitch")  # judged Sunday
    assert w.section() == ["Health: running fine", "M ok, T ok, W ok, T ok, F ok, S ok, S glitch"]


def test_M3_3_each_day_has_the_word_of_the_run_that_judged_it(make: Make) -> None:
    w = make(SLOT)
    w.health_row(date(2027, 1, 11), "fault")  # judged the Sunday before: not shown
    w.health_row(date(2027, 1, 12), "fault")
    w.health_row(date(2027, 1, 14), "glitch")
    _no_row(16)(w)
    days = w.section()[1]
    assert days == "M fault, T ok, W glitch, T ok, F no check, S ok, S ok"


def test_M3_3_dates_before_the_first_row_have_no_word(make: Make) -> None:
    w = make(SLOT)
    w.must("DELETE FROM health_days WHERE date < '2027-01-14'")
    assert w.section() == ["Health: running fine", "M -, T -, W ok, T ok, F ok, S ok, S ok"]


def test_M3_3_the_last_day_is_judged_at_send_time(make: Make) -> None:
    w = make(SLOT)
    w.slot("alerts", ist(17, 12), "error:ValueError")
    lines = w.section()
    assert lines[1] == "M ok, T ok, W ok, T ok, F ok, S ok, S glitch"


@pytest.mark.parametrize(
    ("setup", "line"),
    [
        (_disk(91.0), "Health: something is broken"),
        (_all(_disk(91.0), _last_use()), "Health: something is broken"),
        (_last_use(), "Health: running fine, not being used"),
        (NO_SCREEN, "Health: running fine, not being used"),
        (_no_beats(16), "Health: running fine, not being used"),
        (_no_bill(10, 17), "Health: running fine"),  # an action with no fault
        (lambda w: w.slot("alerts", ist(15, 12), "missed"), "Health: running fine"),
    ],
    ids=["fault", "fault_and_idle", "idle", "no_screen", "silent", "action", "recovered"],
)
def test_M3_3_the_first_line_says_broken_not_used_or_fine(
    make: Make, setup: Callable[[World], Any], line: str
) -> None:
    w = make(SLOT)
    setup(w)
    assert w.section()[0] == line


def test_M3_3_needs_action_is_checked_again_when_it_is_sent(make: Make) -> None:
    """Friday's run said the disk was full; by Sunday it isn't."""
    w = make(SLOT)
    w.health_row(date(2027, 1, 15), "fault")
    w.must(
        "UPDATE health_days SET findings = ? WHERE date = '2027-01-15'",
        json.dumps([{"check": "disk", "code": "disk_full", "level": ACT, "mark": F,
                     "params": {"pct": 91}}]),
    )  # fmt: skip
    assert w.section() == ["Health: running fine", "M ok, T ok, W ok, T fault, F ok, S ok, S ok"]


def test_M3_3_a_bad_week_lists_action_recovered_bugs_and_vitals(make: Make) -> None:
    w = make(SLOT)
    w.disk = 91.0
    w.health_row(date(2027, 1, 13), memory_min_mb=62)
    _crash(3 * DAY)(w)
    w.slot("alerts", ist(15, 12), "missed")
    w.slot("backup", ist(14, 3), "error:ValueError")
    w.error("app.a", ist(12, 9), ist(17, 9))
    w.error("app.b", ist(13, 9))
    found = w.findings(WEEK)
    text = {level: [f"- {w.health.text(f)}" for f in found if f.level == level]
            for level in (ACT, REC)}  # fmt: skip
    assert {f.code for f in found} == {
        "disk_full",
        "crashed",
        "job_recovered",
        "error_new",
        "error_stopped",
    }
    lines = w.section()
    lines[-1] = lines[-1].replace("91.0%", "91%")  # the rounding is not said
    assert lines == [
        "Health: something is broken",
        CLEAN_DAYS.removesuffix("S ok") + "S fault",
        "Needs action:",
        *text[ACT],
        "Recovered:",
        *text[REC],
        "Bugs: 2 new, 1 still happening, 0 regressions.",
        "Vitals: 1 crashes, 62 MB memory free at the lowest, backups 6 of 7, disk 91%.",
    ]


def test_M3_3_headings_only_with_their_lines_and_unread_vitals(make: Make) -> None:
    w = make(SLOT)
    w.memory = w.disk = None
    w.must("UPDATE health_days SET vitals = json_set(vitals, '$.memory_min_mb', NULL)")
    w.slot("alerts", ist(15, 12), "missed")
    lines = w.section()
    assert "Needs action:" not in lines and "Recovered:" in lines
    assert "Bugs: 0 new, 0 still happening, 0 regressions." in lines
    assert "memory not read" in lines[-1] and "disk not read" in lines[-1]


def test_M3_3_the_message_stays_under_the_limit(make: Make) -> None:
    w = make(SLOT)
    w.slot("alerts", ist(15, 12), "missed")
    for n in range(300):
        w.open_alert(f"capture_gap:acct-{n:03d}")
    found = w.findings(WEEK)
    texts = {f"- {w.health.text(f)}": f.level for f in found}
    assert len(texts) == 301
    message = w.sunday()
    assert len(message) <= 4000
    lines = message.splitlines()
    shown = [texts[line] for line in lines if line in texts]
    assert shown and set(shown) == {ACT}, "M3.3: `Recovered` lines are dropped first"
    dropped = sum(int(n) for n in re.findall(r"^- and (\d+) more$", message, re.M))
    assert len(shown) + dropped == 301, "M3.3: `- and <n> more` says how many are left out"
    assert lines[0] == w.cost_text()
    assert any(line.startswith("Vitals: ") for line in lines)


def test_M3_3_the_cost_line_goes_out_when_the_health_part_fails(make: Make) -> None:
    w = make(SLOT)

    def broken(*args: Any, **kwargs: Any) -> str:
        raise M3Failure

    w.mp.setattr(w.health, "weekly_section", broken)
    cost_line = _import("app.cost_line")
    if hasattr(cost_line, "weekly_section"):
        w.mp.setattr(cost_line, "weekly_section", broken)
    assert w.sunday() == (
        f"{w.cost_text()}\n\nHealth: not checked, the checks failed. Send /admin."
    )
    runs = w.rows("SELECT * FROM runs WHERE kind = 'cost_weekly' AND started_at >= ?", _ms(SLOT))
    assert len(runs) == 1, "M3.3: the week counts as sent"


# =========================================================== M3.1, M3.3 one part failing, crashes


def _raises(*args: Any, **kwargs: Any) -> Any:
    raise M3Failure


def _broken(target: str, name: str) -> Callable[[World], None]:
    return lambda w: w.mp.setattr(_import(target), name, _raises)


NO_CRASH_COUNT = _broken("app.errors", "crashes_since")
NO_STREAM = _broken("app.bugs", "stream")
CRASH_LOOP = "daily_run"


def _deploy(ago: timedelta) -> Callable[[World], None]:
    """A boot on a new release, which is what 11.7 calls a deploy (not a crash)."""
    return lambda w: w.sql(
        "INSERT INTO boots (started_at, release, after_crash) VALUES (?, 'next', 0)",
        _ms(w.now - ago),
    )


@pytest.mark.parametrize(
    ("setup", "unread", "failed"),
    [
        (NO_CRASH_COUNT, {"crashes_7d"}, "memory"),
        (NO_STREAM, set(), "errors"),
        (_broken("app.health", "read_disk"), {"disk_pct"}, None),
        (_broken("app.health", "read_memory"), {"memory_free_mb", "memory_min_mb"}, None),
        (
            lambda w: w.run_ddl("DROP TABLE job_slots"),
            {"backups_ok_7d", "backups_due_7d"},
            "backups",
        ),
    ],
    ids=["crash_count", "bug_stream", "disk", "memory", "backups"],
)
def test_M3_1_a_reader_that_raises_loses_only_its_own_vital(
    make: Make,
    caplog: pytest.LogCaptureFixture,
    setup: Callable[[World], Any],
    unread: set[str],
    failed: str | None,
) -> None:
    w = make()
    w.backup.last_bytes = 1_000_000
    setup(w)
    with w.clock.frozen(NOW):
        w.health.after_alerts(w.db_path)
        w.errors.flush(w.db_path)
    row = w.day_row()
    healthy = {
        "memory_free_mb": 100,
        "memory_min_mb": 100,
        "disk_pct": 40.0,
        "crashes_7d": 0,
        "backups_ok_7d": 7,
        "backups_due_7d": 7,
        "backup_bytes": 1_000_000,
    }
    assert row["vitals"] == healthy | dict.fromkeys(unread)
    names = {f["params"]["name"] for f in row["findings"] if f["code"] == "check_failed"}
    assert CRASH_LOOP not in names, "M3.1: a crash count that can't be read counts as none"
    assert failed is None or failed in names, f"M3.1: the check itself says it failed; got {names}"
    assert "OperationalError" in caplog.text or "M3Failure" in caplog.text, "M3.1: class logged"
    stored = json.dumps(row) + json.dumps(w.rows("SELECT * FROM error_signatures"))
    assert MARKER not in stored + caplog.text, "M3.1: never the error's text"


FINE_VITALS = "Vitals: 0 crashes, 100 MB memory free at the lowest, backups 7 of 7, disk 40%."
FINE_BUGS = "Bugs: 0 new, 0 still happening, 0 regressions."
LINKS_FAILED = "The Draft issue links failed. Ask Claude to file the new bugs."


@pytest.mark.parametrize(
    ("setup", "bugs", "vitals"),
    [
        # No deploy to judge, so the regressions check doesn't fail: 0 is true (11.7).
        (NO_STREAM, "Bugs: new ones not read, 0 regressions.", FINE_VITALS),
        (
            _all(_deploy(timedelta(days=2)), NO_STREAM),
            "Bugs: new ones not read, regressions not read.",
            FINE_VITALS,
        ),
        (
            lambda w: w.mp.setitem(w.health.CHECKS, "regressions", _raises),
            "Bugs: 0 new, 0 still happening, regressions not read.",
            FINE_VITALS,
        ),
        (NO_CRASH_COUNT, FINE_BUGS, FINE_VITALS.replace("0 crashes", "crashes not read")),
        (
            lambda w: w.run_ddl("DROP TABLE job_slots"),
            FINE_BUGS,
            FINE_VITALS.replace("backups 7 of 7", "backups not read"),
        ),
        (
            _broken("app.health", "read_memory"),
            FINE_BUGS,
            None,  # the stored lows may still count, so only the rest of the line is said
        ),
    ],
    ids=[
        "bug_stream",
        "bug_stream_after_a_deploy",
        "regressions",
        "crash_count",
        "backups",
        "memory",
    ],
)
def test_M3_3_a_part_that_raises_leaves_the_rest_of_the_message(
    make: Make, setup: Callable[[World], Any], bugs: str, vitals: str | None
) -> None:
    w = make(SLOT)
    w.slot("alerts", ist(15, 12), "missed")  # a finding, so that the two lines are there
    setup(w)
    failed = {f.params["name"] for f in w.findings(7 * DAY) if f.code == "check_failed"}
    assert ("regressions" in failed) == ("regressions not read" in bugs), (
        f"M3.3: `regressions not read` is for a failed regressions check only; failed: {failed}"
    )
    lines = w.section()
    assert lines[0].startswith("Health: running fine"), f"M3.3: still a Health section; {lines}"
    assert lines[1].startswith("M ok, T ok, W ok, T ok, F ok, S ok, S ")
    assert MARKER not in "\n".join(lines)
    if "new ones not read" in bugs:
        # The draft links are made from the same stream, so they fail with it (11.7).
        assert lines.pop() == LINKS_FAILED
        assert not w.links, "M3.3: the message goes out without buttons"
    assert LINKS_FAILED not in lines, "M3.3: said once, and only when making the links failed"
    assert lines[-2] == bugs
    line = lines[-1].replace("40.0%", "40%")
    if vitals is None:
        assert line.startswith("Vitals: 0 crashes, ")
        assert line.endswith(", backups 7 of 7, disk 40%.")
    else:
        assert line == vitals


def test_M3_3_a_days_line_that_cannot_be_built_says_so(make: Make) -> None:
    w = make(SLOT)
    w.run_ddl("DROP TABLE health_days")
    lines = w.section()
    assert lines[0] == "Health: running fine"
    assert lines[1] == "Days not read"


def _crashes(*ats: datetime) -> Callable[[World], None]:
    return _all(*(lambda w, at=at: _crash(w.now - at)(w) for at in ats))


def _spy_checks(w: World) -> list[str]:
    ran: list[str] = []
    for name, check in list(w.health.CHECKS.items()):
        w.mp.setitem(
            w.health.CHECKS,
            name,
            lambda ctx, name=name, check=check: ran.append(name) or check(ctx),
        )
    return ran


@pytest.mark.parametrize("on_fly", [False, True])
def test_M3_1_two_crashes_since_0330_store_a_minimal_row_and_run_no_check(
    make: Make, on_fly: bool
) -> None:
    w = make()
    asked: list[str] = []

    def fetch(path: str) -> Any:
        asked.append(path)
        raise M3Failure

    w.mp.setattr(_import("app.github"), "fetch", fetch)
    if on_fly:
        w.mp.setenv("FLY_APP_NAME", "ladle-test")
    _crashes(ist(11, 12), ist(14, 3, 31), ist(14, 3, 40))(w)
    w.must("DELETE FROM events WHERE type = 'heartbeat'")
    ran = _spy_checks(w)

    w.alert_job(ist(14, 3, 45))
    assert w.open_kinds() == {"kitchen_never"}, "M3.1: the alerts are still evaluated"
    assert (ran, asked) == ([], []), "M3.1: no check ran and GitHub wasn't read"
    row = w.day_row()
    assert row["verdict"] == "fault"
    assert _parse(row["created_at"]) == ist(14, 3, 45)
    assert [(f["code"], f["level"], f["params"]) for f in row["findings"]] == [
        ("check_failed", ACT, {"name": CRASH_LOOP, "error": "crashed"}),
        ("crashed", ACT, {"n": 3}),
    ]
    assert (row["findings"][1]["check"], row["findings"][1]["mark"]) == ("memory", F)
    vitals = dict.fromkeys(
        "memory_free_mb memory_min_mb disk_pct backups_ok_7d backups_due_7d backup_bytes".split()
    )
    assert row["vitals"] == vitals | {"crashes_7d": 3} | ({"github": None} if on_fly else {})

    before = w.day_rows()
    w.alert_job(ist(14, 4))
    assert w.day_rows() == before and (ran, asked) == ([], []), "M3.1: once that day"


@pytest.mark.parametrize(
    "ats",
    [(ist(14, 3, 31),), (ist(14, 3, 10), ist(14, 3, 29)), (ist(14, 3, 29), ist(14, 3, 31))],
    ids=["one", "two_before_0330", "one_each_side"],
)
def test_M3_1_fewer_than_two_crashes_since_0330_run_the_checks(
    make: Make, ats: tuple[datetime, ...]
) -> None:
    w = make()
    _crashes(*ats)(w)
    ran = _spy_checks(w)
    w.alert_job(ist(14, 3, 45))
    assert ran == CHECK_ORDER
    row = w.day_row()
    assert (row["vitals"]["memory_free_mb"], row["vitals"]["crashes_7d"]) == (100, len(ats))
    assert "check_failed" not in {f["code"] for f in row["findings"]}


def _spy_message(w: World) -> list[str]:
    """Which of the two parts of the Sunday message were built."""
    built: list[str] = []
    cost_line = _import("app.cost_line")
    for name in ("weekly_section", "draft_links"):
        real = getattr(w.health, name)

        def spy(*args: Any, name: str = name, real: Any = real, **kwargs: Any) -> Any:
            built.append(name)
            return real(*args, **kwargs)

        for module in (w.health, cost_line):
            if hasattr(module, name):
                w.mp.setattr(module, name, spy)
    return built


def test_M3_3_two_crashes_since_the_slot_send_only_the_cost_line_once(make: Make) -> None:
    w = make(SLOT)
    w.error("app.a", ist(17, 9))  # a new bug: it would have a draft link
    _crashes(ist(17, 21, 31), ist(17, 21, 40))(w)
    built = _spy_message(w)
    assert w.sunday(ist(17, 21, 45)) == (
        f"{w.cost_text()}\n\nHealth: not checked, the checks failed. Send /admin."
    )
    assert (built, w.links) == ([], []), "M3.3: neither part is built, no draft link"
    client = FakeTelegram()
    with w.clock.frozen(ist(17, 21, 50)):
        asyncio.run(_import("app.cost_line").send_due(w.db_path, client, w.users()))
    assert client.sends == [], "M3.3: sent once"


def test_M3_3_a_bug_from_a_week_without_the_section_is_in_the_next_message(make: Make) -> None:
    def send(at: datetime) -> tuple[list[str], int, str]:
        """The message's lines, its number of links and its run's outcome."""
        lines = w.sunday(at).splitlines()
        run = w.rows("SELECT * FROM runs WHERE kind = 'cost_weekly' ORDER BY id DESC LIMIT 1")[0]
        assert _parse(run["started_at"]) == at
        return lines, len(w.links), run["outcome"]

    w = make(SLOT)
    first, second, third = (ist(day, 21, 45) for day in (17, 24, 31))
    w.error("app.a", ist(17, 9))
    _crashes(ist(17, 21, 31), ist(17, 21, 40))(w)
    lines, links, outcome = send(first)
    assert lines[-1] == "Health: not checked, the checks failed. Send /admin."
    assert (links, outcome) == (0, "sent_no_health")

    w.fill(first, second)
    w.sql("DELETE FROM runs WHERE kind = 'cost_weekly' AND started_at > ?", _ms(first))
    w.error("app.a", ist(24, 9))  # the same bug, first seen over 7 days ago by now
    new = [f for f in w.findings(WEEK, second) if f.code == "error_new"]
    assert [dict(f.params) for f in new] == [{"n": 1}], "M3.3: he was not told of it yet"
    told = f"- {w.health.text(new[0])}"
    lines, links, outcome = send(second)
    assert told in lines
    assert any(line.startswith("Bugs: 1 new, 1 still happening, ") for line in lines)
    assert (links, outcome) == (1, "sent")

    w.fill(second, third)
    w.sql("DELETE FROM runs WHERE kind = 'cost_weekly' AND started_at > ?", _ms(second))
    w.error("app.a", ist(31, 9))
    lines, links, outcome = send(third)
    assert told not in lines and (links, outcome) == (0, "sent"), "M3.3: told once"


@pytest.mark.parametrize(
    "ats",
    [(ist(17, 21, 31),), (ist(17, 21, 10), ist(17, 21, 29)), (ist(17, 21, 29), ist(17, 21, 31))],
    ids=["one", "two_before_the_slot", "one_each_side"],
)
def test_M3_3_fewer_than_two_crashes_since_the_slot_send_the_section(
    make: Make, ats: tuple[datetime, ...]
) -> None:
    w = make(SLOT)
    w.error("app.a", ist(17, 9))
    _crashes(*ats)(w)
    built = _spy_message(w)
    lines = w.section(ist(17, 21, 45))
    assert lines[0] == "Health: something is broken"  # the crash itself
    assert lines[-1].startswith(f"Vitals: {len(ats)} crashes, ")
    assert sorted(built) == ["draft_links", "weekly_section"] and len(w.links) == 1


# =========================================================================== M3.4 instant alerts


@dataclass(frozen=True)
class AlertCase:
    kind: str
    built: datetime  # the world is healthy up to here
    setup: Callable[[World], Any]
    quiet_at: datetime | None
    raise_at: datetime
    fix: Callable[[World], Any]
    clear_at: datetime


def _errors_at(area: str, *times: datetime) -> Callable[[World], None]:
    return lambda w: w.error(area, *times)


def _good_backup(w: World) -> None:
    w.sql(
        "INSERT OR REPLACE INTO job_slots (job, slot_at, claimed_at, ended_at, outcome)"
        " VALUES ('backup', ?, ?, ?, 'ok')",
        w.slot_at(ist(13, 3)),
        w.claim_at(ist(13, 3)),
        w.claim_at(ist(13, 3, 10)),
    )


ELEVEN = ist(13, 11)  # Wednesday
UPDATE_AREA = "app.bot.update"

ALERT_CASES = {
    "kitchen_never": AlertCase(
        "kitchen_never",
        built=ist(4, 20, 50),
        setup=NO_SCREEN,
        quiet_at=ist(4, 20, 59),
        raise_at=ist(4, 21),
        fix=lambda w: w.beat(ist(4, 21, 10)),
        clear_at=ist(4, 21, 15),
    ),
    "kitchen_failing": AlertCase(
        "kitchen_failing",
        built=ELEVEN,
        setup=_all(
            _errors_at("route:/kitchen/week.json", ist(13, 10, 46)),
            _errors_at("route:/events", ist(13, 10, 50)),
            _errors_at("route:/k/{secret}", ist(13, 10, 56)),
        ),
        quiet_at=None,
        raise_at=ELEVEN,
        fix=lambda w: w.beat(ist(13, 11, 25)),
        clear_at=ist(13, 11, 32),
    ),
    "bot_failing": AlertCase(
        "bot_failing",
        built=ELEVEN,
        setup=_errors_at(UPDATE_AREA, ist(13, 10, 5), ist(13, 10, 30), ist(13, 10, 56)),
        quiet_at=None,
        raise_at=ELEVEN,
        fix=lambda w: w.beat(ist(13, 11, 45)),
        clear_at=ist(13, 11, 47),
    ),
    # The newest good backup is Monday's, ended at 03:01:09.
    "no_backup": AlertCase(
        "no_backup",
        built=ist(13, 2, 55),
        setup=_drop_backups(ist(12)),
        quiet_at=ist(13, 3, 0),
        raise_at=ist(13, 3, 2),
        fix=_good_backup,
        clear_at=ist(13, 3, 15),
    ),
}


@pytest.mark.parametrize("name", list(ALERT_CASES))
def test_M3_4_a_new_alert_goes_to_the_admin_once_raised_and_once_cleared(
    make: Make, name: str
) -> None:
    case = ALERT_CASES[name]
    w = make(case.built)
    w.alert_job(case.built)
    assert w.open_kinds() == set(), "M3.4 baseline: a healthy household has no alert"
    if case.quiet_at is None:  # the two error alerts: two errors are not enough
        areas = {"kitchen_failing": "route:/kitchen", "bot_failing": UPDATE_AREA}
        w.error(areas[case.kind], ist(13, 10, 5), ist(13, 10, 6))
        w.alert_job(ist(13, 10, 7))
        assert w.open_kinds() == set(), "M3.4: two errors are not enough"
        w.sql("DELETE FROM error_counts")
        w.sql("DELETE FROM error_signatures")
        case.setup(w)
    else:
        case.setup(w)
        w.alert_job(case.quiet_at)
        assert w.open_kinds() == set(), f"M3.4: too early at {case.quiet_at}"

    w.alert_job(case.raise_at)
    assert w.open_kinds() == {case.kind}
    raised = w.send_alerts(case.raise_at)
    assert [c for c, _ in raised] == [K_CHAT], f"M3.4: to the admin only; got {raised}"
    assert raised[0][1].startswith("Alert: ")

    w.alert_job(case.raise_at + timedelta(minutes=1))
    assert w.send_alerts(case.raise_at + timedelta(minutes=1)) == [], "M3.4: once raised"

    case.fix(w)
    w.alert_job(case.clear_at)
    assert w.open_kinds() == set()
    cleared = w.send_alerts(case.clear_at)
    assert cleared == [(K_CHAT, raised[0][1].replace("Alert: ", "Cleared: ", 1))]
    assert w.send_alerts(case.clear_at + timedelta(minutes=1)) == [], "M3.4: once cleared"


@pytest.mark.parametrize(
    ("area", "minutes_ago", "kinds"),
    [
        ("route:/kitchen", (14, 7, 1), {"kitchen_failing"}),
        ("route:/kitchen/photo/{dish_id}", (25, 24, 22), {"kitchen_failing"}),  # an old burst
        ("route:/kitchen", (29, 20, 11), set()),  # never 3 within 15 minutes
        ("route:/kitchen", (34, 33, 32), set()),
        ("route:/healthz", (3, 2, 1), set()),
        (UPDATE_AREA, (72, 70, 68), {"bot_failing"}),
        (UPDATE_AREA, (73, 40, 10), set()),  # never 3 within 60 minutes
        (UPDATE_AREA, (80, 79, 78), set()),
        ("app.bot.poller", (3, 2, 1), set()),
    ],
)
def test_M3_4_error_alerts_need_three_close_together_in_their_area(
    make: Make, area: str, minutes_ago: tuple[int, ...], kinds: set[str]
) -> None:
    w = make(ELEVEN)
    w.error(area, *[ELEVEN - timedelta(minutes=m) for m in minutes_ago])
    w.alert_job(ELEVEN)
    assert w.open_kinds() == kinds


def test_M3_4_three_errors_in_the_same_minute_count(make: Make) -> None:
    w = make(ELEVEN)
    w.error("route:/events", *[ELEVEN - timedelta(minutes=5)] * 3)
    w.alert_job(ELEVEN)
    assert w.open_kinds() == {"kitchen_failing"}


def test_M3_4_no_screen_alert_before_any_plan(make: Make) -> None:
    w = make(ELEVEN)
    NO_SCREEN(w)
    w.must("DELETE FROM plans")
    w.alert_job(ELEVEN)
    assert "kitchen_never" not in w.open_kinds()


def test_M3_4_no_good_backup_ever_counts_from_the_first_one_due(make: Make) -> None:
    w = make(ist(6, 2, 50))  # the first was due on the 4th at 03:00
    w.must("UPDATE job_slots SET outcome = 'error:ValueError' WHERE job = 'backup'")
    w.alert_job(ist(6, 2, 59))
    assert "no_backup" not in w.open_kinds()
    w.alert_job(ist(6, 3, 1))
    assert "no_backup" in w.open_kinds()


def _load_i4() -> ModuleType:
    spec = importlib.util.spec_from_file_location("m3_i4_harness", I4 / "harness.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["m3_i4_harness"] = module
    spec.loader.exec_module(module)
    return module


H = _load_i4()


async def _raise(*args: Any, **kwargs: Any) -> Any:
    raise M3Failure


def _failed_message(env: Any, bot: Any, mp: pytest.MonkeyPatch) -> None:
    users = env.mods["poller"].load_users(H.BOT_USERS_RAW)
    bot.poller = env.mods["poller"].Poller(env.db_path, bot.telegram, users, on_text=_raise)
    bot.say(H.raw("help"))


def _failed_tap(env: Any, bot: Any, mp: pytest.MonkeyPatch) -> None:
    users = env.mods["poller"].load_users(H.BOT_USERS_RAW)

    async def on_text(incoming: Any) -> None:
        return None

    bot.poller = env.mods["poller"].Poller(
        env.db_path, bot.telegram, users, on_text=on_text, on_callback=_raise
    )
    bot.tap("c:" + "0" * 16)


def _failed_photo(env: Any, bot: Any, mp: pytest.MonkeyPatch) -> None:
    bot.telegram.download_file = _raise
    bot.photo(H.BILL_VALID_PNG.read_bytes())


def _failed_plan_now(env: Any, bot: Any, mp: pytest.MonkeyPatch) -> None:
    mods, bills = env.mods, bot.bills

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise M3Failure

    mp.setattr(_import("app.week_plan"), "plan_now", broken)
    users = mods["poller"].load_users(H.BOT_USERS_RAW)
    plan = _import("app.bot.plan_now").PlanNow(env.db_path, bot.telegram, users, llm=None)
    bot.proposals.register(plan.spec)
    intent = mods["intent"].Intent(
        env.db_path, bot.llm, bot.telegram, handlers=bot.proposals.handlers()
    )
    bot.poller = mods["poller"].Poller(
        env.db_path,
        bot.telegram,
        users,
        on_text=intent.on_text,
        on_callback=bot.proposals.on_callback,
    )

    async def drain() -> None:
        for source in (bills, plan):
            done = source.drain()
            if inspect.isawaitable(done):
                await done

    bot.bills = SimpleNamespace(drain=drain)
    bot.say(H.raw("plan_now"))
    bot.tap(f"c:{bot.last_pid()}")


def _failed_poll_then_message(env: Any, bot: Any, mp: pytest.MonkeyPatch) -> None:
    working = bot.telegram.get_updates

    async def go() -> None:
        stop = asyncio.Event()

        async def get_updates(offset: int | None, timeout: int) -> list[Any]:
            stop.set()
            raise M3Failure

        bot.telegram.get_updates = get_updates
        await asyncio.wait_for(bot.poller.run(stop), 20)

    with env.mods["clock"].frozen(H.T0):
        asyncio.run(go())
    bot.telegram.get_updates = working
    _failed_message(env, bot, mp)


@pytest.mark.parametrize(
    "fail",
    [_failed_message, _failed_tap, _failed_photo, _failed_plan_now, _failed_poll_then_message],
    ids=["message", "tap", "photo", "plan_now", "a_failed_poll_is_not_one"],
)
def test_M3_4_what_counts_as_a_failed_bot_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail: Callable[..., None]
) -> None:
    env = H.make_env(tmp_path, monkeypatch, "M3")
    bot = H.make_bot(env, "M3")
    errors = _import("app.errors")
    errors.install()
    fail(env, bot, monkeypatch)
    assert errors.flush(env.db_path) >= 1, "M3.4: the failure left no stored error"
    areas = {r["area"]: r["count"] for r in env.rows("SELECT area, count FROM error_signatures")}
    assert areas.get(UPDATE_AREA, 0) == 1, (
        f"M3.4: one failed update is one error with area {UPDATE_AREA}, and a failed poll of "
        f"Telegram is none; got {areas}"
    )


# =========================================================================== M3.5 push budget


OPS = ("kitchen_stale", "cost_50", "capture_missing", "bot_failing", "no_backup")


def _send_alerts(w: World, kinds: tuple[str, ...], at: datetime) -> int:
    with (
        w.clock.frozen(at),
        contextlib.closing(sqlite3.connect(w.db_path)) as conn,
        conn,
    ):
        for kind in kinds:
            assert w.alerts.raise_alert(conn, kind, "Synthetic alert")
    return len(w.send_alerts(at))


def _over_budget(w: World, at: datetime) -> bool:
    with (
        w.clock.frozen(at),
        contextlib.closing(sqlite3.connect(w.db_path)) as conn,
        conn,
    ):
        w.alerts.push_budget(conn)
    return "push_budget" in w.open_kinds()


def test_M3_5_alerts_only_to_admins_do_not_count_toward_the_push_budget(make: Make) -> None:
    w = make(ELEVEN)
    jobs = tuple(f"job_failed:m3_{n}" for n in range(3))
    assert _send_alerts(w, OPS, ELEVEN) == 5
    with w.clock.frozen(ELEVEN + HOUR), contextlib.closing(sqlite3.connect(w.db_path)) as c, c:
        for kind in OPS:
            w.alerts.clear_alert(c, kind)
    assert len(w.send_alerts(ELEVEN + HOUR)) == 5, "their clears are pushes too"
    assert not _over_budget(w, ELEVEN + HOUR), "M3.5: 10 pushes, all to the admin only"

    assert _send_alerts(w, jobs, ELEVEN + 2 * HOUR) == 6
    assert not _over_budget(w, ELEVEN + 2 * HOUR), "M3.5: 3 job alerts each are in the budget"
    assert _send_alerts(w, ("no_plan",), ELEVEN + 3 * HOUR) == 2
    assert _over_budget(w, ELEVEN + 3 * HOUR), "M3.5: a 4th alert to everyone still counts"


def test_M3_5_the_weekly_message_still_counts(make: Make) -> None:
    w = make(SLOT)
    assert _send_alerts(w, tuple(f"job_failed:m3_{n}" for n in range(3)), SLOT) == 6
    assert _send_alerts(w, OPS, SLOT) == 5
    assert not _over_budget(w, SLOT)
    w.sunday()
    assert _over_budget(w, SLOT + timedelta(minutes=1)), "M3.5: cost_weekly is the admin's 4th"


# =========================================================================== M3.6 runbook


@pytest.mark.parametrize("code", sorted({*CODES, *NEW_ALERTS}))
def test_M3_6_every_finding_and_new_alert_has_a_runbook_line(code: str) -> None:
    path = REPO_ROOT / "specs" / "health-runbook.md"
    assert path.exists(), "M3.6: specs/health-runbook.md is missing"
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if f"`{code}`" in ln]
    assert lines, f"M3.6: no runbook line for `{code}`"
    # What it means, and the first thing to do: two parts, each a few words long.
    parts = [
        [p for p in re.split(r"\|| - |: |\. ", ln.split(f"`{code}`", 1)[1]) if len(p.split()) >= 3]
        for ln in lines
    ]
    assert max(map(len, parts)) >= 2, f"M3.6: `{code}` needs a meaning and a first step: {lines}"


PARAMS: dict[str, dict[str, Any]] = {
    code: params
    for case in CASES.values()
    for _check, code, _level, _mark, params in case.want
    if not any(isinstance(v, AnyNumber) for v in params.values())
} | {
    "spend_high": {"usd": 12.26},
    "disk_full": {"pct": 91},
    "date_due": {"name": "a_date", "date": "2027-01-20"},
    "check_failed": {"name": "jobs", "error": "ValueError"},
}


@pytest.mark.parametrize("code", CODES)
def test_M3_6_every_finding_has_a_one_line_text(code: str) -> None:
    health = _import("app.health")
    finding = health.Finding("zz", code, ACT, None, PARAMS[code])
    text = health.text(finding)
    assert text == text.strip() and text and "\n" not in text
    assert len(text.split()) >= 5, f"M3.6: {code} says what it is and what to do: {text!r}"

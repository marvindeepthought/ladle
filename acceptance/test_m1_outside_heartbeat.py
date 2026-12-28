"""M1 Outside heartbeat (GitHub issue #136, specs/issues.md M1): M1.1 to M1.3.

Criteria (the issue's own IDs):
    M1.1  `GET` and `HEAD /alive` answer 200 `ok` when all hold: an `alerts` job slot ended `ok`
          in the last 45 minutes; the bot reached Telegram in the last 10 minutes (5 minutes'
          grace after a start); no alert has waited over 30 minutes to be sent; fewer than 3
          unclean restarts in the last hour; the database can be read. Each one failing alone
          answers 503 `down`.
    M1.2  A kitchen that is offline or never paired doesn't change the answer. The body is only
          `ok` or `down`.
    M1.3  `/healthz` and Fly's check answer as before.

Not here: M1.4 (the uptime check is set up and a real machine stop produces the message) is done
by hand with Kirushanth's OK; it needs his account and the live machine.

Interface contract: tech-design 11.5 (names used: `app.alive.failing`, `app.alerts.oldest_unsent`,
`Poller.reached_at`, `app.state.started_at`, `app.state.telegram_at`), with 6.10 (`Scheduler`,
`job_slots`), 8.1 (poller), 9 (route roles), 11.2 (alerts), 11.3 (/healthz), 11.4 (`start_boot`).

Test-author choices where the contract is open (stated so a reviewer can check them):
- Most tests boot the app with no bot secrets and a scheduler that never gets the lease, then
  set `app.state.started_at` and `app.state.telegram_at` (the contract's seam) and send the
  request inside `clock.frozen`. The tests named `running_app` leave both to the app.
- State is made by the code that makes it in prod, so stored times have their real format: slots
  by `Scheduler` with a stand-in `run_job`, alerts by `raise_alert` / `clear_alert` /
  `send_pending`, restarts by `errors.start_boot` with no stop.
- Limits are tested a minute either side, never at the exact limit, which the contract leaves
  open.
- A failing code is looked for in the message of any `app.*` log record of the request.

Every Telegram call goes to a fake; no model call, no network. All data is synthetic.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import os
import secrets
import sqlite3
import sys
import time
import tomllib
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DB_ENV = "LADLE_DB_PATH"
IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2027, 1, 6, 12, 7, tzinfo=IST)  # a Wednesday, inside the kitchen's window
UP, DOWN = (200, "ok"), (503, "down")
HEALTHY, OFFLINE = (200, "ok"), (503, "kitchen offline")
CODES = ("alert_job", "telegram", "unsent_alert", "crashes", "database")
MARKER = "m1-marker-quillpod"

USER, CHAT = 7_100_000_021, 7_100_000_021
BOT_USERS_RAW = json.dumps(
    [{"user_id": USER, "chat_id": CHAT, "role": "k", "admin": True, "told_cook": False}]
)


class M1Failure(Exception):
    pass


def ago(**kw: float) -> datetime:
    return NOW - timedelta(**kw)


def _import(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"M1: cannot import {name} (tech-design 11.5): {exc!r}")


class IdleScheduler:
    """Stands in for the scheduler in app.main; it never gets the lease."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def run(self, stop: Any, *args: Any, **kwargs: Any) -> None:
        while not stop.is_set():
            await asyncio.sleep(0.02)


class FakeTelegram:
    """Answers every client call with nothing, or fails every one while `broken`."""

    broken = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.under_chat: dict[int, str] = {}  # M5 (tech-design 11.8)

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        await asyncio.sleep(0.02)
        if type(self).broken:
            raise M1Failure
        return []

    async def send_message(self, chat_id: int, text: str) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        async def noop(*args: Any, **kwargs: Any) -> None:
            return None

        return noop


class Env:
    def __init__(self, db_path: Path, client: Any, scheduler: Any) -> None:
        self.db_path, self.client, self._scheduler = db_path, client, scheduler
        self.clock = _import("app.clock")

    @contextlib.contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            yield conn

    def dump(self) -> list[str]:
        with self.conn() as conn:
            return list(conn.iterdump())

    # --- what the five conditions read

    def slot(self, at: datetime, raises: BaseException | None = None) -> None:
        """Every job due at `at` runs once, through the scheduler; `alerts` may fail."""

        def run_job(name: str, *args: Any, **kwargs: Any) -> None:
            if name == "alerts" and raises is not None:
                raise raises

        with self.clock.frozen(at):
            assert "alerts" in self._scheduler(self.db_path, run_job=run_job).tick()

    def reached(self, at: datetime | None) -> None:
        self.client.app.state.telegram_at = lambda: at

    def started(self, at: datetime) -> None:
        self.client.app.state.started_at = at

    def raise_alert(self, at: datetime, kind: str = "kitchen_offline") -> None:
        with self.clock.frozen(at), self.conn() as conn:
            assert _import("app.alerts").raise_alert(conn, kind, "synthetic") is True

    def clear_alert(self, at: datetime, kind: str = "kitchen_offline", **kw: Any) -> None:
        with self.clock.frozen(at), self.conn() as conn:
            assert _import("app.alerts").clear_alert(conn, kind, **kw) is True

    def send(self, at: datetime) -> int:
        users = _import("app.bot.poller").load_users(BOT_USERS_RAW)
        with self.clock.frozen(at):
            coro = _import("app.alerts").send_pending(self.db_path, FakeTelegram(), users)
            return int(asyncio.run(coro))

    def crash(self, at: datetime) -> None:
        """A start whose previous run (at first the app under test) never stopped cleanly."""
        with self.clock.frozen(at):
            _import("app.errors").start_boot(self.db_path)

    def all_up(self) -> None:
        self.slot(ago(minutes=7))
        self.started(ago(days=2))
        self.reached(ago(minutes=1))

    # --- requests

    def request(self, method: str, path: str, at: datetime, **kw: Any) -> Any:
        with self.clock.frozen(at):
            return self.client.request(method, path, **kw)

    def get(self, path: str = "/alive", at: datetime = NOW, **kw: Any) -> tuple[int, str]:
        response = self.request("GET", path, at, **kw)
        return response.status_code, response.text

    def heartbeat(self, at: datetime) -> None:
        raw = {
            "event_id": str(uuid.uuid4()),
            "type": "heartbeat",
            "device_role": "kitchen",
            "app_version": "0.0.0-test",
            "device_ts": at.isoformat(),
            "device_id": "kitchen-test-1",
            "payload": {"cache_age_s": 60, "online": True},
        }
        with self.clock.frozen(at), self.conn() as conn:
            _import("app.events").record(conn, raw)


@contextlib.contextmanager
def _booted(
    db_path: Path, monkeypatch: pytest.MonkeyPatch, *, bot: bool = False, lease: bool = False
) -> Iterator[Env]:
    for name in ("ANTHROPIC_API_KEY", "LADLE_RESTORE", "LADLE_DRY_RUN", "FLY_APP_NAME"):
        monkeypatch.delenv(name, raising=False)
    for name, value in (("TELEGRAM_BOT_TOKEN", "m1-not-a-token"), ("BOT_USERS", BOT_USERS_RAW)):
        if bot:
            monkeypatch.setenv(name, value)
        else:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(DB_ENV, str(db_path))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(_import("app.bot.telegram"), "PTBClient", FakeTelegram)
    sched = _import("app.scheduler")
    real = sched.Scheduler
    if not lease:
        monkeypatch.setattr(sched, "Scheduler", IdleScheduler)
    main = _import("app.main")
    from fastapi.testclient import TestClient

    with TestClient(main.app, base_url="https://testserver", follow_redirects=False) as client:
        yield Env(db_path, client, real)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    monkeypatch.setenv("KITCHEN_SECRET", secrets.token_hex(32))
    with _booted(tmp_path / "ladle.db", monkeypatch) as e:
        yield e


# =========================================================================== M1.1 each condition


def _no_alert_job(env: Env) -> None:
    with env.conn() as conn:
        conn.execute("DELETE FROM job_slots")


def _break_database(env: Env) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{env.db_path}{suffix}").unlink(missing_ok=True)
    env.db_path.write_bytes(b"M1 test: this is not a SQLite database file. " * 200)


BREAKS: dict[str, Callable[[Env], None]] = {
    "alert_job": _no_alert_job,
    "telegram": lambda env: env.reached(ago(minutes=11)),
    "unsent_alert": lambda env: env.raise_alert(ago(minutes=31)),
    "crashes": lambda env: [env.crash(ago(minutes=m)) for m in (50, 30, 10)] and None,
    "database": _break_database,
}


@pytest.mark.parametrize("code", CODES)
def test_M1_1_each_condition_failing_alone_answers_down(
    env: Env, caplog: pytest.LogCaptureFixture, code: str
) -> None:
    env.all_up()
    up = env.request("GET", "/alive", NOW)
    assert (up.status_code, up.text) == UP, "M1.1: all five conditions hold"
    assert env.request("HEAD", "/alive", NOW).status_code == 200

    BREAKS[code](env)
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    down = env.request("GET", "/alive", NOW)
    logged = " ".join(r.getMessage() for r in caplog.records if r.name.split(".")[0] == "app")
    assert (down.status_code, down.text) == DOWN, f"M1.1: only {code} fails"
    head = env.request("HEAD", "/alive", NOW)
    assert (head.status_code, head.content) == (503, b"")
    for response in (up, down, head):
        assert response.headers["content-type"].startswith("text/plain")
        assert response.headers["cache-control"] == "no-store"
        assert "set-cookie" not in response.headers

    assert code in logged, f"M1.1: the failing code goes to the host log, got {logged!r}"
    others = [c for c in CODES if c not in (code, "database") and c in logged]
    assert not others, f"M1.1: {others} logged though only {code} fails"
    assert str(env.db_path) not in caplog.text


def test_M1_1_alert_job_needs_an_ok_end_in_the_last_45_minutes(env: Env) -> None:
    env.all_up()
    _no_alert_job(env)
    assert env.get() == DOWN, "M1.1: the alerts job never ran"
    env.slot(ago(minutes=46))
    assert env.get() == DOWN, "M1.1: ended ok 46 minutes ago"
    env.slot(ago(minutes=30), raises=M1Failure())
    assert env.get() == DOWN, "M1.1: the other jobs ended ok, alerts ended in an error"
    _no_alert_job(env)
    env.slot(ago(minutes=44))
    env.slot(ago(minutes=10), raises=M1Failure())
    assert env.get() == UP, "M1.1: one ok end 44 minutes ago is enough"


def test_M1_1_alert_job_is_timed_by_its_end_and_must_have_ended(env: Env) -> None:
    env.all_up()
    _no_alert_job(env)
    scheduler = env._scheduler(env.db_path, run_job=lambda *a, **k: None)
    with env.clock.frozen(ago(minutes=50)):
        (slot,) = [s for s in scheduler.claim_due() if s.job == "alerts"]
    assert env.get() == DOWN, "M1.1: a slot still running has not ended ok"
    with env.clock.frozen(ago(minutes=40)):
        assert scheduler.run_slot(slot) == "ok"
    assert env.get() == UP, "M1.1: claimed 50 minutes ago, ended ok 40 minutes ago"


def test_M1_1_telegram_10_minutes_or_5_minutes_after_a_start(env: Env) -> None:
    env.all_up()
    old = ago(days=1)
    cases: list[tuple[datetime, datetime | None, tuple[int, str]]] = [
        (old, ago(minutes=9), UP),
        (old, ago(minutes=11), DOWN),
        (old, None, DOWN),
        (ago(minutes=4), None, UP),
        (ago(minutes=6), None, DOWN),
        (ago(minutes=4), ago(minutes=11), UP),
        (ago(minutes=6), ago(minutes=5), UP),
    ]
    got = []
    for started, reached, _ in cases:
        env.started(started)
        env.reached(reached)
        got.append(env.get())
    assert got == [want for *_, want in cases]


def test_M1_1_grace_after_a_start_covers_only_telegram(env: Env) -> None:
    env.started(ago(minutes=1))
    env.reached(None)
    assert env.get() == DOWN, "M1.1: no alerts job has ended ok"
    env.slot(ago(minutes=20))
    assert env.get() == UP


def test_M1_1_unsent_raise_or_clear_waits_at_most_30_minutes(env: Env) -> None:
    env.all_up()
    env.raise_alert(ago(minutes=29))
    assert env.get() == UP, "M1.1: a raise has waited 29 minutes"
    assert env.get(at=NOW + timedelta(minutes=2)) == DOWN, "M1.1: 31 minutes"
    assert env.send(NOW) == 1
    env.reached(NOW + timedelta(minutes=6))
    assert env.get(at=NOW + timedelta(minutes=8)) == UP, "M1.1: sent; however old, it is quiet"

    env.clear_alert(NOW - timedelta(minutes=22))
    assert env.get(at=NOW + timedelta(minutes=7)) == UP, "M1.1: a clear counts from cleared_at"
    assert env.get(at=NOW + timedelta(minutes=9)) == DOWN, "M1.1: a clear unsent for 31 minutes"
    assert env.send(NOW + timedelta(minutes=9)) == 1
    assert env.get(at=NOW + timedelta(minutes=9)) == UP


def test_M1_1_an_alert_that_will_never_be_sent_does_not_count(env: Env) -> None:
    env.all_up()
    env.raise_alert(ago(hours=3), "bot_loop")
    env.clear_alert(ago(hours=2), "bot_loop")  # cleared before its raise was sent
    assert env.get() == UP
    env.raise_alert(ago(hours=3), "no_plan")
    assert env.send(ago(hours=3)) == 1
    env.clear_alert(ago(hours=2), "no_plan", quiet=True)
    assert env.get() == UP


def test_M1_1_three_unclean_restarts_in_the_last_hour(env: Env) -> None:
    env.all_up()
    for minutes in (61, 40, 20):
        env.crash(ago(minutes=minutes))
    assert env.get() == UP, "M1.1: two in the last hour, one just before it"
    errors = _import("app.errors")
    with env.clock.frozen(ago(minutes=15)):
        errors.stop_boot(env.db_path, errors.start_boot(env.db_path))  # one more, then a clean stop
        clean = errors.start_boot(env.db_path)
        errors.stop_boot(env.db_path, clean)
    assert env.get() == DOWN, "M1.1: three in the last hour"
    assert env.get(at=NOW) == DOWN


def test_M1_1_a_clean_restart_is_not_a_crash(env: Env) -> None:
    env.all_up()
    errors = _import("app.errors")
    env.crash(ago(minutes=30))
    with env.conn() as conn:
        (last,) = conn.execute("SELECT MAX(id) FROM boots").fetchone()
    for minutes in (25, 20, 15, 10):
        with env.clock.frozen(ago(minutes=minutes)):
            errors.stop_boot(env.db_path, last)
            last = errors.start_boot(env.db_path)
    assert env.get() == UP, "M1.1: one crash and four clean restarts"


def test_M1_1_a_missing_database_is_down_and_stays_missing(env: Env) -> None:
    env.all_up()
    assert env.get() == UP
    for path in list(env.db_path.parent.glob("ladle.db*")):
        path.unlink()
    assert env.get() == DOWN
    assert not env.db_path.exists(), "M1.1: opened read only, so a restore still runs (11.1)"


def test_M1_1_the_check_writes_nothing(env: Env) -> None:
    env.all_up()
    before = env.dump()
    assert env.get() == UP
    env.raise_alert(ago(hours=1))
    broken = env.dump()
    assert env.get() == DOWN
    assert env.dump() == broken and len(broken) == len(before) + 1


# --- the interface


def _failing(env: Env, now: datetime, started: datetime, reached: datetime | None) -> list[str]:
    with env.conn() as conn:
        out = _import("app.alive").failing(conn, now, started_at=started, telegram_at=reached)
        assert not conn.in_transaction, "M1.1: failing is read only"
    return list(out)


def test_M1_1_failing_lists_the_codes_in_order(env: Env) -> None:
    now, started = NOW.astimezone(UTC), ago(days=1).astimezone(UTC)
    assert _failing(env, now, started, None) == ["alert_job", "telegram"]
    env.raise_alert(ago(minutes=31))
    for minutes in (30, 20, 10):
        env.crash(ago(minutes=minutes))
    assert _failing(env, now, started, None) == list(CODES[:4])
    env.slot(ago(minutes=5))
    assert _failing(env, now, started, ago(minutes=1)) == ["unsent_alert", "crashes"]
    assert _failing(env, now, ago(minutes=1), None) == ["unsent_alert", "crashes"]
    env.send(NOW)
    assert _failing(env, NOW, started, now) == ["crashes"], "any offset is the same instant"
    assert _failing(env, now + timedelta(minutes=35), started, NOW + timedelta(minutes=35)) == []


def test_M1_1_oldest_unsent_agrees_with_what_send_pending_sends(env: Env) -> None:
    def oldest() -> datetime | None:
        with env.conn() as conn:
            value: datetime | None = _import("app.alerts").oldest_unsent(conn)
        assert value is None or value.tzinfo is not None
        return value

    def is_about(at: datetime) -> bool:
        value = oldest()
        return value is not None and abs(value - at) < timedelta(seconds=1)

    assert oldest() is None and env.send(NOW) == 0
    env.raise_alert(ago(hours=5), "no_plan")
    assert is_about(ago(hours=5))
    assert env.send(ago(hours=5)) == 1
    assert oldest() is None, "a sent raise waits for nothing"

    env.raise_alert(ago(hours=2), "cost_50")
    env.clear_alert(ago(hours=1), "no_plan")
    assert is_about(ago(hours=2)), "a clear waits from cleared_at, not from its raise"
    env.raise_alert(ago(hours=4), "bot_loop")
    assert is_about(ago(hours=4)), "the longest wait, not the newest row"
    env.clear_alert(ago(hours=3), "bot_loop")
    assert is_about(ago(hours=2)), "cleared before its raise was sent: never sent"
    assert env.send(NOW) == 2
    assert oldest() is None and env.send(NOW) == 0


def test_M1_1_poller_reached_at_moves_only_when_get_updates_returned(env: Env) -> None:
    telegram, poller_mod = _import("app.bot.telegram"), _import("app.bot.poller")
    seen: list[datetime | None] = []

    async def on_text(incoming: Any) -> None:
        seen.append(poller.reached_at)

    client = FakeTelegram()
    users = poller_mod.load_users(BOT_USERS_RAW)
    poller = poller_mod.Poller(env.db_path, client, users, on_text=on_text)
    assert getattr(poller, "reached_at", "missing") is None, "M1.1: None before the first call"

    def poll(at: datetime, answer: Any) -> None:
        async def get_updates(offset: int | None, timeout: int) -> list[Any]:
            if isinstance(answer, BaseException):
                raise answer
            return list(answer)

        client.get_updates = get_updates  # type: ignore[method-assign]
        with env.clock.frozen(at), contextlib.suppress(M1Failure):
            asyncio.run(poller.poll_once(timeout=0))

    poll(ago(minutes=50), M1Failure())
    assert poller.reached_at is None
    poll(ago(minutes=40), [])
    assert poller.reached_at == ago(minutes=40), "M1.1: an empty answer reached Telegram"
    poll(ago(minutes=30), M1Failure())
    assert poller.reached_at == ago(minutes=40), "M1.1: a failed call leaves it as it was"
    update = telegram.Update(
        update_id=1, user_id=USER, chat_id=CHAT, chat_type="private", text="today", sent_at=NOW
    )
    poll(ago(minutes=20), [update])
    assert poller.reached_at == ago(minutes=20)
    assert seen == [ago(minutes=20)], "M1.1: set when the call returns, before the updates"


# --- the running app sets started_at and telegram_at itself


def test_M1_1_running_app_with_a_bot_follows_the_last_get_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(FakeTelegram, "broken", False)
    minute = timedelta(minutes=1)
    with _booted(tmp_path / "ladle.db", monkeypatch, bot=True, lease=True) as env:
        state, base = env.client.app.state, env.clock.now()
        assert abs(state.started_at - base) < minute
        deadline = time.monotonic() + 10
        while state.telegram_at() is None:
            assert time.monotonic() < deadline, "M1.1: telegram_at never moved while polling"
            time.sleep(0.02)
        monkeypatch.setattr(FakeTelegram, "broken", True)
        time.sleep(0.3)  # a call already going may still return
        reached = state.telegram_at()
        assert abs(reached - base) < minute
        env.slot(base)
        assert env.get(at=reached + 9 * minute) == UP, "past the grace: the poller counts"
        assert env.get(at=reached + 11 * minute) == DOWN, "Telegram unreachable for 11 minutes"


@pytest.mark.parametrize("why", ["no_bot_secrets", "no_lease", "telegram_never_answers"])
def test_M1_1_running_app_without_a_working_bot_is_down_after_5_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    monkeypatch.setattr(FakeTelegram, "broken", True)
    bot, lease = why != "no_bot_secrets", why != "no_lease"
    with _booted(tmp_path / "ladle.db", monkeypatch, bot=bot, lease=lease) as env:
        time.sleep(0.3)
        started = env.client.app.state.started_at
        assert env.client.app.state.telegram_at() is None
        env.slot(started)
        assert env.get(at=started + timedelta(minutes=4)) == UP, "the grace after a start"
        assert env.get(at=started + timedelta(minutes=6)) == DOWN


# =========================================================================== M1.2 not the kitchen


def test_M1_2_an_offline_or_never_paired_kitchen_changes_nothing(env: Env) -> None:
    env.all_up()
    assert env.get() == UP, "M1.2: never paired"
    env.heartbeat(ago(hours=3))
    env.raise_alert(ago(hours=1))
    assert env.send(ago(hours=1)) == 1
    assert env.get("/healthz") == OFFLINE, "M1.2 setup: the kitchen is offline"
    assert env.get() == UP, "M1.2: an offline kitchen, alert sent, is not an outage of the alerts"
    env.reached(None)
    env.heartbeat(ago(minutes=1))
    assert env.get("/healthz") == HEALTHY
    assert env.get() == DOWN, "M1.2: a live kitchen does not hide a dead alert path"


def test_M1_2_public_and_the_same_for_everyone(env: Env) -> None:
    env.all_up()
    probe = {"X-Ladle-Probe": "fly"}
    assert [env.get(), env.get(headers=probe)] == [UP, UP], "M1.2: no auth needed"
    paired = env.client.get(f"/k/{os.environ['KITCHEN_SECRET']}")
    assert paired.status_code == 303, "M1.2 setup: pairing"
    assert env.get() == UP, "M1.2: a kitchen cookie is ignored (public route)"
    env.raise_alert(ago(hours=1), f"job_failed:{MARKER}")
    query = {"why": "1"}
    answers = [env.get(), env.get(headers=probe), env.get(params=query)]
    env.client.cookies.clear()
    answers.append(env.get(headers={"Accept": "application/json"}))
    assert answers == [DOWN] * 4, "M1.2: the body is only `down`, whoever asks"


# =========================================================================== M1.3 /healthz


def test_M1_3_healthz_and_flys_check_answer_as_before(env: Env) -> None:
    probe = {"X-Ladle-Probe": "fly"}
    env.reached(None)
    env.started(ago(days=1))
    env.raise_alert(ago(hours=1))
    for minutes in (30, 20, 10):
        env.crash(ago(minutes=minutes))
    assert env.get() == DOWN
    assert env.get("/healthz") == HEALTHY, "M1.3: /healthz does not follow /alive"
    assert env.get("/healthz", headers=probe) == HEALTHY

    env.heartbeat(ago(hours=3))
    assert env.get("/healthz") == OFFLINE
    assert env.get("/healthz", headers=probe) == HEALTHY

    _break_database(env)
    assert env.get() == DOWN
    assert env.get("/healthz") == (503, "unavailable")
    assert env.get("/healthz", headers=probe) == HEALTHY

    service = tomllib.loads((REPO_ROOT / "fly.toml").read_text(encoding="utf-8"))["http_service"]
    assert [(c["path"], c["headers"]) for c in service["checks"]] == [("/healthz", probe)]

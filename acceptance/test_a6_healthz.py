"""A2 Heartbeat and /healthz (GitHub issue #43, specs/issues.md A2).

Criterion (prd 12):
    A6  /healthz returns 503 when the last heartbeat is over 2 hours old inside 8 AM to 9 PM,
        200 outside it.

Interface contract: specs/tech-design.md 11.3 (with prd 9, tech-design 8 (routes), 9 (route
roles, kitchen pairing), 11.2 (`kitchen_offline`), 6.1 (fake clock), and F2's event store).
These tests use only the names it lists:

    GET /healthz        `public`: no auth, no cookie, fixed text body only.
                        No `X-Ladle-Probe` header: 503 `kitchen offline` exactly when, at
                        `clock.now()`, the IST time is from 10:00 to 21:00, at least one
                        `heartbeat` event was ever stored, and the newest one by `server_ts`
                        is 2 hours old or more; otherwise 200 `ok`. Database unreadable:
                        503 `unavailable` (error type logged, never the path).
                        `X-Ladle-Probe: fly`: 200 `ok` whenever the process answers, without
                        reading the database. Writes no event.
    app.alerts.kitchen_offline(conn, now_utc) -> bool
                        the one function deciding it for /healthz and the alerts job.
    fly.toml            the check on /healthz sends `X-Ladle-Probe: fly`.

Plus F5's `app.clock.frozen`, F2's `app.events.record` and `POST /events`, K1's pairing
(`KITCHEN_SECRET`, `GET /k/{secret}`) and the `events` table.

Test-author choices where the contract is open (stated so a reviewer can check them):
- The app is booted as the other acceptance tests do (`app.main.app` with LADLE_DB_PATH on a
  temp file, inside `TestClient`); TELEGRAM_BOT_TOKEN and BOT_USERS are unset, so neither the
  poller nor the alerts loop runs. Requests are made inside `clock.frozen(...)`: the frozen
  time is a contextvar and reaches the endpoint through TestClient (checked locally with the
  pinned starlette and anyio, both sync and async endpoints).
- Heartbeats are written with `events.record` under `clock.frozen`, so `server_ts` is the fake
  time; one test sends them through `POST /events` from a paired client, the kitchen's path.
- Exact boundaries (2 hours, 10:00, 21:00) are not tested; a minute either side is. prd 12
  says "over 2 hours", tech-design 11.3 "2 hours or more": the tests agree with both.
- "Inside 8 AM to 9 PM" is read as tech-design 11.3 reads it: the 2-hour gap must lie inside
  the window, so a heartbeat at 07:00 still answers 200 at 09:30 and 503 only from 10:00.
- Bodies are compared after stripping surrounding whitespace.
- "Database unreadable" is made by overwriting the database file with bytes that are not a
  SQLite file (and removing any -wal/-shm files) while the app runs; the test checks that its
  own new connection fails on it first. tech-design 11.3 says /healthz reads `events` on
  every request, so the app sees the damage on the next request.
- Not checked here (stated in the PR): that Fly accepts `headers` in `[[http_service.checks]]`
  (known-limits.md; needs `fly config validate`, which agents don't run) and the external
  uptime checker (Gate D).

Everything runs in-process on a temp DB; no model, Telegram or TTS call, no network (the H7
plugin would fail the run). The kitchen secret is made at runtime; all data is synthetic.
"""

from __future__ import annotations

import importlib
import logging
import secrets
import sqlite3
import sys
import tomllib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FLY_TOML = REPO_ROOT / "fly.toml"
DB_ENV = "LADLE_DB_PATH"
SECRET_ENV = "KITCHEN_SECRET"  # noqa: S105 (the variable name, not a secret)
COOKIE = "ladle_kitchen"
BASE_URL = "https://testserver"
PROBE_HEADER = "X-Ladle-Probe"
IST = timezone(timedelta(hours=5, minutes=30))

OK = (200, "ok")
OFFLINE = (503, "kitchen offline")
UNAVAILABLE = (503, "unavailable")


def ist(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=IST)


# Wednesday 16 and Thursday 17 December 2026 (synthetic dates).
WED, THU = (2026, 12, 16), (2026, 12, 17)


def _import(name: str, what: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"A6: cannot import {name} ({what}): {exc!r}")


def _heartbeat_raw(device_at: datetime) -> dict[str, Any]:
    return {
        "event_id": str(uuid.uuid4()),
        "type": "heartbeat",
        "device_role": "kitchen",
        "app_version": "0.0.0-test",
        "device_ts": device_at.isoformat(),
        "device_id": "kitchen-test-1",
        "payload": {"cache_age_s": 60, "online": True},
    }


@dataclass
class Env:
    db_path: Path
    client: Any

    @property
    def clock(self) -> ModuleType:
        return _import("app.clock", "the fake clock, F5")

    @property
    def events(self) -> ModuleType:
        return _import("app.events", "the event store, F2")

    @property
    def alerts(self) -> ModuleType:
        return _import("app.alerts", "alerts, tech-design 11.2 and 11.3")

    def heartbeat(self, server_at: datetime, device_at: datetime | None = None) -> None:
        """Store one heartbeat whose server_ts is `server_at` (F2 sets it from the clock)."""
        raw = _heartbeat_raw(device_at or server_at)
        conn = sqlite3.connect(self.db_path)
        try:
            with self.clock.frozen(server_at), conn:
                self.events.record(conn, raw)
        finally:
            conn.close()

    def healthz(self, at: datetime, probe: str | None = None) -> Any:
        headers = {PROBE_HEADER: probe} if probe is not None else {}
        with self.clock.frozen(at):
            return self.client.get("/healthz", headers=headers)

    def answer(self, at: datetime, probe: str | None = None) -> tuple[int, str]:
        response = self.healthz(at, probe)
        return response.status_code, response.text.strip()

    def event_count(self) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        finally:
            conn.close()


@contextmanager
def _booted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str) -> Iterator[Env]:
    for name in ("TELEGRAM_BOT_TOKEN", "BOT_USERS", "ANTHROPIC_API_KEY", "LADLE_RESTORE"):
        monkeypatch.delenv(name, raising=False)
    db_path = tmp_path / "ladle.db"
    monkeypatch.setenv(DB_ENV, str(db_path))
    monkeypatch.setenv(SECRET_ENV, secret)
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    main = _import("app.main", "the F1 app")
    from fastapi.testclient import TestClient

    with TestClient(main.app, base_url=BASE_URL, follow_redirects=False) as client:
        yield Env(db_path, client)


@pytest.fixture
def secret() -> str:
    return secrets.token_hex(32)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str) -> Iterator[Env]:
    with _booted(tmp_path, monkeypatch, secret) as e:
        yield e


def _expect(env: Env, cases: list[tuple[datetime, tuple[int, str]]], why: str) -> None:
    got = {at.strftime("%a %H:%M"): env.answer(at) for at, _ in cases}
    want = {at.strftime("%a %H:%M"): expected for at, expected in cases}
    assert got == want, f"A6: {why}: /healthz answers (IST time: (status, body)) differ"


# --- 503 inside the window, 200 outside it ------------------------------------------------


def test_A6_503_when_last_heartbeat_over_2_hours_old_inside_the_window(env: Env) -> None:
    env.heartbeat(ist(*WED, 8, 30))
    _expect(
        env,
        [
            (ist(*WED, 8, 45), OK),
            (ist(*WED, 10, 29), OK),  # 1 h 59 min
            (ist(*WED, 10, 31), OFFLINE),  # 2 h 01 min, inside 8 AM to 9 PM
            (ist(*WED, 14, 0), OFFLINE),
            (ist(*WED, 20, 59), OFFLINE),
        ],
        "last heartbeat 08:30",
    )


def test_A6_200_outside_8am_to_9pm_even_with_an_old_heartbeat(env: Env) -> None:
    env.heartbeat(ist(*WED, 18, 30))
    _expect(
        env,
        [
            (ist(*WED, 20, 29), OK),
            (ist(*WED, 20, 31), OFFLINE),
            (ist(*WED, 21, 1), OK),  # after 9 PM: the overnight gap never counts
            (ist(*WED, 23, 59), OK),
            (ist(*THU, 3, 0), OK),
            (ist(*THU, 7, 59), OK),
            (ist(*THU, 9, 59), OK),  # only 1 h 59 min of the window has passed
            (ist(*THU, 10, 1), OFFLINE),  # 2 h 01 min of the window with no heartbeat
        ],
        "last heartbeat Wed 18:30",
    )


def test_A6_only_the_gap_inside_the_window_counts(env: Env) -> None:
    env.heartbeat(ist(*WED, 7, 0))  # before 8 AM
    _expect(
        env,
        [
            (ist(*WED, 9, 30), OK),  # 2 h 30 min old, but only 1 h 30 min inside the window
            (ist(*WED, 9, 59), OK),
            (ist(*WED, 10, 1), OFFLINE),
        ],
        "last heartbeat 07:00",
    )


def test_A6_a_kitchen_sending_every_15_minutes_is_200_until_it_stops(env: Env) -> None:
    """Alive from 08:00 to 15:00, then silent: 200 while it beats, 503 from 17:00 to 21:00."""
    beat, last_beat = ist(*WED, 8, 0), ist(*WED, 15, 0)
    at = ist(*WED, 7, 7)
    got: dict[str, tuple[int, str]] = {}
    want: dict[str, tuple[int, str]] = {}
    while at <= ist(*WED, 23, 7):
        while beat <= min(at, last_beat):  # only heartbeats already received by `at`
            env.heartbeat(beat)
            beat += timedelta(minutes=15)
        got[f"{at:%H:%M}"] = env.answer(at)
        silent_2h = at - last_beat >= timedelta(hours=2)
        want[f"{at:%H:%M}"] = OFFLINE if silent_2h and at < ist(*WED, 21, 0) else OK
        at += timedelta(minutes=15)
    assert got == want, "A6: a kitchen beating every 15 minutes until 15:00 (IST: answer)"


def test_A6_a_kitchen_that_never_sent_a_heartbeat_answers_200(env: Env) -> None:
    """A new install that never paired is not offline; its first heartbeat starts the clock."""
    assert env.answer(ist(*WED, 12, 0)) == OK, "A6: no heartbeat ever (never paired) is not 503"
    assert env.answer(ist(*WED, 20, 0)) == OK, "A6: no heartbeat ever (never paired) is not 503"
    env.heartbeat(ist(*WED, 12, 30))
    assert env.answer(ist(*WED, 14, 29)) == OK, "A6: first heartbeat 1 h 59 min ago"
    assert env.answer(ist(*WED, 14, 31)) == OFFLINE, "A6: first heartbeat 2 h 01 min ago"


def test_A6_newest_heartbeat_is_found_by_server_ts(env: Env) -> None:
    env.heartbeat(ist(*WED, 11, 0))
    # Stored later, but received earlier: it must not hide the 11:00 one.
    env.heartbeat(ist(*WED, 9, 0), device_at=ist(*WED, 9, 0))
    assert env.answer(ist(*WED, 12, 30)) == OK, "A6: newest by server_ts is 11:00 (1 h 30 min)"
    assert env.answer(ist(*WED, 13, 1)) == OFFLINE, "A6: newest by server_ts is 11:00 (2 h 01)"
    # A device clock claiming "now" does not make an old receipt fresh.
    env.heartbeat(ist(*WED, 10, 0), device_at=ist(*WED, 13, 4))
    assert env.answer(ist(*WED, 13, 5)) == OFFLINE, (
        "A6: a heartbeat is timed by server_ts, not device_ts (tech-design 11.2, 11.3)"
    )


def test_A6_a_heartbeat_posted_by_the_kitchen_turns_503_back_to_200(env: Env, secret: str) -> None:
    env.heartbeat(ist(*WED, 8, 30))
    assert env.answer(ist(*WED, 14, 0)) == OFFLINE, "A6: 5 h 30 min without a heartbeat"

    paired = env.client.get(f"/k/{secret}")
    assert paired.status_code == 303, f"A6 setup: pairing answered {paired.status_code}"
    raw = _heartbeat_raw(ist(*WED, 14, 1))
    with env.clock.frozen(ist(*WED, 14, 1)):
        posted = env.client.post("/events", json={"events": [raw]})
    assert posted.status_code in (200, 201, 202, 204), (
        f"A6 setup: POST /events heartbeat answered {posted.status_code}"
    )
    assert env.answer(ist(*WED, 14, 2)) == OK, (
        "A6: /healthz still 503 after the kitchen's heartbeat; it must read events per request"
    )


# --- what the answer holds ----------------------------------------------------------------


def _set_cookies(response: Any) -> list[str]:
    return [v for k, v in response.headers.multi_items() if k.lower() == "set-cookie"]


def test_A6_answer_is_fixed_text_with_no_cookie_and_no_event(env: Env) -> None:
    env.client.cookies.clear()
    env.heartbeat(ist(*WED, 8, 30))
    before = env.event_count()
    for at, expected in ((ist(*WED, 9, 0), OK), (ist(*WED, 12, 0), OFFLINE)):
        response = env.healthz(at)
        assert (response.status_code, response.text.strip()) == expected, (
            f"A6: /healthz at {at:%H:%M} answered {response.status_code} {response.text[:80]!r}"
        )
        assert not _set_cookies(response), "A6: /healthz must set no cookie (tech-design 11.3)"
        assert str(env.db_path) not in response.text, "A6: /healthz body leaks the DB path"
    assert env.event_count() == before, "A6: /healthz wrote an event (tech-design 11.3: none)"


# --- Fly's check ----------------------------------------------------------------------------


def test_A6_fly_probe_gets_the_app_only_answer(env: Env) -> None:
    env.heartbeat(ist(*WED, 8, 30))
    at = ist(*WED, 14, 0)
    assert env.answer(at) == OFFLINE, "A6: stale heartbeat inside the window, no header"
    assert env.answer(at, probe="fly") == OK, (
        "A6: `X-Ladle-Probe: fly` must get 200 `ok` while the kitchen is offline (11.3)"
    )
    assert env.answer(at, probe="uptime") == OFFLINE, (
        "A6: only `X-Ladle-Probe: fly` gets the app-only answer; the uptime checker must see 503"
    )


def _break_database(db_path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)
    db_path.write_bytes(b"A6 test: this is not a SQLite database file. " * 200)
    check = sqlite3.connect(db_path)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            check.execute("SELECT COUNT(*) FROM events").fetchone()
    finally:
        check.close()


def test_A6_unreadable_database_is_503_but_fly_probe_is_200(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    at = ist(*WED, 12, 0)
    assert env.answer(at) == OK, "A6 setup: a fresh app answers 200"
    _break_database(env.db_path)
    response = env.healthz(at)
    assert (response.status_code, response.text.strip()) == UNAVAILABLE, (
        f"A6: unreadable database answered {response.status_code} {response.text[:80]!r}, "
        "expected 503 `unavailable` (tech-design 11.3)"
    )
    assert str(env.db_path) not in response.text, "A6: /healthz body leaks the DB path"
    assert str(env.db_path) not in caplog.text, "A6: the DB path reached a log (11.3)"
    assert env.answer(at, probe="fly") == OK, (
        "A6: Fly's probe must not read the database: 200 `ok` while the process answers"
    )


def _healthz_checks(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if node.get("path") == "/healthz":
            found.append(node)
        for value in node.values():
            found.extend(_healthz_checks(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_healthz_checks(value))
    return found


def _header_values(headers: Any, name: str) -> list[str]:
    if not isinstance(headers, dict):
        return []
    out: list[str] = []
    for key, value in headers.items():
        if str(key).lower() == name.lower():
            out.extend(str(v) for v in (value if isinstance(value, list) else [value]))
    return out


def test_A6_fly_toml_check_on_healthz_sends_the_probe_header() -> None:
    assert FLY_TOML.is_file(), "A6: no fly.toml at the repo root"
    config = tomllib.loads(FLY_TOML.read_text(encoding="utf-8"))
    checks = _healthz_checks(config)
    assert checks, "A6: fly.toml has no check on /healthz"
    missing = [c for c in checks if _header_values(c.get("headers"), PROBE_HEADER) != ["fly"]]
    assert not missing, (
        f"A6: every fly.toml check on /healthz must send `{PROBE_HEADER}: fly` (tech-design "
        f"11.3), or a stale kitchen fails Fly's check: {missing}"
    )


# --- one function decides it ----------------------------------------------------------------


def test_A6_alerts_kitchen_offline_decides_healthz(env: Env) -> None:
    kitchen_offline = getattr(env.alerts, "kitchen_offline", None)
    assert callable(kitchen_offline), "A6: app.alerts has no kitchen_offline (tech-design 11.3)"

    def decides(at: datetime) -> bool:
        conn = sqlite3.connect(env.db_path)
        try:
            return bool(kitchen_offline(conn, at.astimezone(UTC)))
        finally:
            conn.close()

    samples = [ist(*WED, 7, 0), ist(*WED, 12, 0), ist(*WED, 20, 0)]
    assert [decides(at) for at in samples] == [False] * 3, "A6: no heartbeat ever is not offline"

    # (heartbeat received just before the sample, or None; sample time; offline?)
    plan: list[tuple[datetime | None, datetime, bool]] = [
        (ist(*WED, 8, 30), ist(*WED, 9, 0), False),
        (None, ist(*WED, 10, 29), False),
        (None, ist(*WED, 10, 31), True),
        (None, ist(*WED, 18, 0), True),
        (ist(*WED, 18, 30), ist(*WED, 20, 29), False),
        (None, ist(*WED, 20, 31), True),
        (None, ist(*WED, 21, 30), False),
        (None, ist(*THU, 9, 59), False),
        (None, ist(*THU, 10, 1), True),
    ]
    samples = [at for _, at, _ in plan]
    want = [offline for _, _, offline in plan]
    got_fn: list[bool] = []
    got_http: list[bool] = []
    for beat, at, _ in plan:
        if beat is not None:
            env.heartbeat(beat)
        got_fn.append(decides(at))
        got_http.append(env.answer(at) == OFFLINE)
    labels = [f"{at:%a %H:%M}" for at in samples]
    assert dict(zip(labels, got_fn, strict=True)) == dict(zip(labels, want, strict=True)), (
        "A6: alerts.kitchen_offline disagrees with the 11.2/11.3 condition"
    )
    assert got_http == got_fn, (
        "A6: /healthz and alerts.kitchen_offline disagree: "
        f"{dict(zip(labels, zip(got_http, got_fn, strict=True), strict=True))}"
    )

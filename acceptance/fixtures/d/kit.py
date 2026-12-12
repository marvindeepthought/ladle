"""Shared harness for the dry-run kit tests D1 to D7 (GitHub issues #46 to #52).

Loaded by each `acceptance/test_d*_*.py` with importlib (like fixtures/i4/harness.py), so it
is not collected as a test. Contract: specs/tech-design.md 6.10 (dry-run kit), with 6.1 (clock,
jobs), 4 (tables), 7.1 (llm), 7.3 (cost line), 8.4 (proposals), 8.7 (told-cook), 6.9 (fallback
notices) and 11.1 (backup).

What the harness does, and the choices it makes where 6.10 is open:

- A database is made by booting F1's app on a temp file (startup runs every migration), as
  the other acceptance tests do. Rows are written with SQL in the section 4 columns, events
  with F2's `events.record` under F5's `clock.frozen`, so `server_ts` is the fake time.
- The CLI is run only as 6.10 names it, `python -m app.dryrun <command>`, as a local
  subprocess with `LADLE_DB_PATH` set and `LADLE_DRY_RUN=1` unless a test turns it off.
- The fake clock only moves forward from the real time (a negative offset is offset 0), so
  every fake time here is in the future: a Sunday at least five weeks after the real today,
  whose week and slot week sit inside one calendar month (`base_sunday()`).
- No network, in the test process (H7) or in the subprocess: the subprocess gets no real
  key, token or bucket setting; a `sitecustomize.py` put first on its PYTHONPATH installs
  H7's rule as an audit hook (any non-local host is refused and logged); and every proxy
  variable points at a local listener that only counts connections (`Recorder`), with
  `NO_PROXY` for 127.0.0.1 and localhost. A kit fixture fails its test if either saw
  anything.
- BOT_USERS (synthetic, B1's format) is passed to the CLI for the checks that count "per
  user" (D2 mirror lines, D4 notices, D7 questions): two users, both `told_cook: true`.
- `check` output: one line per check with PASS or FAIL. A passing run is exit 0 with no FAIL
  line; a failing run is exit 1 with at least one FAIL line.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).resolve().parents[1]
P3_CATALOG = FIXTURES / "p3" / "catalog.json"
P3_HAUL = FIXTURES / "p3" / "usual_haul.json"
BAD_CATALOG = FIXTURES / "f5" / "bad_catalog.json"
DB_ENV = "LADLE_DB_PATH"
SWITCH = "LADLE_DRY_RUN"
IST = timezone(timedelta(hours=5, minutes=30))

# Synthetic allow-list (B1's format, tech-design 8.1): k is the admin, both get the 8 PM ask.
K_USER, K_CHAT = 7_310_001, 7_310_001
W_USER, W_CHAT = 7_310_002, 7_320_002
USERS_RAW = json.dumps(
    [
        {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True, "told_cook": True},
        {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False, "told_cook": True},
    ]
)

# Values that must never be printed by the CLI (prd 8.6; 6.10 "Output is counts, codes,
# dates and IDs only"). Built at runtime so no scanner sees a key-shaped literal.
FAKE_KEY = "sk-" + "ant-" + "api03-" + "d" * 40 + "dryrunfake"
FAKE_TOKEN = "7310000:" + "AA" + "e" * 33
FAKE_SECRET = "dryrun-kitchen-secret-" + "f" * 32
PRIVATE_MARKER = "dryrun-private-marker-quillfern"

STAPLES = ("rice", "lentils", "oil", "flour")
TRACKED = (("zorbeet", 1, 3), ("plumroot", 1, 5), ("frostleaf", 1, 10), ("mistcorn", 0, None))

SECRETISH = re.compile(r"(API_?KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)", re.IGNORECASE)
CLEARED = {
    "LADLE_RESTORE",
    "LADLE_BACKUP_DIR",
    "BUCKET_NAME",
    "AWS_ENDPOINT_URL_S3",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_REGION",
    "BOT_USERS",
    "ANTHROPIC_BASE_URL",
    SWITCH,
    DB_ENV,
}
PROXY_NAMES = ("http_proxy", "https_proxy", "all_proxy")
BLOCK_LOG_ENV = "LADLE_DRYRUN_BLOCK_LOG"

# Loaded by every subprocess the kit starts (PYTHONPATH), before any app code: the H7 rule
# (harness/no_network.py) as an audit hook, refusing any non-local host and logging it.
SITECUSTOMIZE = """\
import os
import sys

from harness.no_network import _host_of, is_local_host

_LOG = os.environ.get("LADLE_DRYRUN_BLOCK_LOG")


def _ladle_dryrun_no_network(event, args):
    if not event.startswith("socket."):
        return
    host = _host_of(event, args)
    if host is None or is_local_host(host):
        return
    if _LOG:
        with open(_LOG, "a", encoding="utf-8") as log:
            log.write(str(host) + "\\n")
    raise OSError("dry-run test subprocess: blocked a network call")


sys.addaudithook(_ladle_dryrun_no_network)
"""


# --- time --------------------------------------------------------------------------------


def base_sunday() -> date:
    """A Sunday at least 35 days after the real today (IST), day of month 8 to 20, so the
    Mon to Sun week before it and the cost line's slot week (7.3) sit in one month."""
    d = datetime.now(IST).date() + timedelta(days=35)
    while not (d.weekday() == 6 and 8 <= d.day <= 20):
        d += timedelta(days=1)
    return d


def ist(d: date, h: int, mi: int = 0, s: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, h, mi, s, tzinfo=IST)


def arg(when: datetime) -> str:
    """An ISO time with offset, as the CLI's `clock set` and `--since` take it."""
    return when.astimezone(IST).isoformat(timespec="seconds")


def ts(when: datetime) -> str:
    """UTC in the form F3's start_run/end_run write (milliseconds, +00:00)."""
    u = when.astimezone(UTC)
    return u.strftime("%Y-%m-%dT%H:%M:%S.") + f"{u.microsecond // 1000:03d}+00:00"


def parse_ts(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# --- app modules -------------------------------------------------------------------------


def purge_app_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def import_module(name: str, why: str, tag: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"{tag}: cannot import {name} ({why}): {exc!r}")


def boot_app(db_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str) -> None:
    """Make a fully migrated database by booting F1's app on it (startup runs migrations)."""
    with monkeypatch.context() as m:
        for name in ("TELEGRAM_BOT_TOKEN", "BOT_USERS", "LADLE_RESTORE", SWITCH):
            m.delenv(name, raising=False)
        m.setenv(DB_ENV, str(db_path))
        purge_app_modules(m)
        module = import_module("app.main", "to build the fixture database", tag)
        from fastapi.testclient import TestClient

        with TestClient(module.app):
            pass


# --- a local listener that only counts connections ----------------------------------------


class Recorder:
    """Listens on 127.0.0.1; counts and closes every connection. Used as the subprocess's
    proxy, so a request meant for a real host is seen here and never leaves the machine."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.sock.settimeout(0.2)
        self.port: int = self.sock.getsockname()[1]
        self.connections = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            self.connections += 1
            with contextlib.suppress(OSError):
                conn.close()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self.sock.close()


# --- the kit -----------------------------------------------------------------------------


@dataclass
class Result:
    code: int
    out: str
    err: str

    @property
    def text(self) -> str:
        return self.out + self.err

    def lines(self, word: str) -> list[str]:
        return [ln for ln in self.out.splitlines() if re.search(rf"\b{word}\b", ln)]


@dataclass
class Kit:
    tag: str
    tmp: Path
    monkeypatch: pytest.MonkeyPatch
    recorder: Recorder
    db_path: Path = field(init=False)
    media: Path = field(init=False)

    def __post_init__(self) -> None:
        self.db_path = self.tmp / "data" / "ladle.db"
        self.db_path.parent.mkdir()
        self.media = self.db_path.parent / "media"
        self.guard_dir = self.tmp / "guard"
        self.guard_dir.mkdir()
        (self.guard_dir / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        self.block_log = self.tmp / "blocked-hosts.log"
        boot_app(self.db_path, self.monkeypatch, self.tag)

    def blocked(self) -> list[str]:
        if not self.block_log.exists():
            return []
        return self.block_log.read_text(encoding="utf-8").split()

    @property
    def state_file(self) -> Path:
        return self.db_path.parent / "dryrun.json"

    # --- subprocess

    def env(self, *, switch: bool = True, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in CLEARED
            and k.lower() not in PROXY_NAMES
            and k.lower() != "no_proxy"
            and not SECRETISH.search(k)
            and not k.startswith(("ANTHROPIC", "TELEGRAM", "FLY_", "LADLE_TEST_"))
        }
        env[DB_ENV] = str(self.db_path)
        env["LADLE_MEDIA_DIR"] = str(self.media)
        env["BOT_USERS"] = USERS_RAW
        for name in PROXY_NAMES:
            env[name] = self.recorder.url
            env[name.upper()] = self.recorder.url
        env["no_proxy"] = env["NO_PROXY"] = "127.0.0.1,localhost"
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(self.guard_dir), str(REPO_ROOT), os.environ.get("PYTHONPATH", "")) if p
        )
        env[BLOCK_LOG_ENV] = str(self.block_log)
        if switch:
            env[SWITCH] = "1"
        if extra:
            env.update(extra)
        return env

    def cli(
        self,
        *args: str,
        switch: bool = True,
        extra: dict[str, str] | None = None,
        timeout: int = 240,
    ) -> Result:
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "app.dryrun", *args],
            cwd=REPO_ROOT,
            env=self.env(switch=switch, extra=extra),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return Result(proc.returncode, proc.stdout, proc.stderr)

    def module_cli(self, module: str, *args: str, extra: dict[str, str] | None = None) -> Result:
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-m", module, *args],
            cwd=REPO_ROOT,
            env=self.env(extra=extra),
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        return Result(proc.returncode, proc.stdout, proc.stderr)

    def set_clock(self, when: datetime) -> Result:
        res = self.cli("clock", "set", arg(when))
        assert res.code == 0, (
            f"{self.tag}: `python -m app.dryrun clock set {arg(when)}` with LADLE_DRY_RUN=1 "
            f"must exit 0 (tech-design 6.10), got {res.code}:\n{res.text[-2000:]}"
        )
        return res

    def check(self, run: str, since: datetime) -> Result:
        return self.cli("check", run, "--since", arg(since))

    def assert_check_passes(self, run: str, since: datetime) -> Result:
        res = self.check(run, since)
        assert res.code == 0 and res.lines("PASS") and not res.lines("FAIL"), (
            f"{self.tag}: `check {run} --since {arg(since)}` on a fixture that meets every "
            f"automatic line of the {run} pass line must exit 0 with PASS lines and no FAIL "
            f"line (tech-design 6.10), got exit {res.code}:\n{res.text[-3000:]}"
        )
        self.assert_private(res)
        return res

    def assert_check_fails(self, run: str, since: datetime, why: str) -> Result:
        res = self.check(run, since)
        assert res.code == 1 and res.lines("FAIL"), (
            f"{self.tag}: `check {run}` must exit 1 with a FAIL line when {why} "
            f"(tech-design 6.10), got exit {res.code}:\n{res.text[-3000:]}"
        )
        self.assert_private(res)
        return res

    def assert_private(self, res: Result, extra: tuple[str, ...] = ()) -> None:
        """prd 8.6 / 6.10: counts, codes, dates and IDs only."""
        banned = [
            FAKE_KEY,
            FAKE_TOKEN,
            FAKE_SECRET,
            PRIVATE_MARKER,
            str(K_USER),
            str(W_CHAT),
            *self.dish_names(),
            *extra,
        ]
        leaked = [b for b in banned if b and b in res.text]
        assert not leaked, f"{self.tag}: the CLI printed private values {leaked!r} (prd 8.6)"

    # --- database

    def conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def dish_names(self) -> list[str]:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute("SELECT name_en, name_ta FROM dishes").fetchall()
        return [n for r in rows for n in r if n]

    def count(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            return int(conn.execute(sql, params).fetchone()[0])

    def seed_catalog(self) -> None:
        """The synthetic P3 catalog and usual haul through the CLI's `seed`, then items (F6
        has no items file yet, so the items rows are SQL, as P3's tests write them)."""
        res = self.cli("seed", str(P3_CATALOG), str(P3_HAUL))
        assert res.code == 0, (
            f"{self.tag}: `seed <catalog> <usual haul>` must import the F4 seed files and "
            f"exit 0 (tech-design 6.10), got {res.code}:\n{res.text[-2000:]}"
        )
        self.add_items()

    def add_items(self) -> None:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            for item in STAPLES:
                conn.execute(
                    "INSERT OR IGNORE INTO items (item, category, shelf_days, perishable,"
                    " always_stocked) VALUES (?, 'staple', 180, 0, 1)",
                    (item,),
                )
            for item, perishable, shelf in TRACKED:
                conn.execute(
                    "INSERT OR IGNORE INTO items (item, category, shelf_days, perishable,"
                    " always_stocked) VALUES (?, 'vegetable', ?, ?, 0)",
                    (item, shelf, perishable),
                )

    def dish_ids(self) -> list[int]:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            return [int(r[0]) for r in conn.execute("SELECT id FROM dishes ORDER BY id")]

    def add_dishes(self, n: int) -> list[int]:
        """`n` synthetic dishes by SQL (for tests that need ids, not the planner)."""
        ids = []
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            for i in range(n):
                cur = conn.execute(
                    "INSERT INTO dishes (name_en, name_ta, slots, main_items, side,"
                    " repeat_gap_days, photo_path, active) VALUES (?, ?, ?, ?, 0, 3, NULL, 1)",
                    (
                        f"Dryrun Dish {chr(65 + i)} {PRIVATE_MARKER}",
                        f"டிரை உணவு {i}",
                        json.dumps(["lunch", "dinner"]),
                        json.dumps(["rice"]),
                    ),
                )
                ids.append(int(cur.lastrowid or 0))
        return ids

    def run_row(
        self,
        kind: str,
        outcome: str | None,
        started: datetime,
        ended: datetime | None,
        *,
        cap: float = 0.0,
        spent: float = 0.0,
    ) -> int:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            cur = conn.execute(
                "INSERT INTO runs (kind, started_at, ended_at, cap_usd, spent_usd, outcome)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (kind, ts(started), ts(ended) if ended else None, cap, spent, outcome),
            )
            return int(cur.lastrowid or 0)

    # --- events through F2 under F5's frozen clock

    def record(
        self,
        etype: str,
        payload: dict[str, Any],
        at: datetime,
        *,
        role: str = "household",
        device_ts: datetime | None = None,
    ) -> None:
        clock = import_module("app.clock", "the fake clock, tech-design 6.1", self.tag)
        events = import_module("app.events", "the event store, F2", self.tag)
        raw = {
            "event_id": str(uuid.uuid4()),
            "type": etype,
            "device_role": role,
            "app_version": "0.0.0-test",
            "device_ts": (device_ts or at).isoformat(),
            "payload": payload,
        }
        with clock.frozen(at), contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            assert events.record(conn, raw) is True, f"{self.tag} fixture: {etype} refused"

    def push(
        self, kind: str, at: datetime, role: str, *, run_id: int | None, delivered: bool = True
    ) -> None:
        self.record(
            "bot_push",
            {"kind": kind, "job_run_id": run_id, "delivered": delivered, "user_role": role},
            at,
            role="system",
        )


@contextlib.contextmanager
def make_kit(tag: str, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Kit]:
    for name in ("TELEGRAM_BOT_TOKEN", "BOT_USERS", "ANTHROPIC_API_KEY", SWITCH, "LADLE_RESTORE"):
        monkeypatch.delenv(name, raising=False)
    recorder = Recorder()
    kit: Kit | None = None
    try:
        kit = Kit(tag, tmp, monkeypatch, recorder)
        yield kit
    finally:
        recorder.close()
    if kit is not None and (kit.blocked() or recorder.connections):
        pytest.fail(
            f"{tag}: a subprocess tried to reach a non-local host {sorted(set(kit.blocked()))} "
            f"or a proxy ({recorder.connections} connections); nothing may use the network"
        )

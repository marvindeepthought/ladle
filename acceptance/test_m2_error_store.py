"""M2 Error store and restarts (GitHub issue #135, specs/issues.md M2): M2.1 to M2.8.

Criteria (the issue's own IDs):
    M2.1  a caught failure the app logs (job, bot loop, bot update, bill, proposal, model call)
          and an unhandled exception on a route each leave a stored error: type, place, time,
          release; no message text, arguments or values.
    M2.2  same type, module, function and area: one signature with first seen, last seen, count
          and first release; a different place is another signature.
    M2.3  counts per signature for any time window.
    M2.4  storing never raises, blocks or breaks the failed transaction, or loops; bounded.
    M2.5  one row per start with its release and whether the previous run stopped cleanly.
    M2.6  the release is the deploy's image (`FLY_IMAGE_REF`), `local` when unset.
    M2.7  rows older than 90 days are deleted; signatures are kept.
    M2.8  migration 009 also creates the empty `health_days` table.

Interface contract: tech-design 11.4 (names used: `app.errors` `capture`, `install`, `flush`,
`counts`, `prune`, `release`, `start_boot`, `stop_boot`, `crashes_since`; tables
`error_signatures`, `error_counts`, `boots`, `health_days`), with 6.1 (clock), 6.7 (bills),
6.10 (scheduler), 7.1 (llm), 8.1 (poller), 8.2 (intent), 8.4 (proposals), 8.3 and 9 (kitchen).

Test-author choices where the contract is open (stated so a reviewer can check them):
- Direct captures need an exception raised inside the `app` package at a known place. `Probe`
  compiles a few functions whose `__name__` and file name say `app.zz_m2_probe` (nothing is
  written to `app/`), so a frame is "in the app package" by module name and by path alike.
- `function` may be a bare or a qualified name; only its last part is compared.
- One failure may be logged at two levels (`app.jobs` and `app.scheduler`), so the M2.1 tests
  ask for at least one signature of the expected type, not exactly one. A failed model call may
  be stored as the client's error or as `LLMError`.
- Route failures are real ones: a table the route reads is dropped while the app runs.
- The logger `app` outlives the purge of `app` modules between tests, so each test starts with
  its handlers removed and puts them back.
- The 30-second flush is reached by moving the event loop's own clock 31 s, not by waiting.
- A new release is a new process, so the app modules are loaded again for it.
- "Killed" is a real SIGKILL of a child process that is running the app (in-process client,
  no sockets to anywhere).

Not checked here: `route:unknown` (an exception before any route matched can't be provoked from
outside without knowing the middleware) and the once-a-day prune while running (the prune at
start is); both are for the builder's unit tests.

Every model and Telegram call goes to a fake; no network. All data is synthetic.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import importlib
import importlib.util
import logging
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, TracebackType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
I4 = Path(__file__).resolve().parent / "fixtures" / "i4"
DB_ENV = "LADLE_DB_PATH"
IMAGE_ENV = "FLY_IMAGE_REF"
IST = timezone(timedelta(hours=5, minutes=30))
PROBE = "app.zz_m2_probe"
IMAGE_A = "registry.fly.io/ladle-kitchen:deployment-01M2AAAA"
IMAGE_B = "registry.fly.io/ladle-kitchen:deployment-01M2BBBB"
REL_A, REL_B = "deployment-01M2AAAA", "deployment-01M2BBBB"
T0 = datetime(2027, 1, 4, 10, 15, 20, tzinfo=UTC)

# Stands for household text inside an error. It must appear nowhere in the database.
MARKER = "m2-marker-quillpod-kootu"


class M2Failure(Exception):
    """A synthetic failure whose text, arguments and attributes hold the marker."""

    def __init__(self, text: str = MARKER) -> None:
        super().__init__(text, {"value": MARKER})
        self.detail = MARKER


class OtherFailure(M2Failure):
    pass


def _load_i4() -> ModuleType:
    spec = importlib.util.spec_from_file_location("m2_i4_harness", I4 / "harness.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["m2_i4_harness"] = module
    spec.loader.exec_module(module)
    return module


H = _load_i4()


# --------------------------------------------------------------------------- helpers


def _purge(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def _import(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"M2: cannot import {name} (tech-design 11.4): {exc!r}")


def _errors() -> ModuleType:
    return _import("app.errors")


@pytest.fixture(autouse=True)
def clean_process(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No secrets, no image, and an `app` logger with no handler left by an earlier test."""
    for name in (
        "TELEGRAM_BOT_TOKEN",
        "BOT_USERS",
        "ANTHROPIC_API_KEY",
        "LADLE_RESTORE",
        "KITCHEN_SECRET",
        "LADLE_DRY_RUN",
        IMAGE_ENV,
        DB_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    logger = logging.getLogger("app")
    before, level = list(logger.handlers), logger.level
    logger.handlers[:] = []
    yield
    logger.handlers[:] = before
    logger.setLevel(level)


def _rows(db_path: Path, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args)]


def _signatures(db_path: Path) -> list[dict[str, Any]]:
    return _rows(db_path, "SELECT * FROM error_signatures ORDER BY id")


def _boots(db_path: Path) -> list[dict[str, Any]]:
    return _rows(db_path, "SELECT * FROM boots ORDER BY id")


def _when(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    assert parsed.tzinfo is not None, f"M2: a stored time has no offset: {value!r}"
    return parsed


def _assert_nowhere(db_path: Path, *texts: str) -> None:
    """The texts are in no byte of the database or its side files."""
    for path in sorted(db_path.parent.glob(db_path.name + "*")):
        data = path.read_bytes()
        for text in texts:
            assert text.encode() not in data, f"M2.1: private text was stored in {path.name}"


def _app_place(tb: TracebackType | None) -> tuple[str, str, int]:
    """Module, function and line of the innermost traceback frame in the `app` package."""
    place = ("unknown", "unknown", 0)
    while tb is not None:
        name = str(tb.tb_frame.f_globals.get("__name__", ""))
        if name == "app" or name.startswith("app."):
            place = (name, tb.tb_frame.f_code.co_name, tb.tb_lineno)
        tb = tb.tb_next
    return place


def _place(row: dict[str, Any]) -> tuple[str, str, int]:
    return row["module"], str(row["function"]).split(".")[-1], row["line"]


class Probe:
    """Functions that count as code of the `app` package; `pad` moves every line down."""

    def __init__(self, pad: int = 0) -> None:
        source = "\n" * pad + (
            "def alpha(exc):\n"  # line 1
            "    household = exc.args\n"
            "    raise exc\n"  # line 3
            "def beta(exc):\n"
            "    raise exc\n"  # line 5
            "def through(fn):\n"
            "    fn()\n"  # line 7
        )
        self.pad = pad
        self.ns: dict[str, Any] = {"__name__": PROBE}
        code = compile(source, str(REPO_ROOT / "app" / "zz_m2_probe.py"), "exec")
        exec(code, self.ns)  # noqa: S102 (the fixed source above)

    def raised(self, function: str, arg: Any) -> BaseException:
        try:
            self.ns[function](arg)
        except Exception as exc:
            return exc
        raise AssertionError("M2 test: the probe did not raise")


class World:
    """A migrated temp database with app.errors and app.clock loaded."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.db_path = tmp_path / "ladle.db"
        self.probe = Probe()
        self.load()
        _import("app.db").migrate(self.db_path)

    def load(self, image: str | None = None) -> None:
        """A new process: fresh modules, with this deploy's image."""
        _purge(self.monkeypatch)
        logging.getLogger("app").handlers[:] = []
        if image is not None:
            self.monkeypatch.setenv(IMAGE_ENV, image)
        self.errors = _errors()
        self.clock = _import("app.clock")

    def capture(
        self,
        at: datetime = T0,
        *,
        function: str = "alpha",
        exc: Any = None,
        area: str = "app.zz",
        times: int = 1,
    ) -> None:
        for _ in range(times):
            caught = self.probe.raised(function, exc or M2Failure())
            with self.clock.frozen(at):
                assert self.errors.capture(caught, area) is None

    def flush(self) -> int:
        return int(self.errors.flush(self.db_path))

    def counts(self, since: datetime, until: datetime, **kw: Any) -> dict[int, int]:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            return dict(self.errors.counts(conn, since, until, **kw))


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


class IdleScheduler:
    """Stands in for the scheduler in app.main; it never gets the lease."""

    db_path: Path
    ended_during_slow_stop: bool | None = None

    def __init__(self, db_path: Any, *args: Any, **kwargs: Any) -> None:
        type(self).db_path = Path(db_path)

    async def run(self, stop: Any, *args: Any, **kwargs: Any) -> None:
        while not stop.is_set():
            await asyncio.sleep(0.02)


class SlowStopScheduler(IdleScheduler):
    """Takes up to 3 s to stop, and notes if the boot row was closed meanwhile."""

    async def run(self, stop: Any, *args: Any, **kwargs: Any) -> None:
        await super().run(stop)
        type(self).ended_during_slow_stop = False
        for _ in range(60):
            if _boots(self.db_path)[-1]["ended_at"]:
                type(self).ended_during_slow_stop = True
                return
            await asyncio.sleep(0.05)


class BrokenScheduler(IdleScheduler):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        raise M2Failure


@contextlib.contextmanager
def _booted(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    scheduler: type[IdleScheduler] | None = None,
    raise_errors: bool = True,
) -> Iterator[Any]:
    """The app running on db_path; leaving the block is a clean stop."""
    monkeypatch.setenv(DB_ENV, str(db_path))
    _purge(monkeypatch)
    logging.getLogger("app").handlers[:] = []
    if scheduler is not None:
        monkeypatch.setattr(_import("app.scheduler"), "Scheduler", scheduler)
    main = _import("app.main")
    from fastapi.testclient import TestClient

    with TestClient(
        main.app,
        base_url="https://testserver",
        follow_redirects=False,
        raise_server_exceptions=raise_errors,
    ) as client:
        yield client


@contextlib.contextmanager
def _paired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, raise_errors: bool = True
) -> Iterator[Any]:
    secret = secrets.token_hex(32)
    monkeypatch.setenv("KITCHEN_SECRET", secret)
    with _booted(tmp_path / "ladle.db", monkeypatch, raise_errors=raise_errors) as client:
        assert client.get(f"/k/{secret}").status_code == 303
        yield client


def _drop(db_path: Path, table: str) -> None:
    with contextlib.closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(f'DROP TABLE "{table}"')


# =========================================================================== M2.1 what is stored


def _fail_job(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    jobs, sched = _import("app.jobs"), _import("app.scheduler")
    jobs.load_all()

    def broken(db_path: Path) -> None:
        raise M2Failure

    for name in list(jobs.JOBS):
        monkeypatch.setitem(jobs.JOBS, name, broken if name == "backup" else lambda db_path: None)
    with env.mods["clock"].frozen(H.T0):  # 10:00 IST, inside the backup's catch-up window
        assert "backup" in sched.Scheduler(env.db_path).tick()


def _fail_bot_loop(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = H.make_bot(env, "M2")

    async def go() -> None:
        stop = asyncio.Event()

        async def get_updates(offset: int | None, timeout: int) -> list[Any]:
            stop.set()
            raise M2Failure

        bot.telegram.get_updates = get_updates
        await asyncio.wait_for(bot.poller.run(stop), 20)

    asyncio.run(go())


def _fail_bot_update(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = H.make_bot(env, "M2")

    async def on_text(incoming: Any) -> None:
        raise M2Failure

    mods = env.mods
    users = mods["poller"].load_users(H.BOT_USERS_RAW)
    bot.poller = mods["poller"].Poller(env.db_path, bot.telegram, users, on_text=on_text)
    bot.say(H.raw("help"))


def _fail_bill(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = H.make_bot(env, "M2")

    async def download_file(file_id: str, max_bytes: int) -> bytes:
        raise M2Failure

    bot.telegram.download_file = download_file
    bot.photo(H.BILL_VALID_PNG.read_bytes())
    assert env.mods["bills"].BILL_FAILED in bot.telegram.all_texts()


def _fail_proposal(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = H.make_bot(env, "M2")
    bot.say(H.raw("skip_day", date="2026-12-15"))
    pid = bot.last_pid()

    async def edit_message(chat_id: int, message_id: int, text: str) -> None:
        raise M2Failure

    bot.telegram.edit_message = edit_message
    bot.tap(f"x:{pid}")
    assert env.rows("SELECT outcome FROM proposals") == [{"outcome": "cancelled"}]


def _fail_model_call(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = H.make_bot(env, "M2")

    class M2ModelFailure(M2Failure):
        status_code = 500

    def create(**request: Any) -> Any:
        raise M2ModelFailure

    bot.model.messages.create = create
    bot.say(H.raw("help"))
    assert [r["ok"] for r in env.rows("SELECT ok FROM llm_calls")] == [0]


FAILURES: dict[str, tuple[Callable[[Any, pytest.MonkeyPatch], None], set[str]]] = {
    "job": (_fail_job, {"M2Failure"}),
    "bot_loop": (_fail_bot_loop, {"M2Failure"}),
    "bot_update": (_fail_bot_update, {"M2Failure"}),
    "bill": (_fail_bill, {"M2Failure"}),
    "proposal": (_fail_proposal, {"M2Failure"}),
    "model_call": (_fail_model_call, {"M2ModelFailure", "LLMError"}),
}


@pytest.mark.parametrize("source", list(FAILURES))
def test_M2_1_a_caught_failure_the_app_logs_is_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.setenv(IMAGE_ENV, IMAGE_A)
    env = H.make_env(tmp_path, monkeypatch, "M2")
    errors = _errors()
    errors.install()
    fail, types = FAILURES[source]

    fail(env, monkeypatch)
    assert errors.flush(env.db_path) >= 1, f"M2.1: a failed {source} left no stored error"

    rows = [r for r in _signatures(env.db_path) if r["type"] in types]
    assert rows, f"M2.1: no signature of type {types} for a failed {source}"
    for row in rows:
        assert row["area"].startswith("app."), f"M2.1: area is the logger's name: {row}"
        assert row["module"].startswith("app."), f"M2.1: module is a place in the app: {row}"
        assert row["function"] not in ("", "unknown") and row["line"] > 0, row
        assert _when(row["first_seen"]) <= _when(row["last_seen"])
        assert row["first_release"] == row["last_release"] == REL_A
    _assert_nowhere(env.db_path, MARKER)


@pytest.mark.parametrize(
    ("path", "template"),
    [
        ("/kitchen/week.json", "route:/kitchen/week.json"),
        ("/kitchen/photo/90417", "route:/kitchen/photo/{dish_id}"),
    ],
    ids=["plain", "with_a_parameter"],
)
def test_M2_1_an_unhandled_exception_on_a_route_is_stored_and_still_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, template: str
) -> None:
    monkeypatch.setenv(IMAGE_ENV, IMAGE_A)
    db_path = tmp_path / "ladle.db"
    with _paired(tmp_path, monkeypatch) as client:
        errors, clock = _errors(), _import("app.clock")
        for table in ("meals", "dishes"):
            _drop(db_path, table)
        with clock.frozen(T0), pytest.raises(sqlite3.OperationalError) as caught:
            client.get(path)
        errors.flush(db_path)
        rows = [r for r in _signatures(db_path) if r["area"].startswith("route:")]
    assert len(rows) == 1, f"M2.1: one failed request, one route error; got {rows}"
    (row,) = rows
    assert row["type"] == "OperationalError"
    assert row["area"] == template
    assert _place(row) == _app_place(caught.value.__traceback__)
    assert row["count"] == 1
    assert _when(row["first_seen"]).replace(second=0, microsecond=0) == T0.replace(second=0)
    assert row["first_release"] == REL_A
    _assert_nowhere(db_path, "no such table", "90417")


def test_M2_1_a_route_failure_still_answers_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _paired(tmp_path, monkeypatch, raise_errors=False) as client:
        errors = _errors()
        _drop(tmp_path / "ladle.db", "meals")
        assert client.get("/kitchen/week.json").status_code == 500
        errors.flush(tmp_path / "ladle.db")
        areas = [r["area"] for r in _signatures(tmp_path / "ladle.db")]
        assert "route:/kitchen/week.json" in areas


def test_M2_1_the_pairing_secret_in_a_path_is_never_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pairing route fails (its constant-time compare raises): only the template is kept."""
    broken = False
    real = hmac.compare_digest

    def compare(a: Any, b: Any) -> bool:
        if broken:
            raise M2Failure
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", compare)
    monkeypatch.setattr(secrets, "compare_digest", compare)
    secret = secrets.token_hex(32)
    monkeypatch.setenv("KITCHEN_SECRET", secret)
    db_path = tmp_path / "ladle.db"
    with _booted(db_path, monkeypatch) as client:
        errors = _errors()
        broken = True
        with pytest.raises(M2Failure):
            client.get(f"/k/{secret}")
        errors.flush(db_path)
        areas = [r["area"] for r in _signatures(db_path)]
    assert areas == ["route:/k/{secret}"]
    _assert_nowhere(db_path, secret, MARKER)


def test_M2_1_refusals_and_unknown_paths_are_not_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "ladle.db"
    with _booted(db_path, monkeypatch) as client:
        errors = _errors()
        assert client.get("/kitchen/week.json").status_code == 401
        assert client.get("/k/not-the-secret").status_code == 404
        assert client.get("/no-such-page").status_code == 404
        assert client.get("/healthz").status_code == 200
        assert errors.flush(db_path) == 0
    assert _signatures(db_path) == []


def test_M2_1_only_app_warnings_during_an_exception_are_captured(world: World) -> None:
    world.errors.install()
    app_log, other_log = logging.getLogger("app.zz.part"), logging.getLogger("zz_other")
    app_log.setLevel(logging.DEBUG)
    try:
        app_log.warning("%s with nothing being handled", MARKER)
        try:
            world.probe.ns["alpha"](M2Failure())
        except M2Failure as exc:
            app_log.info("below warning: %s", exc)
            other_log.warning("not an app logger")
            assert world.flush() == 0, "M2.1: only app.* records of WARNING or higher count"
            app_log.warning("failed: %s %s", MARKER, type(exc).__name__)
            app_log.error("failed again: %s", exc)
    finally:
        app_log.setLevel(logging.NOTSET)
    assert world.flush() == 2
    (row,) = _signatures(world.db_path)
    assert (row["type"], row["area"], row["count"]) == ("M2Failure", "app.zz.part", 2)
    _assert_nowhere(world.db_path, MARKER)


def test_M2_1_install_twice_captures_each_record_once(world: World) -> None:
    logger = logging.getLogger("app")
    world.errors.install()
    attached = list(logger.handlers)
    assert len(attached) == 1, "M2.1: install attaches one handler to the `app` logger"
    world.errors.install()
    assert logger.handlers == attached
    try:
        world.probe.ns["alpha"](M2Failure())
    except M2Failure:
        logging.getLogger("app.zz").warning("failed")
    assert world.flush() == 1


def test_M2_1_nothing_of_the_exception_but_its_class_is_stored(world: World) -> None:
    exc = M2Failure()
    exc.add_note(f"note {MARKER}")
    exc.__cause__ = ValueError(f"cause {MARKER}")
    world.capture(exc=exc)
    assert world.flush() == 1
    (row,) = _signatures(world.db_path)
    assert row["type"] == "M2Failure"
    assert _place(row) == (PROBE, "alpha", 3)
    assert row["area"] == "app.zz"
    _assert_nowhere(world.db_path, MARKER)


def test_M2_1_the_place_is_the_innermost_app_frame(world: World) -> None:
    def outside() -> None:
        raise M2Failure

    world.capture(function="through", exc=outside)
    world.capture(
        function="through",
        exc=lambda: world.probe.ns["beta"](M2Failure()),
    )
    try:
        outside()
    except M2Failure as exc:
        world.errors.capture(exc, "app.zz")
    assert world.flush() == 3
    places = [_place(r) for r in _signatures(world.db_path)]
    assert places == [(PROBE, "through", 7), (PROBE, "beta", 5), ("unknown", "unknown", 0)]


def test_M2_1_the_running_app_stores_errors_every_30_seconds_and_at_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app itself installs the handler and flushes, also when it doesn't hold the lease."""
    db_path = tmp_path / "ladle.db"
    real, ahead = asyncio.BaseEventLoop.time, 0.0
    monkeypatch.setattr(asyncio.BaseEventLoop, "time", lambda self: real(self) + ahead)
    probe = Probe()

    def fail(area: str) -> None:
        try:
            probe.ns["alpha"](M2Failure())
        except M2Failure:
            logging.getLogger(area).warning("failed")

    def areas() -> set[str]:
        return {r["area"] for r in _signatures(db_path)}

    with _booted(db_path, monkeypatch, scheduler=IdleScheduler) as client:
        fail("app.zz.running")
        ahead = 31.0
        deadline = time.monotonic() + 10
        while "app.zz.running" not in areas():
            assert time.monotonic() < deadline, "M2.1: no flush 31 s after the error"
            client.get("/healthz", headers={"X-Ladle-Probe": "fly"})  # wakes the loop
            time.sleep(0.02)
        fail("app.zz.last")
    assert "app.zz.last" in areas(), "M2.1: the last flush at shutdown is missing"


# =========================================================================== M2.2 signatures


def test_M2_2_same_place_is_one_signature_across_deploys_and_moved_lines(world: World) -> None:
    world.load(IMAGE_A)
    world.capture(T0, times=2)
    assert world.flush() == 2
    world.capture(T0 + timedelta(hours=1))
    assert world.flush() == 1

    world.load(IMAGE_B)
    world.probe = Probe(pad=40)  # a deploy moved every line
    later = T0 + timedelta(days=2)
    world.capture(later)
    assert world.flush() == 1

    (row,) = _signatures(world.db_path)
    assert _place(row) == (PROBE, "alpha", 43), "M2.2: line holds the latest one"
    assert row["count"] == 4
    minute = timedelta(minutes=1)
    assert abs(_when(row["first_seen"]) - T0) < minute
    assert abs(_when(row["last_seen"]) - later) < minute
    assert (row["first_release"], row["last_release"]) == (REL_A, REL_B)


def test_M2_2_another_type_function_or_area_is_another_signature(world: World) -> None:
    world.capture()
    world.capture(function="beta")
    world.capture(exc=OtherFailure())
    world.capture(area="app.yy")
    world.capture()
    assert world.flush() == 5
    got = {(r["type"], _place(r)[1], r["area"]): r["count"] for r in _signatures(world.db_path)}
    assert got == {
        ("M2Failure", "alpha", "app.zz"): 2,
        ("M2Failure", "beta", "app.zz"): 1,
        ("OtherFailure", "alpha", "app.zz"): 1,
        ("M2Failure", "alpha", "app.yy"): 1,
    }
    assert _rows(world.db_path, "SELECT * FROM events") == [], "M2: errors write no event"


# =========================================================================== M2.3 counts


def test_M2_3_counts_per_signature_for_a_window_around_a_deploy(world: World) -> None:
    deploy = datetime(2027, 1, 4, 10, 15, tzinfo=UTC)
    day = timedelta(hours=24)
    world.load(IMAGE_A)
    world.capture(deploy - timedelta(hours=25), times=5)  # before the window
    world.capture(deploy - timedelta(hours=3), times=2)
    world.capture(deploy - timedelta(seconds=1))  # minute 10:14
    world.capture(deploy - timedelta(hours=2), function="beta")
    world.flush()
    world.load(IMAGE_B)
    world.capture(deploy + timedelta(seconds=40), times=3)  # minute 10:15
    world.capture(deploy + timedelta(hours=23), times=4)
    world.capture(deploy + timedelta(hours=24), times=7)  # past the window
    world.flush()

    ids = {_place(r)[1]: r["id"] for r in _signatures(world.db_path)}
    alpha, beta = ids["alpha"], ids["beta"]
    assert world.counts(deploy - day, deploy) == {alpha: 3, beta: 1}
    assert world.counts(deploy, deploy + day) == {alpha: 7}
    # Both ends are rounded down to the minute; any offset is the same instant.
    ends = deploy + timedelta(seconds=59)
    assert world.counts(ends, ends + timedelta(minutes=1)) == {alpha: 3}
    assert world.counts(ends - timedelta(minutes=1), ends) == {alpha: 1}
    assert world.counts(deploy.astimezone(IST), (deploy + day).astimezone(IST)) == {alpha: 7}
    assert world.counts(deploy + 3 * day, deploy + 4 * day) == {}

    rows = _rows(
        world.db_path, "SELECT * FROM error_counts WHERE minute = ?", ("2027-01-04T10:15+00:00",)
    )
    assert rows == [
        {"signature_id": alpha, "minute": "2027-01-04T10:15+00:00", "release": REL_B, "n": 3}
    ]


def test_M2_3_both_releases_in_one_minute_add_up(world: World) -> None:
    for image in (IMAGE_A, IMAGE_B):
        world.load(image)
        world.capture(T0, times=2)
        world.flush()
    (row,) = _signatures(world.db_path)
    assert world.counts(T0, T0 + timedelta(minutes=1)) == {row["id"]: 4}
    per_release = _rows(world.db_path, "SELECT release, n FROM error_counts ORDER BY release")
    assert per_release == [{"release": REL_A, "n": 2}, {"release": REL_B, "n": 2}]


def test_M2_3_counts_can_be_limited_to_an_area_prefix(world: World) -> None:
    for area in ("app.bot.poller", "app.bot.bills", "app.jobs", "route:/kitchen"):
        world.capture(area=area)
    world.flush()
    ids = {r["area"]: r["id"] for r in _signatures(world.db_path)}
    window = (T0, T0 + timedelta(minutes=1))
    assert set(world.counts(*window)) == set(ids.values())
    assert set(world.counts(*window, area_prefix="app.bot.")) == {
        ids["app.bot.poller"],
        ids["app.bot.bills"],
    }
    assert set(world.counts(*window, area_prefix="route:")) == {ids["route:/kitchen"]}
    for not_a_prefix in ("bot", "app_bot", "%", "ROUTE:"):
        assert world.counts(*window, area_prefix=not_a_prefix) == {}


# =========================================================================== M2.4 harmless


def test_M2_4_capture_inside_a_failed_transaction_neither_blocks_nor_breaks_it(
    world: World,
) -> None:
    world.errors.install()
    conn = sqlite3.connect(world.db_path, isolation_level=None)
    conn.execute("CREATE TABLE zz_m2 (n INTEGER)")
    conn.execute("BEGIN IMMEDIATE")  # holds the database's write lock
    conn.execute("INSERT INTO zz_m2 VALUES (1)")
    started = time.monotonic()
    world.capture()
    try:
        world.probe.ns["beta"](M2Failure())
    except M2Failure:
        logging.getLogger("app.zz").warning("failed")
    assert time.monotonic() - started < 1.0, "M2.4: capture waited for the database"
    assert conn.in_transaction
    conn.execute("INSERT INTO zz_m2 VALUES (2)")
    conn.execute("COMMIT")
    assert conn.execute("SELECT COUNT(*) FROM zz_m2").fetchone()[0] == 2
    conn.close()
    assert world.flush() == 2


def test_M2_4_capture_never_raises(world: World) -> None:
    class Hostile(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no text")

        __repr__ = __str__

    world.errors.capture(M2Failure(), "app.zz")  # never raised: no traceback
    world.capture(exc=Hostile())
    assert world.flush() == 2
    assert {r["type"] for r in _signatures(world.db_path)} == {"M2Failure", "Hostile"}


@pytest.mark.parametrize("how", ["locked", "missing_folder", "tables_gone"])
def test_M2_4_a_failed_flush_keeps_the_buffer_and_captures_nothing(
    world: World, tmp_path: Path, how: str
) -> None:
    world.errors.install()
    world.capture()
    target, lock = world.db_path, None
    if how == "locked":
        lock = sqlite3.connect(world.db_path, isolation_level=None)
        lock.execute("BEGIN IMMEDIATE")
    elif how == "missing_folder":
        target = tmp_path / "no-such-folder" / "ladle.db"
    else:
        target = tmp_path / "empty.db"
        sqlite3.connect(target).close()
    for _ in range(2):
        assert world.errors.flush(target) == 0
    if lock is not None:
        lock.execute("ROLLBACK")
        lock.close()
    assert world.flush() == 1, "M2.4: the one error is kept, and the failed flush adds none"
    (row,) = _signatures(world.db_path)
    assert (row["type"], row["count"]) == ("M2Failure", 1)
    assert world.flush() == 0, "M2.4: a stored occurrence leaves the buffer"


def test_M2_4_the_buffer_holds_500_and_drops_the_oldest(world: World) -> None:
    world.capture(function="beta", times=120)
    world.capture(function="alpha", times=500)
    assert world.flush() == 500
    assert [(_place(r)[1], r["count"]) for r in _signatures(world.db_path)] == [("alpha", 500)]


def test_M2_4_a_failing_job_is_handled_as_before_when_the_store_is_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = H.make_env(tmp_path, monkeypatch, "M2")
    errors = _errors()
    errors.install()
    for table in ("error_counts", "error_signatures"):
        _drop(env.db_path, table)
    _fail_job(env, monkeypatch)
    assert errors.flush(env.db_path) == 0
    (slot,) = env.rows("SELECT outcome FROM job_slots WHERE job = 'backup' AND ended_at NOT NULL")
    assert slot["outcome"] == "error:M2Failure"


# =========================================================================== M2.5 restarts


def test_M2_5_a_start_after_no_clean_stop_is_a_crash(world: World) -> None:
    world.load(IMAGE_A)
    e, db = world.errors, world.db_path
    ids = []
    for i, stops in enumerate((True, False, False, True)):
        with world.clock.frozen(T0 + timedelta(hours=i)):
            ids.append(e.start_boot(db))
            if stops:
                assert e.stop_boot(db, ids[-1]) is None
    with world.clock.frozen(T0 + timedelta(hours=4)):
        ids.append(e.start_boot(db))
    rows = _boots(db)
    assert [r["id"] for r in rows] == ids
    assert [r["after_crash"] for r in rows] == [0, 0, 1, 1, 0]
    assert [bool(r["ended_at"]) for r in rows] == [True, False, False, True, False]
    assert {r["release"] for r in rows} == {REL_A}
    assert abs(_when(rows[2]["started_at"]) - (T0 + timedelta(hours=2))) < timedelta(minutes=1)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert e.crashes_since(conn, T0) == 2
        assert e.crashes_since(conn, T0 + timedelta(hours=2, minutes=30)) == 1
        assert e.crashes_since(conn, (T0 + timedelta(hours=2, minutes=30)).astimezone(IST)) == 1
        assert e.crashes_since(conn, T0 + timedelta(hours=5)) == 0


def test_M2_5_stop_boot_never_raises(world: World, tmp_path: Path) -> None:
    assert world.errors.stop_boot(tmp_path / "no-such-folder" / "ladle.db", 1) is None


def test_M2_5_app_starts_record_clean_and_killed_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "ladle.db"
    with _booted(db_path, monkeypatch):
        (row,) = _boots(db_path)
        assert (row["after_crash"], row["ended_at"], row["release"]) == (0, None, "local")
    assert _boots(db_path)[0]["ended_at"], "M2.5: a clean stop closes the row"

    script = (
        "import os, signal\n"
        "from fastapi.testclient import TestClient\n"
        "from app.main import app\n"
        "with TestClient(app):\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    killed = subprocess.run(  # noqa: S603 (the fixed script above)
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env={**os.environ, DB_ENV: str(db_path), IMAGE_ENV: IMAGE_A},
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert killed.returncode == -signal.SIGKILL, killed.stderr[-500:]

    with _booted(db_path, monkeypatch):
        rows = _boots(db_path)
    assert [r["after_crash"] for r in rows] == [0, 0, 1]
    assert rows[1]["ended_at"] is None and rows[1]["release"] == REL_A


def test_M2_5_a_slow_stop_is_already_recorded_as_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _booted(tmp_path / "ladle.db", monkeypatch, scheduler=SlowStopScheduler) as client:
        client.get("/healthz")
        time.sleep(0.1)  # let the scheduler's loop start
    assert SlowStopScheduler.ended_during_slow_stop is True, (
        "M2.5: stop_boot runs before anything that can be slow at shutdown"
    )


def test_M2_5_a_startup_that_fails_counts_as_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "ladle.db"
    with (
        pytest.raises(M2Failure),
        _booted(db_path, monkeypatch, scheduler=BrokenScheduler),
    ):
        pass
    (row,) = _boots(db_path)
    assert row["ended_at"] is None


# =========================================================================== M2.6 release


@pytest.mark.parametrize(
    ("image", "expected"),
    [(IMAGE_A, REL_A), (IMAGE_B, REL_B), (None, "local"), ("", "local")],
    ids=["image_a", "image_b", "unset", "empty"],
)
def test_M2_6_release_is_the_deploys_image(
    world: World, monkeypatch: pytest.MonkeyPatch, image: str | None, expected: str
) -> None:
    monkeypatch.delenv(IMAGE_ENV, raising=False)
    world.load(image)
    assert world.errors.release() == expected
    world.errors.start_boot(world.db_path)
    world.capture()
    world.flush()
    assert _boots(world.db_path)[0]["release"] == expected
    assert _signatures(world.db_path)[0]["first_release"] == expected
    assert _rows(world.db_path, "SELECT release FROM error_counts") == [{"release": expected}]


def test_M2_6_release_is_at_most_80_characters(world: World) -> None:
    tag = "d" * 200
    world.load(f"registry.fly.io/ladle-kitchen:{tag}")
    assert re.fullmatch(r"d{80}", world.errors.release())


# =========================================================================== M2.7 90 days


def test_M2_7_counts_and_starts_older_than_90_days_go_signatures_stay(world: World) -> None:
    e, db = world.errors, world.db_path
    old, kept = T0 - timedelta(days=91), T0 - timedelta(days=89)
    for at, function in ((old, "beta"), (old, "alpha"), (kept, "alpha")):
        world.capture(at, function=function)
        with world.clock.frozen(at):
            e.stop_boot(db, e.start_boot(db))
    world.flush()
    before = _signatures(db)
    with world.clock.frozen(T0):
        assert e.prune(db) is None
    assert [r["minute"][:10] for r in _rows(db, "SELECT minute FROM error_counts")] == [
        kept.date().isoformat()
    ]
    assert [_when(r["started_at"]).date() for r in _boots(db)] == [kept.date()]
    assert _signatures(db) == before and len(before) == 2


def test_M2_7_the_newest_start_is_kept_however_old(world: World) -> None:
    e, db = world.errors, world.db_path
    for days in (200, 100):
        with world.clock.frozen(T0 - timedelta(days=days)):
            newest = e.start_boot(db)
    with world.clock.frozen(T0):
        e.prune(db)
    assert [r["id"] for r in _boots(db)] == [newest]


def test_M2_7_the_app_prunes_when_it_starts(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.capture(datetime(2026, 1, 5, 10, 0, tzinfo=UTC))
    world.flush()
    assert len(_rows(world.db_path, "SELECT * FROM error_counts")) == 1
    # The real clock is long past 90 days after 5 Jan 2026.
    with _booted(world.db_path, monkeypatch):
        pass
    assert _rows(world.db_path, "SELECT * FROM error_counts") == []
    assert len(_signatures(world.db_path)) == 1


# =========================================================================== M2.8 migration 009


def test_M2_8_migration_009_creates_an_empty_health_days_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = sorted(p.name for p in (REPO_ROOT / "migrations").glob("009_*.sql"))
    assert files == ["009_error_store.sql"], f"M2.8: migration 009 is missing: {files}"
    db_path = tmp_path / "ladle.db"
    with _booted(db_path, monkeypatch):
        pass
    columns = _rows(db_path, "PRAGMA table_info(health_days)")
    assert {c["name"] for c in columns} == {
        "date",
        "verdict",
        "findings",
        "vitals",
        "created_at",
    }
    assert [c["name"] for c in columns if c["pk"]] == ["date"]
    assert _rows(db_path, "SELECT * FROM health_days") == [], "M2.8: empty until M3 writes it"

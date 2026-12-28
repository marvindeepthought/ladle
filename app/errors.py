"""Error store and restarts (issue M2, tech-design 11.4).

Host logs don't last, so each caught-and-logged failure, each exception that escapes a route and
each start of the app is kept in the database. `capture` only adds to a small in-memory buffer:
it is called inside failed transactions, so it must never touch the database or raise. `flush`
writes the buffer in its own connection.

Only the error's class name, its place in the code, the area, the time and the release are kept:
never its text, arguments or the log message, which can hold household data (prd 8.6).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
import threading
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType

from starlette.types import ASGIApp, Receive, Scope, Send

from app import clock, db

log = logging.getLogger(__name__)

RELEASE_ENV = "FLY_IMAGE_REF"  # set by Fly on every machine; changes with each deploy
MAX_NAME = 80
BUFFER_MAX = 500
KEEP = timedelta(days=90)
FLUSH_EVERY_S = 30.0
UNKNOWN = "unknown"


@dataclass(frozen=True)
class _Occurrence:
    type: str
    module: str
    function: str
    area: str
    line: int
    at: datetime
    release: str


_buffer: deque[_Occurrence] = deque(maxlen=BUFFER_MAX)
_buffer_lock = threading.Lock()
_flush_lock = threading.Lock()


def release() -> str:
    """The running deploy: the tag of Fly's image reference, else `local`."""
    return os.environ.get(RELEASE_ENV, "").strip().rpartition(":")[2][:MAX_NAME] or "local"


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


def _minute(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="minutes")


# --------------------------------------------------------------------------- capture


def _place(tb: TracebackType | None) -> tuple[str, str, int]:
    """Module, function and line of the innermost frame in the app package."""
    found = (UNKNOWN, UNKNOWN, 0)
    while tb is not None:
        module = tb.tb_frame.f_globals.get("__name__", "")
        if isinstance(module, str) and (module == "app" or module.startswith("app.")):
            found = (module, tb.tb_frame.f_code.co_name, tb.tb_lineno)
        tb = tb.tb_next
    return found


def capture(exc: BaseException, area: str) -> None:
    """Buffer one occurrence of `exc`. Never raises and never touches the database."""
    try:
        module, function, line = _place(exc.__traceback__)
        item = _Occurrence(
            type=type(exc).__name__[:MAX_NAME],
            module=module,
            function=function,
            area=area,
            line=line,
            at=clock.now(),
            release=release(),
        )
        with _buffer_lock:
            _buffer.append(item)
    except Exception:  # noqa: BLE001, S110 (recording an error must never cause another)
        pass


class _Handler(logging.Handler):
    """Captures the exception being handled when an app logger writes a warning or worse.

    Python prints warnings to stderr by itself only while no logger has a handler, so attaching
    this one would silence every `app.*` line in the host log. It prints them itself instead,
    unless another handler is there to do it.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)

    def emit(self, record: logging.LogRecord) -> None:
        exc = sys.exc_info()[1]
        if exc is not None and record.name != __name__:
            capture(exc, record.name)
        others = [*logging.getLogger("app").handlers, *logging.getLogger().handlers]
        if logging.lastResort is not None and all(isinstance(h, _Handler) for h in others):
            logging.lastResort.handle(record)


def install() -> None:
    """Attach the handler to the `app` logger, once."""
    logger = logging.getLogger("app")
    if not any(isinstance(handler, _Handler) for handler in logger.handlers):
        logger.addHandler(_Handler())


class RouteErrors:
    """ASGI middleware: captures what escapes a route, then lets it propagate as before."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await self.app(scope, receive, send)
        except Exception as exc:
            if scope["type"] == "http":
                # The template, never the real path: /k/{secret} holds the pairing secret.
                path = getattr(scope.get("route"), "path", None)
                capture(exc, f"route:{path if isinstance(path, str) else UNKNOWN}")
            raise


# --------------------------------------------------------------------------- store


def _connect(db_path: Path) -> sqlite3.Connection:
    """Open an existing database: a missing one stays missing, so a restore can run (11.1)."""
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError("database file missing")
    return db.connect(path)


def _write(conn: sqlite3.Connection, item: _Occurrence) -> None:
    at = _stamp(item.at)
    (signature_id,) = conn.execute(
        "INSERT INTO error_signatures (type, module, function, area, line, first_seen, "
        "last_seen, count, first_release, last_release) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?) "
        "ON CONFLICT (type, module, function, area) DO UPDATE SET line = excluded.line, "
        "last_seen = excluded.last_seen, count = count + 1, last_release = excluded.last_release "
        "RETURNING id",
        (
            item.type,
            item.module,
            item.function,
            item.area,
            item.line,
            at,
            at,
            item.release,
            item.release,
        ),
    ).fetchone()
    conn.execute(
        "INSERT INTO error_counts (signature_id, minute, release, n) VALUES (?, ?, ?, 1) "
        "ON CONFLICT (signature_id, minute, release) DO UPDATE SET n = n + 1",
        (signature_id, _minute(item.at), item.release),
    )


def flush(db_path: Path) -> int:
    """Store the buffer; returns how many occurrences. A failure keeps them for the next flush."""
    with _flush_lock:
        with _buffer_lock:
            items = list(_buffer)
            _buffer.clear()
        if not items:
            return 0
        try:
            conn = _connect(db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for item in items:
                        _write(conn, item)
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 (by type only; this logger is never captured)
            with _buffer_lock:
                newer = list(_buffer)
                _buffer.clear()
                _buffer.extend(items + newer)  # over the limit, the oldest go
            log.warning("error store not written: %s", type(exc).__name__)
            return 0
        return len(items)


def counts(
    conn: sqlite3.Connection, since: datetime, until: datetime, *, area_prefix: str = ""
) -> dict[int, int]:
    """Occurrences per signature id in `[since, until)`, both rounded down to the minute."""
    rows = conn.execute(
        "SELECT c.signature_id, SUM(c.n) FROM error_counts c "
        "JOIN error_signatures s ON s.id = c.signature_id "
        "WHERE c.minute >= ? AND c.minute < ? AND substr(s.area, 1, ?) = ? "
        "GROUP BY c.signature_id",
        (_minute(since), _minute(until), len(area_prefix), area_prefix),
    ).fetchall()
    return {int(signature_id): int(n) for signature_id, n in rows}


def burst(
    conn: sqlite3.Connection,
    now: datetime,
    areas: Sequence[str],
    *,
    within: timedelta,
    lookback: timedelta,
) -> int:
    """The most occurrences in any `within` in a row of the last `lookback`, over every area that
    starts with one of `areas` (whole minutes, tech-design 11.2)."""
    rows = conn.execute(
        "SELECT c.minute, SUM(c.n) FROM error_counts c "
        "JOIN error_signatures s ON s.id = c.signature_id "
        "WHERE c.minute >= ? AND c.minute <= ? AND EXISTS ("
        "SELECT 1 FROM json_each(?) a WHERE substr(s.area, 1, length(a.value)) = a.value) "
        "GROUP BY c.minute",
        (_minute(now - lookback), _minute(now), json.dumps(list(areas))),
    ).fetchall()
    seen = [(datetime.fromisoformat(minute), int(n)) for minute, n in rows]
    return max(
        (sum(n for at, n in seen if start <= at < start + within) for start, _ in seen),
        default=0,
    )


def prune(db_path: Path) -> None:
    """Delete counts and starts older than 90 days; signatures and the newest start stay."""
    cutoff = clock.now() - KEEP
    conn = _connect(db_path)
    try:
        conn.execute("DELETE FROM error_counts WHERE minute < ?", (_minute(cutoff),))
        conn.execute(
            "DELETE FROM boots WHERE started_at < ? AND id < (SELECT MAX(id) FROM boots)",
            (_stamp(cutoff),),
        )
    finally:
        conn.close()


# --------------------------------------------------------------------------- restarts


def start_boot(db_path: Path) -> int:
    """Record this start; `after_crash` when the previous one never ended."""
    conn = _connect(db_path)
    try:
        (boot_id,) = conn.execute(
            "INSERT INTO boots (started_at, release, after_crash) VALUES (?, ?, "
            "COALESCE((SELECT ended_at IS NULL FROM boots ORDER BY id DESC LIMIT 1), 0)) "
            "RETURNING id",
            (_stamp(clock.now()), release()),
        ).fetchone()
        return int(boot_id)
    finally:
        conn.close()


def stop_boot(db_path: Path, boot_id: int) -> None:
    """Record a clean stop. Never raises: it runs first in a shutdown."""
    try:
        conn = _connect(db_path)
        try:
            conn.execute(
                "UPDATE boots SET ended_at = ? WHERE id = ?", (_stamp(clock.now()), boot_id)
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 (by type only)
        log.warning("clean stop not recorded: %s", type(exc).__name__)


def crashes_since(conn: sqlite3.Connection, since: datetime) -> int:
    """Starts at or after `since` that followed a crash."""
    row = conn.execute(
        "SELECT COUNT(*) FROM boots WHERE after_crash = 1 AND started_at >= ?", (_stamp(since),)
    ).fetchone()
    return int(row[0])


async def run_loop(db_path: Path, stop: asyncio.Event, *, every_s: float = FLUSH_EVERY_S) -> None:
    """Flush every 30 seconds and prune once a day; needs no lease (11.4)."""
    pruned_on = clock.now().date()
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=every_s)
        except TimeoutError:
            pass
        await asyncio.to_thread(flush, db_path)
        today = clock.now().date()
        if today != pruned_on:
            try:
                await asyncio.to_thread(prune, db_path)
                pruned_on = today
            except Exception as exc:  # noqa: BLE001 (by type only; the next pass retries)
                log.warning("error store not pruned: %s", type(exc).__name__)

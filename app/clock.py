"""The one place server code reads the time (issue F5, tech-design 6.1).

`now()` is real UTC time, except inside `frozen(at)`, where it is `at`. Jobs, event writes
and anything else that needs "now" call `now()` (or `now_ist()`), never `datetime.now()` or
`time.time()`, so a replay or a test can run a job at any time without waiting for it.

The frozen time lives in a `contextvars` variable: it follows the code a job calls (and
asyncio tasks started inside it) but never leaks into another thread or request. So a
plain thread a job starts itself does not see it either: pass the time in, or use
`contextvars.copy_context()` (asyncio tasks and `asyncio.to_thread` copy it already).
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

# India Standard Time. India has no daylight saving, so a fixed offset is exact and needs
# no tz database in the image.
IST = timezone(timedelta(hours=5, minutes=30), "IST")

_frozen: ContextVar[datetime | None] = ContextVar("ladle_frozen_clock", default=None)


# Dry-run clock (tech-design 6.11): with LADLE_DRY_RUN=1, `now()` is the real time plus the
# offset in <directory of LADLE_DB_PATH>/dryrun.json, written only by `python -m app.dryrun`.
DRY_RUN_ENV = "LADLE_DRY_RUN"
DRY_RUN_FILE = "dryrun.json"
# The largest offset taken seriously (about 100 years): more would overflow datetime.
_MAX_OFFSET_S = 100 * 366 * 86400.0
# (path, inode, mtime_ns, size) -> offset seconds; the file is read again when any of them changes.
_cache: tuple[tuple[str, int, int, int], float] | None = None


def dry_run_state_path() -> Path | None:
    """Where the dry-run state lives, or None when the switch is off or there is no DB path."""
    if os.environ.get(DRY_RUN_ENV) != "1":
        return None
    db = os.environ.get("LADLE_DB_PATH", "").strip()
    if not db:
        return None
    return Path(db).parent / DRY_RUN_FILE


def read_offset_s(path: Path) -> float:
    """The offset in a state file; 0 for a missing, unreadable, malformed, negative or
    non-finite one (6.11)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return 0.0
    value = data.get("offset_s") if isinstance(data, dict) else None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    offset = float(value)
    if not math.isfinite(offset) or offset < 0 or offset > _MAX_OFFSET_S:
        return 0.0
    return offset


def dry_run_offset() -> timedelta:
    """The dry-run offset in effect: zero unless LADLE_DRY_RUN=1 and the state file says so."""
    global _cache
    path = dry_run_state_path()
    if path is None:
        return timedelta(0)
    try:
        st = path.stat()
    except OSError:
        return timedelta(0)
    key = (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
    if _cache is None or _cache[0] != key:
        _cache = (key, read_offset_s(path))
    return timedelta(seconds=_cache[1])


def real_now() -> datetime:
    """The real UTC time, ignoring `frozen` and the dry-run offset (for the dry-run CLI)."""
    return datetime.now(UTC)


def now() -> datetime:
    """The current time, timezone-aware, in UTC (the frozen time inside `frozen`; real time
    plus the dry-run offset with LADLE_DRY_RUN=1, tech-design 6.11)."""
    at = _frozen.get()
    if at is not None:
        return at
    return datetime.now(UTC) + dry_run_offset()


def now_ist() -> datetime:
    """`now()` in IST, for schedules and dates the household sees (tech-design 6)."""
    return now().astimezone(IST)


@contextmanager
def frozen(at: datetime) -> Iterator[datetime]:
    """Make `now()` return `at` (in UTC) inside the block. The clock does not tick.

    A naive `at` is refused: its time zone would be a guess, and a wrong guess moves a
    Sunday 21:00 IST job by hours.
    """
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("frozen() needs a time with a UTC offset, such as +05:30")
    utc = at.astimezone(UTC)
    token = _frozen.set(utc)
    try:
        yield utc
    finally:
        _frozen.reset(token)

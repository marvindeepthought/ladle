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

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta, timezone

# India Standard Time. India has no daylight saving, so a fixed offset is exact and needs
# no tz database in the image.
IST = timezone(timedelta(hours=5, minutes=30), "IST")

_frozen: ContextVar[datetime | None] = ContextVar("ladle_frozen_clock", default=None)


def now() -> datetime:
    """The current time, timezone-aware, in UTC (the frozen time inside `frozen`)."""
    at = _frozen.get()
    return at if at is not None else datetime.now(UTC)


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

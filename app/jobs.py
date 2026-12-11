"""The job registry the scheduler and the replay tool share (issue F5, tech-design 6 and 6.1).

`JOBS` maps a job name from tech-design 6 (`week_plan`, `daily_check`, ...) to a function
that takes the database path. Each job issue adds its own entry (P3 adds `week_plan`); F5
ships it empty. A job reads the time only through `app.clock`.

`run` enforces one run at a time per job kind within this process, with a lock (one
machine, so that is enough, tech-design 6). A second run of a kind that is already
running raises `JobBusy` at once rather than queueing behind it: a late duplicate of a
scheduled run, or a replay started while the same job runs, should not run it twice.
"""

from __future__ import annotations

import importlib
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger(__name__)

Job = Callable[[Path], None]

JOBS: dict[str, Job] = {}

# Modules that add entries to JOBS when imported; each job issue appends its own (P3 adds
# the planner's module). `load_all` imports them, so the scheduler and the replay tool see
# every job without importing the modules themselves.
JOB_MODULES: tuple[str, ...] = (
    "app.backup",
    "app.intake",
    "app.alerts",
    "app.daily_check",
    "app.week_plan",
)

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


class UnknownJob(KeyError):
    """No job is registered under that name."""


class JobBusy(RuntimeError):
    """A run of this job kind is already going."""


def _lock_for(name: str) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(name)
        if lock is None:
            lock = _locks[name] = threading.Lock()
        return lock


def load_all() -> None:
    """Import every module in JOB_MODULES so its jobs are in JOBS."""
    for module in JOB_MODULES:
        importlib.import_module(module)


@contextmanager
def hold(name: str) -> Iterator[None]:
    """Hold job kind `name`'s one-run-at-a-time lock; `JobBusy` at once if it is taken.

    `run` uses it, and so does a caller that runs a job's body itself (P3's `plan_now`).
    """
    lock = _lock_for(name)
    if not lock.acquire(blocking=False):
        raise JobBusy(name)
    try:
        yield
    finally:
        lock.release()


def run(name: str, db_path: Path) -> None:
    """Run job `name` on the database at `db_path`; raises what the job raises."""
    fn = JOBS.get(name)
    if fn is None:
        raise UnknownJob(name)
    with hold(name):
        try:
            fn(db_path)
        except Exception as exc:
            record_result(name, db_path, exc)
            raise
        record_result(name, db_path, None)


def record_result(name: str, db_path: Path, error: Exception | None) -> None:
    """Raise or clear `job_failed:<name>` (A1, tech-design 11.2); never hides the job's error."""
    try:
        from app import alerts  # imported here: alerts registers itself in JOBS

        alerts.record_job_result(db_path, name, error)
    except Exception as exc:  # noqa: BLE001 (log by type only)
        log.warning("job_failed alert not written for %s: %s", name, type(exc).__name__)

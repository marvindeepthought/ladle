"""Run one job at a given time against a copy of the database (issue F5, tech-design 6.1).

    python scripts/replay.py --clock 2026-12-13T21:00:00+05:30 --data <private dir> \\
        --job week_plan [--out <path>]

<private dir>/ladle.db, if present, is the starting database: it is copied with SQLite's
backup API from a read-only connection and never written. Without it the run starts from an
empty database. Every <private dir>/seed/*.json (name order) is imported into the copy with
the F4 seed import. The copy goes to --out (default: a new file under the system temp
directory), which must not exist yet. Migrations are applied to the copy, then the job runs
inside clock.frozen(--clock) through jobs.run. The last line printed is the copy's path.

Exit codes: 0 the job finished; 1 the job raised, the same job was already running, or the
copy could not be prepared (only the error type is printed, since its message may hold
household data); 2 a usage problem, with no job run and no copy made.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sqlite3
import sys
import tempfile
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

# Run from a checkout without installing: make `app` importable from the repo root.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app import clock, db, jobs, seed  # noqa: E402

SOURCE_DB = "ladle.db"
SEED_DIR = "seed"


class UsageError(Exception):
    """A problem with the arguments or the data directory; nothing has run."""


def _parse_clock(value: str) -> datetime:
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        raise UsageError("--clock: not an ISO 8601 time") from None
    if at.tzinfo is None or at.utcoffset() is None:
        raise UsageError("--clock: needs a UTC offset, such as 2026-12-13T21:00:00+05:30")
    return at


def _copy_source(source: Path, target: Path) -> None:
    """Copy `source` into `target` with the backup API, reading the source read-only."""
    uri = source.resolve().as_uri() + "?mode=ro"
    with (
        contextlib.closing(sqlite3.connect(uri, uri=True)) as src,
        contextlib.closing(sqlite3.connect(target)) as dst,
    ):
        src.backup(dst)


# Settings that point a job at the real backup store (A3, tech-design 11.1). A replayed
# `backup` at a future time would otherwise prune every real backup older than 30 days
# before the fake date.
_BACKUP_SETTINGS = (
    "LADLE_BACKUP_DIR",
    "LADLE_RESTORE",
    "BUCKET_NAME",
    "AWS_ENDPOINT_URL_S3",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
)


@contextlib.contextmanager
def _replay_backup_store(out: Path) -> Iterator[Path]:
    """Point backups at a new directory next to the copy while the job runs; restore after."""
    saved = {name: os.environ.pop(name) for name in _BACKUP_SETTINGS if name in os.environ}
    store = Path(tempfile.mkdtemp(prefix=f"{out.stem}-backups-", dir=out.parent))
    os.environ["LADLE_BACKUP_DIR"] = str(store)
    try:
        yield store
    finally:
        os.environ.pop("LADLE_BACKUP_DIR", None)
        os.environ.update(saved)


def _prepare(args: argparse.Namespace) -> tuple[datetime, Path, list[Path], Path | None]:
    """Check everything before anything is written; raises UsageError."""
    at = _parse_clock(args.clock)
    if args.job not in jobs.JOBS:
        known = ", ".join(sorted(jobs.JOBS)) or "none registered"
        raise UsageError(f"--job: unknown job {args.job!r} (known: {known})")
    data: Path = args.data
    if not data.is_dir():
        raise UsageError(f"--data: not a directory: {data}")
    source = data / SOURCE_DB
    seed_dir = data / SEED_DIR
    seeds = sorted(seed_dir.glob("*.json")) if seed_dir.is_dir() else []
    if seeds:
        parsed = seed.check_files(seeds)
        if parsed.errors:  # count only: problem lines name dishes (private data)
            raise UsageError(
                f"{len(parsed.errors)} errors in seed files; nothing run "
                "(see them with scripts/import_catalog.py --check)"
            )
    out: Path | None = args.out
    if out is not None:
        if out.exists() or out.is_symlink():
            raise UsageError(f"--out: already exists, never overwritten: {out}")
        if not out.parent.is_dir():
            raise UsageError(f"--out: directory does not exist: {out.parent}")
    return at, source, seeds, out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--clock", required=True, help="ISO 8601 time with a UTC offset")
    parser.add_argument("--data", required=True, type=Path, help="private replay data dir")
    parser.add_argument("--job", required=True, help="job name (tech-design 6)")
    parser.add_argument("--out", type=Path, help="where the copy goes; must not exist")
    args = parser.parse_args(argv)

    jobs.load_all()
    try:
        at, source, seeds, out = _prepare(args)
    except UsageError as exc:
        print(f"replay: {exc}", file=sys.stderr)
        return 2

    if out is None:
        out = Path(tempfile.mkdtemp(prefix="ladle-replay-")) / "ladle.db"
    try:  # claim --out atomically, so a file that appeared since the check is not overwritten
        os.close(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        print(f"replay: --out: already exists, never overwritten: {out}", file=sys.stderr)
        return 2
    try:
        if source.is_file():
            _copy_source(source, out)
        db.migrate(out)
        if seeds:
            parsed = seed.import_files(out, seeds)
            if parsed.errors:  # checked above; a file changed underneath us
                print(f"replay: {len(parsed.errors)} errors in seed files", file=sys.stderr)
                print(out)
                return 1
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"replay: preparing the copy failed: {type(exc).__name__}", file=sys.stderr)
        print(out)
        return 1

    print(f"replay: {args.job} at {at.isoformat()} on {out}")
    try:
        with clock.frozen(at), _replay_backup_store(out):
            jobs.run(args.job, out)
    except Exception as exc:  # report the type only: the message may hold household data
        print(f"replay: {args.job} failed: {type(exc).__name__}", file=sys.stderr)
        print(out)
        return 1
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

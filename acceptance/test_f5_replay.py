"""F5 Fake clock and replay tooling (GitHub issue #14, specs/issues.md F5).

Criterion F5 (checks): `scripts/replay.py --clock <ISO> --data <private dir>` runs a job at a
given time against a copy of the DB; a test runs the week plan at a fixed Sunday 21:00.
The issue gives no prd 12 ID, so the criterion is split into parts; each test name carries
its part:

    F5.1 replay     replay.py runs a job at the given time against a copy of the database:
                    the job sees the fake time, writes only to the copy, the source
                    `ladle.db` is never written, seed files are imported into the copy,
                    usage problems exit 2 with nothing run, a failing job exits 1 without
                    printing data.
    F5.2 week plan  the week plan runs at a fixed Sunday 21:00 IST (2026-12-13, a Sunday)
                    through replay, and the events it writes carry that time.
    F5.3 clock      the fake-clock seam the replay rests on (tech-design 6.1, clock).
    F5.4 jobs       the job registry the replay and scheduler share (tech-design 6.1, jobs).

Interface contract (tech-design 6.1, added in commit badb626):

    app/clock.py   now() -> timezone-aware UTC datetime. IST = fixed UTC+05:30.
                   now_ist() = now() in IST. frozen(at): context manager; inside it now()
                   returns `at` converted to UTC; a naive `at` raises ValueError; outside it
                   now() is the real time; held per context (contextvars), so it reaches
                   code the job calls, including events.record (server_ts is the fake
                   time); a frozen clock does not tick.
    app/jobs.py    JOBS: dict name -> fn(db_path: Path) -> None (F5 ships it empty; P3 adds
                   week_plan). run(name, db_path) runs one job; a second run of the same
                   kind while one is going raises JobBusy (no waiting); an unknown name
                   raises UnknownJob.
    scripts/replay.py
                   --clock <ISO with offset> --data <dir> --job <name> [--out <path>].
                   <dir>/ladle.db (optional) is the starting DB, copied with SQLite's
                   backup API, opened read-only, never written; without it the run starts
                   empty. <dir>/seed/*.json (name order) are imported into the copy with
                   the F4 seed import; other subdirectories are left alone. The copy goes to
                   --out (default: a new file under the system temp directory); --out must
                   not exist. Pending migrations are applied to the copy, then the job runs
                   inside clock.frozen(--clock) through jobs.run. Last output line: the
                   copy's path. Exit 0 job finished; 1 job raised (error type printed,
                   never data); 2 usage problem (no offset on --clock, unknown job, missing
                   --data, --out exists, a seed file with problems), with nothing run.
                   replay.main(argv) returns the exit code.

Before P3 there is no real `week_plan`, so the tests register a stand-in under that name
(the contract's own route for tests). The stand-in reads the seeded catalog from the copy,
records a server event and notes the time it saw.

Fixtures in acceptance/fixtures/f5/ are synthetic: invented dishes and items. Everything
runs in-process or as a local subprocess on temp files; no network, no model, no Telegram.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "replay.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "f5"
DB_ENV = "LADLE_DB_PATH"

IST = timezone(timedelta(hours=5, minutes=30))
# 13 Dec 2026 is a Sunday; the week plan's slot is Sun 21:00 IST (tech-design 6).
SUNDAY_2100_IST = datetime(2026, 12, 13, 21, 0, tzinfo=IST)
SUNDAY_2100_ARG = "2026-12-13T21:00:00+05:30"
SUNDAY_2100_UTC = datetime(2026, 12, 13, 15, 30, tzinfo=UTC)

# Something a job could hold (an item name, a note) that must never reach replay's output.
PRIVATE_MARKER = "f5-private-marker-velvetgourd"


# --- helpers ---------------------------------------------------------------------------


def _purge_app_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def _import(name: str, why: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"F5: cannot import {name} ({why}, tech-design 6.1): {exc!r}")


def _clock() -> ModuleType:
    return _import("app.clock", "the fake clock")


def _jobs() -> ModuleType:
    return _import("app.jobs", "the job registry")


def _load_replay() -> ModuleType:
    if not SCRIPT.is_file():
        pytest.fail("F5: scripts/replay.py does not exist (tech-design 6.1)")
    spec = importlib.util.spec_from_file_location("f5_replay_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except ImportError as exc:
        pytest.fail(f"F5: scripts/replay.py does not import: {exc!r}")
    if not callable(getattr(module, "main", None)):
        pytest.fail("F5: scripts/replay.py has no main(argv) (tech-design 6.1)")
    return module


class Replay:
    """app.clock, app.jobs and replay loaded together, so the stand-in job is seen."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        monkeypatch.delenv(DB_ENV, raising=False)
        _purge_app_modules(monkeypatch)
        self.clock = _clock()
        self.jobs = _jobs()
        self.module = _load_replay()

    def register(self, name: str, fn: Callable[[Path], None]) -> None:
        self.monkeypatch.setitem(self.jobs.JOBS, name, fn)

    def run(self, argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
        """Call replay.main(argv); a usage SystemExit from argparse counts as its code."""
        try:
            code = self.module.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
        out, err = capsys.readouterr()
        return code, out, err


def _last_line(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    assert lines, "F5: replay printed nothing; the copy's path must be the last line"
    return lines[-1].strip()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _listing(directory: Path) -> list[str]:
    """Files in a directory, leaving out SQLite's -wal/-shm side files: a read-only open of a
    WAL database may leave them, and they are not the database file."""
    return sorted(
        p.name for p in directory.iterdir() if not p.name.endswith(("-wal", "-shm", "-journal"))
    )


def _tables(db: Path) -> set[str]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _boot_app(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a fully migrated database by booting F1's app on it (startup runs migrations)."""
    with monkeypatch.context() as m:
        m.setenv(DB_ENV, str(db_path))
        _purge_app_modules(m)
        try:
            module = importlib.import_module("app.main")
            from fastapi.testclient import TestClient
        except ImportError as exc:
            pytest.fail(f"F5: cannot import app.main to build a starting database: {exc!r}")
        with TestClient(module.app):
            pass


def _meal_swapped_event() -> dict[str, Any]:
    """A server-written event (prd 8.1 meal_swapped), synthetic, as in A1's tests."""
    return {
        "event_id": str(uuid.uuid4()),
        "type": "meal_swapped",
        "device_role": "household",
        "app_version": "0.0.0-test",
        "device_ts": "2026-12-13T21:00:00+05:30",
        "payload": {
            "date": "2026-12-14",
            "slot": "lunch",
            "from_dish": 1,
            "to_dish": 2,
            "offered_rank": 1,
            "via": "bot",
        },
    }


def _parse_ts(value: Any) -> datetime:
    """A stored timestamp as an aware datetime (naive text is read as UTC)."""
    assert value, "F5: server_ts is empty"
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _data_dir(tmp_path: Path, *, seed: list[Path] | None = None) -> Path:
    data = tmp_path / "private_data"
    data.mkdir()
    if seed is not None:
        seed_dir = data / "seed"
        seed_dir.mkdir()
        # Written in reverse so directory order is unlikely to match name order by luck.
        for f in reversed(seed):
            shutil.copyfile(f, seed_dir / f.name)
    return data


class StandIn:
    """A stand-in job: notes each call's db_path and clock reading, optionally does work."""

    def __init__(self, clock: ModuleType, work: Callable[[Path], None] | None = None) -> None:
        self.clock = clock
        self.work = work
        self.calls: list[tuple[Path, datetime, datetime]] = []

    def __call__(self, db_path: Path) -> None:
        self.calls.append((Path(db_path), self.clock.now(), self.clock.now_ist()))
        if self.work is not None:
            self.work(Path(db_path))


# --- F5.1 replay runs a job at a given time against a copy of the DB -------------------


def test_F5_1_replay_runs_job_at_given_time_on_a_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The job sees --clock, gets the copy (not the source), and the source is never written."""
    data = _data_dir(tmp_path)
    source = data / "ladle.db"
    _boot_app(source, monkeypatch)
    with contextlib.closing(sqlite3.connect(source)) as conn:
        conn.execute("CREATE TABLE f5_marker (value TEXT)")
        conn.execute("INSERT INTO f5_marker VALUES ('from-source')")
        conn.commit()
    source_hash = _sha256(source)
    data_listing = _listing(data)

    r = Replay(monkeypatch)
    seen: list[Any] = []

    def work(db_path: Path) -> None:
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            seen.extend(conn.execute("SELECT value FROM f5_marker").fetchall())
            conn.execute("INSERT INTO f5_marker VALUES ('written-by-job')")
            conn.commit()

    job = StandIn(r.clock, work)
    r.register("f5_probe", job)
    out_path = tmp_path / "replay_out" / "copy.db"
    out_path.parent.mkdir()

    code, out, err = r.run(
        [
            "--clock",
            SUNDAY_2100_ARG,
            "--data",
            str(data),
            "--job",
            "f5_probe",
            "--out",
            str(out_path),
        ],
        capsys,
    )

    assert code == 0, f"F5: replay exit {code}\nstdout:\n{out}\nstderr:\n{err}"
    assert len(job.calls) == 1, f"F5: the job ran {len(job.calls)} times, expected once"
    called_path, now_utc, now_ist = job.calls[0]
    assert called_path.resolve() == out_path.resolve(), (
        f"F5: the job got {called_path}, not the copy at --out {out_path}"
    )
    assert now_utc == SUNDAY_2100_UTC and now_utc.utcoffset() == timedelta(0), (
        f"F5: clock.now() inside the job was {now_utc!r}, expected {SUNDAY_2100_UTC!r} (UTC)"
    )
    assert now_ist == SUNDAY_2100_IST and now_ist.utcoffset() == timedelta(hours=5, minutes=30)
    assert seen == [("from-source",)], f"F5: the job's database lacks the source rows: {seen}"
    assert Path(_last_line(out)).resolve() == out_path.resolve(), (
        f"F5: the last output line must be the copy's path\nstdout:\n{out}"
    )
    with contextlib.closing(sqlite3.connect(out_path)) as conn:
        rows = sorted(conn.execute("SELECT value FROM f5_marker").fetchall())
    assert rows == [("from-source",), ("written-by-job",)], f"F5: copy holds {rows}"

    assert _sha256(source) == source_hash, "F5: replay wrote to the source ladle.db"
    with contextlib.closing(sqlite3.connect(source)) as conn:
        assert conn.execute("SELECT value FROM f5_marker").fetchall() == [("from-source",)]
    assert _listing(data) == data_listing, (
        "F5: replay changed the --data directory (it must only read it)"
    )

    real = r.clock.now()
    assert abs(real - datetime.now(UTC)) < timedelta(minutes=1), (
        f"F5: after replay returns, clock.now() is {real!r}; the fake time leaked out"
    )


def test_F5_1_replay_without_db_starts_empty_and_migrated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No ladle.db in --data: the run starts from an empty DB with every migration applied."""
    data = _data_dir(tmp_path)
    reference = tmp_path / "reference.db"
    _boot_app(reference, monkeypatch)
    expected_tables = _tables(reference)

    r = Replay(monkeypatch)
    seen_tables: list[set[str]] = []
    r.register("f5_probe", StandIn(r.clock, lambda p: seen_tables.append(_tables(p))))
    out_path = tmp_path / "copy.db"

    code, out, err = r.run(
        [
            "--clock",
            SUNDAY_2100_ARG,
            "--data",
            str(data),
            "--job",
            "f5_probe",
            "--out",
            str(out_path),
        ],
        capsys,
    )

    assert code == 0, f"F5: replay exit {code}\nstdout:\n{out}\nstderr:\n{err}"
    assert seen_tables, "F5: the job did not run"
    missing = sorted(expected_tables - seen_tables[0])
    assert not missing, f"F5: migrations were not applied before the job; missing {missing}"
    assert {"schema_migrations", "events", "dishes"} <= seen_tables[0]
    assert not (data / "ladle.db").exists(), "F5: replay created a ladle.db in --data"


def test_F5_1_replay_default_out_is_new_file_in_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without --out the copy is a new file under the system temp directory."""
    data = _data_dir(tmp_path)
    sys_tmp = tmp_path / "system_tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(sys_tmp))
    monkeypatch.setenv("TMPDIR", str(sys_tmp))

    r = Replay(monkeypatch)
    job = StandIn(r.clock)
    r.register("f5_probe", job)

    code, out, err = r.run(
        ["--clock", SUNDAY_2100_ARG, "--data", str(data), "--job", "f5_probe"], capsys
    )

    assert code == 0, f"F5: replay exit {code}\nstdout:\n{out}\nstderr:\n{err}"
    copy = Path(_last_line(out)).resolve()
    assert copy.is_file(), f"F5: the printed copy {copy} does not exist"
    assert copy.is_relative_to(sys_tmp.resolve()), (
        f"F5: default copy {copy} is not under the system temp directory {sys_tmp}"
    )
    assert job.calls and job.calls[0][0].resolve() == copy
    assert not any(data.rglob("*.db")), "F5: the default copy was written into --data"


def test_F5_1_replay_imports_seed_files_in_name_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """seed/*.json are imported into the copy, in name order; other files and dirs are left."""
    seed = [FIXTURES / "01_catalog.json", FIXTURES / "02_catalog_late.json"]
    seed.append(FIXTURES / "03_usual_haul.json")
    data = _data_dir(tmp_path, seed=seed)
    (data / "seed" / "readme.txt").write_text("not a seed file\n", encoding="utf-8")
    (data / "bills").mkdir()
    (data / "bills" / "unread.json").write_text("{not json at all", encoding="utf-8")

    r = Replay(monkeypatch)
    seen: dict[str, Any] = {}

    def work(db_path: Path) -> None:
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            seen["dishes"] = dict(conn.execute("SELECT name_en, name_ta FROM dishes").fetchall())
            seen["haul"] = sorted(r[0] for r in conn.execute("SELECT item FROM usual_haul"))

    r.register("f5_probe", StandIn(r.clock, work))
    out_path = tmp_path / "copy.db"

    code, out, err = r.run(
        [
            "--clock",
            SUNDAY_2100_ARG,
            "--data",
            str(data),
            "--job",
            "f5_probe",
            "--out",
            str(out_path),
        ],
        capsys,
    )

    assert code == 0, f"F5: replay exit {code}\nstdout:\n{out}\nstderr:\n{err}"
    assert seen, "F5: the job did not run"
    late = json.loads((FIXTURES / "02_catalog_late.json").read_text(encoding="utf-8"))
    late_name_ta = late["dishes"][0]["name_ta"]
    assert set(seen["dishes"]) == {"Duskpea Sambar", "Quillgrain Pongal", "Velvetgourd Poriyal"}, (
        f"F5: the seed catalogs were not imported before the job: {sorted(seen['dishes'])}"
    )
    assert seen["dishes"]["Duskpea Sambar"] == late_name_ta, (
        "F5: seed files were not imported in name order (02_ must win over 01_)"
    )
    assert seen["haul"] == ["duskpea", "quillgrain", "velvetgourd"]


@pytest.mark.parametrize(
    "case",
    ["clock_without_offset", "unknown_job", "missing_data_dir", "out_exists", "bad_seed_file"],
)
def test_F5_1_replay_usage_problem_exits_2_and_runs_nothing(
    case: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each usage problem in tech-design 6.1 exits 2, runs no job and makes no copy."""
    data = _data_dir(
        tmp_path, seed=[FIXTURES / "bad_catalog.json"] if case == "bad_seed_file" else None
    )
    out_path = tmp_path / "copy.db"
    clock_arg, job_name, data_arg = SUNDAY_2100_ARG, "f5_probe", str(data)
    if case == "clock_without_offset":
        clock_arg = "2026-12-13T21:00:00"
    elif case == "unknown_job":
        job_name = "f5_no_such_job"
    elif case == "missing_data_dir":
        data_arg = str(tmp_path / "no_such_dir")
    elif case == "out_exists":
        out_path.write_bytes(b"already here")

    r = Replay(monkeypatch)
    job = StandIn(r.clock)
    r.register("f5_probe", job)

    code, out, err = r.run(
        ["--clock", clock_arg, "--data", data_arg, "--job", job_name, "--out", str(out_path)],
        capsys,
    )

    assert code == 2, f"F5 ({case}): expected exit 2, got {code}\nstdout:\n{out}\nstderr:\n{err}"
    assert job.calls == [], f"F5 ({case}): the job ran despite a usage problem"
    if case == "out_exists":
        assert out_path.read_bytes() == b"already here", "F5: replay overwrote an existing --out"
    else:
        assert not out_path.exists(), f"F5 ({case}): a copy was made despite a usage problem"


def test_F5_1_replay_failing_job_exits_1_without_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A job that raises: exit 1, the error type is printed, the error's text is not."""
    data = _data_dir(tmp_path)
    r = Replay(monkeypatch)

    class F5StandInError(RuntimeError):
        pass

    def work(db_path: Path) -> None:
        raise F5StandInError(f"cannot plan with {PRIVATE_MARKER}")

    job = StandIn(r.clock, work)
    r.register("f5_probe", job)

    code, out, err = r.run(
        [
            "--clock",
            SUNDAY_2100_ARG,
            "--data",
            str(data),
            "--job",
            "f5_probe",
            "--out",
            str(tmp_path / "copy.db"),
        ],
        capsys,
    )

    assert len(job.calls) == 1, "F5: the job did not run"
    assert code == 1, (
        f"F5: a job that raised must exit 1, got {code}\nstdout:\n{out}\nstderr:\n{err}"
    )
    assert "F5StandInError" in out + err, "F5: the error type was not printed"
    assert PRIVATE_MARKER not in out + err, "F5: replay printed the error's text (data)"


def test_F5_1_replay_goes_through_jobs_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Replay calls jobs.run, so a replay while the same job kind is running does not run it."""
    data = _data_dir(tmp_path)
    r = Replay(monkeypatch)
    started, release = threading.Event(), threading.Event()

    def work(db_path: Path) -> None:
        if not started.is_set():
            started.set()
            release.wait(timeout=30)

    job = StandIn(r.clock, work)
    r.register("f5_probe", job)
    holder = threading.Thread(target=r.jobs.run, args=("f5_probe", tmp_path / "held.db"))
    holder.start()
    try:
        assert started.wait(timeout=10), "F5: jobs.run did not start the stand-in job"
        code, out, err = r.run(
            [
                "--clock",
                SUNDAY_2100_ARG,
                "--data",
                str(data),
                "--job",
                "f5_probe",
                "--out",
                str(tmp_path / "copy.db"),
            ],
            capsys,
        )
    finally:
        release.set()
        holder.join(timeout=30)

    assert len(job.calls) == 1, (
        "F5: replay ran the job while the same kind was running; it must go through jobs.run"
    )
    assert code != 0, f"F5: replay reported success though the job did not run\nstdout:\n{out}"


def test_F5_1_replay_cli_usage_error_exits_2(tmp_path: Path) -> None:
    """As a command: a --clock without an offset exits 2 and makes no copy."""
    if not SCRIPT.is_file():
        pytest.fail("F5: scripts/replay.py does not exist (tech-design 6.1)")
    data = _data_dir(tmp_path)
    out_path = tmp_path / "copy.db"
    env = dict(os.environ)
    env.pop(DB_ENV, None)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(REPO_ROOT), env.get("PYTHONPATH", "")) if p)
    for args in (
        ["--clock", "2026-12-13T21:00:00", "--job", "week_plan"],
        ["--clock", SUNDAY_2100_ARG, "--job", "f5_no_such_job"],
    ):
        result = subprocess.run(  # noqa: S603
            [sys.executable, str(SCRIPT), *args, "--data", str(data), "--out", str(out_path)],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 2, (
            f"F5: {args} should exit 2, got {result.returncode}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert not out_path.exists(), f"F5: {args} made a copy despite a usage problem"


# --- F5.2 the week plan at a fixed Sunday 21:00 ----------------------------------------


def test_F5_2_week_plan_runs_at_fixed_sunday_2100(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`replay --job week_plan --clock <Sun 21:00 IST>`: the job sees Sunday 21:00 IST, reads
    the seeded catalog and usual haul from the copy, and its events carry the fake time."""
    seed = [FIXTURES / "01_catalog.json", FIXTURES / "03_usual_haul.json"]
    data = _data_dir(tmp_path, seed=seed)
    r = Replay(monkeypatch)
    events = _import("app.events", "the event store, F2")
    seen: dict[str, Any] = {}

    def week_plan(db_path: Path) -> None:
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            seen["dishes"] = conn.execute("SELECT COUNT(*) FROM dishes").fetchone()[0]
            seen["haul"] = conn.execute("SELECT COUNT(*) FROM usual_haul").fetchone()[0]
            with conn:
                events.record(conn, _meal_swapped_event())

    job = StandIn(r.clock, week_plan)
    r.register("week_plan", job)  # P3's real job replaces this stand-in
    out_path = tmp_path / "week.db"

    code, out, err = r.run(
        [
            "--clock",
            SUNDAY_2100_ARG,
            "--data",
            str(data),
            "--job",
            "week_plan",
            "--out",
            str(out_path),
        ],
        capsys,
    )

    assert code == 0, f"F5: replay exit {code}\nstdout:\n{out}\nstderr:\n{err}"
    assert len(job.calls) == 1, "F5: week_plan did not run exactly once"
    _, now_utc, now_ist = job.calls[0]
    assert now_ist.weekday() == 6 and (now_ist.hour, now_ist.minute) == (21, 0), (
        f"F5: week_plan saw {now_ist!r}, not Sunday 21:00 IST"
    )
    assert now_ist.date().isoformat() == "2026-12-13"
    assert now_utc == SUNDAY_2100_UTC
    assert seen == {"dishes": 2, "haul": 3}, f"F5: week_plan saw {seen} in the copy"
    with contextlib.closing(sqlite3.connect(out_path)) as conn:
        stamps = [row[0] for row in conn.execute("SELECT server_ts FROM events")]
    assert len(stamps) == 1, f"F5: expected the week plan's one event in the copy, got {stamps}"
    assert _parse_ts(stamps[0]) == SUNDAY_2100_UTC, (
        f"F5: the event's server_ts is {stamps[0]!r}, not the replayed time (tech-design 6.1)"
    )


# --- F5.3 the clock ----------------------------------------------------------------------


def test_F5_3_clock_now_is_aware_utc_real_time() -> None:
    clock = _clock()
    now = clock.now()
    assert isinstance(now, datetime) and now.tzinfo is not None, "F5: clock.now() is naive"
    assert now.utcoffset() == timedelta(0), f"F5: clock.now() is not UTC: {now!r}"
    assert abs(now - datetime.now(UTC)) < timedelta(minutes=1), "F5: clock.now() is not real time"
    assert clock.IST.utcoffset(None) == timedelta(hours=5, minutes=30), "F5: clock.IST != +05:30"
    ist = clock.now_ist()
    assert ist.utcoffset() == timedelta(hours=5, minutes=30)
    assert abs(ist - datetime.now(UTC)) < timedelta(minutes=1)


def test_F5_3_frozen_returns_given_time_in_utc_and_does_not_tick() -> None:
    clock = _clock()
    with clock.frozen(SUNDAY_2100_IST):
        first = clock.now()
        time.sleep(0.02)
        second = clock.now()
        ist = clock.now_ist()
    assert first == SUNDAY_2100_UTC and first.utcoffset() == timedelta(0), (
        f"F5: frozen now() gave {first!r}, expected {SUNDAY_2100_UTC!r} in UTC"
    )
    assert second == first, "F5: a frozen clock ticked"
    assert ist == SUNDAY_2100_IST and ist.utcoffset() == timedelta(hours=5, minutes=30)
    assert abs(clock.now() - datetime.now(UTC)) < timedelta(minutes=1), (
        "F5: clock.now() is not real time after frozen() exits"
    )


def test_F5_3_frozen_refuses_naive_time() -> None:
    clock = _clock()
    with pytest.raises(ValueError), clock.frozen(datetime(2026, 12, 13, 21, 0)):  # noqa: DTZ001
        pass


def test_F5_3_frozen_restores_after_an_error() -> None:
    clock = _clock()
    with pytest.raises(KeyError), clock.frozen(SUNDAY_2100_IST):
        raise KeyError("boom")
    assert abs(clock.now() - datetime.now(UTC)) < timedelta(minutes=1), (
        "F5: the fake time stayed after frozen() exited with an error"
    )


def test_F5_3_frozen_is_per_context() -> None:
    clock = _clock()
    """A frozen clock in one thread (a replay) does not freeze another (the scheduler)."""
    seen: list[datetime] = []
    with clock.frozen(SUNDAY_2100_IST):
        worker = threading.Thread(target=lambda: seen.append(clock.now()))
        worker.start()
        worker.join(timeout=10)
        assert clock.now() == SUNDAY_2100_UTC
    assert seen, "F5: the other thread did not run"
    assert abs(seen[0] - datetime.now(UTC)) < timedelta(minutes=1), (
        f"F5: another thread saw the frozen time {seen[0]!r}; it must be held per context"
    )


def test_F5_3_events_record_uses_the_fake_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """events.record inside frozen(): server_ts is the fake time (tech-design 6.1)."""
    db_path = tmp_path / "ladle.db"
    _boot_app(db_path, monkeypatch)
    _purge_app_modules(monkeypatch)
    clock = _clock()
    events = _import("app.events", "the event store, F2")
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        with clock.frozen(SUNDAY_2100_IST), conn:
            assert events.record(conn, _meal_swapped_event()) is True
        stamps = [row[0] for row in conn.execute("SELECT server_ts FROM events")]
    assert len(stamps) == 1
    assert _parse_ts(stamps[0]) == SUNDAY_2100_UTC, (
        f"F5: server_ts is {stamps[0]!r}; events.record must read clock.now()"
    )


# --- F5.4 the job registry -------------------------------------------------------------


def _fresh_jobs(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    _purge_app_modules(monkeypatch)
    module = _jobs()
    assert isinstance(module.JOBS, dict), "F5: jobs.JOBS must be a plain dict"
    return module


def test_F5_4_run_passes_db_path_and_rejects_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = _fresh_jobs(monkeypatch)
    calls: list[Path] = []
    monkeypatch.setitem(jobs.JOBS, "f5_probe", lambda p: calls.append(Path(p)))
    jobs.run("f5_probe", tmp_path / "x.db")
    assert calls == [tmp_path / "x.db"], f"F5: jobs.run passed {calls}"
    assert "f5_no_such_job" not in jobs.JOBS
    with pytest.raises(jobs.UnknownJob):
        jobs.run("f5_no_such_job", tmp_path / "x.db")


def test_F5_4_same_kind_twice_raises_jobbusy_other_kinds_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = _fresh_jobs(monkeypatch)
    started, release = threading.Event(), threading.Event()
    counts = {"slow": 0, "other": 0}

    def slow(db_path: Path) -> None:
        counts["slow"] += 1
        started.set()
        release.wait(timeout=30)

    def other(db_path: Path) -> None:
        counts["other"] += 1

    monkeypatch.setitem(jobs.JOBS, "f5_slow", slow)
    monkeypatch.setitem(jobs.JOBS, "f5_other", other)
    db = tmp_path / "x.db"
    holder = threading.Thread(target=jobs.run, args=("f5_slow", db))
    holder.start()
    second: dict[str, BaseException | None] = {}

    def run_second() -> None:
        try:
            jobs.run("f5_slow", db)
            second["error"] = None
        except BaseException as exc:  # noqa: BLE001
            second["error"] = exc

    try:
        assert started.wait(timeout=10), "F5: the first run did not start"
        contender = threading.Thread(target=run_second)
        contender.start()
        contender.join(timeout=5)
        waited = contender.is_alive()
        jobs.run("f5_other", db)  # a different kind is not blocked
    finally:
        release.set()
        holder.join(timeout=30)
    if waited:
        contender.join(timeout=30)
    assert not waited, "F5: a second run of the same kind waited; it must raise JobBusy"
    assert isinstance(second.get("error"), jobs.JobBusy), (
        f"F5: a second run of the same kind gave {second.get('error')!r}, not jobs.JobBusy"
    )
    assert counts == {"slow": 1, "other": 1}, f"F5: runs were {counts}"

    jobs.run("f5_slow", db)  # free again once the first run ended
    assert counts["slow"] == 2


def test_F5_4_lock_released_after_job_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = _fresh_jobs(monkeypatch)
    attempts = {"n": 0}

    def flaky(db_path: Path) -> None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("first run fails")

    monkeypatch.setitem(jobs.JOBS, "f5_flaky", flaky)
    with pytest.raises(RuntimeError):
        jobs.run("f5_flaky", tmp_path / "x.db")
    jobs.run("f5_flaky", tmp_path / "x.db")  # must not raise JobBusy
    assert attempts["n"] == 2

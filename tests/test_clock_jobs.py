"""Unit tests for F5's clock seam, job registry and replay tool (tech-design 6.1).

The acceptance tests (acceptance/test_f5_replay.py) cover the contract; these cover the
builder's own choices: where real time may still be read, and replay's edge cases.
"""

from __future__ import annotations

import importlib.util
import re
import sqlite3
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest

from app import clock, jobs

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_TIME = re.compile(r"datetime\.now\(|datetime\.utcnow\(|date\.today\(|time\.time\(")
# The only places allowed to read the real time directly, each with its reason.
REAL_TIME_ALLOWED = {
    "app/clock.py": "the seam itself",
    # Migration bookkeeping records when the file was really applied, not a replayed time.
    "app/db.py": "schema_migrations.applied_at",
}


def test_app_reads_time_only_through_clock() -> None:
    offenders = []
    for path in sorted((REPO_ROOT / "app").rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in REAL_TIME_ALLOWED:
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if REAL_TIME.search(line):
                offenders.append(f"{rel}:{n}")
    assert not offenders, f"read time through app.clock.now() instead: {offenders}"


def test_frozen_nests_and_unwinds() -> None:
    a = datetime(2026, 12, 13, 15, 30, tzinfo=UTC)
    b = datetime(2026, 12, 14, 14, 30, tzinfo=UTC)
    with clock.frozen(a):
        with clock.frozen(b):
            assert clock.now() == b
        assert clock.now() == a
    assert clock.now() != a


def test_frozen_ist_date_crosses_midnight() -> None:
    # 19:00 UTC is 00:30 the next day in IST: dates the household sees come from now_ist().
    with clock.frozen(datetime(2026, 12, 13, 19, 0, tzinfo=UTC)):
        assert clock.now_ist().date().isoformat() == "2026-12-14"


@pytest.fixture
def replay(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    spec = importlib.util.spec_from_file_location("replay_unit", REPO_ROOT / "scripts/replay.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(jobs, "JOBS", {})
    monkeypatch.setattr(module.jobs, "JOBS", jobs.JOBS)
    yield module


def _args(data: Path, out: Path, job: str = "probe") -> list[str]:
    return ["--clock", "2026-12-13T21:00:00+05:30", "--data", str(data), "--job", job,
            "--out", str(out)]  # fmt: skip


def test_replay_busy_job_exits_1_and_says_so(
    replay: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    started, release = threading.Event(), threading.Event()

    def slow(db_path: Path) -> None:
        started.set()
        release.wait(10)

    jobs.JOBS["probe"] = slow
    t = threading.Thread(target=jobs.run, args=("probe", tmp_path / "other.db"))
    t.start()
    try:
        assert started.wait(10)
        assert replay.main(_args(tmp_path, tmp_path / "copy.db")) == 1
    finally:
        release.set()
        t.join()
    assert "JobBusy" in capsys.readouterr().err


def test_replay_copies_a_wal_source_with_uncheckpointed_rows(
    replay: ModuleType, tmp_path: Path
) -> None:
    source = tmp_path / "ladle.db"
    writer = sqlite3.connect(source)
    writer.execute("PRAGMA journal_mode = WAL")
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("CREATE TABLE t (v TEXT)")
    writer.execute("INSERT INTO t VALUES ('in-wal')")
    writer.commit()  # stays in the -wal file while this connection is open
    seen: list[list[tuple[str]]] = []

    def probe(db_path: Path) -> None:
        with sqlite3.connect(db_path) as conn:
            seen.append(conn.execute("SELECT v FROM t").fetchall())

    jobs.JOBS["probe"] = probe
    try:
        assert replay.main(_args(tmp_path, tmp_path / "copy.db")) == 0
    finally:
        writer.close()
    assert seen == [[("in-wal",)]]


def test_replay_out_symlink_is_refused(replay: ModuleType, tmp_path: Path) -> None:
    jobs.JOBS["probe"] = lambda db_path: None
    out = tmp_path / "link.db"
    out.symlink_to(tmp_path / "nowhere.db")  # dangling: exists() is False, still refused
    assert replay.main(_args(tmp_path, out)) == 2
    assert not (tmp_path / "nowhere.db").exists()


def test_llm_default_clock_follows_frozen(tmp_path: Path) -> None:
    # Replayed model runs (D5 cost week, B7 weekly cost line) must land on the replayed dates,
    # and the month cap must count the replayed month.
    from app import db, llm

    db_path = tmp_path / "ladle.db"
    db.migrate(db_path)
    model = llm.LLM(db_path, client=None)
    at = datetime(2026, 12, 13, 15, 30, tzinfo=UTC)
    with clock.frozen(at):
        run_id = model.start_run("week_plan")
    with sqlite3.connect(db_path) as conn:
        (started,) = conn.execute("SELECT started_at FROM runs WHERE id = ?", (run_id,)).fetchone()
    assert datetime.fromisoformat(started) == at

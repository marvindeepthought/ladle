"""Unit tests for I1 (app/intake.py, tech-design 6.2).

The acceptance tests in acceptance/test_i1_bill_validation.py cover I1, I2 and I6; these pin
the details around them. Temp files only, synthetic values, no network.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import clock, db, intake, jobs
from app.intake import Extraction, Line

AT = datetime(2026, 12, 12, 18, 0, tzinfo=clock.IST)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    p = tmp_path / "t.db"
    db.migrate(p)
    c = db.connect(p)
    c.execute(
        "INSERT INTO items (item, shelf_days, perishable, always_stocked)"
        " VALUES ('testgourd', 4, 1, 0), ('testsalt', NULL, 0, 1)"
    )
    c.close()
    return p


@pytest.fixture
def conn(path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(path)
    yield c
    c.close()


def _bill(total: float = 100.0, ref: str | None = None, store: str = "Test Stall") -> Extraction:
    return Extraction(
        store=store,
        purchased_on="2026-12-12",
        order_ref=ref,
        total=total,
        lines=[
            Line("gourd", qty=1, unit="kg", price=60.0, item="testgourd"),
            Line("salt", qty=1, unit="pkt", price=40.0, item="testsalt"),
        ],
    )


def _ingest(conn: sqlite3.Connection, ex: Extraction) -> tuple[int, intake.Outcome]:
    conn.execute("BEGIN")
    pid = intake.new_purchase(conn, source="photo")
    intake.save_extraction(conn, pid, ex)
    conn.execute("COMMIT")
    conn.execute("BEGIN")
    out = intake.check_and_apply(conn, pid)
    conn.execute("COMMIT")
    return pid, out


def test_line_sum_ignores_missing_prices_and_flags_them() -> None:
    check = intake.validate(Extraction("s", None, None, 10.0, [Line("a", price=10.0), Line("b")]))
    assert check.line_sum == 10.0
    assert check.total_ok
    assert check.flagged == [(1, "no_price")]
    assert not check.ok


def test_line_can_carry_two_flags() -> None:
    check = intake.validate(Extraction("s", None, None, 5.0, [Line("a", qty=0, price=-1.0)]))
    assert check.flagged == [(0, "bad_price"), (0, "bad_qty")]


def test_tolerance_uses_the_larger_of_two_rupees_and_one_percent() -> None:
    assert intake.validate(Extraction("s", None, None, 1000.0, [Line("a", price=990.0)])).total_ok
    assert not intake.validate(
        Extraction("s", None, None, 1000.0, [Line("a", price=989.0)])
    ).total_ok


def test_extraction_survives_a_crash_before_the_check(path: Path) -> None:
    c = db.connect(path)
    c.execute("BEGIN")
    pid = intake.new_purchase(c, source="photo")
    intake.save_extraction(c, pid, _bill())
    c.execute("COMMIT")
    c.close()  # "crash": the check never ran
    c = db.connect(path)
    c.execute("BEGIN")
    assert intake.check_and_apply(c, pid).state == "applied"
    c.execute("COMMIT")
    c.close()


def test_always_stocked_lines_stay_in_ledger_but_not_pantry(conn: sqlite3.Connection) -> None:
    pid, _ = _ingest(conn, _bill())
    assert conn.execute(
        "SELECT COUNT(*) FROM purchase_lines WHERE purchase_id = ?", (pid,)
    ).fetchone() == (2,)
    assert conn.execute("SELECT item, expires_on FROM pantry_items").fetchall() == [
        ("testgourd", "2026-12-16")
    ]


def test_a_deleted_duplicate_is_not_matched_again(conn: sqlite3.Connection) -> None:
    first, _ = _ingest(conn, _bill(ref="T-1"))
    _, second = _ingest(conn, _bill(ref="T-1"))
    _, third = _ingest(conn, _bill(ref="T-1"))
    assert second.duplicate_of == first
    assert third.duplicate_of == first


def test_apply_purchase_refuses_an_applied_or_duplicate_bill(conn: sqlite3.Connection) -> None:
    pid, _ = _ingest(conn, _bill(ref="T-2"))
    dup, _ = _ingest(conn, _bill(ref="T-2"))
    for target in (pid, dup):
        with pytest.raises(intake.IntakeError):
            intake.apply_purchase(conn, target)
    with pytest.raises(intake.IntakeError):
        intake.check_and_apply(conn, 9999)


def test_auto_apply_rolls_back_a_failing_bill_and_raises(
    path: Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    with clock.frozen(AT):
        pid, out = _ingest(conn, _bill(total=500.0))
    assert out.state == "invalid"

    def boom(*_: object) -> None:
        raise RuntimeError("fail")

    monkeypatch.setattr(intake, "_event", boom)
    with clock.frozen(AT + timedelta(hours=25)), pytest.raises(intake.IntakeError):
        jobs.run(intake.JOB_NAME, path)
    assert conn.execute("SELECT state FROM purchases WHERE id = ?", (pid,)).fetchone() == (
        "invalid",
    )
    assert conn.execute("SELECT COUNT(*) FROM pantry_items").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone() == (0,)


def test_auto_apply_leaves_fallback_notices_to_p5(path: Path, conn: sqlite3.Connection) -> None:
    with clock.frozen(AT):
        _ingest(conn, _bill(total=500.0))
    with clock.frozen(AT + timedelta(hours=24)):
        jobs.run(intake.JOB_NAME, path)
    assert conn.execute("SELECT kind, cap_usd, outcome FROM runs").fetchall() == [
        ("bill_auto_apply", 0, "fallback:invalid_bill")
    ]
    assert conn.execute("SELECT COUNT(*) FROM fallback_notices").fetchone() == (0,)


def test_job_module_is_listed() -> None:
    assert "app.intake" in jobs.JOB_MODULES
    jobs.load_all()
    assert jobs.JOBS[intake.JOB_NAME] is intake.apply_unconfirmed

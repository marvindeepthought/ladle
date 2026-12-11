"""Builder unit tests for P3 (tech-design 6.8), beyond acceptance/."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import clock, db, jobs, planner, rules, week_plan
from app.rules import Meal

IST = timezone(timedelta(hours=5, minutes=30))
SHOP = date(2026, 12, 13)
MON = date(2026, 12, 14)


@pytest.fixture
def conn(tmp_path: Path):
    path = tmp_path / "ladle.db"
    db.migrate(path)
    c = sqlite3.connect(path)
    c.execute(
        "INSERT INTO dishes (id, name_en, name_ta, slots, main_items, repeat_gap_days)"
        " VALUES (1, 'dish1', 't1', '[\"lunch\",\"dinner\"]', '[\"rice\"]', 3)"
    )
    c.commit()
    yield c
    c.close()


def _purchase(c: sqlite3.Connection, state: str, on: date | None, deleted: int = 0) -> None:
    c.execute(
        "INSERT INTO purchases (source, purchased_on, state, deleted) VALUES ('photo', ?, ?, ?)",
        (on.isoformat() if on else None, state, deleted),
    )


def test_hold_is_the_lock_jobs_run_uses() -> None:
    jobs.JOBS["p3_unit_probe"] = lambda _p: None
    try:
        with jobs.hold("p3_unit_probe"):
            with pytest.raises(jobs.JobBusy):
                jobs.run("p3_unit_probe", Path("unused.db"))
            with pytest.raises(jobs.JobBusy), jobs.hold("p3_unit_probe"):
                pass
        with jobs.hold("p3_unit_probe"):  # released after the block
            pass
    finally:
        del jobs.JOBS["p3_unit_probe"]


def test_week_plan_module_is_listed() -> None:
    assert "app.week_plan" in jobs.JOB_MODULES
    assert jobs.JOBS["week_plan"] is week_plan.plan


def test_a_valid_bill_beats_an_invalid_one(conn: sqlite3.Connection) -> None:
    _purchase(conn, "invalid", SHOP)
    assert rules.shop_bill(conn, SHOP) == "invalid"
    _purchase(conn, "valid", SHOP - timedelta(days=1))
    assert rules.shop_bill(conn, SHOP) == "bill"


def test_extracted_and_out_of_window_purchases_count_as_none(conn: sqlite3.Connection) -> None:
    _purchase(conn, "extracted", SHOP)
    _purchase(conn, "applied", SHOP - timedelta(days=7))
    _purchase(conn, "applied", SHOP + timedelta(days=7))
    _purchase(conn, "applied", None)  # undated and no event: not counted
    assert rules.shop_bill(conn, SHOP) == "none"


def test_planned_monday_and_target_week() -> None:
    assert rules.planned_monday(date(2026, 12, 13)) == MON  # Sunday -> next Monday
    assert rules.planned_monday(date(2026, 12, 19)) == MON  # Saturday -> its week
    assert week_plan.target_week(date(2026, 12, 18)) == MON  # Friday
    assert week_plan.target_week(date(2026, 12, 19)) == date(2026, 12, 21)  # Saturday


def test_write_slot_still_refuses_an_empty_slot_without_create(conn: sqlite3.Connection) -> None:
    version = planner.new_plan_version(conn, job="test")
    meal = [Meal(MON, "lunch", 0, 1)]
    with pytest.raises(ValueError):
        planner.write_slot(conn, MON, "lunch", meal, plan_version=version)
    planner.write_slot(conn, MON, "lunch", meal, plan_version=version, create=True)
    assert conn.execute("SELECT COUNT(*) FROM meals").fetchone()[0] == 1


def test_assumed_haul_needs_a_haul_plan_for_that_week(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO usual_haul (item, qty, unit) VALUES ('gourd', 1, 'kg')")
    assert rules.assumed_haul(conn, MON) == ()
    planner.new_plan_version(
        conn, job="week_plan", inputs={"monday": MON.isoformat(), "usual_haul": SHOP.isoformat()}
    )
    assert [p.item for p in rules.assumed_haul(conn, MON + timedelta(days=3))] == ["gourd"]
    assert rules.assumed_haul(conn, MON + timedelta(days=7)) == ()  # another week
    planner.new_plan_version(conn, job="daily_check", inputs={"monday": MON.isoformat()})
    assert len(rules.assumed_haul(conn, MON)) == 1  # only week_plan / plan_now rows decide


def test_unknown_job_name_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    with clock.frozen(datetime(2026, 12, 13, 21, 0, tzinfo=IST)), pytest.raises(ValueError):
        week_plan.run(path, job="daily_check")

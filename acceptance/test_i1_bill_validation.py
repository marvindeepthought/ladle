"""I1 Bill validation and duplicates (GitHub issue #18, specs/issues.md I1).

Criteria (prd 12, Intake), with prd 4.3 (the rule) and 5.4 steps 2 and 4:

    I1  Unit: lines that sum to the total within tolerance pass; ₹50 off fails and is
        flagged.
    I2  Unit: same order_ref twice -> second is a duplicate; same store, date and total ->
        duplicate.
    I6  Unit: a bill that fails validation is not in the pantry; after 24 h unconfirmed it is
        applied as extracted.

Each test name carries its criterion (i1, i2, i6).

Interface contract (tech-design 6.2, added in commit aa19278), as the tests use it:

    app/intake.py  Extraction(store, purchased_on 'YYYY-MM-DD', order_ref, total, lines) and
                   Line(raw_name, qty=None, unit=None, price=None, item=None, category=None),
                   dataclasses; `price` is the line amount in rupees.
                   new_purchase(conn, *, source, raw_path=None, account_label=None) -> id,
                   state `stored`, no event.
                   save_extraction(conn, purchase_id, extraction): needs `stored` (else
                   IntakeError); writes the row's store/purchased_on/order_ref/total, one
                   purchase_lines row per line in order, state `extracted`.
                   validate(extraction) -> Check(line_sum, total_ok, flagged, ok), pure.
                   total_ok when total present and |line_sum - total| <= max(2.0, 0.01 *
                   total) (TOLERANCE_RUPEES = 2.0, TOLERANCE_SHARE = 0.01). Line flags,
                   0-based index and code: no_price, bad_price (<= 0 or above the bill
                   total), bad_qty (qty given and <= 0). ok = total_ok and not flagged.
                   find_duplicate(conn, purchase_id) -> earlier id or None: a lower id,
                   deleted = 0, state not `stored`, with the same non-empty order_ref, or the
                   same store (trimmed, case-folded), purchased_on and total (to the paisa).
                   check_and_apply(conn, purchase_id) -> Outcome(state, check, duplicate_of):
                   needs `extracted` (else IntakeError); one `intake_extracted` event
                   (purchase_id, source, lines, total_ok, dupe; device_role system);
                   duplicate -> deleted = 1, stays `extracted`, nothing in the pantry;
                   valid -> `applied` at once; invalid -> `invalid`, not in the pantry.
                   apply_purchase(conn, purchase_id) -> pantry rows written: one
                   pantry_items row per line whose `item` names a non-always_stocked
                   `items` row (bought_on = purchased_on or today in IST, expires_on =
                   bought_on + shelf_days or NULL, status in_stock, source_line_id).
                   apply_unconfirmed(db_path): the job `bill_auto_apply` (jobs.JOBS, module
                   in jobs.JOB_MODULES). Applies every `invalid`, not deleted, unconfirmed
                   purchase whose intake_extracted server_ts is >= 24 h before clock.now(),
                   with an intake_confirmed event (how auto_24h, device_role system);
                   confirmed_at stays NULL. When it applies at least one: one `runs` row
                   (kind bill_auto_apply, cap_usd 0) and one fallback_notices row for it
                   (reasons ["invalid_bill"], sent_at NULL). Nothing to apply: no rows.
                   Twice: each bill applied once.
                   None of these functions commits; the caller owns the transaction.

Readings the contract leaves open, chosen here and named in the PR:
    - `intake_extracted.lines` is the number of lines (events carry no free text, prd 8.6).
    - `purchases.source` and the event's `source` are the same short code; the tests use
      `photo` (a bill photo, prd 4.3).
    - Outcome.state is the row's state after the call (`applied`, `invalid`); for a
      duplicate only `duplicate_of` and the row are checked.

The database is a temp file migrated by booting F1's app (as F4 and F5's tests do). The
fixture in acceptance/fixtures/i1/bills.json is synthetic: invented stores and items,
small amounts. No model, Telegram or network; the 24 h wait is the fake clock (F5).
"""

from __future__ import annotations

import contextlib
import importlib
import json
import sqlite3
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "i1"
DB_ENV = "LADLE_DB_PATH"
SOURCE = "photo"

IST = timezone(timedelta(hours=5, minutes=30))
# Saturday 12 Dec 2026, 18:00 IST: the bill arrives; the 24 h mark is Sunday 18:00 IST,
# before the 21:00 week plan.
UPLOADED_AT = datetime(2026, 12, 12, 18, 0, tzinfo=IST)


def _fixture() -> dict[str, Any]:
    return json.loads((FIXTURES / "bills.json").read_text(encoding="utf-8"))


# --- helpers ---------------------------------------------------------------------------


def _purge_app_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def _import(name: str, why: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"I1: cannot import {name} ({why}, tech-design 6.2): {exc!r}")


@dataclass
class Env:
    db_path: Path
    conn: sqlite3.Connection
    intake: ModuleType
    clock: ModuleType
    jobs: ModuleType


@pytest.fixture
def intake_mod(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """app.intake alone, for the pure validate() tests."""
    _purge_app_modules(monkeypatch)
    return _import("app.intake", "bill validation and duplicates")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    """A temp DB migrated by booting the app, the synthetic `items` rows, and fresh modules."""
    db_path = tmp_path / "ladle.db"
    monkeypatch.setenv(DB_ENV, str(db_path))
    _purge_app_modules(monkeypatch)
    main = _import("app.main", "the app, whose startup applies the migrations")
    from fastapi.testclient import TestClient

    with TestClient(main.app):
        pass
    intake = _import("app.intake", "bill validation and duplicates")
    clock = _import("app.clock", "the fake clock")
    jobs = _import("app.jobs", "the job registry")

    conn = sqlite3.connect(db_path)
    for it in _fixture()["items"]:
        conn.execute(
            "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
            " VALUES (?, ?, ?, ?, ?)",
            (it["item"], it["category"], it["shelf_days"], it["perishable"], it["always_stocked"]),
        )
    conn.commit()
    try:
        yield Env(db_path, conn, intake, clock, jobs)
    finally:
        conn.close()


def _extraction(intake: ModuleType, bill: dict[str, Any], **overrides: Any) -> Any:
    data = {**bill, **overrides}
    lines = [intake.Line(**line) for line in data["lines"]]
    return intake.Extraction(
        store=data["store"],
        purchased_on=data["purchased_on"],
        order_ref=data["order_ref"],
        total=data["total"],
        lines=lines,
    )


def _bill(name: str) -> dict[str, Any]:
    bill: dict[str, Any] = _fixture()["bills"][name]
    return bill


def _ingest(e: Env, bill: dict[str, Any], **overrides: Any) -> tuple[int, Any]:
    """new_purchase -> save_extraction -> commit -> check_and_apply -> commit."""
    pid = e.intake.new_purchase(e.conn, source=SOURCE)
    e.intake.save_extraction(e.conn, pid, _extraction(e.intake, bill, **overrides))
    e.conn.commit()
    outcome = e.intake.check_and_apply(e.conn, pid)
    e.conn.commit()
    return pid, outcome


def _rows(conn: sqlite3.Connection, sql: str, *args: Any) -> list[dict[str, Any]]:
    cur = conn.execute(sql, args)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def _purchase(conn: sqlite3.Connection, pid: int) -> dict[str, Any]:
    rows = _rows(
        conn,
        "SELECT id, source, store, order_ref, purchased_on, total, state, confirmed_at, deleted"
        " FROM purchases WHERE id = ?",
        pid,
    )
    assert len(rows) == 1, f"I1: purchase {pid} not found"
    return rows[0]


def _pantry_for(conn: sqlite3.Connection, pid: int) -> list[dict[str, Any]]:
    return _rows(
        conn,
        "SELECT p.item, p.qty, p.unit, p.bought_on, p.expires_on, p.status, p.source_line_id"
        " FROM pantry_items p JOIN purchase_lines l ON l.id = p.source_line_id"
        " WHERE l.purchase_id = ? ORDER BY p.item",
        pid,
    )


def _pantry_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM pantry_items").fetchone()[0])


def _events(conn: sqlite3.Connection, event_type: str) -> list[dict[str, Any]]:
    rows = _rows(
        conn,
        "SELECT type, payload, device_role, server_ts FROM events WHERE type = ? ORDER BY rowid",
        event_type,
    )
    for r in rows:
        r["payload"] = json.loads(r["payload"])
    return rows


def _events_for(conn: sqlite3.Connection, event_type: str, pid: int) -> list[dict[str, Any]]:
    return [r for r in _events(conn, event_type) if r["payload"].get("purchase_id") == pid]


def _auto_runs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return _rows(
        conn,
        "SELECT id, kind, cap_usd FROM runs WHERE kind = 'bill_auto_apply' ORDER BY id",
    )


def _notices(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return _rows(conn, "SELECT run_id, reasons, sent_at FROM fallback_notices ORDER BY run_id")


def _run_auto_apply(e: Env, at: datetime) -> None:
    """Run the bill_auto_apply job at a fake time through the registry (tech-design 6.1)."""
    e.jobs.load_all()
    assert "bill_auto_apply" in e.jobs.JOBS, (
        "I6: job `bill_auto_apply` is not in jobs.JOBS after jobs.load_all() (its module must"
        " be listed in jobs.JOB_MODULES, tech-design 6.2)"
    )
    with e.clock.frozen(at):
        e.jobs.run("bill_auto_apply", e.db_path)


def _flag_set(check: Any) -> set[tuple[int, str]]:
    return {(int(i), str(code)) for i, code in check.flagged}


# --- I1: validation --------------------------------------------------------------------


def test_i1_tolerance_constants(intake_mod: ModuleType) -> None:
    assert intake_mod.TOLERANCE_RUPEES == 2.0, "I1: TOLERANCE_RUPEES must be 2.0 (prd 5.4)"
    assert intake_mod.TOLERANCE_SHARE == 0.01, "I1: TOLERANCE_SHARE must be 0.01 (prd 5.4)"


def test_i1_lines_within_two_rupees_pass(intake_mod: ModuleType) -> None:
    check = intake_mod.validate(_extraction(intake_mod, _bill("within_rupees")))
    assert check.line_sum == pytest.approx(95.5), f"I1: line_sum {check.line_sum}, expected 95.5"
    assert check.total_ok is True, "I1: lines ₹1.50 under the total must pass"
    assert list(check.flagged) == [], f"I1: a clean bill was flagged: {check.flagged}"
    assert check.ok is True


def test_i1_two_rupee_edge_passes_and_just_over_fails(intake_mod: ModuleType) -> None:
    bill = _bill("within_rupees")  # lines sum to 95.5
    at_edge = intake_mod.validate(_extraction(intake_mod, bill, total=97.5))
    assert at_edge.total_ok is True, "I1: exactly ₹2 off must pass (<= tolerance)"
    over = intake_mod.validate(_extraction(intake_mod, bill, total=97.75))
    assert over.total_ok is False, "I1: ₹2.25 off a ₹97.75 bill must fail"
    assert over.ok is False


def test_i1_one_percent_tolerance_on_larger_bills(intake_mod: ModuleType) -> None:
    within = intake_mod.validate(_extraction(intake_mod, _bill("within_share")))
    assert within.line_sum == pytest.approx(495.0)
    assert within.total_ok is True, "I1: ₹5 off a ₹500 bill is within 1% and must pass"
    assert within.ok is True
    outside = intake_mod.validate(_extraction(intake_mod, _bill("outside_share")))
    assert outside.total_ok is False, "I1: ₹6 off a ₹500 bill is over 1% and must fail"
    assert outside.ok is False


def test_i1_fifty_rupees_off_fails(intake_mod: ModuleType) -> None:
    check = intake_mod.validate(_extraction(intake_mod, _bill("off_by_50")))
    assert check.line_sum == pytest.approx(95.5)
    assert check.total_ok is False, "I1: lines ₹50 under the total must fail the sum check"
    assert check.ok is False, "I1: a bill ₹50 off must not be ok"


def test_i1_missing_total_fails(intake_mod: ModuleType) -> None:
    check = intake_mod.validate(_extraction(intake_mod, _bill("within_rupees"), total=None))
    assert check.total_ok is False, "I1: no total means the sum can't be checked: not ok"
    assert check.ok is False


def test_i1_bad_lines_are_flagged_with_index_and_code(intake_mod: ModuleType) -> None:
    lines = [
        {"raw_name": "DUSKPEA", "qty": 1, "unit": "kg", "price": None},  # 0 no_price
        {"raw_name": "EMBERLEAF", "qty": 1, "unit": "bunch", "price": 0.0},  # 1 bad_price
        {"raw_name": "QUILLGRAIN", "qty": 1, "unit": "kg", "price": 120.0},  # 2 bad_price (> total)
        {"raw_name": "DUSKPEA", "qty": 0, "unit": "kg", "price": 10.0},  # 3 bad_qty
        {"raw_name": "EMBERLEAF", "qty": -1, "unit": "bunch", "price": 5.0},  # 4 bad_qty
        {"raw_name": "QUILLGRAIN", "price": 5.0},  # 5 fine: qty not given
        {"raw_name": "DUSKPEA", "qty": 1, "unit": "kg", "price": -3.0},  # 6 bad_price
    ]
    bill = {**_bill("within_rupees"), "total": 100.0, "lines": lines}
    check = intake_mod.validate(_extraction(intake_mod, bill))
    assert _flag_set(check) == {
        (0, "no_price"),
        (1, "bad_price"),
        (2, "bad_price"),
        (3, "bad_qty"),
        (4, "bad_qty"),
        (6, "bad_price"),
    }, f"I1: flagged lines {sorted(_flag_set(check))}"
    assert check.ok is False


def test_i1_flagged_line_fails_even_when_sum_matches(intake_mod: ModuleType) -> None:
    lines = [
        {"raw_name": "DUSKPEA", "qty": 0, "unit": "kg", "price": 40.0},
        {"raw_name": "EMBERLEAF", "qty": 1, "unit": "bunch", "price": 30.0},
    ]
    bill = {**_bill("within_rupees"), "total": 70.0, "lines": lines}
    check = intake_mod.validate(_extraction(intake_mod, bill))
    assert check.total_ok is True
    assert _flag_set(check) == {(0, "bad_qty")}
    assert check.ok is False, "I1: ok = total_ok and not flagged"


def test_i1_valid_bill_applied_at_once_with_event(env: Env) -> None:
    pid, outcome = _ingest(env, _bill("within_rupees"))
    row = _purchase(env.conn, pid)
    assert row["state"] == "applied", f"I1: a valid bill must be applied at once, got {row}"
    assert outcome.state == "applied"
    assert outcome.duplicate_of is None
    assert outcome.check.ok is True
    assert row["deleted"] == 0
    assert row["confirmed_at"] is None, "I1: applying a valid bill is not a confirmation"

    lines = _rows(
        env.conn,
        "SELECT raw_name, price FROM purchase_lines WHERE purchase_id = ? ORDER BY id",
        pid,
    )
    assert [r["raw_name"] for r in lines] == [
        x["raw_name"] for x in _bill("within_rupees")["lines"]
    ]

    # Fan-out (prd 5.2 rule 2): tracked veg to the pantry, the always-stocked staple not.
    pantry = _pantry_for(env.conn, pid)
    assert [p["item"] for p in pantry] == ["duskpea", "emberleaf"], f"I1: pantry {pantry}"
    by_item = {p["item"]: p for p in pantry}
    assert by_item["duskpea"]["bought_on"] == "2026-12-12"
    assert by_item["duskpea"]["expires_on"] == "2026-12-16", "I1: bought_on + shelf_days (4)"
    assert by_item["emberleaf"]["expires_on"] is None, "I1: NULL shelf_days -> NULL expiry"
    assert all(p["status"] == "in_stock" for p in pantry)
    assert by_item["duskpea"]["qty"] == pytest.approx(0.5)
    assert by_item["duskpea"]["unit"] == "kg"

    events = _events_for(env.conn, "intake_extracted", pid)
    assert len(events) == 1, f"I1: expected one intake_extracted event, got {len(events)}"
    ev = events[0]
    assert ev["device_role"] == "system"
    assert ev["payload"]["source"] == SOURCE == row["source"]
    assert ev["payload"]["lines"] == 3, "I1: `lines` is the number of lines"
    assert ev["payload"]["total_ok"] is True
    assert ev["payload"]["dupe"] is False


def test_i1_fifty_off_is_held_invalid_and_flagged_in_event(env: Env) -> None:
    pid, outcome = _ingest(env, _bill("off_by_50"))
    row = _purchase(env.conn, pid)
    assert row["state"] == "invalid", f"I1: a bill ₹50 off must be held as invalid, got {row}"
    assert outcome.state == "invalid"
    assert outcome.check.total_ok is False and outcome.check.ok is False
    assert outcome.duplicate_of is None
    assert _pantry_for(env.conn, pid) == [], "I1: an invalid bill must not reach the pantry"
    # The ledger still holds what was extracted (save_extraction), awaiting confirmation.
    n_lines = env.conn.execute(
        "SELECT COUNT(*) FROM purchase_lines WHERE purchase_id = ?", (pid,)
    ).fetchone()[0]
    assert n_lines == 3

    events = _events_for(env.conn, "intake_extracted", pid)
    assert len(events) == 1
    assert events[0]["payload"]["total_ok"] is False
    assert events[0]["payload"]["dupe"] is False
    assert events[0]["device_role"] == "system"


def test_i1_validation_reads_the_stored_extraction(env: Env) -> None:
    """check_and_apply validates from the stored row and lines (after a commit/restart)."""
    pid = env.intake.new_purchase(env.conn, source=SOURCE)
    assert _purchase(env.conn, pid)["state"] == "stored"
    env.intake.save_extraction(env.conn, pid, _extraction(env.intake, _bill("off_by_50")))
    env.conn.commit()
    assert _purchase(env.conn, pid)["state"] == "extracted"
    # A fresh connection, as after a crash between saving and checking.
    env.conn.close()
    env.conn = sqlite3.connect(env.db_path)
    outcome = env.intake.check_and_apply(env.conn, pid)
    env.conn.commit()
    assert outcome.check.line_sum == pytest.approx(95.5)
    assert outcome.check.total_ok is False
    assert _purchase(env.conn, pid)["state"] == "invalid"


def test_i1_state_guards_raise_intake_error(env: Env) -> None:
    intake = env.intake
    pid = intake.new_purchase(env.conn, source=SOURCE)
    with pytest.raises(intake.IntakeError):
        intake.check_and_apply(env.conn, pid)  # still `stored`
    intake.save_extraction(env.conn, pid, _extraction(intake, _bill("within_rupees")))
    with pytest.raises(intake.IntakeError):
        intake.save_extraction(env.conn, pid, _extraction(intake, _bill("within_rupees")))
    intake.check_and_apply(env.conn, pid)
    env.conn.commit()
    with pytest.raises(intake.IntakeError):
        intake.check_and_apply(env.conn, pid)  # already applied
    with pytest.raises(intake.IntakeError):
        intake.apply_purchase(env.conn, pid)  # already applied: no second fan-out
    env.conn.rollback()
    assert len(_pantry_for(env.conn, pid)) == 2


def test_i1_bought_on_defaults_to_today_in_ist(env: Env) -> None:
    # 01:00 IST on 13 Dec is still 12 Dec in UTC; the pantry date must be the IST one.
    at = datetime(2026, 12, 13, 1, 0, tzinfo=IST)
    with env.clock.frozen(at):
        pid, outcome = _ingest(env, _bill("within_rupees"), purchased_on=None)
    assert outcome.state == "applied"
    by_item = {p["item"]: p for p in _pantry_for(env.conn, pid)}
    assert by_item["duskpea"]["bought_on"] == "2026-12-13"
    assert by_item["duskpea"]["expires_on"] == "2026-12-17"


# --- I2: duplicates --------------------------------------------------------------------


def test_i2_same_order_ref_twice_second_is_duplicate(env: Env) -> None:
    first, out1 = _ingest(env, _bill("within_share"))
    assert out1.duplicate_of is None
    pantry_before = _pantry_count(env.conn)
    # Same order_ref; a different store spelling, date and total, so only the ref matches.
    second, out2 = _ingest(
        env,
        _bill("within_share"),
        store="Mosswick Grocer App",
        purchased_on="2026-12-12",
        total=495.0,
    )
    assert out2.duplicate_of == first, f"I2: same order_ref -> duplicate of {first}, got {out2}"
    row = _purchase(env.conn, second)
    assert row["deleted"] == 1, "I2: the duplicate row is marked deleted"
    assert row["state"] == "extracted", "I2: the duplicate stays `extracted`"
    assert _pantry_for(env.conn, second) == [], "I2: nothing from a duplicate reaches the pantry"
    assert _pantry_count(env.conn) == pantry_before
    assert _purchase(env.conn, first)["deleted"] == 0, "I2: the earlier purchase is untouched"

    ev = _events_for(env.conn, "intake_extracted", second)
    assert len(ev) == 1 and ev[0]["payload"]["dupe"] is True
    assert env.intake.find_duplicate(env.conn, second) == first


def test_i2_same_store_date_total_is_duplicate(env: Env) -> None:
    first, _ = _ingest(env, _bill("within_rupees"))
    pantry_before = _pantry_count(env.conn)
    # No order_ref; store differs only in case and outer spaces.
    second, out2 = _ingest(env, _bill("within_rupees"), store="  lantern LANE greens ")
    assert out2.duplicate_of == first, f"I2: same store, date and total -> duplicate, got {out2}"
    row = _purchase(env.conn, second)
    assert row["deleted"] == 1 and row["state"] == "extracted"
    assert _pantry_count(env.conn) == pantry_before
    ev = _events_for(env.conn, "intake_extracted", second)
    assert len(ev) == 1 and ev[0]["payload"]["dupe"] is True


def test_i2_invalid_bill_can_still_be_duplicate(env: Env) -> None:
    """An earlier bill held as invalid still counts (state not `stored`)."""
    first, out1 = _ingest(env, _bill("off_by_50"))
    assert out1.state == "invalid"
    second, out2 = _ingest(env, _bill("off_by_50"))
    assert out2.duplicate_of == first
    row = _purchase(env.conn, second)
    assert row["deleted"] == 1 and row["state"] == "extracted"


def test_i2_not_duplicate_when_store_date_or_total_differ(env: Env) -> None:
    first, _ = _ingest(env, _bill("within_rupees"))
    _, other_total = _ingest(env, _bill("off_by_50"))  # same store and date, other total
    assert other_total.duplicate_of is None
    _, other_date = _ingest(env, _bill("within_rupees"), purchased_on="2026-12-05")
    assert other_date.duplicate_of is None
    _, other_store = _ingest(env, _bill("within_rupees"), store="Brindle Corner Stores")
    assert other_store.duplicate_of is None
    assert _purchase(env.conn, first)["deleted"] == 0


def test_i2_total_compared_to_the_paisa(env: Env) -> None:
    first, _ = _ingest(env, _bill("within_rupees"))  # total 97.00
    _, near = _ingest(env, _bill("within_rupees"), total=97.01)
    assert near.duplicate_of is None, "I2: ₹97.01 is not ₹97.00"
    _, same = _ingest(env, _bill("within_rupees"), total=97.000001)
    assert same.duplicate_of == first, "I2: totals equal to the paisa are the same total"


def test_i2_only_earlier_live_processed_purchases_count(env: Env) -> None:
    intake = env.intake
    # A purchase still `stored` (not extracted) is not a match.
    intake.new_purchase(env.conn, source=SOURCE)
    first, _ = _ingest(env, _bill("within_share"))
    assert intake.find_duplicate(env.conn, first) is None, "I2: only an earlier purchase counts"
    # A deleted earlier purchase is not a match.
    env.conn.execute("UPDATE purchases SET deleted = 1 WHERE id = ?", (first,))
    env.conn.commit()
    second, out2 = _ingest(env, _bill("within_share"))
    assert out2.duplicate_of is None, "I2: a deleted purchase is not a duplicate source"
    assert _purchase(env.conn, second)["state"] == "applied"


def test_i2_empty_order_ref_does_not_match(env: Env) -> None:
    _ingest(env, _bill("within_rupees"), order_ref="")
    _, out = _ingest(env, _bill("within_share"), order_ref="")
    assert out.duplicate_of is None, "I2: an empty order_ref matches nothing"


# --- I6: the 24 h apply ----------------------------------------------------------------


def test_i6_invalid_bill_waits_then_applies_after_24h(env: Env) -> None:
    with env.clock.frozen(UPLOADED_AT):
        pid, outcome = _ingest(env, _bill("off_by_50"))
    assert outcome.state == "invalid"
    assert _pantry_for(env.conn, pid) == [], "I6: a bill that fails validation is not in the pantry"
    env.conn.close()

    # One minute short of 24 h: still waiting, no fallback written.
    _run_auto_apply(env, UPLOADED_AT + timedelta(hours=23, minutes=59))
    with contextlib.closing(sqlite3.connect(env.db_path)) as conn:
        assert _purchase(conn, pid)["state"] == "invalid", "I6: applied before 24 h"
        assert _pantry_for(conn, pid) == []
        assert _events_for(conn, "intake_confirmed", pid) == []
        assert _auto_runs(conn) == [], "I6: a run that applies nothing writes no runs row"
        assert _notices(conn) == [], "I6: a run that applies nothing writes no fallback notice"

    # At 24 h: applied as extracted.
    _run_auto_apply(env, UPLOADED_AT + timedelta(hours=24))
    with contextlib.closing(sqlite3.connect(env.db_path)) as conn:
        row = _purchase(conn, pid)
        assert row["state"] == "applied", f"I6: not applied after 24 h unconfirmed: {row}"
        assert row["confirmed_at"] is None, "I6: nobody confirmed, so confirmed_at stays NULL"
        assert row["deleted"] == 0
        assert row["total"] == pytest.approx(145.5), "I6: applied as extracted (total unchanged)"

        pantry = _pantry_for(conn, pid)
        assert [p["item"] for p in pantry] == ["duskpea", "emberleaf"], f"I6: pantry {pantry}"
        assert all(p["bought_on"] == "2026-12-12" for p in pantry)
        assert all(p["status"] == "in_stock" for p in pantry)

        confirmed = _events_for(conn, "intake_confirmed", pid)
        assert len(confirmed) == 1, f"I6: expected one intake_confirmed, got {confirmed}"
        assert confirmed[0]["payload"]["how"] == "auto_24h"
        assert confirmed[0]["device_role"] == "system"

        runs = _auto_runs(conn)
        assert len(runs) == 1, f"I6: expected one bill_auto_apply runs row, got {runs}"
        assert runs[0]["cap_usd"] == 0
        n_calls = conn.execute(
            "SELECT COUNT(*) FROM llm_calls WHERE run_id = ?", (runs[0]["id"],)
        ).fetchone()[0]
        assert n_calls == 0, "I6: the 24 h apply makes no model call"

        notices = _notices(conn)
        assert len(notices) == 1, f"I6: expected one fallback notice, got {notices}"
        assert notices[0]["run_id"] == runs[0]["id"]
        assert json.loads(notices[0]["reasons"]) == ["invalid_bill"]
        assert notices[0]["sent_at"] is None, "I6: P5 sends it; the job only queues it"

    # Running again applies nothing twice and writes no second run or notice.
    _run_auto_apply(env, UPLOADED_AT + timedelta(hours=25))
    with contextlib.closing(sqlite3.connect(env.db_path)) as conn:
        assert len(_pantry_for(conn, pid)) == 2, "I6: a second run applied the bill again"
        assert len(_events_for(conn, "intake_confirmed", pid)) == 1
        assert len(_auto_runs(conn)) == 1
        assert len(_notices(conn)) == 1


def test_i6_only_unconfirmed_live_invalid_bills_are_auto_applied(env: Env) -> None:
    with env.clock.frozen(UPLOADED_AT):
        valid, _ = _ingest(env, _bill("within_rupees"))
        invalid_a, _ = _ingest(env, _bill("off_by_50"))
        dupe, out_dupe = _ingest(env, _bill("off_by_50"))
        confirmed, _ = _ingest(
            env, _bill("off_by_50"), store="Brindle Corner Stores", purchased_on="2026-12-11"
        )
        removed, _ = _ingest(
            env, _bill("off_by_50"), store="Hollyfern Market", purchased_on="2026-12-10"
        )
    assert out_dupe.duplicate_of == invalid_a
    # Stand-ins for B9 (not built yet): one bill confirmed by a person, one discarded.
    env.conn.execute(
        "UPDATE purchases SET confirmed_at = ? WHERE id = ?",
        ("2026-12-12T13:00:00+00:00", confirmed),
    )
    env.conn.execute("UPDATE purchases SET deleted = 1 WHERE id = ?", (removed,))
    env.conn.commit()
    valid_pantry = len(_pantry_for(env.conn, valid))
    env.conn.close()

    _run_auto_apply(env, UPLOADED_AT + timedelta(hours=24, minutes=15))
    with contextlib.closing(sqlite3.connect(env.db_path)) as conn:
        assert _purchase(conn, invalid_a)["state"] == "applied"
        assert len(_pantry_for(conn, invalid_a)) == 2
        assert len(_pantry_for(conn, valid)) == valid_pantry, "I6: valid bill applied twice"
        for pid, why in (
            (dupe, "a duplicate"),
            (confirmed, "a confirmed bill"),
            (removed, "a deleted bill"),
        ):
            assert _pantry_for(conn, pid) == [], f"I6: the 24 h apply touched {why}"
            assert _events_for(conn, "intake_confirmed", pid) == [], f"I6: event for {why}"
        assert _purchase(conn, dupe)["state"] == "extracted"
        assert _purchase(conn, removed)["state"] == "invalid"
        assert len(_auto_runs(conn)) == 1, "I6: one run row per job run, however many bills"
        assert len(_notices(conn)) == 1


def test_i6_nothing_to_apply_writes_nothing(env: Env) -> None:
    with env.clock.frozen(UPLOADED_AT):
        _ingest(env, _bill("within_rupees"))
    env.conn.close()
    _run_auto_apply(env, UPLOADED_AT + timedelta(days=2))
    with contextlib.closing(sqlite3.connect(env.db_path)) as conn:
        assert _auto_runs(conn) == []
        assert _notices(conn) == []
        assert _events(conn, "intake_confirmed") == []


def test_i6_job_is_registered_and_calls_apply_unconfirmed(env: Env) -> None:
    env.jobs.load_all()
    assert "bill_auto_apply" in env.jobs.JOBS, "I6: bill_auto_apply missing from jobs.JOBS"
    assert callable(env.intake.apply_unconfirmed)
    # Direct call behaves like the job (it reads time from clock.now()).
    with env.clock.frozen(UPLOADED_AT):
        pid, _ = _ingest(env, _bill("off_by_50"))
    env.conn.close()
    with env.clock.frozen(UPLOADED_AT + timedelta(hours=24)):
        env.intake.apply_unconfirmed(env.db_path)
    with contextlib.closing(sqlite3.connect(env.db_path)) as conn:
        assert _purchase(conn, pid)["state"] == "applied"

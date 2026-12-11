"""Bill validation, duplicates and the 24 h apply (issue I1, tech-design 6.2).

prd 4.3 (the rule) and 5.4 steps 2 and 4. A purchase moves
stored -> extracted -> applied (valid, at once) or invalid; an invalid one is applied when
the household confirms it (B9) or, unconfirmed, by the `bill_auto_apply` job 24 h after it
was extracted. A duplicate is kept with `deleted = 1` and never applied.

Extraction (I3), normalization (I2, `app/normalize.py`) and the bot replies build on this.
No function here commits: the caller owns the transaction, and every state change writes
its event in it (tech-design 5). `apply_unconfirmed` is a job, so it opens and commits its
own transaction.
"""

from __future__ import annotations

import math
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app import __version__, clock, db, events, jobs

TOLERANCE_RUPEES = 2.0  # prd 5.4 [guess]
TOLERANCE_SHARE = 0.01  # prd 5.4 [guess]
AUTO_APPLY_AFTER = timedelta(hours=24)  # prd 4.3 [choice]
JOB_NAME = "bill_auto_apply"
FALLBACK_OUTCOME = "fallback:invalid_bill"
APP_VERSION = __version__  # shared with other server-written events (B1)


class IntakeError(ValueError):
    """A step was asked of a purchase in the wrong state (or one that doesn't exist)."""


@dataclass(frozen=True)
class Line:
    raw_name: str
    qty: float | None = None
    unit: str | None = None
    price: float | None = None  # the line amount in rupees
    item: str | None = None
    category: str | None = None


@dataclass(frozen=True)
class Extraction:
    store: str | None
    purchased_on: str | None  # YYYY-MM-DD
    order_ref: str | None
    total: float | None
    lines: list[Line] = field(default_factory=list)


@dataclass(frozen=True)
class Check:
    line_sum: float
    total_ok: bool
    flagged: list[tuple[int, str]]
    ok: bool


@dataclass(frozen=True)
class Outcome:
    state: str
    check: Check
    duplicate_of: int | None


# --- validation ------------------------------------------------------------------------


def validate(extraction: Extraction) -> Check:
    """Line sum against the total (within ₹2 or 1%) and per-line flags. Pure."""
    total = extraction.total
    line_sum = round(sum(ln.price for ln in extraction.lines if ln.price is not None), 2)
    total_ok = (
        total is not None
        and math.isfinite(total)
        and total > 0
        and math.isfinite(line_sum)
        and abs(line_sum - total) <= max(TOLERANCE_RUPEES, TOLERANCE_SHARE * total)
    )
    flagged: list[tuple[int, str]] = []
    for i, ln in enumerate(extraction.lines):
        if ln.price is None:
            flagged.append((i, "no_price"))
        elif (
            not math.isfinite(ln.price) or ln.price <= 0 or (total is not None and ln.price > total)
        ):
            flagged.append((i, "bad_price"))
        if ln.qty is not None and (not math.isfinite(ln.qty) or ln.qty <= 0):
            flagged.append((i, "bad_qty"))
    return Check(line_sum, total_ok, flagged, total_ok and not flagged)


# --- purchases -------------------------------------------------------------------------


def new_purchase(
    conn: sqlite3.Connection,
    *,
    source: str,
    raw_path: str | None = None,
    account_label: str | None = None,
) -> int:
    """Insert a purchase in state `stored`; the caller writes `bill_uploaded`."""
    cur = conn.execute(
        "INSERT INTO purchases (source, raw_path, account_label, state) VALUES (?, ?, ?, 'stored')",
        (source, raw_path, account_label),
    )
    return int(cur.lastrowid or 0)


def _row(conn: sqlite3.Connection, purchase_id: int) -> dict[str, Any]:
    cur = conn.execute(
        "SELECT id, source, store, order_ref, purchased_on, total, state, deleted"
        " FROM purchases WHERE id = ?",
        (purchase_id,),
    )
    names = [d[0] for d in cur.description]
    row = cur.fetchone()
    if row is None:
        raise IntakeError(f"purchase {purchase_id} does not exist")
    return dict(zip(names, row, strict=True))


def _require(row: dict[str, Any], *states: str) -> None:
    if row["state"] not in states or row["deleted"]:
        raise IntakeError(
            f"purchase {row['id']} is in state {row['state']!r}"
            f"{' (deleted)' if row['deleted'] else ''}; needs {' or '.join(states)}"
        )


def save_extraction(conn: sqlite3.Connection, purchase_id: int, extraction: Extraction) -> None:
    """Store the extraction (row fields and lines) before any check; state -> extracted."""
    _require(_row(conn, purchase_id), "stored")
    conn.execute(
        "UPDATE purchases SET store = ?, purchased_on = ?, order_ref = ?, total = ?,"
        " state = 'extracted' WHERE id = ?",
        (
            extraction.store,
            _iso_date(extraction.purchased_on),
            extraction.order_ref,
            _finite(extraction.total),
            purchase_id,
        ),
    )
    conn.executemany(
        "INSERT INTO purchase_lines (purchase_id, raw_name, item, qty, unit, price, category)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (purchase_id, ln.raw_name, ln.item, ln.qty, ln.unit, ln.price, ln.category)
            for ln in extraction.lines
        ],
    )


def _iso_date(value: object) -> str | None:
    """`value` if it is a real YYYY-MM-DD date, else None (a misread date)."""
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _stored_extraction(conn: sqlite3.Connection, row: dict[str, Any]) -> Extraction:
    lines = [
        Line(raw_name=r[0], qty=r[1], unit=r[2], price=r[3], item=r[4], category=r[5])
        for r in conn.execute(
            "SELECT raw_name, qty, unit, price, item, category FROM purchase_lines"
            " WHERE purchase_id = ? ORDER BY id",
            (row["id"],),
        )
    ]
    return Extraction(row["store"], row["purchased_on"], row["order_ref"], row["total"], lines)


def _store_key(store: str | None) -> str:
    return (store or "").strip().casefold()


def _finite(value: float | None) -> float | None:
    """`value` if it is a usable total, else None (a misread total such as 1e400)."""
    if value is None or not math.isfinite(value) or not math.isfinite(value * 100):
        return None  # non-finite, or so large its paise overflow (above about 1.8e306)
    return value


def _paisa(total: float | None) -> int | None:
    total = _finite(total)
    return None if total is None else round(total * 100)


def find_duplicate(conn: sqlite3.Connection, purchase_id: int) -> int | None:
    """An earlier live, processed purchase with the same order_ref, or same store/date/total."""
    row = _row(conn, purchase_id)
    ref = (row["order_ref"] or "").strip()
    store = _store_key(row["store"])
    paisa = _paisa(row["total"])
    for pid, o_ref, o_store, o_date, o_total in conn.execute(
        "SELECT id, order_ref, store, purchased_on, total FROM purchases"
        " WHERE id < ? AND deleted = 0 AND state != 'stored' ORDER BY id",
        (purchase_id,),
    ):
        if ref and (o_ref or "").strip() == ref:
            return int(pid)
        if (
            store
            and row["purchased_on"] is not None
            and paisa is not None
            and _store_key(o_store) == store
            and o_date == row["purchased_on"]
            and _paisa(o_total) == paisa
        ):
            return int(pid)
    return None


def _event(conn: sqlite3.Connection, type_: str, payload: dict[str, Any]) -> None:
    events.record(
        conn,
        {
            "event_id": str(uuid.uuid4()),
            "type": type_,
            "device_role": "system",
            "app_version": APP_VERSION,
            "device_ts": clock.now().isoformat(timespec="milliseconds"),
            "payload": payload,
        },
    )


def check_and_apply(conn: sqlite3.Connection, purchase_id: int) -> Outcome:
    """Validate the saved extraction, dedupe, and apply a valid bill at once."""
    row = _row(conn, purchase_id)
    _require(row, "extracted")
    extraction = _stored_extraction(conn, row)
    check = validate(extraction)
    duplicate_of = find_duplicate(conn, purchase_id)
    _event(
        conn,
        "intake_extracted",
        {
            "purchase_id": purchase_id,
            "source": row["source"],
            "lines": len(extraction.lines),
            "total_ok": check.total_ok,
            "dupe": duplicate_of is not None,
        },
    )
    if duplicate_of is not None:
        conn.execute("UPDATE purchases SET deleted = 1 WHERE id = ?", (purchase_id,))
        return Outcome("extracted", check, duplicate_of)
    if check.ok:
        conn.execute("UPDATE purchases SET state = 'valid' WHERE id = ?", (purchase_id,))
        apply_purchase(conn, purchase_id)
        return Outcome("applied", check, None)
    conn.execute("UPDATE purchases SET state = 'invalid' WHERE id = ?", (purchase_id,))
    return Outcome("invalid", check, None)


def apply_purchase(conn: sqlite3.Connection, purchase_id: int) -> int:
    """Fan a valid or invalid purchase out to the pantry; state -> applied. No event."""
    row = _row(conn, purchase_id)
    _require(row, "valid", "invalid")
    written = 0
    for (line_id,) in conn.execute(
        "SELECT id FROM purchase_lines WHERE purchase_id = ? ORDER BY id", (purchase_id,)
    ).fetchall():
        written += fan_out_line(conn, int(line_id))
    conn.execute("UPDATE purchases SET state = 'applied' WHERE id = ?", (purchase_id,))
    return written


def fan_out_line(conn: sqlite3.Connection, line_id: int) -> bool:
    """Write the line's one pantry row (I3, tech-design 6.7), as `apply_purchase` does: only
    when its `item` is a tracked item and it has no `in_stock` row yet. Never commits."""
    found = conn.execute(
        "SELECT l.item, l.qty, l.unit, i.shelf_days, p.purchased_on FROM purchase_lines l"
        " JOIN items i ON i.item = l.item JOIN purchases p ON p.id = l.purchase_id"
        " WHERE l.id = ? AND i.always_stocked = 0",
        (line_id,),
    ).fetchone()
    if found is None:
        return False
    if conn.execute(
        "SELECT 1 FROM pantry_items WHERE source_line_id = ? AND status = 'in_stock'", (line_id,)
    ).fetchone():
        return False
    item, qty, unit, shelf_days, purchased_on = found
    bought_on = _iso_date(purchased_on) or clock.now_ist().date().isoformat()
    expires_on = (
        None
        if shelf_days is None
        else (date.fromisoformat(bought_on) + timedelta(days=int(shelf_days))).isoformat()
    )
    conn.execute(
        "INSERT INTO pantry_items (item, qty, unit, bought_on, expires_on, status,"
        " source_line_id) VALUES (?, ?, ?, ?, ?, 'in_stock', ?)",
        (item, qty, unit, bought_on, expires_on, line_id),
    )
    return True


# --- the 24 h apply (job) --------------------------------------------------------------


def _due(conn: sqlite3.Connection) -> list[int]:
    now = clock.now()
    due: list[int] = []
    for pid, extracted_at in conn.execute(
        "SELECT p.id, MAX(e.server_ts) FROM purchases p"
        " JOIN events e ON e.type = 'intake_extracted'"
        "  AND json_extract(e.payload, '$.purchase_id') = p.id"
        " WHERE p.state = 'invalid' AND p.deleted = 0 AND p.confirmed_at IS NULL"
        " GROUP BY p.id ORDER BY p.id"
    ).fetchall():
        if now - datetime.fromisoformat(extracted_at) >= AUTO_APPLY_AFTER:
            due.append(int(pid))
    return due


def apply_unconfirmed(db_path: Path) -> None:
    """Apply, as extracted, every invalid bill left unconfirmed for 24 h (a fallback)."""
    conn = db.connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        failed: list[int] = []
        try:
            applied = 0
            for pid in _due(conn):
                # One savepoint per bill: a bill that fails is rolled back alone, so it
                # can't hold back the others (tech-design 6.2).
                conn.execute("SAVEPOINT bill")
                try:
                    apply_purchase(conn, pid)
                    _event(conn, "intake_confirmed", {"purchase_id": pid, "how": "auto_24h"})
                except Exception:
                    conn.execute("ROLLBACK TO bill")
                    conn.execute("RELEASE bill")
                    failed.append(pid)
                    continue
                conn.execute("RELEASE bill")
                applied += 1
            if applied:
                stamp = clock.now().isoformat(timespec="seconds")
                # Written directly, not through llm.start_run: this run calls no model. The
                # outcome carries the fallback reason; P5 sends the message and writes the
                # append-only fallback_notices row then (tech-design 4, 6, 6.2).
                conn.execute(
                    "INSERT INTO runs (kind, started_at, ended_at, cap_usd, outcome)"
                    " VALUES (?, ?, ?, 0, ?)",
                    (JOB_NAME, stamp, stamp, FALLBACK_OUTCOME),
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    if failed:
        # Ids only, never bill data; the others were applied and committed above.
        raise IntakeError(f"bill_auto_apply could not apply purchases {failed}")


jobs.JOBS[JOB_NAME] = apply_unconfirmed

"""Spend totals and the spend reply (S1; prd 4.4; tech-design 4.2).

Read only: nothing here writes or logs an event (the bot's `bot_message` records the ask).
Amounts are sums of `purchase_lines.price` over counted purchases: not deleted, state
`valid` or `applied`, in the month of `purchased_on`.
"""

from __future__ import annotations

import sqlite3
from datetime import date

from app import clock

GROUPS = ("category", "store")
COUNTED_STATES = ("valid", "applied")
NO_BILLS = "No bills yet"

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_GROUP_SQL = {
    "category": "COALESCE(NULLIF(TRIM(l.category), ''), 'other')",
    "store": "COALESCE(NULLIF(TRIM(p.store), ''), 'unknown')",
}


def _check_month(month: str) -> tuple[int, int]:
    try:
        year_s, mon_s = month.split("-")
        year, mon = int(year_s), int(mon_s)
    except ValueError:
        raise ValueError("month must be YYYY-MM") from None
    if len(year_s) != 4 or len(mon_s) != 2 or not 1 <= mon <= 12:
        raise ValueError("month must be YYYY-MM")
    return year, mon


def _where(month: str, source: str | None) -> tuple[str, list[object]]:
    sql = (
        "p.deleted = 0 AND p.state IN (?, ?) AND p.purchased_on IS NOT NULL "
        "AND substr(p.purchased_on, 1, 7) = ?"
    )
    params: list[object] = [*COUNTED_STATES, month]
    if source is not None:
        sql += " AND p.source = ?"
        params.append(source)
    return sql, params


def spend_totals(
    conn: sqlite3.Connection, month: str, group_by: str, source: str | None = None
) -> dict[str, float]:
    """Totals for one `YYYY-MM` month by `category` or `store`, largest first, then by name."""
    if group_by not in GROUPS:
        raise ValueError(f"group_by must be one of {GROUPS}")
    _check_month(month)
    where, params = _where(month, source)
    rows = conn.execute(
        f"SELECT {_GROUP_SQL[group_by]} AS g, SUM(COALESCE(l.price, 0)) "  # noqa: S608
        "FROM purchase_lines l JOIN purchases p ON p.id = l.purchase_id "
        f"WHERE {where} GROUP BY g",
        params,
    ).fetchall()
    totals = {str(g): round(float(amount), 2) for g, amount in rows}
    return dict(sorted(totals.items(), key=lambda kv: (-kv[1], kv[0])))


def _sources(conn: sqlite3.Connection, month: str, source: str | None) -> list[str]:
    where, params = _where(month, source)
    rows = conn.execute(
        "SELECT DISTINCT p.source FROM purchase_lines l JOIN purchases p "  # noqa: S608
        f"ON p.id = l.purchase_id WHERE {where}",
        params,
    ).fetchall()
    return sorted(str(r[0]) for r in rows)


def _grand_total(conn: sqlite3.Connection, month: str, source: str | None) -> float:
    where, params = _where(month, source)
    (amount,) = conn.execute(
        "SELECT COALESCE(SUM(COALESCE(l.price, 0)), 0) FROM purchase_lines l "  # noqa: S608
        f"JOIN purchases p ON p.id = l.purchase_id WHERE {where}",
        params,
    ).fetchone()
    return round(float(amount), 2)


def _money(amount: float) -> str:
    return f"₹{amount:.2f}"


def _month_label(month: str) -> str:
    year, mon = _check_month(month)
    return f"{_MONTHS[mon - 1]} {year}"


def _block(conn: sqlite3.Connection, month: str, group_by: str, source: str | None) -> list[str]:
    header = f"Spend {_month_label(month)} by {group_by}"
    if source is not None:
        header += f" ({source})"
    totals = spend_totals(conn, month, group_by, source)
    if not totals:
        return [header, NO_BILLS]
    lines = [header]
    lines += [f"{name}  {_money(amount)}" for name, amount in totals.items()]
    lines.append(f"Total  {_money(_grand_total(conn, month, source))}")
    lines.append("Sources: " + ", ".join(_sources(conn, month, source)))
    return lines


def _previous(month: str) -> str:
    year, mon = _check_month(month)
    return f"{year - 1}-12" if mon == 1 else f"{year}-{mon - 1:02d}"


def spend_reply(
    conn: sqlite3.Connection,
    month: str | None = None,
    group_by: str = "category",
    source: str | None = None,
) -> str:
    """Plain-text spend reply: one month, or this month and last month (IST) by default."""
    if group_by not in GROUPS:
        raise ValueError(f"group_by must be one of {GROUPS}")
    if month is None:
        today: date = clock.now_ist().date()
        this = f"{today.year:04d}-{today.month:02d}"
        months = [this, _previous(this)]
    else:
        months = [month]
    blocks = ["\n".join(_block(conn, m, group_by, source)) for m in months]
    return "\n\n".join(blocks)

"""Bot read replies and slash commands (issue B4; contract in tech-design 8.5).

`Reads` answers the read actions B2 chooses (`show_plan`, `show_shopping_list`, `show_spend`,
`show_notes`, `admin_summary`) and the slash commands, which never reach the model, so they
work with no key, past a cap and past the loop guard (prd 4.2). Everything here only reads:
no table changes and no event of its own (Intent writes the one `bot_message` event).

Replies are plain text: item, store and note text come from bills and the household, so they
are never sent with a Telegram parse mode (tech-design 4.2).
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

from app import alerts, clock, db, llm, shopping, spend
from app.bot import actions
from app.bot.actions import Choice
from app.bot.poller import Incoming
from app.bot.telegram import TelegramClient

ADMIN_ONLY = "Only the admin can see that."
UNKNOWN_COMMAND = "I don't know that command."
COMMANDS = "Commands: /today /tomorrow /week /list /spend /notes /bill <number>"
ADMIN_COMMAND = "/admin"
SWAP_COMMAND = "/swap"  # B5 (8.6): listed in help when the swap flow is wired
NO_NOTES = "No open notes"
BILL_USAGE = "Send /bill and a purchase number, like /bill 12."
ORDERS_FOOTER = "Send /bill <number> to see its lines."
# Telegram's message limit is 4,096 characters (recalled, unverified: core.telegram.org is not
# reachable from the build session); a longer reply goes as several messages, split at lines.
MAX_MESSAGE_CHARS = 4000

# purchases.source codes as the household reads them (prd 4.4).
SOURCE_LABELS: Mapping[str, str] = MappingProxyType(
    {"photo": "veg bill", "note": "notes", "blinkit": "Blinkit", "instamart": "Instamart"}
)

# Runs that are not jobs: left out of the admin summary's "Last runs".
_NOT_JOBS = ("bot_message", "eval", "test")

_COMMAND = re.compile(r"^/([A-Za-z_]+)(?:@\w+)?$")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


# --------------------------------------------------------------------------- formatting


def day_label(d: date) -> str:
    """`Fri 11 Dec`."""
    return f"{_DAYS[d.weekday()]} {d.day} {_MONTHS[d.month - 1]}"


def _when(stamp: str | None) -> str | None:
    """A stored ISO time as IST `Fri 11 Dec 09:05`, or None when it can't be read."""
    if not stamp:
        return None
    try:
        at = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    local = at.astimezone(clock.IST)
    return f"{day_label(local.date())} {local:%H:%M}"


def _rupees(amount: float) -> str:
    return f"₹{amount:.2f}"


def _qty(qty: float) -> str:
    return str(int(qty)) if float(qty).is_integer() else str(qty)


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


# --------------------------------------------------------------------------- plan


def plan_reply(conn: sqlite3.Connection, from_date: date, to_date: date) -> str:
    """One block per date, oldest first, joined by a blank line (8.5)."""
    rows = conn.execute(
        "SELECT m.date, m.slot, m.status, d.name_en, d.name_ta FROM meals m "
        "JOIN dishes d ON d.id = m.dish_id WHERE m.status != 'replaced' AND m.date >= ? "
        "AND m.date <= ? "
        "ORDER BY m.date, m.position",
        (from_date.isoformat(), to_date.isoformat()),
    ).fetchall()
    slots: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for day, slot, status, name_en, name_ta in rows:
        slots.setdefault((str(day)[:10], slot), []).append((status, f"{name_en} ({name_ta})"))
    skipped_days = {
        str(r[0])[:10]
        for r in conn.execute(
            "SELECT date FROM days WHERE skipped_reason IS NOT NULL AND date >= ? AND date <= ?",
            (from_date.isoformat(), to_date.isoformat()),
        )
    }

    blocks: list[str] = []
    d = from_date
    while d <= to_date:
        key = d.isoformat()
        if not actions.is_cook_day(d):
            blocks.append(f"{day_label(d)}: no cooking")
        elif key in skipped_days:
            blocks.append(f"{day_label(d)}: skipped")
        else:
            lines = [day_label(d)]
            for slot, title in (("lunch", "Lunch"), ("dinner", "Dinner")):
                meals = slots.get((key, slot), [])
                shown = [name for status, name in meals if status != "skipped"]
                if shown:
                    text = ", ".join(shown)
                elif meals:
                    text = "skipped"
                else:
                    text = "not planned"
                lines.append(f"{title}: {text}")
            blocks.append("\n".join(lines))
        d += timedelta(days=1)
    return "\n\n".join(blocks)


# --------------------------------------------------------------------------- notes


def notes_reply(conn: sqlite3.Connection, today: date) -> str:
    notes = actions.open_notes(conn, today)
    if not notes:
        return NO_NOTES
    return "\n".join(["Open notes", *(f"- {text}" for _id, _kind, text in notes)])


# --------------------------------------------------------------------------- spend


def source_code(value: str) -> str:
    """A source as the household or the model wrote it, as a `purchases.source` code."""
    wanted = value.strip().lower()
    for code, label in SOURCE_LABELS.items():
        if wanted in (code, label.lower()):
            return code
    return wanted


def source_label(code: str) -> str:
    return SOURCE_LABELS.get(code, code)


def _relabel(block: str, source: str | None) -> str:
    out: list[str] = []
    for line in block.split("\n"):
        if line.startswith("Sources: "):
            codes = line[len("Sources: ") :].split(", ")
            line = "Sources: " + ", ".join(sorted(source_label(c) for c in codes))
        elif source is not None and line.startswith("Spend ") and line.endswith(f" ({source})"):
            line = line[: -len(f" ({source})")] + f" ({source_label(source)})"
        out.append(line)
    return "\n".join(out)


def _previous(month: str) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    return f"{year - 1}-12" if mon == 1 else f"{year}-{mon - 1:02d}"


def _orders(conn: sqlite3.Connection, months: list[str], source: str) -> list[str]:
    marks = ", ".join("?" for _ in months)
    rows = conn.execute(
        "SELECT p.id, p.purchased_on, p.store, COALESCE(SUM(COALESCE(l.price, 0)), 0) "  # noqa: S608
        "FROM purchases p LEFT JOIN purchase_lines l ON l.purchase_id = p.id "
        "WHERE p.deleted = 0 AND p.state IN (?, ?) AND p.source = ? "
        f"AND p.purchased_on IS NOT NULL AND substr(p.purchased_on, 1, 7) IN ({marks}) "
        "GROUP BY p.id ORDER BY p.purchased_on DESC, p.id DESC",
        (*spend.COUNTED_STATES, source, *months),
    ).fetchall()
    if not rows:
        return []
    lines = [f"Orders ({source_label(source)})"]
    for pid, on, store, total in rows:
        when = day_label(date.fromisoformat(str(on)[:10]))
        name = store.strip() if isinstance(store, str) and store.strip() else "unknown"
        lines.append(f"#{pid} {when} {name} {_rupees(float(total))}")
    lines.append(ORDERS_FOOTER)
    return lines


def spend_text(
    conn: sqlite3.Connection, month: str, group_by: str, source: str | None, today: date
) -> str:
    """The asked month (and last month when it is this month), both groupings, asked first."""
    this = f"{today.year:04d}-{today.month:02d}"
    months = [month, _previous(month)] if month == this else [month]
    code = source_code(source) if source else None
    groups = [group_by, *(g for g in spend.GROUPS if g != group_by)]
    blocks = [
        _relabel(spend.spend_reply(conn, month=m, group_by=g, source=code), code)
        for m in months
        for g in groups
    ]
    if code is not None:
        orders = _orders(conn, months, code)
        if orders:
            blocks.append("\n".join(orders))
    return "\n\n".join(blocks)


def purchase_reply(conn: sqlite3.Connection, number: int) -> str:
    row = conn.execute(
        "SELECT id, source, store, purchased_on, state FROM purchases WHERE id = ? AND deleted = 0",
        (number,),
    ).fetchone()
    if row is None:
        return f"No purchase #{number}."
    pid, source, store, on, state = row
    name = store.strip() if isinstance(store, str) and store.strip() else "unknown"
    when = day_label(date.fromisoformat(str(on)[:10])) if on else "no date"
    lines = [f"Purchase #{pid}: {name}, {when}, {source_label(str(source))}"]
    total = 0.0
    for n, (raw_name, item, qty, unit, price) in enumerate(
        conn.execute(
            "SELECT raw_name, item, qty, unit, price FROM purchase_lines "
            "WHERE purchase_id = ? ORDER BY id",
            (pid,),
        ),
        start=1,
    ):
        text = f"{n}. {item or raw_name}"
        if qty is not None and unit:
            text += f" {_qty(qty)} {unit}"
        if price is not None:
            text += f" {_rupees(float(price))}"
            total += float(price)
        lines.append(text)
    lines.append(f"Total {_rupees(total)}")
    if state not in spend.COUNTED_STATES:
        lines.append(f"Not counted in spend ({state})")
    return "\n".join(lines)


# --------------------------------------------------------------------------- admin


def admin_reply(conn: sqlite3.Connection, dropped: int | None) -> str:
    now = clock.now()
    local = now.astimezone(clock.IST)
    day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = day_start.replace(day=1)
    month_end = (month_start + timedelta(days=32)).replace(day=1)

    def cost(start: datetime, end: datetime) -> float:
        row = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE created_at >= ? "
            "AND created_at < ?",
            (_stamp(start), _stamp(end)),
        ).fetchone()
        return float(row[0])

    today_usd = cost(day_start, day_start + timedelta(days=1))
    month_usd = cost(month_start, month_end)
    lines = [
        "Ladle admin",
        f"Model cost today ${today_usd:.2f}, this month ${month_usd:.2f} "
        f"of ${llm.MONTH_CAP_USD:.2f}",
    ]

    marks = ", ".join("?" for _ in _NOT_JOBS)
    newest: dict[str, tuple[str, int, str | None]] = {}
    for kind, started, rid, outcome in conn.execute(
        f"SELECT kind, started_at, id, outcome FROM runs WHERE kind NOT IN ({marks})",  # noqa: S608
        _NOT_JOBS,
    ):
        current = newest.get(kind)
        if current is None or (started, rid) > (current[0], current[1]):
            newest[kind] = (started, rid, outcome)
    if newest:
        lines.append("Last runs")
        for kind in sorted(newest):
            started, _rid, outcome = newest[kind]
            lines.append(f"- {kind}: {outcome or 'running'}, {_when(started) or started}")
    else:
        lines.append("Last runs: none yet")

    beat = conn.execute(
        "SELECT server_ts FROM events WHERE type = 'heartbeat' ORDER BY server_ts DESC LIMIT 1"
    ).fetchone()
    if beat is None:
        lines.append("Kitchen: no heartbeat yet")
    else:
        lines.append(f"Kitchen: last heartbeat {_when(beat[0]) or beat[0]}")

    captures: dict[str, tuple[datetime, str, str | None, int, int]] = {}
    for label, started, outcome, seen, saved in conn.execute(
        "SELECT account_label, started_at, outcome, orders_seen, orders_saved FROM capture_runs"
    ):
        try:
            at = datetime.fromisoformat(started)
        except (TypeError, ValueError):
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        seen_at = captures.get(label)
        if seen_at is None or at > seen_at[0]:
            captures[label] = (at, started, outcome, int(seen), int(saved))
    if captures:
        lines.append("Capture")
        for label in sorted(captures):
            _at, started, outcome, seen, saved = captures[label]
            lines.append(
                f"- {label}: {outcome or 'running'}, {_when(started)}, {saved} of {seen} orders"
            )
    else:
        lines.append("Capture: no runs")

    open_rows = alerts.open_alerts(conn)
    if open_rows:
        lines.append("Open alerts")
        lines += [f"- {a.message}" for a in open_rows]
    else:
        lines.append("Open alerts: none")

    if dropped is not None:
        lines.append(f"Ignored messages since restart: {dropped}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- sending


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Parts of at most `limit` characters, cut at line breaks (a longer line is cut hard)."""
    parts: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            parts.append(current)
            current = line
        else:
            current = candidate
    if current or not parts:
        parts.append(current)
    return [p for p in parts if p.strip()] or [text[:limit]]


# --------------------------------------------------------------------------- commands


def parse_command(text: str) -> tuple[str, str] | None:
    """`(command, args)` for a slash command, else None (8.5)."""
    stripped = text.strip()
    if not stripped:
        return None
    first, _, rest = stripped.partition(" ")
    match = _COMMAND.match(first)
    if match is None:
        return None
    return match.group(1).lower(), rest.strip()


@dataclass(frozen=True)
class CommandResult:
    """What a command came to, for the `bot_message` event."""

    action: str
    fields_ok: bool = True


Handler = Callable[[Incoming, Choice], Any]


class Reads:
    """Read-action handlers and slash commands. Never writes."""

    def __init__(
        self,
        db_path: Path,
        client: TelegramClient,
        *,
        dropped: Callable[[], int] | None = None,
    ) -> None:
        self.db_path = db_path
        self.client = client
        self.dropped = dropped
        # B5 (8.6): `/swap` answers through the swap flow when it is wired (`Swaps.command`).
        self.swap_command: Callable[[Incoming, str], Awaitable[None]] | None = None

    def handlers(self) -> dict[str, Handler]:
        return {
            "show_plan": self._show_plan,
            "show_shopping_list": self._show_shopping_list,
            "show_spend": self._show_spend,
            "show_notes": self._show_notes,
            "admin_summary": self._admin_summary,
        }

    # ------------------------------------------------------------------ io

    def _read(self, fn: Callable[[sqlite3.Connection], str]) -> str:
        conn = db.connect(self.db_path)
        try:
            return fn(conn)
        finally:
            conn.close()

    async def _send(self, incoming: Incoming, text: str) -> None:
        for part in split_message(text):
            await self.client.send_message(incoming.user.chat_id, part)

    def _admin_text(self, incoming: Incoming) -> str:
        if not incoming.user.admin:
            return ADMIN_ONLY
        dropped = self.dropped() if self.dropped is not None else None
        return self._read(lambda conn: admin_reply(conn, dropped))

    # ------------------------------------------------------------------ read actions

    async def _show_plan(self, incoming: Incoming, choice: Choice) -> None:
        start, end = choice.fields["from_date"], choice.fields["to_date"]
        await self._send(incoming, self._read(lambda conn: plan_reply(conn, start, end)))

    async def _show_shopping_list(self, incoming: Incoming, choice: Choice) -> None:
        today = _today(incoming)
        await self._send(incoming, self._read(lambda conn: shopping.shopping_reply(conn, today)))

    async def _show_spend(self, incoming: Incoming, choice: Choice) -> None:
        today = _today(incoming)
        f = choice.fields
        text = self._read(
            lambda conn: spend_text(conn, f["month"], f["group_by"], f.get("source"), today)
        )
        await self._send(incoming, text)

    async def _show_notes(self, incoming: Incoming, choice: Choice) -> None:
        today = _today(incoming)
        await self._send(incoming, self._read(lambda conn: notes_reply(conn, today)))

    async def _admin_summary(self, incoming: Incoming, choice: Choice) -> None:
        await self._send(incoming, self._admin_text(incoming))

    # ------------------------------------------------------------------ commands

    async def run_command(self, incoming: Incoming, command: str, args: str) -> CommandResult:
        """Answer one slash command (8.5 table); returns the event's action and fields_ok."""
        today = _today(incoming)
        result = CommandResult("show_plan")
        if command in ("today", "tomorrow"):
            day = today + timedelta(days=1 if command == "tomorrow" else 0)
            text = self._read(lambda conn: plan_reply(conn, day, day))
        elif command == "week":
            text = self._read(lambda conn: plan_reply(conn, today, today + timedelta(days=6)))
        elif command == "list":
            result = CommandResult("show_shopping_list")
            text = self._read(lambda conn: shopping.shopping_reply(conn, today))
        elif command == "spend":
            result = CommandResult("show_spend")
            month = f"{today.year:04d}-{today.month:02d}"
            source = args or None
            text = self._read(lambda conn: spend_text(conn, month, "category", source, today))
        elif command == "bill":
            text, ok = self._bill(args)
            result = CommandResult("show_purchase", ok)
        elif command == "notes":
            result = CommandResult("show_notes")
            text = self._read(lambda conn: notes_reply(conn, today))
        elif command == "admin":
            result = CommandResult("admin_summary")
            text = self._admin_text(incoming)
        elif command == "swap" and self.swap_command is not None:
            await self.swap_command(incoming, args)
            return CommandResult("swap_meal")
        elif command in ("help", "start"):
            from app.bot.intent import CAPABILITIES  # intent imports this module

            result = CommandResult("help")
            commands = COMMANDS + (f" {SWAP_COMMAND}" if self.swap_command is not None else "")
            commands += f" {ADMIN_COMMAND}" if incoming.user.admin else ""
            text = f"{CAPABILITIES}\n\n{commands}"
        else:
            result = CommandResult("unknown_command", False)
            text = f"{UNKNOWN_COMMAND}\n\n{COMMANDS}"
        await self._send(incoming, text)
        return result

    def _bill(self, args: str) -> tuple[str, bool]:
        if not args.isascii() or not args.isdigit():
            return BILL_USAGE, False
        number = int(args)
        text = self._read(lambda conn: purchase_reply(conn, number))
        return text, not text.startswith("No purchase #")


def _today(incoming: Incoming) -> date:
    """Today for this message: the IST date it was sent (late messages, B12)."""
    at = incoming.sent_at if incoming.sent_at is not None else clock.now()
    return at.astimezone(clock.IST).date()


__all__ = [
    "ADMIN_ONLY",
    "COMMANDS",
    "SOURCE_LABELS",
    "UNKNOWN_COMMAND",
    "CommandResult",
    "Reads",
    "admin_reply",
    "notes_reply",
    "parse_command",
    "plan_reply",
    "purchase_reply",
    "spend_text",
]

"""Bot proposals and Confirm (issue B3; contract in tech-design 8.4).

A write the household asks for never applies on its own. The action's handler (registered with
`Intent(handlers=Proposals(...).handlers())`) checks it, stores a `proposals` row and sends the
proposal text, written by code from the validated fields, with Confirm and Cancel buttons whose
callback data is `c:<id>` or `x:<id>`. Confirm applies the stored fields, once, in one
transaction, only for the person it was made for, before it expires, and only if the meal or day
it touches hasn't changed since (prd 4.2, 5.7 rules 2, 2a and 3). Each outcome writes one
`bot_proposal` event.

Telegram IDs never reach the database: `chat_ref` is the role. Logs carry exception types only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import sqlite3
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from app import __version__, clock, db, events
from app.bot import actions
from app.bot.actions import Choice
from app.bot.intent import Handler, HandlerResult
from app.bot.poller import BotUser, Incoming
from app.bot.telegram import TelegramClient

log = logging.getLogger(__name__)

LIFETIME = timedelta(minutes=30)  # [guess], prd 4.2
LATE_AFTER = timedelta(hours=2)  # [guess], prd 4.2
EXPIRE_EVERY_S = 300  # tech-design 6: proposal expiry every 5 minutes

CONFIRM_LABEL = "Confirm"
CANCEL_LABEL = "Cancel"
LATE = "I was offline when you sent this. Still want it?"
EXPIRED_TAP = "That one expired. Send it again if you still want it."
STALE_DAY = "That day changed, here's the new one."
STALE_MEAL = "That meal changed, here's the new one."
STALE_AGAIN = "That changed again, so I left it. Please send it again."
OUT_OF_WINDOW = "That day is no longer one I can change, so I left it."
MIRROR_SUFFIX = "(confirmed in the other chat)"

_CALLBACK = re.compile(r"^([cx]):([A-Za-z0-9_-]{16,64})$")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

Fields = Mapping[str, Any]
# `none` (B6, 8.7): an action with no version check (prd 5.7 rule 2), so no touched row.
Kind = Literal["day", "meal", "none"]
# A callback handler for a registered prefix (8.4 Callback data): `async (user, data)`.
PrefixHandler = Callable[[BotUser, str], Awaitable[object]]


def long_day(d: date) -> str:
    """`Friday 18 Dec`."""
    return f"{_WEEKDAYS[d.weekday()]} {d.day} {d.strftime('%b')}"


@dataclass(frozen=True)
class ProposalSpec:
    """One write action's proposal (8.4 A spec). `check` returns a refusal or None; `render`
    returns (proposal text, done text); `apply` writes the change and its events, never
    committing. `recheck` (B5, 8.6), when set, runs inside the Confirm transaction after the
    version check: a refusal makes the outcome `stale`, is sent, and is never re-proposed.
    `with_message` (B9, 8.9) stores the message's `bot_messages` id in the fields as
    `message_id`, so render and apply can read the household's words. `after` (B9), when set,
    is awaited with (fields, role) after a confirmed Confirm commits and its message is edited."""

    action: str
    kind: Kind
    check: Callable[[sqlite3.Connection, Fields], str | None]
    render: Callable[[sqlite3.Connection, Fields], tuple[str, str]]
    apply: Callable[[sqlite3.Connection, Fields, str], None]
    recheck: Callable[[sqlite3.Connection, Fields], str | None] | None = None
    with_message: bool = False
    after: Callable[[Fields, str], Awaitable[None]] | None = None


# ----------------------------------------------------------------------------- fields


def _dump(fields: Fields) -> str:
    out = {k: v.isoformat() if isinstance(v, date) else v for k, v in fields.items()}
    return json.dumps(out, sort_keys=True, separators=(",", ":"))


def _load(raw: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(raw)
    if isinstance(data.get("date"), str):
        data["date"] = date.fromisoformat(data["date"])
    return data


def _event(conn: sqlite3.Connection, type_: str, payload: dict[str, Any], role: str) -> None:
    events.record(
        conn,
        {
            "event_id": str(uuid.uuid4()),
            "type": type_,
            "device_role": role,
            "app_version": __version__,
            "device_ts": clock.now().isoformat(timespec="milliseconds"),
            "payload": payload,
        },
    )


# ----------------------------------------------------------------------------- touched rows


def touched(conn: sqlite3.Connection, kind: Kind, fields: Fields) -> tuple[str | None, int | None]:
    """(touched_row, version) for a proposal (8.4 Touched row and version); kind `none` has
    neither, so Confirm never finds it stale by version (notes, told-cook and bill actions,
    prd 5.7 rule 2)."""
    if kind == "none":
        return None, None
    day: date = fields["date"]
    if kind == "day":
        (n,) = conn.execute(
            "SELECT count(*) FROM events WHERE type = 'day_skipped' "
            "AND json_extract(payload, '$.date') = ?",
            (day.isoformat(),),
        ).fetchone()
        return f"day:{day.isoformat()}", 1 + int(n)
    slot = fields["slot"]
    (total,) = conn.execute(
        "SELECT coalesce(sum(row_version), 0) FROM meals "
        "WHERE household_id = 1 AND date = ? AND slot = ?",
        (day.isoformat(), slot),
    ).fetchone()
    return f"meal:{day.isoformat()}:{slot}", max(int(total), 1)


# ----------------------------------------------------------------------------- the three B3 actions


def _skipped(conn: sqlite3.Connection, day: date) -> bool:
    row = conn.execute(
        "SELECT skipped_reason FROM days WHERE household_id = 1 AND date = ?", (day.isoformat(),)
    ).fetchone()
    return row is not None and row[0] is not None


def _check_skip(conn: sqlite3.Connection, f: Fields) -> str | None:
    return f"{long_day(f['date'])} is already skipped." if _skipped(conn, f["date"]) else None


def _check_unskip(conn: sqlite3.Connection, f: Fields) -> str | None:
    return None if _skipped(conn, f["date"]) else f"{long_day(f['date'])} isn't skipped."


def _render_skip(conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
    day = long_day(f["date"])
    return f"Skip {day}?", f"Skipped {day}."


def _render_unskip(conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
    day = long_day(f["date"])
    return f"Unskip {day}?", f"Unskipped {day}."


def _apply_skip(conn: sqlite3.Connection, f: Fields, role: str) -> None:
    reason = f.get("reason") or "skipped"
    conn.execute(
        "INSERT INTO days (household_id, date, skipped_reason) VALUES (1, ?, ?) "
        "ON CONFLICT (household_id, date) DO UPDATE SET skipped_reason = excluded.skipped_reason",
        (f["date"].isoformat(), reason),
    )
    _event(conn, "day_skipped", {"date": f["date"].isoformat(), "reason": "skip"}, "household")


def _apply_unskip(conn: sqlite3.Connection, f: Fields, role: str) -> None:
    conn.execute(
        "UPDATE days SET skipped_reason = NULL WHERE household_id = 1 AND date = ?",
        (f["date"].isoformat(),),
    )
    _event(conn, "day_skipped", {"date": f["date"].isoformat(), "reason": "unskip"}, "household")


def _slot_rows(conn: sqlite3.Connection, f: Fields) -> list[tuple[int, str]]:
    return [
        (int(pos), str(status))
        for pos, status in conn.execute(
            "SELECT position, status FROM meals WHERE household_id = 1 AND date = ? AND slot = ? "
            "AND status != 'replaced' ORDER BY position",
            (f["date"].isoformat(), f["slot"]),
        )
    ]


def _check_status(conn: sqlite3.Connection, f: Fields) -> str | None:
    if not _slot_rows(conn, f):
        return f"Nothing was planned for {long_day(f['date'])} {f['slot']}."
    return None


def _render_status(conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
    what = f"{long_day(f['date'])} {f['slot']} as {f['status']}"
    extra = ""
    if f.get("actual_dish") is not None:
        row = conn.execute(
            "SELECT name_en FROM dishes WHERE id = ?", (f["actual_dish"],)
        ).fetchone()
        if row is not None:
            extra = f" (cooked {row[0]} instead)"
    return f"Mark {what}{extra}?", f"Marked {what}{extra}."


def _apply_status(conn: sqlite3.Connection, f: Fields, role: str) -> None:
    rows = _slot_rows(conn, f)
    previous = rows[0][1] if rows else None
    conn.execute(
        "UPDATE meals SET status = ?, row_version = row_version + 1 "
        "WHERE household_id = 1 AND date = ? AND slot = ? AND status != 'replaced'",
        (f["status"], f["date"].isoformat(), f["slot"]),
    )
    payload: dict[str, Any] = {
        "date": f["date"].isoformat(),
        "slot": f["slot"],
        "status": f["status"],
        "changed_by": role,
        "previous_status": previous,
        "via": "bot",
    }
    if f.get("actual_dish") is not None:
        payload["actual_dish"] = int(f["actual_dish"])
    _event(conn, "meal_status_set", payload, "household")


B3_SPECS: tuple[ProposalSpec, ...] = (
    ProposalSpec("skip_day", "day", _check_skip, _render_skip, _apply_skip),
    ProposalSpec("unskip_day", "day", _check_unskip, _render_unskip, _apply_unskip),
    ProposalSpec("set_meal_status", "meal", _check_status, _render_status, _apply_status),
)


def default_specs() -> tuple[ProposalSpec, ...]:
    """Every registered write action: B3's three plus each later issue's module (imported here,
    lazily, because those modules import this one)."""
    from app.bot import (
        meal_skip,  # B8
        note_actions,  # B9
    )

    return B3_SPECS + meal_skip.SPECS + note_actions.SPECS


# ----------------------------------------------------------------------------- the framework


def _in_window_now(action: str, fields: Fields) -> bool:
    """The action's date window (8.2), read against today's IST date, at proposing and again at
    Confirm, so neither a late message nor a confirm after midnight can change a passed day.
    Every date field is checked; an action with a window and no readable date fails closed."""
    spec = actions.ACTIONS[action]
    if spec.window is None:
        return True
    today = clock.now_ist().date()
    dates = [fields[k] for k in actions.DATE_FIELDS & set(fields)]
    if not dates and not (actions.DATE_FIELDS & spec.required):
        return True  # only an optional date has the window, and none is set (add_note, 8.9)
    if not dates or not all(isinstance(d, date) for d in dates):
        return False
    return all(actions.in_window(spec, d, today) for d in dates)


@dataclass(frozen=True)
class _Row:
    id: str
    role: str
    action: str
    fields: dict[str, Any]
    row_version: int | None
    message_id: int | None
    expires_at: datetime
    outcome: str | None
    reproposed: bool
    late: bool


class Proposals:
    def __init__(
        self,
        db_path: Path,
        client: TelegramClient,
        users: Mapping[int, BotUser],
        *,
        specs: tuple[ProposalSpec, ...] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.client = client
        self.users = dict(users)
        self.specs: dict[str, ProposalSpec] = {}
        self.prefixes: dict[str, PrefixHandler] = {}
        for spec in specs if specs is not None else default_specs():
            self.register(spec)

    def register(self, spec: ProposalSpec) -> None:
        if spec.action not in actions.ACTIONS or actions.ACTIONS[spec.action].kind != "write":
            raise ValueError(f"not a write action: {spec.action}")
        if spec.action in self.specs:
            raise ValueError(f"proposal spec already registered: {spec.action}")
        self.specs[spec.action] = spec

    def route(self, prefix: str, handler: PrefixHandler) -> None:
        """Send taps whose data starts with `prefix` (like `t:`) to `handler` before the
        Confirm and Cancel match (8.4 Callback data). `c:` and `x:` are this module's own."""
        if not re.fullmatch(r"[a-z]:", prefix) or prefix in ("c:", "x:"):
            raise ValueError("a callback prefix is one lower-case letter and a colon, not c: or x:")
        if prefix in self.prefixes:
            raise ValueError(f"callback prefix already routed: {prefix}")
        self.prefixes[prefix] = handler

    def handlers(self) -> dict[str, Handler]:
        return {action: self._handler(action) for action in self.specs}

    def _handler(self, action: str) -> Handler:
        async def handle(incoming: Incoming, choice: Choice) -> HandlerResult | None:
            late = incoming.sent_at is not None and clock.now() - incoming.sent_at > LATE_AFTER
            fields = dict(choice.fields)
            if self.specs[action].with_message:
                fields["message_id"] = incoming.bot_message_id  # B9, 8.9
            await self.propose(incoming.user, choice.action, fields, late=late)
            return None

        return handle

    # ------------------------------------------------------------------ proposing

    def _user(self, role: str) -> BotUser | None:
        return next((u for u in self.users.values() if u.role == role), None)

    async def propose(
        self,
        user: BotUser,
        action: str,
        fields: dict[str, Any],
        *,
        late: bool = False,
        prefix: str | None = None,
        reproposed: bool = False,
    ) -> str | None:
        """Check, store and send one proposal; returns its id, or None after a refusal."""
        spec = self.specs[action]
        conn = db.connect(self.db_path)
        try:
            refusal = spec.check(conn, fields) if _in_window_now(action, fields) else OUT_OF_WINDOW
            if refusal is not None:
                proposal_id = None
            else:
                text = self._text(conn, spec, fields, late)
                touched_row, version = touched(conn, spec.kind, fields)
                proposal_id = secrets.token_hex(11)  # 22 lower-case hex: an event `Code`
                now = clock.now()
                with conn:
                    conn.execute(
                        "INSERT INTO proposals (id, role, chat_ref, action, fields, touched_row, "
                        "row_version, created_at, expires_at, reproposed) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            proposal_id,
                            user.role,
                            user.role,
                            action,
                            _dump({**fields, **({"_late": True} if late else {})}),
                            touched_row,
                            version,
                            now.isoformat(),
                            (now + LIFETIME).isoformat(),
                            1 if reproposed else 0,
                        ),
                    )
        finally:
            conn.close()
        if proposal_id is None:
            await self.client.send_message(user.chat_id, refusal or "")
            return None
        shown = f"{prefix} {text}" if prefix else text
        message_id = await self.client.send_buttons(
            user.chat_id,
            shown,
            [(CONFIRM_LABEL, f"c:{proposal_id}"), (CANCEL_LABEL, f"x:{proposal_id}")],
        )
        conn = db.connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "UPDATE proposals SET message_id = ? WHERE id = ?", (message_id, proposal_id)
                )
        finally:
            conn.close()
        return proposal_id

    def _text(self, conn: sqlite3.Connection, spec: ProposalSpec, f: Fields, late: bool) -> str:
        text = spec.render(conn, f)[0]
        return f"{LATE} {text}" if late else text

    # ------------------------------------------------------------------ taps

    def _row(self, conn: sqlite3.Connection, proposal_id: str) -> _Row | None:
        row = conn.execute(
            "SELECT id, role, action, fields, row_version, message_id, expires_at, outcome, "
            "reproposed FROM proposals WHERE id = ?",
            (proposal_id,),
        ).fetchone()
        if row is None:
            return None
        fields = _load(row[3])
        late = bool(fields.pop("_late", False))
        return _Row(
            id=row[0],
            role=row[1],
            action=row[2],
            fields=fields,
            row_version=row[4],
            message_id=row[5],
            expires_at=datetime.fromisoformat(row[6]),
            outcome=row[7],
            reproposed=bool(row[8]),
            late=late,
        )

    def _decide(self, conn: sqlite3.Connection, row: _Row, outcome: str, role: str) -> bool:
        cur = conn.execute(
            "UPDATE proposals SET outcome = ?, decided_at = ? WHERE id = ? AND outcome IS NULL",
            (outcome, clock.now().isoformat(), row.id),
        )
        if cur.rowcount != 1:
            return False
        _event(
            conn,
            "bot_proposal",
            {
                "proposal_id": row.id,
                "action": row.action,
                "row_version": row.row_version,
                "outcome": outcome,
            },
            role,
        )
        return True

    async def on_callback(self, user: BotUser, data: str | None) -> None:
        """The poller's callback handler (8.1 step 3); the poller already checked the chat."""
        routed = self.prefixes.get((data or "")[:2])
        if routed is not None:
            await routed(user, data or "")
            return
        match = _CALLBACK.fullmatch(data or "")
        if match is None:
            return
        confirm = match.group(1) == "c"
        conn = db.connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._row(conn, match.group(2))
                if row is None or row.role != user.role or row.outcome is not None:
                    conn.execute("ROLLBACK")
                    return
                spec = self.specs.get(row.action)
                if spec is None:
                    conn.execute("ROLLBACK")
                    return
                text = self._text(conn, spec, row.fields, row.late)
                done = spec.render(conn, row.fields)[1]
                passed = False
                refusal: str | None = None
                if clock.now() >= row.expires_at:
                    outcome = "expired"
                elif not confirm:
                    outcome = "late_declined" if row.late else "cancelled"
                elif not _in_window_now(row.action, row.fields):
                    outcome, passed = "stale", True  # prd 5.7 rule 1, read at Confirm
                elif touched(conn, spec.kind, row.fields)[1] != row.row_version:
                    outcome = "stale"
                elif spec.recheck is not None and (refusal := spec.recheck(conn, row.fields)):
                    outcome = "stale"  # a rule broken since the proposal (B5, 8.6)
                else:
                    outcome = "confirmed"
                if not self._decide(conn, row, outcome, "household"):
                    conn.execute("ROLLBACK")
                    return
                if outcome == "confirmed":
                    spec.apply(conn, row.fields, row.role)
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        if outcome == "confirmed":
            await self._edit(user, row.message_id, done)
            await self._mirror(user, f"{done} {MIRROR_SUFFIX}")
            if spec.after is not None:
                await spec.after(row.fields, row.role)
        elif outcome == "expired":
            await self._edit(user, row.message_id, f"Expired: {text}")
            await self.client.send_message(user.chat_id, EXPIRED_TAP)
        elif outcome in ("cancelled", "late_declined"):
            await self._edit(user, row.message_id, f"Cancelled: {text}")
        else:  # stale
            await self._edit(user, row.message_id, f"Not applied: {text}")
            if passed:
                await self.client.send_message(user.chat_id, OUT_OF_WINDOW)
            elif refusal is not None:
                await self.client.send_message(user.chat_id, refusal)
            elif row.reproposed:
                await self.client.send_message(user.chat_id, STALE_AGAIN)
            else:
                prefix = STALE_DAY if spec.kind == "day" else STALE_MEAL
                await self.propose(
                    user, row.action, row.fields, late=row.late, prefix=prefix, reproposed=True
                )

    async def _edit(self, user: BotUser, message_id: int | None, text: str) -> None:
        if message_id is None:
            return
        try:
            await self.client.edit_message(user.chat_id, message_id, text)
        except Exception as exc:  # noqa: BLE001 (any client failure: log type only)
            log.warning("proposal edit failed: %s", type(exc).__name__)

    async def _mirror(self, user: BotUser, text: str) -> None:
        for other in self.users.values():
            if other.role == user.role:
                continue
            try:
                await self.client.send_message(other.chat_id, text)
                delivered = True
            except Exception as exc:  # noqa: BLE001 (any client failure: log type only)
                log.warning("mirror send failed: %s", type(exc).__name__)
                delivered = False
            conn = db.connect(self.db_path)
            try:
                with conn:
                    _event(
                        conn,
                        "bot_push",
                        {
                            "kind": "mirror",
                            "job_run_id": None,
                            "delivered": delivered,
                            "user_role": other.role,
                        },
                        "system",
                    )
            finally:
                conn.close()

    # ------------------------------------------------------------------ expiry

    async def expire_due(self) -> int:
        """Mark every open proposal past expires_at expired, then edit its message."""
        now = clock.now()
        expired: list[tuple[_Row, str]] = []
        conn = db.connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                ids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT id, expires_at FROM proposals WHERE outcome IS NULL"
                    ).fetchall()
                    if datetime.fromisoformat(r[1]) <= now
                ]
                for proposal_id in ids:
                    row = self._row(conn, proposal_id)
                    if row is None:
                        continue
                    spec = self.specs.get(row.action)
                    text = self._text(conn, spec, row.fields, row.late) if spec else ""
                    if self._decide(conn, row, "expired", "system"):
                        expired.append((row, text))
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        for row, text in expired:
            user = self._user(row.role)
            if user is not None and text:
                await self._edit(user, row.message_id, f"Expired: {text}")
        return len(expired)

    async def run_loop(self, stop: asyncio.Event, *, every_s: float = EXPIRE_EVERY_S) -> None:
        """Until the scheduler exists: expire due proposals every 5 minutes (section 6)."""
        while not stop.is_set():
            try:
                await self.expire_due()
            except Exception as exc:  # noqa: BLE001 (log by type only; next round retries)
                log.warning("proposal expiry failed: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=every_s)
            except TimeoutError:
                pass

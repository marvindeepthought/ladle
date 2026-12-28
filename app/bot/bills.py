"""Bill photos through the bot (issue I3; contract in specs/tech-design.md 6.7; prd 4.3, 5.4).

A photo from an allowed user (handed over by the poller's `on_photo`) is downloaded, kept under
the media folder, read by one `extraction` call (`app.extract`), saved before any check, matched
to catalog items (`app.normalize`) and checked and applied (`app.intake`): a bill that passes
reaches spend and the pantry at once, with nobody tapping anything (prd 4.3). One reply, written
by code, says what happened, with buttons: Looks right, Save anyway, Show lines (`b:` callback
data, routed here by `app.main`). A typed `correct_bill_line` is a proposal (`correction_spec`,
registered on B3's `Proposals`).

Model suggestions for item names are kept in memory only and written as aliases only when a
button confirms them. Text read off a bill is untrusted: it is cleaned and cut before the
household sees it (tech-design 16.5 addition). Logs carry exception types only.
"""

from __future__ import annotations

import asyncio
import logging
import math
import secrets
import sqlite3
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from app import __version__, clock, db, events, extract, intake, kitchen, normalize
from app.bot.poller import BotUser, PhotoIncoming, update_log
from app.bot.proposals import Fields, ProposalSpec
from app.bot.replies import day_label, split_message
from app.bot.telegram import FileTooBig, TelegramClient
from app.llm import LLM, CapExceeded, LLMError

log = logging.getLogger(__name__)

MAX_PHOTO_BYTES = 7_000_000  # 10 MB base64 per image (Anthropic vision docs, read 11 Dec)
SHOWN_CHARS = 40
RUN_KIND = "intake"
BILLS_DIR = "bills"
PREFIX = "b:"  # callback data of the bill buttons, routed by `Proposals.route` (6.7)
_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}

READING = "Reading the bill…"
NOT_A_BILL = "That doesn't look like a bill."
UNREADABLE = "I couldn't read that bill. Please send a clearer photo."
TOO_BIG = "That file is too big. Please send the bill as a photo."
BILL_MODEL_DOWN = "I can't read bills right now. Please send the photo again later."
BILL_FAILED = "Something went wrong reading that bill. Please send the photo again."

LOOKS_RIGHT = "Looks right"
SAVE_ANYWAY = "Save anyway"
SHOW_LINES = "Show lines"
CONFIRMED_SUFFIX = " Confirmed."
SAVED_SUFFIX = " Saved."

_FLAG_TEXT = {
    "no_price": "Line {n} has no price.",
    "bad_price": "Line {n}'s price looks wrong.",
    "bad_qty": "Line {n}'s quantity looks wrong.",
}


def money(amount: float) -> str:
    """`₹1,234.50`."""
    return f"₹{amount:,.2f}"


def _num(value: float) -> str:
    return f"{value:g}"


def shown(text: str | None) -> str:
    """Bill text as the household sees it: cleaned and cut to SHOWN_CHARS."""
    return extract.clean_text(text or "", SHOWN_CHARS)


def _day(value: str | None) -> str | None:
    try:
        return day_label(date.fromisoformat(str(value))) if value else None
    except ValueError:
        return None


def _line_list(numbers: list[int]) -> str:
    joined = ", ".join(str(n) for n in numbers)
    return f"line {joined}" if len(numbers) == 1 else f"lines {joined}"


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


@dataclass(frozen=True)
class _Sent:
    message_id: int
    text: str


class Bills:
    def __init__(
        self,
        db_path: Path,
        llm: LLM | None,
        client: TelegramClient,
        users: Mapping[int, BotUser],
        *,
        media_dir: Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.llm = llm
        self.client = client
        self.users = dict(users)
        self._media_dir = media_dir
        self._tasks: set[asyncio.Task[None]] = set()
        # In memory only (lost on restart, known limit): model suggestions per purchase as
        # (line_id, item), and the summary message, for the buttons.
        self._suggested: dict[int, list[tuple[int, str]]] = {}
        self._sent: dict[int, _Sent] = {}

    @property
    def media_dir(self) -> Path:
        return self._media_dir if self._media_dir is not None else kitchen.media_dir()

    # ------------------------------------------------------------------ the photo

    async def on_photo(self, photo: PhotoIncoming) -> None:
        """The poller's photo handler: quick checks here, the rest in the background."""
        chat = photo.user.chat_id
        if photo.file_size is not None and photo.file_size > MAX_PHOTO_BYTES:
            await self.client.send_message(chat, TOO_BIG)
            return
        if self.llm is None:
            await self.client.send_message(chat, BILL_MODEL_DOWN)
            return
        await self.client.send_message(chat, READING)
        task = asyncio.create_task(self._process_logged(photo))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Wait for every bill still being read (tests, shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _process_logged(self, photo: PhotoIncoming) -> None:
        try:
            await self.process(photo)
        except Exception as exc:  # noqa: BLE001 (background task: log the type only)
            update_log.warning("bill photo failed: %s", type(exc).__name__)
            # Never leave the household with only "Reading the bill…" (6.7).
            try:
                await self.client.send_message(photo.user.chat_id, BILL_FAILED)
            except Exception as send_exc:  # noqa: BLE001
                log.warning("bill failure reply failed: %s", type(send_exc).__name__)

    async def process(self, photo: PhotoIncoming) -> None:
        chat = photo.user.chat_id
        try:
            data = bytes(await self.client.download_file(photo.file_id, MAX_PHOTO_BYTES))
        except FileTooBig:
            await self.client.send_message(chat, TOO_BIG)
            return
        if len(data) > MAX_PHOTO_BYTES:
            await self.client.send_message(chat, TOO_BIG)
            return
        media_type = (photo.mime_type or "image/jpeg").lower()
        if media_type not in _EXT:
            media_type = "image/jpeg"
        purchase_id = self._store_photo(data, media_type)

        llm = self.llm
        if llm is None:  # on_photo checked; kept for the type checker
            await self.client.send_message(chat, BILL_MODEL_DOWN)
            return
        run_id = llm.start_run(RUN_KIND)
        try:
            read = await asyncio.to_thread(extract.extract_bill, llm, run_id, data, media_type)
        except CapExceeded:
            llm.end_run(run_id, "cap")
            await self.client.send_message(chat, BILL_MODEL_DOWN)
            return
        except LLMError:
            llm.end_run(run_id, "error")
            await self.client.send_message(chat, BILL_MODEL_DOWN)
            return
        if read.kind != "bill" or read.extraction is None:
            # A photo that is not a bill is not kept (prd 6 keeps bill photos as eval inputs;
            # a personal photo sent by mistake must not live on in every backup). An
            # unreadable one may be a bill, so it is kept.
            self._set_deleted(purchase_id, drop_photo=read.kind == "not_bill")
            llm.end_run(run_id, read.kind)
            await self.client.send_message(
                chat, NOT_A_BILL if read.kind == "not_bill" else UNREADABLE
            )
            return

        try:
            outcome, suggestions = await asyncio.to_thread(
                self._save_and_check, purchase_id, read.extraction, run_id
            )
        except BaseException:
            llm.end_run(run_id, "error")
            raise
        llm.end_run(run_id, "ok")
        if suggestions:
            self._suggested[purchase_id] = suggestions
        await self._reply(photo.user, purchase_id, outcome)

    def _store_photo(self, data: bytes, media_type: str) -> int:
        """Keep the photo (prd 6) and make the purchase with its bill_uploaded event."""
        relative = f"{BILLS_DIR}/{secrets.token_hex(16)}.{_EXT[media_type]}"
        path = self.media_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        conn = db.connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                purchase_id = intake.new_purchase(conn, source="photo", raw_path=relative)
                _event(
                    conn,
                    "bill_uploaded",
                    {"purchase_id": purchase_id, "size_kb": math.ceil(len(data) / 1024)},
                    "household",
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        return purchase_id

    def _set_deleted(self, purchase_id: int, *, drop_photo: bool = False) -> None:
        conn = db.connect(self.db_path)
        try:
            with conn:
                (raw_path,) = conn.execute(
                    "SELECT raw_path FROM purchases WHERE id = ?", (purchase_id,)
                ).fetchone()
                if drop_photo:
                    conn.execute(
                        "UPDATE purchases SET deleted = 1, raw_path = NULL WHERE id = ?",
                        (purchase_id,),
                    )
                else:
                    conn.execute("UPDATE purchases SET deleted = 1 WHERE id = ?", (purchase_id,))
        finally:
            conn.close()
        if drop_photo and raw_path:
            (self.media_dir / str(raw_path)).unlink(missing_ok=True)

    def _save_and_check(
        self, purchase_id: int, extraction: intake.Extraction, run_id: int
    ) -> tuple[intake.Outcome, list[tuple[int, str]]]:
        conn = db.connect(self.db_path)
        try:
            # 6.2: the extraction is saved and committed before any check.
            conn.execute("BEGIN IMMEDIATE")
            try:
                intake.save_extraction(conn, purchase_id, extraction)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            # Outside a transaction, so its model calls never hold the write lock; each line
            # update commits on its own (autocommit connection).
            matches = normalize.fill_purchase_items(conn, purchase_id, llm=self.llm, run_id=run_id)
            suggestions = [
                (line_id, m.item) for line_id, m in matches if m.source == "model" and m.item
            ]
            conn.execute("BEGIN IMMEDIATE")
            try:
                outcome = intake.check_and_apply(conn, purchase_id)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        return outcome, suggestions

    # ------------------------------------------------------------------ the reply

    def _numbers(self, conn: sqlite3.Connection, purchase_id: int) -> dict[int, int]:
        """line_id -> its 1-based line number."""
        return {
            int(r[0]): n
            for n, r in enumerate(
                conn.execute(
                    "SELECT id FROM purchase_lines WHERE purchase_id = ? ORDER BY id",
                    (purchase_id,),
                ),
                start=1,
            )
        }

    def summary_text(
        self, conn: sqlite3.Connection, purchase_id: int, outcome: intake.Outcome
    ) -> str:
        row = conn.execute(
            "SELECT store, purchased_on, total FROM purchases WHERE id = ?", (purchase_id,)
        ).fetchone()
        store, purchased_on, total = row
        numbers = self._numbers(conn, purchase_id)
        suggested = self._suggested.get(purchase_id, [])
        suggested_ids = {line_id for line_id, _ in suggested}
        unmatched = [
            numbers[int(r[0])]
            for r in conn.execute(
                "SELECT id FROM purchase_lines WHERE purchase_id = ? AND item IS NULL ORDER BY id",
                (purchase_id,),
            )
            if int(r[0]) not in suggested_ids
        ]
        extra: list[str] = []
        if suggested:
            parts = ", ".join(f"line {numbers[lid]} looks like {item}" for lid, item in suggested)
            extra.append(f"Please check: {parts}.")
        if unmatched:
            extra.append(f"Not matched to an item, so in spend only: {_line_list(unmatched)}.")

        if outcome.state == "applied":
            n = len(numbers)
            when = _day(purchased_on) or "date not read"
            head = (
                f"Bill {purchase_id} saved: {shown(store) or 'unknown store'}, {when}, "
                f"{money(float(total))}, {n} line{'' if n == 1 else 's'}. "
                "Spend and pantry are updated."
            )
            return " ".join([head, *extra])

        check = outcome.check
        if check.total_ok:
            head = f"Bill {purchase_id} needs a look."
        elif total is None:
            head = f"Bill {purchase_id} needs a look: I couldn't read the total."
        else:
            head = (
                f"Bill {purchase_id} needs a look: the lines add up to {money(check.line_sum)} "
                f"but the total reads {money(float(total))}."
            )
        flags = [_FLAG_TEXT[code].format(n=index + 1) for index, code in check.flagged]
        tail = (
            "It isn't in spend or the pantry yet. Fix a line in words, like "
            f'"bill {purchase_id} line 4 price 40", or tap Save anyway. '
            "If nothing changes I'll use it as read in 24 hours."
        )
        return " ".join([head, *flags, *extra, tail])

    async def _reply(self, user: BotUser, purchase_id: int, outcome: intake.Outcome) -> None:
        conn = db.connect(self.db_path)
        try:
            if outcome.duplicate_of is not None:
                (earlier,) = conn.execute(
                    "SELECT purchased_on FROM purchases WHERE id = ?", (outcome.duplicate_of,)
                ).fetchone()
                when = _day(earlier)
                text = (
                    f"Already saved on {when} (bill {outcome.duplicate_of})."
                    if when
                    else f"Already saved (bill {outcome.duplicate_of})."
                )
                await self.client.send_message(user.chat_id, text)
                return
            text = self.summary_text(conn, purchase_id, outcome)
        finally:
            conn.close()
        first = (LOOKS_RIGHT, f"b:ok:{purchase_id}")
        if outcome.state != "applied":
            first = (SAVE_ANYWAY, f"b:sa:{purchase_id}")
        message_id = await self.client.send_buttons(
            user.chat_id, text, [first, (SHOW_LINES, f"b:ls:{purchase_id}")]
        )
        self._sent[purchase_id] = _Sent(message_id, text)

    # ------------------------------------------------------------------ buttons

    async def on_callback(self, user: BotUser, data: str | None) -> None:
        # Any allowed user may tap: the poller already checked the user and their private chat,
        # both household members may confirm a bill, and each tap acts at most once.
        parts = (data or "").split(":")
        if len(parts) != 3 or parts[0] != "b" or parts[1] not in ("ok", "sa", "ls"):
            return
        if not parts[2].isdigit() or len(parts[2]) > 18:
            return
        purchase_id = int(parts[2])
        if parts[1] == "ls":
            await self._show_lines(user, purchase_id)
            return
        how = "looks_right" if parts[1] == "ok" else "save_anyway"
        if not self._confirm(purchase_id, how):
            return
        sent = self._sent.get(purchase_id)
        if sent is not None:
            suffix = CONFIRMED_SUFFIX if how == "looks_right" else SAVED_SUFFIX
            try:
                await self.client.edit_message(user.chat_id, sent.message_id, sent.text + suffix)
            except Exception as exc:  # noqa: BLE001 (any client failure: log type only)
                log.warning("bill edit failed: %s", type(exc).__name__)

    def _confirm(self, purchase_id: int, how: str) -> bool:
        """Looks right (applied bill) or Save anyway (invalid bill), once, in one transaction."""
        conn = db.connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                done = self._confirm_in(conn, purchase_id, how)
                conn.execute("COMMIT" if done else "ROLLBACK")
                if done:
                    self._suggested.pop(purchase_id, None)  # only once the commit held
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        return done

    def _confirm_in(self, conn: sqlite3.Connection, purchase_id: int, how: str) -> bool:
        """The button's change inside the caller's transaction (also a typed Save anyway, B9);
        never commits. False, with nothing written, when the bill isn't waiting for it."""
        state = "applied" if how == "looks_right" else "invalid"
        row = conn.execute(
            "SELECT 1 FROM purchases WHERE id = ? AND state = ? AND deleted = 0"
            " AND confirmed_at IS NULL",
            (purchase_id, state),
        ).fetchone()
        if row is None:
            return False
        for line_id, item in self._suggested.get(purchase_id, []):
            found = conn.execute(
                "SELECT raw_name FROM purchase_lines WHERE id = ? AND item IS NULL",
                (line_id,),
            ).fetchone()
            if found is None:
                continue
            normalize.confirm_alias(conn, str(found[0]), item)
            conn.execute("UPDATE purchase_lines SET item = ? WHERE id = ?", (item, line_id))
            if how == "looks_right":
                intake.fan_out_line(conn, line_id)
        if how == "save_anyway":
            intake.apply_purchase(conn, purchase_id)
        conn.execute(
            "UPDATE purchases SET confirmed_at = ? WHERE id = ?",
            (clock.now().isoformat(), purchase_id),
        )
        _event(conn, "intake_confirmed", {"purchase_id": purchase_id, "how": how}, "household")
        return True

    def lines_text(self, conn: sqlite3.Connection, purchase_id: int) -> str | None:
        if (
            conn.execute(
                "SELECT 1 FROM purchases WHERE id = ? AND deleted = 0", (purchase_id,)
            ).fetchone()
            is None
        ):
            return None
        out = [f"Bill {purchase_id} lines:"]
        for n, (raw_name, item, qty, unit, price) in enumerate(
            conn.execute(
                "SELECT raw_name, item, qty, unit, price FROM purchase_lines "
                "WHERE purchase_id = ? ORDER BY id",
                (purchase_id,),
            ),
            start=1,
        ):
            parts: list[str] = []
            if qty is not None:
                parts.append(f"{_num(float(qty))} {shown(unit)}".strip())
            parts.append(money(float(price)) if price is not None else "no price")
            out.append(f"{n}. {shown(raw_name)} → {item or 'no item'}, {', '.join(parts)}")
        return "\n".join(out)

    async def _show_lines(self, user: BotUser, purchase_id: int) -> None:
        conn = db.connect(self.db_path)
        try:
            text = self.lines_text(conn, purchase_id)
        finally:
            conn.close()
        if text is None:
            return
        for part in split_message(text):
            await self.client.send_message(user.chat_id, part)

    # ------------------------------------------------------------------ correct_bill_line

    def correction_spec(self) -> ProposalSpec:
        return ProposalSpec("correct_bill_line", "none", _check_fix, _render_fix, _apply_fix)

    # ------------------------------------------------------------------ typed save / discard (B9)

    def typed_specs(self) -> tuple[ProposalSpec, ...]:
        """bill_save_anyway and bill_discard typed in words (tech-design 8.9), kind `none`."""
        return (
            ProposalSpec(
                "bill_save_anyway", "none", _check_waiting, _render_save, self._apply_save,
                recheck=_check_waiting, after=self._forget,
            ),
            ProposalSpec(
                "bill_discard", "none", _check_waiting, _render_discard, self._apply_discard,
                recheck=_check_waiting, after=self._forget,
            ),
        )  # fmt: skip

    def _apply_save(self, conn: sqlite3.Connection, f: Fields, role: str) -> None:
        self._confirm_in(conn, int(f["bill_id"]), "save_anyway")

    def _apply_discard(self, conn: sqlite3.Connection, f: Fields, role: str) -> None:
        purchase_id = int(f["bill_id"])
        cur = conn.execute(
            "UPDATE purchases SET deleted = 1, confirmed_at = ? WHERE id = ? AND state = 'invalid'"
            " AND deleted = 0 AND confirmed_at IS NULL",
            (clock.now().isoformat(), purchase_id),
        )
        if cur.rowcount != 1:
            return
        _event(
            conn, "intake_discarded", {"purchase_id": purchase_id, "how": "discard"}, "household"
        )

    async def _forget(self, f: Fields, role: str) -> None:
        """After a typed save or discard commits: its remembered suggestions are done with."""
        self._suggested.pop(int(f["bill_id"]), None)


# --------------------------------------------------------------------------- correction helpers


def _bill_line(conn: sqlite3.Connection, f: Fields) -> tuple[int, str, str | None, Any, Any] | None:
    """(line_id, raw_name, item, qty, price) of the line `f` names, or None."""
    rows = conn.execute(
        "SELECT id, raw_name, item, qty, price FROM purchase_lines WHERE purchase_id = ? "
        "ORDER BY id",
        (int(f["bill_id"]),),
    ).fetchall()
    index = int(f["line"]) - 1
    if not 0 <= index < len(rows):
        return None
    line_id, raw_name, item, qty, price = rows[index]
    return int(line_id), str(raw_name), item, qty, price


def _bill_open(conn: sqlite3.Connection, bill_id: int) -> str | None:
    row = conn.execute(
        "SELECT state FROM purchases WHERE id = ? AND deleted = 0", (bill_id,)
    ).fetchone()
    if row is None or row[0] not in ("applied", "valid", "invalid"):
        return None
    return str(row[0])


def resolve_item(conn: sqlite3.Connection, value: str) -> str | None:
    """A catalog item for a typed name: equal ignoring case, else an alias or fuzzy match."""
    wanted = value.strip()
    if not wanted:
        return None
    row = conn.execute(
        "SELECT item FROM items WHERE lower(item) = lower(?) ORDER BY item LIMIT 1", (wanted,)
    ).fetchone()
    if row is not None:
        return str(row[0])
    (match,) = normalize.normalize_names(conn, [wanted])
    return match.item if match.source in ("alias", "fuzzy") else None


def _positive(value: Any) -> float | None:
    try:
        number = float(str(value).strip())
    except ValueError:
        return None
    return number if math.isfinite(number) and number > 0 else None


def _new_value(conn: sqlite3.Connection, f: Fields) -> str | float | None:
    if f["field"] == "item":
        return resolve_item(conn, str(f["value"]))
    return _positive(f["value"])


def _check_fix(conn: sqlite3.Connection, f: Fields) -> str | None:
    bill_id = int(f["bill_id"])
    if _bill_open(conn, bill_id) is None or _bill_line(conn, f) is None:
        return f"Bill {bill_id} can't be changed."
    if _new_value(conn, f) is None:
        n = int(f["line"])
        if f["field"] == "item":
            return f"I couldn't match that to an item, so I left line {n}."
        return f"That isn't a number I can use, so I left line {n}."
    return None


def _show(field: str, value: Any) -> str:
    if value is None:
        return "no item" if field == "item" else "not set"
    if field == "price":
        return money(float(value))
    if field == "qty":
        return _num(float(value))
    return str(value)


def _render_fix(conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
    line = _bill_line(conn, f)
    old = None
    if line is not None:
        old = {"item": line[2], "qty": line[3], "price": line[4]}[f["field"]]
    new = _new_value(conn, f)
    where = f"bill {int(f['bill_id'])} line {int(f['line'])} {f['field']}"
    return (
        f"Change {where} from {_show(f['field'], old)} to {_show(f['field'], new)}?",
        f"Changed {where} to {_show(f['field'], new)}.",
    )


def _apply_fix(conn: sqlite3.Connection, f: Fields, role: str) -> None:
    line = _bill_line(conn, f)
    state = _bill_open(conn, int(f["bill_id"]))
    new = _new_value(conn, f)
    if line is None or state is None or new is None:
        return  # changed since it was proposed; nothing to apply
    line_id, raw_name, item, qty, price = line
    field = f["field"]
    if field == "item":
        old: Any = item
        conn.execute("UPDATE purchase_lines SET item = ? WHERE id = ?", (new, line_id))
        normalize.confirm_alias(conn, raw_name, str(new))
        conn.execute(
            "UPDATE pantry_items SET status = 'corrected' "
            "WHERE source_line_id = ? AND status = 'in_stock'",
            (line_id,),
        )
        if state == "applied":
            intake.fan_out_line(conn, line_id)
    elif field == "qty":
        old = qty
        conn.execute("UPDATE purchase_lines SET qty = ? WHERE id = ?", (new, line_id))
        conn.execute(
            "UPDATE pantry_items SET qty = ? WHERE source_line_id = ? AND status = 'in_stock'",
            (new, line_id),
        )
    else:
        old = price
        conn.execute("UPDATE purchase_lines SET price = ? WHERE id = ?", (new, line_id))
    _event(
        conn,
        "line_corrected",
        {
            "purchase_id": int(f["bill_id"]),
            "line_id": line_id,
            "field": field,
            "old": float(old) if field != "item" and old is not None else old,
            "new": new,
        },
        "household",
    )


# --------------------------------------------------------------------------- typed save / discard


def _check_waiting(conn: sqlite3.Connection, f: Fields) -> str | None:
    """Only a bill that failed its check and waits (8.9): invalid, not deleted, not confirmed."""
    bill_id = int(f["bill_id"])
    row = conn.execute(
        "SELECT state, deleted, confirmed_at FROM purchases WHERE id = ?", (bill_id,)
    ).fetchone()
    if row is not None and row[1] == 0:
        if row[0] == "invalid" and row[2] is None:
            return None
        if row[0] in ("applied", "valid", "invalid"):  # saved, or saved by the button
            return f"Bill {bill_id} is already saved."
    return f"Bill {bill_id} can't be changed."


def _bill_size(conn: sqlite3.Connection, bill_id: int) -> str:
    (total,) = conn.execute("SELECT total FROM purchases WHERE id = ?", (bill_id,)).fetchone()
    (n,) = conn.execute(
        "SELECT count(*) FROM purchase_lines WHERE purchase_id = ?", (bill_id,)
    ).fetchone()
    shown_total = money(float(total)) if total is not None else "no total"
    return f"{shown_total}, {n} line{'' if n == 1 else 's'}"


def _render_save(conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
    bill_id = int(f["bill_id"])
    return (
        f"Save bill {bill_id} as read ({_bill_size(conn, bill_id)})? "
        "It goes into spend and the pantry.",
        f"Saved bill {bill_id}. Spend and pantry are updated.",
    )


def _render_discard(conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
    bill_id = int(f["bill_id"])
    return (
        f"Discard bill {bill_id} ({_bill_size(conn, bill_id)})? "
        "It won't count in spend or the pantry.",
        f"Discarded bill {bill_id}.",
    )

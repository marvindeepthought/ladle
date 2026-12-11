"""I3 Bill photo through the bot (GitHub issue #39, specs/issues.md I3): criterion I4.

Criterion (prd 12, Intake):
    I4  Integration (mocked model and Telegram): a fixture bill photo sent to the bot -> ledger
        and pantry updated at once and one summary reply; a confirmed correct_bill_line updates
        both and stores line_corrected.

The issue also puts the "Looks right", "Save anyway" and "Show lines" buttons in I3 (specs/
issues.md I3), and prd 4.3 names the bill states (failed check, duplicate, not a bill, too
big), so those are checked here too, each as part of I4.

Interface contract: specs/tech-design.md 6.7 (with 6.2 for `intake`, 7.1 for `llm`, 7.2 for
`normalize`, 8.1 for the poller and Telegram client, 8.2 for `Intent`, 8.4 for proposals, 4
for the tables, prd 8.1 for the events). Names used: `app.bot.bills` (`Bills`, `on_photo`,
`drain`, `on_callback`, `correction_spec`, `READING`, `NOT_A_BILL`, `UNREADABLE`, `TOO_BIG`,
`BILL_MODEL_DOWN`, `MAX_PHOTO_BYTES`), `app.bot.telegram` (`Update` with `file_id`,
`file_size`, `mime_type`; `FileTooBig`), `app.bot.poller.Poller(on_photo=...)`,
`app.bot.proposals.Proposals.register`, `app.extract` (module exists), `app.spend.spend_totals`.

Test-author choices where the contract is open (stated so a reviewer can check them):
- The harness (`acceptance/fixtures/i4/harness.py`) wires the bot as 6.7 says `app.main` does:
  `Bills(db, llm, client, users, media_dir=...)`, `proposals.register(bills.correction_spec())`,
  `Intent(handlers=proposals.handlers())`, `Poller(on_text, on_callback=<router: "b:" to
  bills, else proposals>, on_photo=bills.on_photo)`. The model is F3's real `LLM` with a fake
  SDK client; Telegram is a fake recording every call. After each update the test awaits
  `bills.drain()`.
- The photo is a PNG sent as a document (`mime_type` `image/png`), so it is saved as `.png`.
- `READING` is sent with `send_message`; the summary with buttons with `send_buttons`; a
  duplicate, a refusal and the Show lines reply with `send_message` (6.7: "no buttons").
- `download_file` is served sync or async (the fake's bytes can be awaited).
- Where 6.7 gives a sentence but not how sentences are joined, the test checks the first
  sentence as a prefix and the rest with `in`.
- The extraction answer is a JSON text block with stop reason `end_turn` (structured output).
- Today is Sun 13 Dec 2026 IST; the bill is dated Sat 12 Dec 2026.

Every store, item and number is synthetic; the photos are drawn fixtures.
"""

from __future__ import annotations

import importlib.util
import math
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "i4"


def _load_harness() -> ModuleType:
    spec = importlib.util.spec_from_file_location("i4_harness", FIXTURES / "harness.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("i4_harness", module)
    spec.loader.exec_module(module)
    return module


H = _load_harness()
TAG = "I4"
PHOTO = H.BILL_VALID_PNG.read_bytes()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    return H.make_env(tmp_path, monkeypatch, TAG)


def B(env: Any, name: str) -> Any:
    value = getattr(env.mods["bills"], name, None)
    if value is None:
        pytest.fail(f"I4: app.bot.bills has no {name} (tech-design 6.7)")
    return value


def send_bill(bot: Any, payload: dict[str, Any], data: bytes = PHOTO) -> int:
    """Send one photo whose extraction is `payload`; return the new purchase id."""
    before = {p["id"] for p in bot.env.purchases()}
    bot.model.messages.extraction.append(H.extraction_reply(payload))
    bot.photo(data)
    new = [p for p in bot.env.purchases() if p["id"] not in before]
    assert len(new) == 1, f"I4: one photo should make one purchases row, got {len(new)}"
    return int(new[0]["id"])


def summary(pid: int, total: str, n: int) -> str:
    return (
        f"Bill {pid} saved: {H.STORE}, Sat 12 Dec, {total}, {n} lines. "
        "Spend and pantry are updated."
    )


# =========================================================================== the photo


def test_I4_bill_photo_updates_ledger_and_pantry_at_once_with_one_summary_reply(env: Any) -> None:
    bot = H.make_bot(env, TAG)
    mark = bot.telegram.mark()
    pid = send_bill(bot, H.bill())

    # One summary reply (after "Reading the bill..."), written by code, with the two buttons.
    out = bot.telegram.outgoing_since(mark)
    assert [n for n, _ in out] == ["send_message", "send_buttons"], (
        f"I4: a bill photo gets READING then exactly one summary reply; got {out}"
    )
    assert out[0][1] == (H.K_CHAT, B(env, "READING"))
    chat, text, buttons, _mid = out[1][1]
    assert chat == H.K_CHAT
    assert text == summary(pid, "₹1,234.50", 3)
    assert buttons == [("Looks right", f"b:ok:{pid}"), ("Show lines", f"b:ls:{pid}")]

    # Ledger at once: the purchase is applied with its three lines, and spend counts it.
    (purchase,) = env.purchases()
    assert purchase["state"] == "applied"
    assert purchase["source"] == "photo"
    assert purchase["deleted"] == 0
    assert purchase["confirmed_at"] is None, "nobody tapped anything yet"
    assert purchase["store"] == H.STORE
    assert purchase["purchased_on"] == "2026-12-12"
    assert purchase["total"] == pytest.approx(1234.5)
    lines = env.lines(pid)
    assert [(ln["raw_name"], ln["item"], ln["price"]) for ln in lines] == [
        ("DSKP LOOSE", "duskpea", pytest.approx(600.0)),
        ("EMBRLF BUNCH", "emberleaf", pytest.approx(400.0)),
        ("QUILLGRAIN 1KG", "quillgrain", pytest.approx(234.5)),
    ]
    assert env.spend_by_store() == {H.STORE: pytest.approx(1234.5)}

    # Pantry at once: the two tracked items, not the staple.
    stock = env.in_stock()
    assert set(stock) == {"duskpea", "emberleaf"}
    assert stock["duskpea"]["qty"] == pytest.approx(2)
    assert stock["duskpea"]["unit"] == "kg"
    assert stock["duskpea"]["bought_on"] == "2026-12-12"
    assert stock["duskpea"]["expires_on"] == "2026-12-16"
    assert stock["emberleaf"]["expires_on"] == "2026-12-15"
    assert stock["duskpea"]["source_line_id"] == lines[0]["id"]

    # The photo is kept under the media folder as bills/<32 hex>.png.
    raw_path = purchase["raw_path"]
    assert re.fullmatch(r"bills/[0-9a-f]{32}\.png", raw_path or ""), raw_path
    assert (env.media_dir / raw_path).read_bytes() == PHOTO

    # Events: bill_uploaded (household), intake_extracted (system), bot_message for the photo.
    (up,) = env.events("bill_uploaded")
    assert up["payload"]["purchase_id"] == pid
    assert up["payload"]["size_kb"] == math.ceil(len(PHOTO) / 1024)
    assert up["device_role"] == "household"
    (ex,) = env.events("intake_extracted")
    assert ex["payload"]["purchase_id"] == pid
    assert ex["payload"]["lines"] == 3
    assert ex["payload"]["total_ok"] is True
    assert ex["payload"]["dupe"] is False
    msgs = env.events("bot_message")
    assert [m["payload"]["action"] for m in msgs] == ["bill_photo"]
    assert msgs[0]["payload"]["model_ok"] is False
    assert msgs[0]["payload"]["fields_ok"] is False
    assert env.events("intake_confirmed") == [], "a passing bill needs no tap"

    # The photo row is stored with no text; one extraction call, in an `intake` run that is ok.
    rows = env.rows("SELECT text FROM bot_messages")
    assert rows == [{"text": None}]
    assert env.llm_purposes() == ["extraction"]
    runs = env.rows("SELECT kind, outcome FROM runs WHERE kind = 'intake'")
    assert runs == [{"kind": "intake", "outcome": "ok"}]

    # The image reached the model as the downloaded bytes, capped at MAX_PHOTO_BYTES.
    assert B(env, "MAX_PHOTO_BYTES") == 7_000_000
    assert [mb for _fid, mb in bot.telegram.downloads] == [7_000_000]


def test_I4_confirmed_correct_bill_line_item_updates_ledger_and_pantry(env: Any) -> None:
    bot = H.make_bot(env, TAG)
    pid = send_bill(bot, H.bill())
    line2 = env.lines(pid)[1]
    old_row = env.in_stock()["emberleaf"]

    mark = bot.telegram.mark()
    before = env.snapshot(H.BOT_TABLES)
    bot.say(H.raw("correct_bill_line", bill_id=pid, line=2, field="item", value="ashgourd"))
    chat, text, buttons, mid = bot.last_buttons(mark)
    assert chat == H.K_CHAT
    assert text == f"Change bill {pid} line 2 item from emberleaf to ashgourd?"
    pid_prop = bot.last_pid(mark)
    assert buttons == [("Confirm", f"c:{pid_prop}"), ("Cancel", f"x:{pid_prop}")]
    assert env.snapshot(H.BOT_TABLES) == before, "a proposal changes nothing until Confirm"
    assert env.events("line_corrected") == []

    mark = bot.telegram.mark()
    bot.tap(f"c:{pid_prop}")
    edits = bot.telegram.since(mark, "edit_message")
    assert (H.K_CHAT, mid, f"Changed bill {pid} line 2 item to ashgourd.") in edits

    # Ledger: the line now names ashgourd; spend is unchanged (price not touched).
    assert env.lines(pid)[1]["item"] == "ashgourd"
    assert env.spend_by_store() == {H.STORE: pytest.approx(1234.5)}
    # Pantry: the old row is kept as corrected, and the line is fanned out again.
    old_now = env.rows("SELECT * FROM pantry_items WHERE id = ?", (old_row["id"],))[0]
    assert old_now["status"] == "corrected"
    stock = env.in_stock()
    assert "emberleaf" not in stock
    assert stock["ashgourd"]["source_line_id"] == line2["id"]
    assert stock["ashgourd"]["qty"] == pytest.approx(4)
    assert stock["ashgourd"]["bought_on"] == "2026-12-12"
    assert stock["ashgourd"]["expires_on"] == "2026-12-18"
    # The raw name is now a confirmed alias of the corrected item.
    alias = env.alias("EMBRLF BUNCH")
    assert alias is not None and alias["item"] == "ashgourd" and alias["confirmed_at"]

    (lc,) = env.events("line_corrected")
    assert lc["payload"] == {
        "purchase_id": pid,
        "line_id": line2["id"],
        "field": "item",
        "old": "emberleaf",
        "new": "ashgourd",
    }
    assert lc["device_role"] == "household"
    assert [e["payload"]["outcome"] for e in env.events("bot_proposal")] == ["confirmed"]

    # A second tap does nothing.
    after = env.snapshot(set())
    mark = bot.telegram.mark()
    bot.tap(f"c:{pid_prop}")
    assert bot.telegram.outgoing_since(mark) == []
    assert env.snapshot({"bot_offset"}) == {k: v for k, v in after.items() if k != "bot_offset"}


def test_I4_confirmed_correct_bill_line_qty_and_price(env: Any) -> None:
    bot = H.make_bot(env, TAG)
    pid = send_bill(bot, H.bill())
    line1 = env.lines(pid)[0]

    # qty: the ledger line and its in_stock pantry row get the new qty.
    mark = bot.telegram.mark()
    bot.say(H.raw("correct_bill_line", bill_id=pid, line=1, field="qty", value="3"))
    _c, text, _b, _m = bot.last_buttons(mark)
    assert text.startswith(f"Change bill {pid} line 1 qty from ") and text.endswith("?")
    bot.tap(f"c:{bot.last_pid(mark)}")
    assert env.lines(pid)[0]["qty"] == pytest.approx(3)
    assert env.in_stock()["duskpea"]["qty"] == pytest.approx(3)

    # price: the ledger only.
    pantry_before = env.pantry()
    mark = bot.telegram.mark()
    bot.say(H.raw("correct_bill_line", bill_id=pid, line=1, field="price", value="550"))
    _c, text, _b, mid = bot.last_buttons(mark)
    assert text == f"Change bill {pid} line 1 price from ₹600.00 to ₹550.00?"
    tap_mark = bot.telegram.mark()
    bot.tap(f"c:{bot.last_pid(mark)}")
    assert (H.K_CHAT, mid, f"Changed bill {pid} line 1 price to ₹550.00.") in bot.telegram.since(
        tap_mark, "edit_message"
    )
    assert env.lines(pid)[0]["price"] == pytest.approx(550)
    assert env.spend_by_store() == {H.STORE: pytest.approx(1184.5)}
    assert env.pantry() == pantry_before

    events = env.events("line_corrected")
    assert [(e["payload"]["field"], e["payload"]["line_id"]) for e in events] == [
        ("qty", line1["id"]),
        ("price", line1["id"]),
    ]
    assert float(events[0]["payload"]["old"]) == 2 and float(events[0]["payload"]["new"]) == 3
    assert float(events[1]["payload"]["old"]) == 600 and float(events[1]["payload"]["new"]) == 550
    assert env.purchases()[0]["state"] == "applied", "a correction never re-runs the check"


@pytest.mark.parametrize(
    ("line", "fld", "value", "refusal"),
    [
        (2, "item", "moonrock", "I couldn't match that to an item, so I left line 2."),
        (1, "price", "0", "That isn't a number I can use, so I left line 1."),
        (1, "qty", "lots", "That isn't a number I can use, so I left line 1."),
    ],
)
def test_I4_correct_bill_line_refusals_store_nothing(
    env: Any, line: int, fld: str, value: str, refusal: str
) -> None:
    bot = H.make_bot(env, TAG)
    pid = send_bill(bot, H.bill())
    before = env.snapshot({"events", "llm_calls", "runs", "bot_messages", "bot_offset"})
    mark = bot.telegram.mark()
    bot.say(H.raw("correct_bill_line", bill_id=pid, line=line, field=fld, value=value))
    out = bot.telegram.outgoing_since(mark)
    assert out == [("send_message", (H.K_CHAT, refusal))], out
    assert env.snapshot({"events", "llm_calls", "runs", "bot_messages", "bot_offset"}) == before
    assert env.events("line_corrected") == []


# =========================================================================== buttons


def test_I4_looks_right_confirms_a_model_suggestion_once(env: Any) -> None:
    bot = H.make_bot(env, TAG)
    bot.model.messages.suggest = {"ZQ GRN PACK": "ashgourd"}
    payload = H.bill(total=1284.5, lines=[*H.LINES, H.UNKNOWN_LINE])
    mark = bot.telegram.mark()
    pid = send_bill(bot, payload)
    _c, text, buttons, mid = bot.last_buttons(mark)
    assert text.startswith(summary(pid, "₹1,284.50", 4))
    assert "Please check: line 4 looks like ashgourd." in text
    assert buttons == [("Looks right", f"b:ok:{pid}"), ("Show lines", f"b:ls:{pid}")]

    # A suggestion is never written before a tap (prd 4.3).
    assert env.alias("ZQ GRN PACK") is None
    assert env.lines(pid)[3]["item"] is None
    assert "ashgourd" not in env.in_stock()

    mark = bot.telegram.mark()
    bot.tap(f"b:ok:{pid}")
    assert bot.telegram.since(mark, "edit_message") == [(H.K_CHAT, mid, text + " Confirmed.")]
    alias = env.alias("ZQ GRN PACK")
    assert alias is not None and alias["item"] == "ashgourd" and alias["confirmed_at"]
    assert env.lines(pid)[3]["item"] == "ashgourd"
    assert env.in_stock()["ashgourd"]["source_line_id"] == env.lines(pid)[3]["id"]
    assert env.purchases()[0]["confirmed_at"]
    (conf,) = env.events("intake_confirmed")
    assert conf["payload"]["purchase_id"] == pid
    assert conf["payload"]["how"] == "looks_right"

    # Tapping again (already confirmed) does nothing.
    after = env.snapshot({"bot_offset"})
    mark = bot.telegram.mark()
    bot.tap(f"b:ok:{pid}")
    assert bot.telegram.outgoing_since(mark) == []
    assert env.snapshot({"bot_offset"}) == after


def test_I4_failed_check_waits_then_correction_and_save_anyway(env: Any) -> None:
    bot = H.make_bot(env, TAG)
    mark = bot.telegram.mark()
    pid = send_bill(bot, H.bill(total=1300.0))
    _c, text, buttons, mid = bot.last_buttons(mark)
    assert text.startswith(
        f"Bill {pid} needs a look: the lines add up to ₹1,234.50 but the total reads ₹1,300.00."
    ), text
    assert "It isn't in spend or the pantry yet." in text
    assert buttons == [("Save anyway", f"b:sa:{pid}"), ("Show lines", f"b:ls:{pid}")]
    assert env.purchases()[0]["state"] == "invalid"
    assert env.pantry() == []
    assert env.spend_by_store() == {}

    # Looks right on an invalid bill does nothing.
    snap = env.snapshot({"bot_offset"})
    m = bot.telegram.mark()
    bot.tap(f"b:ok:{pid}")
    assert bot.telegram.outgoing_since(m) == []
    assert env.snapshot({"bot_offset"}) == snap

    # A confirmed correction updates the ledger but never re-runs the check.
    m = bot.telegram.mark()
    bot.say(H.raw("correct_bill_line", bill_id=pid, line=1, field="price", value="665.5"))
    bot.tap(f"c:{bot.last_pid(m)}")
    assert env.lines(pid)[0]["price"] == pytest.approx(665.5)
    assert env.purchases()[0]["state"] == "invalid"
    assert env.pantry() == []
    assert len(env.events("line_corrected")) == 1

    # Save anyway applies it.
    m = bot.telegram.mark()
    bot.tap(f"b:sa:{pid}")
    assert bot.telegram.since(m, "edit_message") == [(H.K_CHAT, mid, text + " Saved.")]
    purchase = env.purchases()[0]
    assert purchase["state"] == "applied"
    assert purchase["confirmed_at"]
    assert set(env.in_stock()) == {"duskpea", "emberleaf"}
    assert env.spend_by_store() == {H.STORE: pytest.approx(1300.0)}
    (conf,) = env.events("intake_confirmed")
    assert conf["payload"] == {"purchase_id": pid, "how": "save_anyway"}

    snap = env.snapshot({"bot_offset"})
    m = bot.telegram.mark()
    bot.tap(f"b:sa:{pid}")
    assert bot.telegram.outgoing_since(m) == []
    assert env.snapshot({"bot_offset"}) == snap


def test_I4_show_lines_is_read_only(env: Any) -> None:
    bot = H.make_bot(env, TAG)
    payload = H.bill(total=1284.5, lines=[*H.LINES, {**H.UNKNOWN_LINE, "price": None}])
    pid = send_bill(bot, payload)
    snap = env.snapshot({"bot_offset"})
    mark = bot.telegram.mark()
    bot.tap(f"b:ls:{pid}")
    out = bot.telegram.outgoing_since(mark)
    assert out and all(n == "send_message" for n, _ in out), out
    body = "\n".join(args[1] for _n, args in out)
    rows = body.split("\n")
    assert rows[0] == f"Bill {pid} lines:"
    assert len(rows) == 5, body
    assert rows[1].startswith("1. DSKP LOOSE → duskpea, ") and rows[1].endswith("₹600.00")
    assert "kg" in rows[1]
    assert rows[3].startswith("3. QUILLGRAIN 1KG → quillgrain, ")
    assert rows[4].startswith("4. ZQ GRN PACK → no item")
    assert "no price" in rows[4]
    assert env.snapshot({"bot_offset"}) == snap


# =========================================================================== other states


def test_I4_duplicate_bill_is_kept_flagged_and_says_already_saved(env: Any) -> None:
    bot = H.make_bot(env, TAG)
    first = send_bill(bot, H.bill())
    pantry_before = env.pantry()
    mark = bot.telegram.mark()
    second = send_bill(bot, H.bill())
    out = bot.telegram.outgoing_since(mark)
    assert out == [
        ("send_message", (H.K_CHAT, B(env, "READING"))),
        ("send_message", (H.K_CHAT, f"Already saved on Sat 12 Dec (bill {first}).")),
    ], out
    dup = [p for p in env.purchases() if p["id"] == second][0]
    assert dup["deleted"] == 1
    assert env.pantry() == pantry_before
    assert env.spend_by_store() == {H.STORE: pytest.approx(1234.5)}
    assert env.events("intake_extracted")[-1]["payload"]["dupe"] is True


@pytest.mark.parametrize(
    ("answer", "reply_name", "outcome"),
    [
        (H.extraction_reply(H.bill(is_bill=False, lines=[])), "NOT_A_BILL", "not_bill"),
        (H.extraction_reply(H.bill(lines=[])), "NOT_A_BILL", "not_bill"),
        (H.message([H.text_block("I see a receipt")], "end_turn"), "UNREADABLE", "unreadable"),
        (H.message([H.text_block('{"is_bill": tr')], "max_tokens"), "UNREADABLE", "unreadable"),
        (H.message([], "refusal"), "UNREADABLE", "unreadable"),
    ],
    ids=["not_bill", "no_lines", "not_json", "max_tokens", "refusal"],
)
def test_I4_not_a_bill_or_unreadable(env: Any, answer: Any, reply_name: str, outcome: str) -> None:
    bot = H.make_bot(env, TAG)
    bot.model.messages.extraction.append(answer)
    mark = bot.telegram.mark()
    bot.photo(PHOTO)
    out = bot.telegram.outgoing_since(mark)
    assert out == [
        ("send_message", (H.K_CHAT, B(env, "READING"))),
        ("send_message", (H.K_CHAT, B(env, reply_name))),
    ], out
    (purchase,) = env.purchases()
    assert purchase["deleted"] == 1
    assert env.pantry() == []
    assert env.lines(purchase["id"]) == []
    runs = env.rows("SELECT outcome FROM runs WHERE kind = 'intake'")
    assert runs == [{"outcome": outcome}]


def test_I4_reply_texts(env: Any) -> None:
    assert B(env, "READING") == "Reading the bill…"
    assert B(env, "NOT_A_BILL") == "That doesn't look like a bill."
    assert B(env, "UNREADABLE") == "I couldn't read that bill. Please send a clearer photo."
    assert B(env, "TOO_BIG") == "That file is too big. Please send the bill as a photo."
    assert B(env, "BILL_MODEL_DOWN") == (
        "I can't read bills right now. Please send the photo again later."
    )


def test_I4_too_big_by_reported_size_stores_nothing(env: Any) -> None:
    bot = H.make_bot(env, TAG)
    mark = bot.telegram.mark()
    bot.photo(PHOTO, file_size=7_000_001)
    assert bot.telegram.outgoing_since(mark) == [("send_message", (H.K_CHAT, B(env, "TOO_BIG")))]
    assert env.purchases() == []
    assert bot.telegram.downloads == []
    assert bot.model.messages.created == []


def test_I4_too_big_on_download_replies_too_big(env: Any) -> None:
    bot = H.make_bot(env, TAG)
    big = PHOTO + b"\0" * (7_000_001 - len(PHOTO))
    mark = bot.telegram.mark()
    bot.photo(big, file_size=None)
    texts = [args[1] for _n, args in bot.telegram.outgoing_since(mark)]
    assert texts[-1] == B(env, "TOO_BIG"), texts
    assert bot.telegram.downloads and bot.telegram.downloads[0][1] == 7_000_000
    assert bot.model.messages.created == []
    assert env.purchases() == [], "the purchase is made only after a download that fits"
    assert env.pantry() == []


def test_I4_no_model_says_model_down_and_stores_nothing(env: Any) -> None:
    bot = H.make_bot(env, TAG, with_model=False)
    mark = bot.telegram.mark()
    bot.photo(PHOTO)
    assert bot.telegram.outgoing_since(mark) == [
        ("send_message", (H.K_CHAT, B(env, "BILL_MODEL_DOWN")))
    ]
    assert env.purchases() == []
    assert bot.telegram.downloads == []


@pytest.mark.parametrize("failure", ["cap", "error"])
def test_I4_model_cap_or_error_keeps_photo_stored(env: Any, failure: str) -> None:
    if failure == "cap":
        bot = H.make_bot(env, TAG, month_cap_usd=0.0001)
    else:
        bot = H.make_bot(env, TAG)
        bot.model.messages.extraction.append(H.FakeAPIError(500, "internal error"))
    mark = bot.telegram.mark()
    bot.photo(PHOTO)
    texts = [args[1] for _n, args in bot.telegram.outgoing_since(mark)]
    assert texts == [B(env, "READING"), B(env, "BILL_MODEL_DOWN")], texts
    (purchase,) = env.purchases()
    assert purchase["state"] == "stored"
    assert (env.media_dir / purchase["raw_path"]).read_bytes() == PHOTO
    assert len(env.events("bill_uploaded")) == 1
    assert env.rows("SELECT outcome FROM runs WHERE kind = 'intake'") == [{"outcome": failure}]

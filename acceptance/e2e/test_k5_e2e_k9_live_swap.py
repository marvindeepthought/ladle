"""K9 (specs/prd.md 12, E2E; issue K5, #42): a confirmed bot swap of today's meal shows on
/kitchen within one poll interval (clock faked).

Contract: tech-design 8.3 (the page fetches `week.json` at load and every 5 minutes, renders
again after each fetch; `version` is the highest plan version in the window, and "K5 keeps
that true for swaps"; `meal_shown` each time the plan version or dish list changes), 8.6 (a
swap goes through `app.bot.swap.Swaps` and B3's `Proposals`; Confirm makes a new plan version,
rewrites the slot and writes `meal_swapped` with `via` `bot`), 8.4 (Confirm `c:<id>`), 8.1
(the poller and its `Update`), 6.1 (`app.clock.frozen`), prd 4.1 ("plan changes reach the
screen within 5 minutes (poll)") and prd 8.1 (`meal_shown`: date, slot, dish_ids,
plan_version).

How the test runs (test-author choices where the contract is open, stated for review):
- Its own app subprocess and database (this module overrides the harness's `server`
  fixture), seeded with a small synthetic catalog written at runtime and imported with
  `scripts/import_catalog.py` (tech-design 4.1), so the K2 world shared by the other E2E tests
  is untouched and the swap has dishes that pass every hard rule.
- The bot runs in this test process against the same database file, as `app.main` would wire
  it with the bot secrets set: B1's `Poller` with a fake Telegram client and a synthetic
  two-user allow-list, B3's `Proposals`, B5's `Swaps` (no model: a swap offer tap needs none,
  8.6 Buttons). The household taps the offer button `s:<YYYYMMDD>l:<main id>:1`, then
  Confirm. As in `app.main`, `s:`/`m:` are routed to `Swaps.on_callback` with
  `Proposals.route` and the poller's callback is `Proposals.on_callback` (8.4 "Callback
  data", 8.6 Buttons); `Swaps` registers `swap_meal` itself (8.6 Names), with no fallback.
- "Today" is D: the real IST date when it is a cook day, else the next day (Monday). The bot
  runs inside `clock.frozen` at D 10:00 IST (and a minute later for Confirm), so D lunch is
  today's meal for the bot. The server's clock is the real one (known-limits: it can't be
  faked from outside its process); D is always inside its window (yesterday to 7 days ahead).
- The device clock is faked with Playwright's `page.clock` at D 10:00 IST, so the screen
  shows D lunch. The page is loaded once and never reloaded (a marker set on `window` before
  the swap must still be there). After the Confirm, the device clock is run forward by one
  poll interval, 5 minutes (prd 4.1, tech-design 8.3), and only then must the screen show the
  new dish (the real time spent waiting for the fetch and render is at most 15 s more).
- What "shows" means: `#today` is D lunch, `#dishes` holds exactly the new main (Marrow Rice
  takes no side, so the old side is gone, 8.6 Confirm), its `.dish-name` is its Tamil name,
  its photo loads, and a `meal_shown` event arrives with `dish_ids` the new main and
  `plan_version` the swap's new version (above the one shown before).

Every dish, name and photo is synthetic and made at runtime; Telegram IDs are small invented
numbers; nothing reaches a model, Telegram or the network (the harness aborts non-local
browser requests).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from kitchen_e2e import (
    REPO_ROOT,
    WORLD,
    Kitchen,
    Server,
    _free_port,
    _wait_up,
    snapshot,
    wait_for,
    wait_rendered,
)

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
IMPORT_SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
POLL_INTERVAL_MS = 5 * 60 * 1000  # prd 4.1 / tech-design 8.3: week.json every 5 minutes
EVENT_TIMEOUT_MS = 15_000

# Synthetic allow-list (invented small IDs; never real ones).
K_USER, K_CHAT = 4901, 5901
W_USER, W_CHAT = 4902, 5902
BOT_USERS_RAW = json.dumps(
    [
        {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True, "told_cook": False},
        {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False, "told_cook": True},
    ]
)

# Synthetic catalog (tech-design 4.1 format). Every main item is an always-stocked staple, so
# rule 2 always passes; Hollow Pongal at D dinner is the only other meal.
CATALOG = {
    "dishes": [
        {
            "name_en": "Quillberry Kootu",
            "name_ta": "குயில்பழ கூட்டு",
            "slots": ["lunch", "dinner"],
            "main_items": ["lentils"],
            "repeat_gap_days": 3,
        },
        {
            "name_en": "Marrow Rice",
            "name_ta": "மஜ்ஜை சாதம்",
            "slots": ["lunch", "dinner"],
            "main_items": ["rice"],
            "repeat_gap_days": 3,
        },
        {
            "name_en": "Hollow Pongal",
            "name_ta": "குழி பொங்கல்",
            "slots": ["lunch", "dinner"],
            "main_items": ["rice"],
            "repeat_gap_days": 3,
        },
        {
            "name_en": "Dorai Poriyal",
            "name_ta": "டோரை பொரியல்",
            "slots": ["lunch", "dinner"],
            "main_items": ["oil"],
            "repeat_gap_days": 3,
            "side": True,
            "side_kind": "veg",
        },
    ]
}
ITEMS = [
    # item, category, shelf_days, perishable, always_stocked
    ("lentils", "staples", 180, 0, 1),
    ("rice", "staples", 180, 0, 1),
    ("oil", "staples", 180, 0, 1),
]
PHOTO_COLOURS = {
    "Quillberry Kootu": (200, 40, 40),
    "Dorai Poriyal": (40, 160, 40),
    "Marrow Rice": (40, 40, 200),
    "Hollow Pongal": (200, 200, 40),
}


def _today_cook_day() -> dt.date:
    day = dt.datetime.now(IST).date()
    return day + dt.timedelta(days=1) if day.weekday() == 6 else day


@dataclass
class SwapWorld:
    day: dt.date
    ids: dict[str, int] = field(default_factory=dict)
    name_ta: dict[int, str] = field(default_factory=dict)


def _seed(db_path: Path, media: Path, day: dt.date) -> SwapWorld:
    world = SwapWorld(day)
    photos = media / "photos"
    photos.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        for name, i, ta in conn.execute("SELECT name_en, id, name_ta FROM dishes"):
            world.ids[name] = i
            world.name_ta[i] = ta
        for name, rgb in PHOTO_COLOURS.items():
            photo = f"k9-{world.ids[name]}.png"
            (photos / photo).write_bytes(WORLD.png_bytes(rgb))
            conn.execute("UPDATE dishes SET photo_path = ? WHERE id = ?", (photo, world.ids[name]))
        for row in ITEMS:
            conn.execute(
                "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
                " VALUES (?, ?, ?, ?, ?)",
                row,
            )
        conn.execute(
            "INSERT INTO plans (version, created_at, job, inputs) VALUES (1, ?, 'week_plan', '{}')",
            ((dt.datetime.now(dt.UTC) - dt.timedelta(days=1)).isoformat(),),
        )
        for slot, pos, dish in (
            ("lunch", 0, "Quillberry Kootu"),
            ("lunch", 1, "Dorai Poriyal"),
            ("dinner", 0, "Hollow Pongal"),
        ):
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version,"
                " locked, status, reason) VALUES (?, ?, ?, ?, 1, 1, 0, 'planned', 'synthetic')",
                (day.isoformat(), slot, pos, world.ids[dish]),
            )
        conn.commit()
    finally:
        conn.close()
    return world


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    """This module's own app subprocess (overrides the harness's session `server`)."""
    root = tmp_path_factory.mktemp("kitchen_e2e_k9")
    media = root / "media"
    media.mkdir()
    db_path = root / "ladle.db"
    secret = secrets.token_hex(32)
    port = _free_port()
    log = root / "app.log"
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"LADLE_RESTORE", "TELEGRAM_BOT_TOKEN", "BOT_USERS"}
    }
    env.update(
        {
            "LADLE_DB_PATH": str(db_path),
            "KITCHEN_SECRET": secret,
            "LADLE_MEDIA_DIR": str(media),
            "PYTHONPATH": os.pathsep.join(
                p for p in (str(REPO_ROOT), env.get("PYTHONPATH", "")) if p
            ),
        }
    )
    with log.open("wb") as log_file:
        proc = subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=REPO_ROOT,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    try:
        _wait_up(port, proc, log)
        catalog = root / "catalog.json"
        catalog.write_text(json.dumps(CATALOG, ensure_ascii=False), encoding="utf-8")
        result = subprocess.run(  # noqa: S603
            [sys.executable, str(IMPORT_SCRIPT), str(catalog)],
            cwd=REPO_ROOT,
            env={**env, "LADLE_DB_PATH": str(db_path)},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, f"K9 setup: catalog import failed: {result.stderr[-500:]}"
        world = _seed(db_path, media, _today_cook_day())
        yield Server(port, secret, db_path, media, world, log)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


# --------------------------------------------------------------------------- fake Telegram


@dataclass
class FakeTelegram:
    batches: list[list[Any]] = field(default_factory=list)
    calls: list[tuple[str, Any]] = field(default_factory=list)
    next_message_id: int = 700

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        return self.batches.pop(0) if self.batches else []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.calls.append(("send_message", (chat_id, text)))

    async def answer_callback(self, callback_id: str) -> None:
        self.calls.append(("answer_callback", callback_id))

    async def send_buttons(self, chat_id: int, text: str, buttons: Any) -> int:
        self.next_message_id += 1
        self.calls.append(("send_buttons", (chat_id, text, list(buttons), self.next_message_id)))
        return self.next_message_id

    async def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        self.calls.append(("edit_message", (chat_id, message_id, text)))

    def said(self) -> list[Any]:
        return [a for n, a in self.calls if n != "answer_callback"]

    def confirm_id(self) -> str:
        for name, args in reversed(self.calls):
            if name == "send_buttons" and args[2] and args[2][0][1].startswith("c:"):
                return str(args[2][0][1][2:])
        raise AssertionError(
            f"K9: the swap tap made no proposal (no Confirm button); bot said {self.said()!r}"
        )


@dataclass
class Bot:
    mods: SimpleNamespace
    telegram: FakeTelegram
    poller: Any
    next_update: int = 300

    def tap(self, data: str, at: dt.datetime) -> None:
        """One button tap from household member k, polled with the bot clock frozen at `at`.

        Runs in its own thread: sync Playwright owns this thread's event loop, and the frozen
        clock is set inside the thread (tech-design 6.1: it doesn't cross into a plain thread).
        """
        update = self.mods.telegram.Update(
            update_id=self.next_update,
            user_id=K_USER,
            chat_id=K_CHAT,
            chat_type="private",
            text=None,
            sent_at=at,
            callback_id=f"cbq-k9-{self.next_update}",
            callback_data=data,
        )
        self.next_update += 1
        self.telegram.batches.append([update])
        outcome: dict[str, Any] = {}

        def run() -> None:
            try:
                with self.mods.clock.frozen(at):
                    outcome["fetched"] = asyncio.run(self.poller.poll_once(timeout=0))
            except BaseException as exc:  # noqa: BLE001 - reported below
                outcome["error"] = exc

        worker = threading.Thread(target=run)
        worker.start()
        worker.join(timeout=60)
        assert not worker.is_alive(), "K9: the bot did not finish handling a tap within 60 s"
        if "error" in outcome:
            raise outcome["error"]
        assert outcome.get("fetched") == 1, "K9: the poller did not fetch the tap"


def _make_bot(server: Server, monkeypatch: pytest.MonkeyPatch) -> Bot:
    for name in ("TELEGRAM_BOT_TOKEN", "BOT_USERS", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LADLE_DB_PATH", str(server.db_path))
    monkeypatch.setenv("LADLE_MEDIA_DIR", str(server.media))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    try:
        mods = SimpleNamespace(
            clock=importlib.import_module("app.clock"),
            telegram=importlib.import_module("app.bot.telegram"),
            poller=importlib.import_module("app.bot.poller"),
            proposals=importlib.import_module("app.bot.proposals"),
            swap_bot=importlib.import_module("app.bot.swap"),
            swap=importlib.import_module("app.swap"),
        )
    except ImportError as exc:
        pytest.fail(f"K9: the bot swap flow does not import (B5, tech-design 8.6): {exc!r}")
    telegram = FakeTelegram()
    users = mods.poller.load_users(BOT_USERS_RAW)
    proposals = mods.proposals.Proposals(server.db_path, telegram, users)
    # Swaps registers swap_meal on Proposals itself (8.6 Names); no fallback here, so a
    # regression there fails the Confirm below.
    swaps = mods.swap_bot.Swaps(server.db_path, telegram, proposals, llm=None)
    # Wired as app.main does (8.6 Buttons, 8.4 Callback data): s: and m: routed through B6's
    # router, and the poller's only callback handler is proposals.on_callback.
    proposals.route("s:", swaps.on_callback)
    proposals.route("m:", swaps.on_callback)
    poller = mods.poller.Poller(server.db_path, telegram, users, on_callback=proposals.on_callback)
    return Bot(mods, telegram, poller)


# --------------------------------------------------------------------------- reading the DB


def _events(db_path: Path, etype: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT payload FROM events WHERE type = ? ORDER BY rowid", (etype,)
        ).fetchall()
    finally:
        conn.close()
    return [json.loads(p) for (p,) in rows]


def _max_plan_version(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        (version,) = conn.execute("SELECT COALESCE(MAX(version), 0) FROM plans").fetchone()
    finally:
        conn.close()
    return int(version)


def _wait_meal_shown(
    page: Any, db_path: Path, match: Callable[[dict[str, Any]], bool], what: str
) -> dict[str, Any]:
    waited = 0
    while waited < EVENT_TIMEOUT_MS:
        found = [p for p in _events(db_path, "meal_shown") if match(p)]
        if found:
            return found[-1]
        page.wait_for_timeout(250)  # lets Playwright serve the page's requests meanwhile
        waited += 250
    shown = _events(db_path, "meal_shown")
    pytest.fail(f"K9: {what}; meal_shown events stored: {shown!r}")


# --------------------------------------------------------------------------- the check


def test_K9_confirmed_bot_swap_of_todays_meal_shows_within_one_poll_interval(
    kitchen_factory: Callable[..., Kitchen], monkeypatch: pytest.MonkeyPatch
) -> None:
    kitchen = kitchen_factory()
    server = kitchen.server
    world: SwapWorld = server.world
    day = world.day
    day_iso = day.isoformat()
    old = [world.ids["Quillberry Kootu"], world.ids["Dorai Poriyal"]]
    new_main = world.ids["Marrow Rice"]

    # The screen shows today's lunch as planned.
    page = kitchen.pair_at(WORLD.ist_instant(day, 10, 0))
    wait_rendered(page, day_iso, "lunch")
    wait_for(
        page,
        "(ids) => JSON.stringify([...document.querySelectorAll('#dishes .dish')]"
        ".map((d) => Number(d.dataset.dishId))) === JSON.stringify(ids)",
        old,
        f"K9 setup: today's lunch {old} never showed before the swap",
    )
    before = _wait_meal_shown(
        page,
        server.db_path,
        lambda p: p.get("date") == day_iso and p.get("slot") == "lunch",
        "K9 setup: no meal_shown for today's lunch before the swap",
    )
    version_before = before.get("plan_version")
    page.evaluate("() => { window.__ladleK9NoReload = true; }")

    # The household swaps today's lunch through the bot and confirms.
    bot = _make_bot(server, monkeypatch)
    at = dt.datetime(day.year, day.month, day.day, 10, 0, tzinfo=IST)
    bot.tap(f"s:{day.strftime('%Y%m%d')}l:{new_main}:1", at)
    pid = bot.telegram.confirm_id()
    bot.tap(f"c:{pid}", at + dt.timedelta(minutes=1))
    swapped = _events(server.db_path, "meal_swapped")
    assert len(swapped) == 1 and swapped[0].get("to_dish") == new_main, (
        f"K9: the Confirm did not apply the swap (meal_swapped: {swapped!r}); "
        f"bot said {bot.telegram.said()!r}"
    )
    assert swapped[0].get("via") == "bot", "K9: meal_swapped is not via bot"
    new_version = _max_plan_version(server.db_path)
    assert isinstance(version_before, int) and new_version > version_before, (
        f"K9 / 8.3: the swap made no new plan version (shown {version_before!r}, "
        f"plans max {new_version})"
    )

    # One poll interval passes on the device; the open screen must show the swap.
    page.clock.run_for(POLL_INTERVAL_MS)
    wait_for(
        page,
        "(ids) => JSON.stringify([...document.querySelectorAll('#dishes .dish')]"
        ".map((d) => Number(d.dataset.dishId))) === JSON.stringify(ids)",
        [new_main],
        f"K9: within one poll interval ({POLL_INTERVAL_MS // 60000} min) after the confirmed "
        f"swap, /kitchen did not show the new dish {new_main} in place of {old}",
    )
    assert page.evaluate("() => window.__ladleK9NoReload === true"), (
        "K9: the screen reloaded to show the swap; it must update the open page"
    )
    shown = snapshot(page)
    assert (shown["date"], shown["slot"]) == (day_iso, "lunch"), (
        f"K9: the screen moved off today's lunch: {shown['date']} {shown['slot']}"
    )
    assert shown["message"] == "" and shown["message_hidden"], (
        f"K9: #message shows {shown['message']!r} next to the swapped dish"
    )
    dish = shown["dishes"][0]
    assert dish["name"] == world.name_ta[new_main] and dish["name_lang"] == "ta", (
        f"K9: the swapped dish shows name {dish['name']!r}, expected its Tamil name"
    )
    wait_for(
        page,
        "() => [...document.querySelectorAll('img.dish-photo')]"
        ".length === 1 && [...document.querySelectorAll('img.dish-photo')]"
        ".every((i) => i.complete && i.naturalWidth > 0)",
        None,
        "K9: the swapped dish's photo did not load",
    )
    after = _wait_meal_shown(
        page,
        server.db_path,
        lambda p: (
            p.get("date") == day_iso
            and p.get("slot") == "lunch"
            and p.get("dish_ids") == [new_main]
        ),
        "K9: no meal_shown for the swapped lunch (prd 8.1: a new plan version shown)",
    )
    assert after.get("plan_version") == new_version, (
        f"K9: meal_shown plan_version is {after.get('plan_version')!r}, expected the swap's "
        f"new version {new_version}"
    )

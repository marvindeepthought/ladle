"""K6 (specs/prd.md 12, E2E; issue K4, #41): play button -> audio_play event stored with
dish_id.

The clip is made the way K4 makes clips: `scripts/make_clips.py` `make` with a mocked TTS
passed as `main(argv, provider=...)` (tech-design 7.4), into the running app's database and
media folder. Then a paired kitchen shows the dish with its play button, `GET
/kitchen/audio/<dish_id>` serves the made bytes (8.3: the chosen clip, path relative to
`<media>/audio`), and a tap on `button.play` stores one `audio_play` event with that
`dish_id`, the shown `slot` and `device_role` `kitchen` (prd 8.1, tech-design 8.3 Events).

Until K4 builds `scripts/make_clips.py` and `app.tts`, this fails at the clip-making step.

The dish, its photo and the fake clip are synthetic and made at runtime. It is planned at
lunch on a cook day 1 to 6 days ahead that the K2 world (acceptance/fixtures/k2/world.py)
leaves unused, with plan version 5 (the window's version already), so the K2 E2E tests
sharing this session's server see the same week.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import sqlite3
import sys
import wave
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from kitchen_e2e import REPO_ROOT, WORLD, Kitchen, snapshot, wait_for, wait_rendered

SCRIPT = REPO_ROOT / "scripts" / "make_clips.py"
NAME_EN = "Thornmallow Kootu"
NAME_TA = "முள்மல்லி கூட்டு"
EVENT_TIMEOUT_MS = 15_000


def _wav(frames: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(8000)
        out.writeframes(b"\x00\x00" * frames)
    return buf.getvalue()


class FakeTTS:
    """A mocked TTS provider (tech-design 7.4): records calls, never touches the network."""

    name = "acctest"
    extension = ".wav"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.answer = _wav(4000)

    def synthesize(self, text: str, voice: str) -> bytes:
        self.calls.append((text, voice))
        return self.answer


def _load_script() -> ModuleType:
    if not SCRIPT.is_file():
        pytest.fail("K6: scripts/make_clips.py does not exist (K4, tech-design 7.4)")
    spec = importlib.util.spec_from_file_location("k6_make_clips_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except ImportError as exc:
        pytest.fail(f"K6: scripts/make_clips.py does not import: {exc!r}")
    if not callable(getattr(module, "main", None)):
        pytest.fail("K6: scripts/make_clips.py has no main(argv, provider) (tech-design 7.4)")
    return module


def _free_cook_day(world: Any) -> dt.date:
    used = {world.cook_day, world.empty_day, world.half_day, world.media_day, world.sunday}
    for n in range(1, 7):
        day = world.today + dt.timedelta(days=n)
        if day.weekday() != 6 and day not in used:
            return day
    pytest.fail("K6 setup: no unused cook day 1 to 6 days ahead")


def _add_dish(db_path: Path, media: Path, day: dt.date) -> int:
    photo = f"k6-{day.isoformat()}.png"
    (media / "photos" / photo).write_bytes(WORLD.png_bytes((120, 60, 180)))
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO dishes (name_en, name_ta, slots, main_items, side,"
            " repeat_gap_days, photo_path, active) VALUES (?, ?, ?, ?, 0, 3, ?, 1)",
            (NAME_EN, NAME_TA, json.dumps(["lunch"]), json.dumps(["thornmallow"]), photo),
        )
        dish_id = cur.lastrowid
        assert dish_id is not None
        conn.execute(
            "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version,"
            " locked, status, reason) VALUES (?, 'lunch', 0, ?, 5, 1, 0, 'planned', 'synthetic')",
            (day.isoformat(), dish_id),
        )
        conn.commit()
    finally:
        conn.close()
    return dish_id


def _audio_play_rows(db_path: Path) -> list[tuple[dict[str, Any], str]]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT payload, device_role FROM events WHERE type = 'audio_play' ORDER BY rowid"
        ).fetchall()
    finally:
        conn.close()
    return [(json.loads(payload), role) for payload, role in rows]


def test_K6_play_button_stores_audio_play_with_dish_id(
    kitchen: Kitchen, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = kitchen.server
    world = server.world
    day = _free_cook_day(world)
    dish_id = _add_dish(server.db_path, server.media, day)

    # Make the clip as K4 does, with a mocked TTS, into the app's database and media folder.
    monkeypatch.setenv("LADLE_DB_PATH", str(server.db_path))
    monkeypatch.setenv("LADLE_MEDIA_DIR", str(server.media))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    script = _load_script()
    fake = FakeTTS()
    capsys.readouterr()
    code = script.main(["make", "--voice", "k6", "--dish", str(dish_id)], provider=fake)
    capsys.readouterr()
    assert code == 0, f"K6: make_clips exited {code} for the K6 dish"
    assert fake.calls == [(NAME_TA, "k6")], "K6: the mocked TTS was not called once for the dish"

    page = kitchen.pair_at(WORLD.ist_instant(day, 10, 0))
    wait_rendered(page, day.isoformat(), "lunch")
    wait_for(
        page,
        '(id) => !!document.querySelector(`#dishes .dish[data-dish-id="${id}"] button.play`)',
        dish_id,
        "K6: the dish with the made clip never showed a play button",
    )
    shown = snapshot(page)
    assert [d["id"] for d in shown["dishes"]] == [dish_id], (
        f"K6: lunch on {day} shows {[d['id'] for d in shown['dishes']]}, expected [{dish_id}]"
    )
    assert shown["dishes"][0]["play_visible"], "K6: the play button is not visible"

    served = kitchen.context.request.get(f"{server.base}/kitchen/audio/{dish_id}")
    assert served.status == 200, f"K6: /kitchen/audio/{dish_id} answered {served.status}"
    assert served.body() == fake.answer, "K6: the audio route does not serve the made clip"

    before = [p for p, _ in _audio_play_rows(server.db_path) if p.get("dish_id") == dish_id]
    assert before == [], "K6: an audio_play event for the dish exists before any tap"

    page.click(f'#dishes .dish[data-dish-id="{dish_id}"] button.play')

    waited = 0
    rows: list[tuple[dict[str, Any], str]] = []
    while waited < EVENT_TIMEOUT_MS:
        rows = [
            (p, role) for p, role in _audio_play_rows(server.db_path) if p.get("dish_id") == dish_id
        ]
        if rows:
            break
        page.wait_for_timeout(250)  # lets Playwright serve the page's requests meanwhile
        waited += 250
    assert len(rows) == 1, (
        f"K6: expected one audio_play event with dish_id {dish_id} after one tap, "
        f"found {len(rows)} within {EVENT_TIMEOUT_MS // 1000} s"
    )
    payload, role = rows[0]
    assert payload.get("slot") == "lunch", f"K6: audio_play slot is {payload.get('slot')!r}"
    assert role == "kitchen", f"K6: audio_play device_role is {role!r}, expected 'kitchen'"

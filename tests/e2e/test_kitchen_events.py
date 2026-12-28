"""K2: every kitchen screen action stores its event (prd 4.1, 8.1; tech-design 8.3).

meal_shown when a slot shows, heartbeat at load and every 15 minutes, audio_play on a tap.
Read back from the events table the server wrote, so the page's events pass F2's schemas.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from tests.e2e.conftest import HARNESS

WORLD = HARNESS.WORLD


def _events(
    page: Any,
    server: Any,
    kind: str,
    *,
    count: int,
    where: Callable[[dict[str, Any]], bool] = lambda _event: True,
) -> list[dict[str, Any]]:
    """Poll the events table. Waits through the page, never time.sleep: sync Playwright
    serves the context's route handler only while Python is inside a Playwright call.

    The server is shared by the whole file, so earlier tests' events are in the table too:
    `where` picks the ones to count when those would satisfy the wait at once."""
    deadline = time.monotonic() + 15
    rows: list[tuple[dict[str, Any], str]] = []
    while time.monotonic() < deadline:
        conn = sqlite3.connect(server.db_path)
        try:
            stored = conn.execute(
                "SELECT payload, device_role FROM events WHERE type = ? ORDER BY server_ts",
                (kind,),
            ).fetchall()
        finally:
            conn.close()
        rows = [(event, role) for text, role in stored if where(event := json.loads(text))]
        if len(rows) >= count:
            break
        page.wait_for_timeout(200)
    assert len(rows) >= count, f"{kind}: {len(rows)} stored, expected at least {count}"
    assert {role for _payload, role in rows} == {"kitchen"}
    return [event for event, _role in rows]


def test_meal_shown_heartbeat_and_audio_play_are_stored(kitchen: Any) -> None:
    world = kitchen.server.world
    page = kitchen.pair_at(WORLD.ist_instant(world.cook_day, 10, 0))
    HARNESS.wait_rendered(page, world.cook_day.isoformat(), "lunch")
    page.wait_for_selector("button.play")

    shown = _events(page, kitchen.server, "meal_shown", count=1)
    first = shown[0]
    assert first["date"] == world.cook_day.isoformat() and first["slot"] == "lunch"
    assert first["dish_ids"] == [world.dish_id("quillberry"), world.dish_id("driftseed")]
    assert first["plan_version"] == world.window_version

    beats = _events(page, kitchen.server, "heartbeat", count=1)
    assert beats[0]["online"] is True

    page.click(f"button.play[data-dish-id='{world.dish_id('driftseed')}']")
    plays = _events(page, kitchen.server, "audio_play", count=1)
    assert plays[-1] == {"dish_id": world.dish_id("driftseed"), "slot": "lunch"}

    page.clock.run_for(15 * 60 * 1000 + 1000)
    _events(page, kitchen.server, "heartbeat", count=2)

    # Dinner shows at 15:00: a second meal_shown, with its own dishes.
    page.clock.run_for(5 * 60 * 60 * 1000)
    shown = _events(page, kitchen.server, "meal_shown", count=2)
    moonbean = [world.dish_id("moonbean")]
    assert any(e["slot"] == "dinner" and e["dish_ids"] == moonbean for e in shown)


def test_offline_reload_marks_meal_shown_from_cache(kitchen: Any) -> None:
    world = kitchen.server.world
    page = kitchen.pair_at(WORLD.ist_instant(world.half_day, 16, 0))
    HARNESS.wait_rendered(page, world.half_day.isoformat(), "dinner")
    page.wait_for_selector(".dish")
    page.wait_for_load_state("networkidle")
    page.close()

    kitchen.go_offline()
    again = kitchen.page_at(WORLD.ist_instant(world.half_day, 16, 5))
    HARNESS.wait_rendered(again, world.half_day.isoformat(), "dinner")
    again.wait_for_selector("#status-dot[data-state='offline']")
    # Two for this slot: the online page's event, then the offline reload's.
    shown = _events(
        again,
        kitchen.server,
        "meal_shown",
        count=2,
        where=lambda e: e["date"] == world.half_day.isoformat() and e["slot"] == "dinner",
    )
    assert [e["from_cache"] for e in shown] == [False, True]
    _events(again, kitchen.server, "heartbeat", count=1, where=lambda e: e["online"] is False)


def test_client_error_stores_only_the_error_type_name(kitchen: Any) -> None:
    world = kitchen.server.world
    page = kitchen.pair_at(WORLD.ist_instant(world.cook_day, 10, 0))
    HARNESS.wait_rendered(page, world.cook_day.isoformat(), "lunch")
    sentinel = "sentinel-text-from-the-page"
    # The page's CSP refuses injected scripts, and the fake clock catches errors thrown in
    # its timers, so the uncaught errors are dispatched as the browser would report them.
    page.evaluate(
        """(text) => {
            window.dispatchEvent(new ErrorEvent('error', { error: new TypeError(text) }));
            window.dispatchEvent(new ErrorEvent('error', { error: { name: text + ' x' } }));
        }""",
        sentinel,
    )
    errors = _events(page, kitchen.server, "client_error", count=2)
    assert {e["message"] for e in errors} == {"TypeError", "error"}
    assert all(e["load_ms"] is None for e in errors)
    assert all(e["line"] is None for e in errors)  # the browser gave none (M5)

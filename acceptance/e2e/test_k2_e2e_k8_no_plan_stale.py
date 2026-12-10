"""K8 (specs/prd.md 12, E2E; issue K2, #28): no plan for today -> the no-plan message; cache
older than 36 h -> amber dot.

Contract (tech-design 8.3): "A cook day whose slot has no dishes, or no cached week, shows
"இன்று திட்டம் இல்லை"" in `#message`, with `#dishes` empty. The page keeps the last good
week.json in `localStorage` and renders from it; `#status-dot[data-state]` is `online` (last
fetch worked), `offline` (last fetch failed) or `stale` (cache older than 36 hours by the
device clock; amber, wins over offline).

Offline here means every week.json fetch is aborted (the page itself still loads; the
offline service worker is K3's issue). The device clock is moved forward between loads, in
the same browser context, so the cache written at the first load ages by the device clock.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from kitchen_e2e import WORLD, Kitchen, snapshot, wait_for, wait_rendered


def _assert_no_plan(page: Any, date: str, slot: str, why: str) -> None:
    wait_rendered(page, date, slot)
    page.wait_for_load_state("networkidle")
    page.clock.run_for(31_000)
    wait_for(
        page,
        "(text) => document.querySelector('#message')?.textContent.trim() === text",
        WORLD.NO_PLAN_MESSAGE,
        f"K8: the no-plan message never showed ({why})",
    )
    shown = snapshot(page)
    assert not shown["message_hidden"], f"K8: the no-plan message is hidden ({why})"
    assert shown["dishes"] == [], f"K8: dishes show next to the no-plan message ({why})"
    assert page.locator("button.play").count() == 0


def _wait_dot(page: Any, state: str, why: str) -> dict[str, Any]:
    wait_for(
        page,
        "(s) => document.querySelector('#status-dot')?.dataset.state === s",
        state,
        f"K8: #status-dot never reached {state!r} ({why})",
    )
    return snapshot(page)


@pytest.mark.parametrize(("hour", "slot"), [(10, "lunch"), (17, "dinner")])
def test_K8_cook_day_without_a_plan_shows_no_plan_message(
    kitchen: Kitchen, hour: int, slot: str
) -> None:
    world = kitchen.server.world
    page = kitchen.pair_at(WORLD.ist_instant(world.empty_day, hour, 0))
    _assert_no_plan(page, world.empty_day.isoformat(), slot, f"empty cook day, {slot}")
    shown = _wait_dot(page, "online", "the fetch worked")
    assert shown["message"] != WORLD.SUNDAY_MESSAGE


def test_K8_slot_with_only_skipped_meals_shows_no_plan_message(kitchen: Kitchen) -> None:
    world = kitchen.server.world
    page = kitchen.pair_at(WORLD.ist_instant(world.half_day, 11, 0))
    _assert_no_plan(page, world.half_day.isoformat(), "lunch", "lunch all skipped")
    # Same day, dinner has a dish: the message goes and the dish shows.
    page.clock.run_for(5 * 60 * 60 * 1000)  # 16:00
    wait_rendered(page, world.half_day.isoformat(), "dinner")
    wait_for(
        page,
        "(id) => [...document.querySelectorAll('#dishes .dish')]"
        ".map((d) => Number(d.dataset.dishId)).join() === String(id)",
        world.dish_id("moonbean"),
        "K8: dinner's dish never replaced the no-plan message",
    )
    shown = snapshot(page)
    assert shown["message"] == "" and shown["message_hidden"]


def test_K8_no_cached_week_and_no_network_shows_no_plan_and_offline(kitchen: Kitchen) -> None:
    world = kitchen.server.world
    kitchen.go_offline()
    page = kitchen.pair_at(WORLD.ist_instant(world.cook_day, 10, 0))
    _assert_no_plan(page, world.cook_day.isoformat(), "lunch", "no cache, fetch fails")
    assert kitchen.failed_week_fetches, "K8: the page never asked for week.json"
    _wait_dot(page, "offline", "no cache, fetch fails")


@pytest.mark.parametrize(
    ("hours_later", "state"),
    [(35, "offline"), (37, "stale")],
    ids=["35h-offline", "37h-stale"],
)
def test_K8_cache_older_than_36h_shows_amber_dot(
    kitchen: Kitchen, hours_later: int, state: str
) -> None:
    world = kitchen.server.world
    start = WORLD.ist_instant(world.cook_day, 10, 0)
    first = kitchen.pair_at(start)
    wait_rendered(first, world.cook_day.isoformat(), "lunch")
    wait_for(
        first,
        "(n) => document.querySelectorAll('#dishes .dish').length === n",
        2,
        "K8 setup: the cook day's lunch never showed online",
    )
    _wait_dot(first, "online", "first load, fetch worked")
    first.wait_for_load_state("networkidle")
    first.close()

    kitchen.go_offline()
    later = start + dt.timedelta(hours=hours_later)
    page = kitchen.page_at(later)
    slot = "lunch" if later.astimezone(WORLD.IST).hour < 15 else "dinner"
    wait_rendered(page, later.astimezone(WORLD.IST).date().isoformat(), slot)
    wait_for(
        page,
        "() => document.querySelectorAll('#dishes .dish').length > 0"
        " || !!document.querySelector('#message')?.textContent.trim()",
        None,
        "K8: the page rendered nothing from its cache",
    )
    shown = _wait_dot(page, state, f"cache {hours_later} h old, fetch fails")
    assert kitchen.failed_week_fetches, "K8: the later load never asked for week.json"
    assert shown["dot_visible"], f"K8: #status-dot is not drawn when {state}"
    page.clock.run_for(31_000)  # a re-render keeps the state
    assert snapshot(page)["dot"] == state

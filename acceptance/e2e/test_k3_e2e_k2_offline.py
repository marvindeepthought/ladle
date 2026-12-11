"""K2 (specs/prd.md 12, E2E; issue K3, #40): load /kitchen once, turn the network off, reload
at the next slot time -> the correct cached slot shows with the offline dot; audio plays.

Contract (tech-design 8.3, "Offline cache (K3, issue #40)"): the page registers
`/kitchen/sw.js` with scope `/kitchen`; the worker stores the page at install and, after each
week.json fetch that works, the week's photos and clips (`{type: "sync", urls}` ->
`{type: "synced"}`). `#today[data-cache]` is `off`, `pending` or `ready` (a sync finished
during this load). A navigation with no network shows the stored page; a media request gets
the stored copy (a `Range` request gets the whole file, so Chrome plays it). The worker never
answers week.json: the page's `localStorage` copy is the week cache, so the dot is `offline`
(grey). A 401 navigation (unpaired) deletes the whole cache.

How the network goes off: Playwright's `context.set_offline(True)`, which in Chromium also
fails the worker's own fetches (tech-design 8.3, E2E). This is the real "network off"; the
harness's `go_offline` (week.json only) is not used here, because the page itself must come
from the device.

How "audio plays" is seen: an init script wraps `HTMLMediaElement.prototype.play` and records,
per call, the element's source and whether it reached `playing` or `ended` (or `error`, or
the play promise was rejected). The tap is a real Playwright click on the dish's play button.

Device clock: lunch at 10:00 IST on the cook day, then the reload at 15:30 IST (dinner, the
next slot) on the same day. The server clock is real; dates come from the real window.
"""

from __future__ import annotations

from typing import Any

from kitchen_e2e import WORLD, Kitchen, snapshot, wait_for, wait_rendered

AUDIO_PROBE = """
(() => {
  const log = [];
  Object.defineProperty(window, '__k3Audio', { value: log });
  const original = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function (...args) {
    const el = this;
    const entry = { src: el.currentSrc || el.src || '', events: [] };
    log.push(entry);
    for (const name of ['playing', 'ended', 'error']) {
      el.addEventListener(name, () => {
        entry.events.push(name);
        entry.src = el.currentSrc || el.src || entry.src;
      });
    }
    const result = original.apply(el, args);
    if (result && typeof result.then === 'function') {
      result.then(
        () => entry.events.push('resolved'),
        (e) => entry.events.push('rejected:' + (e && e.name)),
      );
    }
    return result;
  };
})();
"""

# Every path held in a `ladle-kitchen-*` cache on this origin.
CACHED_PATHS = """async () => {
    const out = [];
    for (const name of await caches.keys()) {
        if (!name.startsWith('ladle-kitchen-')) continue;
        const cache = await caches.open(name);
        for (const req of await cache.keys()) out.push(new URL(req.url).pathname);
    }
    return out;
}"""


def _first_load_fills_the_cache(kitchen: Kitchen) -> Any:
    """Pair at 10:00 on the cook day; wait for lunch and for a finished media sync."""
    world = kitchen.server.world
    page = kitchen.pair_at(WORLD.ist_instant(world.cook_day, 10, 0))
    wait_rendered(page, world.cook_day.isoformat(), "lunch")
    wait_for(
        page,
        "(n) => document.querySelectorAll('#dishes .dish').length === n",
        2,
        "K2 setup: the cook day's lunch never showed online",
    )
    wait_for(
        page,
        "() => document.querySelector('#today')?.dataset.cache === 'ready'",
        None,
        "K2: #today never reached data-cache='ready' (no service worker finished a media sync "
        "during the first load; tech-design 8.3)",
    )
    return page


def test_K2_offline_reload_at_next_slot_shows_cached_dinner_and_plays_audio(
    kitchen: Kitchen,
) -> None:
    world = kitchen.server.world
    kitchen.context.add_init_script(AUDIO_PROBE)
    first = _first_load_fills_the_cache(kitchen)
    first.close()

    kitchen.context.set_offline(True)
    page = kitchen.context.new_page()
    page.clock.install(time=WORLD.ist_instant(world.cook_day, 15, 30))
    try:
        page.goto(kitchen.server.base + "/kitchen")
    except Exception as exc:  # noqa: BLE001 - name what failed
        raise AssertionError(
            "K2: with the network off, reloading /kitchen failed instead of showing the "
            f"stored page ({exc.__class__.__name__}; tech-design 8.3)"
        ) from None

    date = world.cook_day.isoformat()
    wait_rendered(page, date, "dinner")
    moonbean = world.dish_id("moonbean")
    wait_for(
        page,
        "(id) => [...document.querySelectorAll('#dishes .dish')]"
        ".map((d) => Number(d.dataset.dishId)).join() === String(id)",
        moonbean,
        "K2: the cached dinner (one dish) never showed offline",
    )
    wait_for(
        page,
        "() => document.querySelector('#status-dot')?.dataset.state === 'offline'",
        None,
        "K2: #status-dot never showed 'offline' with the network off",
    )
    wait_for(
        page,
        "() => [...document.querySelectorAll('img.dish-photo')].length === 1"
        " && [...document.querySelectorAll('img.dish-photo')]"
        ".every((i) => i.complete && i.naturalWidth > 0)",
        None,
        "K2: the dinner photo did not load from the device cache offline",
    )
    shown = snapshot(page)
    assert shown["slot_label"] == WORLD.DINNER_LABEL, (
        f"K2: offline #slot-label is {shown['slot_label']!r}, expected {WORLD.DINNER_LABEL!r}"
    )
    assert shown["dot_visible"], "K2: the offline dot is not drawn"
    assert shown["message"] == "" and shown["message_hidden"], (
        f"K2: #message shows {shown['message']!r} next to the cached dinner"
    )
    [dish] = shown["dishes"]
    assert dish["name"] == world.name_ta("moonbean") and dish["name_lang"] == "ta"
    assert dish["photo_attr"] != "missing" and not dish["name_large"], (
        "K2: offline, the dinner dish is drawn as missing its photo or clip"
    )
    assert dish["play"] == moonbean and dish["play_visible"], (
        "K2: offline, the dinner dish has no visible play button"
    )

    page.click(f"#dishes .dish[data-dish-id='{moonbean}'] button.play")
    wait_for(
        page,
        "(path) => (window.__k3Audio || []).some((e) => e.src.endsWith(path)"
        " && (e.events.includes('playing') || e.events.includes('ended')))",
        f"/kitchen/audio/{moonbean}",
        "K2: offline, a play tap did not play the stored clip",
    )
    played = page.evaluate("() => window.__k3Audio")
    errors = [e for e in played if "error" in e["events"]]
    assert not errors, f"K2: offline, a clip failed to play: {errors}"


def test_K2_unpairing_deletes_the_cached_media(kitchen: Kitchen) -> None:
    """A screen that gets a 401 (unpaired or secret rotated) keeps no plan media (8.3)."""
    world = kitchen.server.world
    first = _first_load_fills_the_cache(kitchen)
    before = first.evaluate(CACHED_PATHS)
    clip = f"/kitchen/audio/{world.dish_id('moonbean')}"
    assert clip in before, f"K2: the device cache never held this week's clips: {before}"
    first.close()

    kitchen.context.clear_cookies()
    page = kitchen.context.new_page()
    page.goto(kitchen.server.base + "/kitchen")
    held: list[str] = []
    for _ in range(75):  # up to about 15 s, waiting through Playwright
        held = page.evaluate(CACHED_PATHS)
        if not held:
            break
        page.wait_for_timeout(200)
    assert not held, f"K2: after a 401 on /kitchen the device still caches {sorted(held)}"
    body = page.content()
    for dish in world.dishes.values():
        assert dish.name_ta not in body, "K2: the unpaired screen shows plan data from cache"

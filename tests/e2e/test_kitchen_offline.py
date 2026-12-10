"""K3: the kitchen's service worker cache (tech-design 8.3 "Offline cache").

Builder's tests beside the acceptance ones: the media sync keeps only this week's photos and
clips, refuses any other path, never stores week.json, and a page that doesn't answer within
4 seconds falls back to the stored copy. Waits go through Playwright, never time.sleep.
"""

from __future__ import annotations

from typing import Any

from tests.e2e.conftest import HARNESS

WORLD = HARNESS.WORLD

CACHED = """async () => {
    const out = [];
    for (const name of await caches.keys()) {
        const cache = await caches.open(name);
        for (const req of await cache.keys()) out.push(new URL(req.url).pathname);
    }
    return out.sort();
}"""

STORED = "async (u) => !!(await (await caches.open('ladle-kitchen-v1')).match(u))"

# Post a sync to the worker and resolve once it answers.
SYNC = """async (urls) => {
    const reg = await navigator.serviceWorker.ready;
    return await new Promise((resolve) => {
        const done = (event) => {
            if (event.data && event.data.type === 'synced') {
                navigator.serviceWorker.removeEventListener('message', done);
                resolve(true);
            }
        };
        navigator.serviceWorker.addEventListener('message', done);
        reg.active.postMessage({ type: 'sync', urls });
    });
}"""


def _ready(kitchen: Any) -> Any:
    world = kitchen.server.world
    page = kitchen.pair_at(WORLD.ist_instant(world.cook_day, 10, 0))
    HARNESS.wait_rendered(page, world.cook_day.isoformat(), "lunch")
    HARNESS.wait_for(
        page,
        "() => document.querySelector('#today')?.dataset.cache === 'ready'",
        None,
        "the first media sync never finished",
    )
    return page


def _week_media(page: Any) -> set[str]:
    urls: list[str] = page.evaluate(
        """async () => {
            const week = await (await fetch('/kitchen/week.json')).json();
            const out = [];
            for (const day of week.days) for (const slot of ['lunch', 'dinner'])
                for (const d of day[slot]) for (const u of [d.photo, d.audio]) if (u) out.push(u);
            return out;
        }"""
    )
    return set(urls)


def test_sync_stores_this_weeks_media_and_the_page_but_not_the_week(kitchen: Any) -> None:
    page = _ready(kitchen)
    media = _week_media(page)
    assert media, "the synthetic week has media"
    cached = set(page.evaluate(CACHED))
    assert cached == media | {"/kitchen"}, cached
    assert page.evaluate("() => caches.keys()") == ["ladle-kitchen-v1"]


def test_sync_drops_media_outside_the_week_and_refuses_other_paths(kitchen: Any) -> None:
    page = _ready(kitchen)
    page.evaluate(
        """async () => {
            const cache = await caches.open('ladle-kitchen-v1');
            await cache.put('/kitchen/photo/987654', new Response('old'));
        }"""
    )
    media = sorted(_week_media(page))
    page.evaluate(
        SYNC,
        media
        + [
            "/kitchen/week.json",
            "/events",
            "/kitchen/photo/1?x=1",
            "/kitchen/photo/../week.json",
            "http://127.0.0.1:1/kitchen/photo/1",
        ],
    )
    assert set(page.evaluate(CACHED)) == set(media) | {"/kitchen"}


def test_slow_page_falls_back_to_the_stored_copy_after_4_seconds(kitchen: Any) -> None:
    world = kitchen.server.world
    page = _ready(kitchen)
    page.close()
    held: list[Any] = []

    def stall(route: Any) -> None:
        held.append(route)  # never answered until the end: the server "hangs"

    kitchen.context.route("**/kitchen", stall)
    try:
        page = kitchen.context.new_page()
        page.clock.install(time=WORLD.ist_instant(world.cook_day, 15, 30))
        page.goto(kitchen.server.base + "/kitchen", wait_until="commit", timeout=15_000)
        HARNESS.wait_rendered(page, world.cook_day.isoformat(), "dinner")
        assert held, "the page request never reached the network (stalled route unused)"
    finally:
        for route in held:
            route.abort()
        kitchen.context.unroute("**/kitchen", stall)


def test_media_removed_on_the_server_leaves_the_cache_on_refresh(kitchen: Any) -> None:
    page = _ready(kitchen)
    media = sorted(_week_media(page))
    photo = next(u for u in media if "/photo/" in u)
    gone = kitchen.server.media / "photos"
    # Remove every photo file: the background refresh answers 404 and the stored copy goes.
    removed = []
    for path in gone.rglob("*"):
        if path.is_file():
            removed.append((path, path.read_bytes()))
            path.unlink()
    try:
        assert page.evaluate(STORED, photo), "the photo was not stored before the refresh"
        page.evaluate("(u) => fetch(u).then((r) => r.status)", photo)  # stored copy, refresh
        for _ in range(50):  # wait_for_function can't await a promise: poll through the page
            if not page.evaluate(STORED, photo):
                break
            page.wait_for_timeout(100)
        assert not page.evaluate(STORED, photo), "a photo the server lost stayed in the cache"
    finally:
        for path, data in removed:
            path.write_bytes(data)


def test_app_down_5xx_shows_the_stored_page(kitchen: Any) -> None:
    world = kitchen.server.world
    page = _ready(kitchen)
    page.close()

    def down(route: Any) -> None:
        route.fulfill(status=503, body="down")

    kitchen.context.route("**/kitchen", down)
    try:
        page = kitchen.context.new_page()
        page.clock.install(time=WORLD.ist_instant(world.cook_day, 15, 30))
        page.goto(kitchen.server.base + "/kitchen")
        HARNESS.wait_rendered(page, world.cook_day.isoformat(), "dinner")
    finally:
        kitchen.context.unroute("**/kitchen", down)

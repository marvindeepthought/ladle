"""K3 (specs/prd.md 12, E2E; issue K2, #28): on Sunday -> the no-cooking message shows.

Contract (tech-design 8.2): "Sunday shows "இன்று சமையல் இல்லை" whatever the plan holds";
`#message` holds it and `#dishes` is empty. The synthetic week plans both Sunday slots, so a
page that only shows the message when the slot is empty fails. Checked at 10:00 (lunch) and
16:00 (dinner) IST, with the device in IST and in a far time zone (where 10:00 IST Sunday is
still Saturday locally).
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from kitchen_e2e import WORLD, Kitchen, snapshot, wait_for, wait_rendered


@pytest.mark.parametrize("timezone_id", ["Asia/Kolkata", "America/Los_Angeles"])
@pytest.mark.parametrize(("hour", "slot"), [(10, "lunch"), (16, "dinner")], ids=["10:00", "16:00"])
def test_K3_sunday_shows_no_cooking_message(
    kitchen_factory: Callable[..., Kitchen], timezone_id: str, hour: int, slot: str
) -> None:
    kitchen = kitchen_factory(timezone_id)
    world = kitchen.server.world
    page = kitchen.pair_at(WORLD.ist_instant(world.sunday, hour, 0))
    wait_rendered(page, world.sunday.isoformat(), slot)
    # Let the first fetch land, so a page that would draw Sunday's planned dishes has them.
    page.wait_for_load_state("networkidle")
    page.clock.run_for(31_000)  # one 30 s re-render after the fetch
    wait_for(
        page,
        "(text) => document.querySelector('#message')?.textContent.trim() === text",
        WORLD.SUNDAY_MESSAGE,
        f"K3: the no-cooking message never showed on Sunday {hour:02d}:00 ({timezone_id})",
    )
    shown = snapshot(page)
    assert shown["message"] == WORLD.SUNDAY_MESSAGE
    assert not shown["message_hidden"], "K3: the Sunday message is hidden"
    assert shown["dishes"] == [], (
        f"K3: Sunday shows planned dishes {[d['id'] for d in shown['dishes']]}"
    )
    assert shown["all_imgs"] == [], "K3: Sunday shows an image"
    assert page.locator("button.play").count() == 0, "K3: Sunday shows a play button"
    for key in ("quillberry", "moonbean"):
        assert world.name_ta(key) not in page.inner_text("body"), (
            f"K3: Sunday shows the planned dish {key}"
        )

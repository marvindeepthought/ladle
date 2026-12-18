"""K2: a long Tamil dish name fits a phone-width screen (found in the dry-run sitting, 18 Dec).

The name shrinks until it fits the width; only at the floor (28 px) may it break inside the
word. Synthetic name, set in this module's own database.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from tests.e2e.conftest import HARNESS

WORLD = HARNESS.WORLD
LONG = "வெண்டைக்காய்" * 2 + " பொரியல்"  # one word wider than a phone at 64 px


def test_a_long_name_fits_a_phone_width(kitchen: Any) -> None:
    world = kitchen.server.world
    with sqlite3.connect(kitchen.server.db_path) as conn:
        conn.execute(
            "UPDATE dishes SET name_ta = ? WHERE id = ?", (LONG, world.dish_id("driftseed"))
        )
    page = kitchen.pair_at(WORLD.ist_instant(world.cook_day, 10, 0))
    page.set_viewport_size({"width": 390, "height": 844})
    HARNESS.wait_rendered(page, world.cook_day.isoformat(), "lunch")
    page.wait_for_selector(f".dish[data-dish-id='{world.dish_id('driftseed')}'] .dish-name")
    page.wait_for_timeout(100)
    sizes = page.evaluate(
        """() => [...document.querySelectorAll('.dish-name')].map((n) => ({
            fits: n.scrollWidth <= n.clientWidth + 1,
            right: n.getBoundingClientRect().right <= window.innerWidth,
            px: parseFloat(getComputedStyle(n).fontSize),
        }))"""
    )
    assert sizes and all(s["fits"] and s["right"] for s in sizes), sizes
    assert all(s["px"] >= 28 for s in sizes), sizes

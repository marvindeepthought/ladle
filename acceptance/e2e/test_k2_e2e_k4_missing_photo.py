"""K4 (specs/prd.md 12, E2E; issue K2, #28): a dish with a missing photo -> its Tamil name
shows in large text, no broken image.

Contract (tech-design 8.3): a missing photo (`photo` null in week.json, or the image fails to
load) means no `img` in the page, `data-photo="missing"` on the `.dish` and class `large` on
`.dish-name`; a missing audio clip means no play button and class `large` on `.dish-name`
(prd 4.1 error state). A file counts as missing when it is not there, its path is absolute,
leaves its folder, or has another extension.

The synthetic media day (acceptance/fixtures/k2/world.py) has, at lunch: a photo that was
never written, a `../` path out of the photo folder, and a `.jpg` whose bytes don't decode;
at dinner: a dish with its photo but no chosen clip, an absolute photo path, and a `.gif`
photo with a `.txt` clip.
"""

from __future__ import annotations

from typing import Any

import pytest
from kitchen_e2e import WORLD, Kitchen, snapshot, wait_for, wait_rendered

SLOTS = {
    "lunch": (10, ["emberleaf", "hollowroot", "glimmerpod"]),
    "dinner": (18, ["saltreed", "cinderleaf", "pebblenut"]),
}


@pytest.mark.parametrize("slot", ["lunch", "dinner"])
def test_K4_missing_photo_shows_large_tamil_name_and_no_broken_image(
    kitchen: Kitchen, slot: str
) -> None:
    world = kitchen.server.world
    hour, keys = SLOTS[slot]
    page = kitchen.pair_at(WORLD.ist_instant(world.media_day, hour, 0))
    wait_rendered(page, world.media_day.isoformat(), slot)
    wait_for(
        page,
        "(n) => document.querySelectorAll('#dishes .dish').length === n",
        len(keys),
        f"K4: the media day's {slot} dishes never showed",
    )
    page.wait_for_load_state("networkidle")  # every image has loaded or failed
    # A failed image is handled when it fails; allow one re-render after that.
    page.clock.run_for(31_000)
    wait_for(
        page,
        "() => [...document.querySelectorAll('img')]"
        ".every((i) => i.complete && i.naturalWidth > 0)",
        None,
        f"K4: a broken image stays in the page at {slot}",
    )
    shown = snapshot(page)
    by_id: dict[int, dict[str, Any]] = {d["id"]: d for d in shown["dishes"]}
    assert [d["id"] for d in shown["dishes"]] == [world.dish_id(k) for k in keys], (
        f"K4: the {slot} dishes are not in plan order"
    )
    for key in keys:
        dish = world.dishes[key]
        got = by_id[world.dish_id(key)]
        assert got["name"] == dish.name_ta, (
            f"K4: {key} shows {got['name']!r}, expected its Tamil name"
        )
        photo_shows = dish.photo_ok and dish.photo_decodes
        if photo_shows:
            assert got["img"] is not None and got["img"]["width"] > 0, (
                f"K4: {key} has its photo but it is not shown"
            )
            assert got["photo_attr"] != "missing"
        else:
            assert got["img"] is None, f"K4: {key} has a missing photo but an img in the page"
            assert got["photo_attr"] == "missing", (
                f"K4: {key} has a missing photo but data-photo is {got['photo_attr']!r}"
            )
        if dish.audio_ok:
            assert got["play"] == world.dish_id(key), f"K4: {key} has its clip but no play button"
        else:
            assert got["play"] is None, f"K4: {key} has no clip but shows a play button"
        should_be_large = not photo_shows or not dish.audio_ok
        assert got["name_large"] == should_be_large, (
            f"K4: {key} name large is {got['name_large']}, expected {should_be_large} "
            f"(photo shows: {photo_shows}, clip: {dish.audio_ok})"
        )
    assert all(i["width"] > 0 for i in shown["all_imgs"]), "K4: a broken image is in the page"

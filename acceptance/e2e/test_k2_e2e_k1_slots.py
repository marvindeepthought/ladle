"""K1 (specs/prd.md 12, E2E; issue K2, #28): load /kitchen at 10:00 on a cook day with a plan
-> today's lunch dishes, Tamil names and play buttons show; at 14:59 -> still lunch; at 15:00
-> dinner.

Contract (tech-design 8.3): the slot is picked on the device from its clock in IST (UTC +
05:30, whatever time zone the device is set to): before 15:00 lunch, from 15:00 dinner.
`#today[data-date][data-slot]`, `#slot-label` "காலை" / "மாலை", `#date-label`; `#message`
empty and hidden when dishes show; one `.dish[data-dish-id]` per dish in plan order with
`.dish-name[lang=ta]`, `img.dish-photo` and `button.play[data-dish-id]`; the page re-renders
every 30 seconds, so the 15:00 switch happens without a reload.

Each load is a fresh page with its device clock faked by Playwright; the device time zone is
both IST and one far from it (America/Los_Angeles, where 10:00 IST is still the day before),
so a page that reads the local date or hour instead of IST fails.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from kitchen_e2e import WORLD, Kitchen, snapshot, wait_for, wait_rendered

TIMEZONES = ["Asia/Kolkata", "America/Los_Angeles"]


def _expected(world: Any, slot: str) -> list[tuple[int, str]]:
    keys = ["quillberry", "driftseed"] if slot == "lunch" else ["moonbean"]
    return [(world.dish_id(k), world.name_ta(k)) for k in keys]


def _assert_slot(page: Any, world: Any, slot: str, when: str) -> None:
    date = world.cook_day.isoformat()
    wait_rendered(page, date, slot)
    expected = _expected(world, slot)
    wait_for(
        page,
        "(n) => document.querySelectorAll('#dishes .dish').length === n",
        len(expected),
        f"K1: {len(expected)} dishes never showed at {when}",
    )
    shown = snapshot(page)
    label = WORLD.LUNCH_LABEL if slot == "lunch" else WORLD.DINNER_LABEL
    assert shown["slot_label"] == label, (
        f"K1: at {when} #slot-label is {shown['slot_label']!r}, expected {label!r}"
    )
    assert shown["date_label"], f"K1: at {when} #date-label is empty"
    assert shown["message"] == "" and shown["message_hidden"], (
        f"K1: at {when} #message shows {shown['message']!r} next to the dishes"
    )
    got = [(d["id"], d["name"]) for d in shown["dishes"]]
    assert got == expected, f"K1: at {when} the dishes are {got}, expected {expected}"
    for dish in shown["dishes"]:
        assert dish["name_lang"] == "ta", f"K1: dish {dish['id']} name has no lang=ta"
        assert dish["play"] == dish["id"] and dish["play_visible"], (
            f"K1: at {when} dish {dish['id']} has no visible play button"
        )
        assert dish["img"] is not None and dish["img"]["cls"], (
            f"K1: at {when} dish {dish['id']} has no img.dish-photo"
        )
        assert not dish["name_large"] and dish["photo_attr"] != "missing", (
            f"K1: dish {dish['id']} has its photo and clip but is drawn as missing"
        )
    wait_for(
        page,
        "() => [...document.querySelectorAll('img.dish-photo')]"
        ".every((i) => i.complete && i.naturalWidth > 0)",
        None,
        f"K1: a dish photo did not load at {when}",
    )


@pytest.mark.parametrize("timezone_id", TIMEZONES)
@pytest.mark.parametrize(
    ("hour", "minute", "slot"),
    [(10, 0, "lunch"), (14, 59, "lunch"), (15, 0, "dinner")],
    ids=["10:00-lunch", "14:59-lunch", "15:00-dinner"],
)
def test_K1_kitchen_shows_the_slot_for_the_device_time(
    kitchen_factory: Callable[..., Kitchen], timezone_id: str, hour: int, minute: int, slot: str
) -> None:
    kitchen = kitchen_factory(timezone_id)
    world = kitchen.server.world
    page = kitchen.pair_at(WORLD.ist_instant(world.cook_day, hour, minute))
    _assert_slot(page, world, slot, f"{hour:02d}:{minute:02d} IST ({timezone_id}, pairing load)")
    page.close()
    # A fresh load of /kitchen on the already paired device shows the same.
    again = kitchen.page_at(WORLD.ist_instant(world.cook_day, hour, minute))
    _assert_slot(again, world, slot, f"{hour:02d}:{minute:02d} IST ({timezone_id}, reload)")


@pytest.mark.parametrize("timezone_id", TIMEZONES)
def test_K1_lunch_turns_to_dinner_at_15_00_without_a_reload(
    kitchen_factory: Callable[..., Kitchen], timezone_id: str
) -> None:
    kitchen = kitchen_factory(timezone_id)
    world = kitchen.server.world
    page = kitchen.pair_at(WORLD.ist_instant(world.cook_day, 14, 59, 20))
    _assert_slot(page, world, "lunch", f"14:59:20 IST ({timezone_id})")
    page.clock.run_for(75_000)  # past 15:00 and past one 30 s re-render
    _assert_slot(page, world, "dinner", f"15:00:35 IST after the clock ran ({timezone_id})")

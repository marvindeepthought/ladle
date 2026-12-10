"""K2 kitchen page (GitHub issue #28): the data behind K1 and K4, checked in-process.

Criteria (specs/prd.md 12; issue K2 lists K1, K3, K4, K8): the E2E checks are in
`acceptance/e2e/` (a real browser). This file checks the server half of the same contract,
tech-design 8.2, so the main CI run (`pytest -q --ignore=acceptance/e2e`) also fails until
K2 is built:

    K1  `GET /kitchen/week.json` gives today's dishes: 9 IST dates, yesterday to 7 days
        ahead, oldest first; each slot its meals by position without skipped rows; each dish
        {dish_id, name_ta, photo, audio}; `version` the highest plan version in the window;
        `Cache-Control: no-store`; photo and audio served by kitchen routes.
    K4  a missing photo (or clip) is `null` in week.json and 404 on its route: no file, an
        absolute path, a path or link leaving its folder, another extension. Media for a
        dish outside the window is 404, and the routes need the kitchen cookie.

Specs read: prd 4.1, 6, 12; tech-design 4 (dishes, audio_clips, plans, meals), 8, 8.2 (the
interface contract), 9 (kitchen auth, from K1).

Setup: temp `LADLE_DB_PATH`, `LADLE_MEDIA_DIR` and a runtime `KITCHEN_SECRET`; TestClient as
a context manager applies the migrations; rows and synthetic media come from
`acceptance/fixtures/k2/world.py`. The server clock is the real one, so expected dates are
computed around each request. No network.
"""

from __future__ import annotations

import datetime as dt
import importlib
import importlib.util
import secrets
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "k2"
BASE_URL = "https://testserver"


def _load_world() -> ModuleType:
    spec = importlib.util.spec_from_file_location("k2_world", FIXTURES / "world.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("k2_world", module)
    spec.loader.exec_module(module)
    return module


WORLD = _load_world()


def _fresh_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str) -> Any:
    monkeypatch.setenv("LADLE_DB_PATH", str(tmp_path / "ladle.db"))
    monkeypatch.setenv("KITCHEN_SECRET", secret)
    monkeypatch.setenv("LADLE_MEDIA_DIR", str(tmp_path / "media"))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    try:
        return importlib.import_module("app.main")
    except ImportError as exc:
        pytest.fail(f"K2: cannot import app.main: {exc!r}")


@pytest.fixture
def kitchen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, Any]]:
    """A paired TestClient on a seeded temp DB; yields (client, world)."""
    from fastapi.testclient import TestClient

    secret = secrets.token_hex(32)
    module = _fresh_app(tmp_path, monkeypatch, secret)
    module.app.dependency_overrides.clear()
    with TestClient(module.app, base_url=BASE_URL, follow_redirects=False):
        pass  # startup applies the migrations
    (tmp_path / "media").mkdir()
    world = WORLD.seed(tmp_path / "ladle.db", tmp_path / "media")
    with TestClient(module.app, base_url=BASE_URL, follow_redirects=False) as client:
        pair = client.get(f"/k/{secret}")
        assert pair.status_code == 303, f"K2 setup: pairing answered {pair.status_code}"
        yield client, world


def _window(today: dt.date) -> list[str]:
    return [(today + dt.timedelta(days=n)).isoformat() for n in range(-1, 8)]


def _week(client: Any) -> tuple[Any, dict[str, Any]]:
    before = dt.datetime.now(WORLD.IST).date()
    response = client.get("/kitchen/week.json")
    after = dt.datetime.now(WORLD.IST).date()
    assert response.status_code == 200, f"K1: week.json answered {response.status_code}"
    body = response.json()
    assert isinstance(body, dict) and set(body) == {"version", "days"}, (
        f"K1: week.json keys are {sorted(body) if isinstance(body, dict) else type(body)}"
    )
    dates = [day.get("date") for day in body["days"]]
    assert dates in (_window(before), _window(after)), (
        f"K1: week.json dates are {dates}, expected yesterday to 7 days ahead (IST)"
    )
    return response, {day["date"]: day for day in body["days"]} | {"_version": body["version"]}


def _slot(days: dict[str, Any], day: dt.date, slot: str) -> list[dict[str, Any]]:
    entry = days[day.isoformat()]
    assert set(entry) == {"date", "lunch", "dinner"}, f"K1: a day has keys {sorted(entry)}"
    dishes = entry[slot]
    assert isinstance(dishes, list)
    return dishes


def test_K1_week_json_lists_todays_dishes_in_plan_order(kitchen: Any) -> None:
    client, world = kitchen
    response, days = _week(client)
    assert "no-store" in response.headers.get("cache-control", ""), (
        "K1: week.json is not sent with Cache-Control: no-store"
    )
    lunch = _slot(days, world.cook_day, "lunch")
    assert [d["dish_id"] for d in lunch] == [
        world.dish_id("quillberry"),
        world.dish_id("driftseed"),
    ], "K1: cook day lunch is not main then side, by position"
    for dish, key in zip(lunch, ["quillberry", "driftseed"], strict=True):
        assert set(dish) == {"dish_id", "name_ta", "photo", "audio"}, (
            f"K1: a dish has keys {sorted(dish)}"
        )
        assert dish["name_ta"] == world.name_ta(key)
        assert dish["photo"] == f"/kitchen/photo/{world.dish_id(key)}"
        assert dish["audio"] == f"/kitchen/audio/{world.dish_id(key)}"
    dinner = _slot(days, world.cook_day, "dinner")
    assert [d["dish_id"] for d in dinner] == [world.dish_id("moonbean")], (
        "K1: a skipped meal row is listed in the cook day's dinner"
    )


def test_K1_week_json_empty_and_skipped_slots_are_empty_lists(kitchen: Any) -> None:
    client, world = kitchen
    _response, days = _week(client)
    assert _slot(days, world.empty_day, "lunch") == []
    assert _slot(days, world.empty_day, "dinner") == []
    assert _slot(days, world.half_day, "lunch") == [], "K1: an all-skipped slot is not []"
    assert [d["dish_id"] for d in _slot(days, world.half_day, "dinner")] == [
        world.dish_id("moonbean")
    ]


def test_K1_week_json_version_is_highest_plan_version_in_window(kitchen: Any) -> None:
    client, world = kitchen
    _response, days = _week(client)
    assert days["_version"] == world.window_version, (
        f"K1: version is {days['_version']!r}; the window's highest plan version is "
        f"{world.window_version} (plan 9 is only outside the window)"
    )
    far = world.far_day.isoformat()
    assert far not in days, "K1: a date 10 days ahead is in week.json"


def test_K1_week_json_version_is_zero_without_meals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    secret = secrets.token_hex(32)
    module = _fresh_app(tmp_path, monkeypatch, secret)
    module.app.dependency_overrides.clear()
    with TestClient(module.app, base_url=BASE_URL, follow_redirects=False) as client:
        client.get(f"/k/{secret}")
        _response, days = _week(client)
    assert days["_version"] == 0
    for date in _window(dt.datetime.now(WORLD.IST).date())[1:-1]:
        assert days[date]["lunch"] == [] and days[date]["dinner"] == []


@pytest.mark.parametrize("kind", ["photo", "audio"])
def test_K1_media_routes_serve_this_weeks_files(kitchen: Any, kind: str) -> None:
    client, world = kitchen
    stored = world.photo_bytes if kind == "photo" else world.audio_bytes
    for key in ("quillberry", "driftseed", "moonbean"):
        response = client.get(f"/kitchen/{kind}/{world.dish_id(key)}")
        assert response.status_code == 200, (
            f"K1: GET /kitchen/{kind}/<{key}> answered {response.status_code}"
        )
        assert response.content == stored[key], f"K1: /kitchen/{kind}/<{key}> is not its file"


# Which media must count as missing (tech-design 8.2): dish key -> (photo ok, audio ok).
MEDIA_CASES = {
    "emberleaf": (False, True),  # photo file not on disk
    "hollowroot": (False, False),  # ../ out of photos/ and audio/
    "glimmerpod": (True, True),  # the photo exists (the browser can't decode it: e2e)
    "saltreed": (True, False),  # its only clip is not chosen
    "cinderleaf": (False, True),  # absolute photo path
    "pebblenut": (False, False),  # .gif photo, .txt clip
    "linkvine": (False, False),  # symlinks that resolve outside the folders
}


def test_K4_missing_media_is_null_in_week_json(kitchen: Any) -> None:
    client, world = kitchen
    _response, days = _week(client)
    listed: dict[int, dict[str, Any]] = {}
    for day in (world.media_day, world.yesterday):
        for slot in ("lunch", "dinner"):
            for dish in _slot(days, day, slot):
                listed[dish["dish_id"]] = dish
    for key, (photo_ok, audio_ok) in MEDIA_CASES.items():
        dish = listed.get(world.dish_id(key))
        assert dish is not None, f"K4: {key} is not listed in week.json"
        expected_photo = f"/kitchen/photo/{world.dish_id(key)}" if photo_ok else None
        expected_audio = f"/kitchen/audio/{world.dish_id(key)}" if audio_ok else None
        assert dish["photo"] == expected_photo, (
            f"K4: {key} photo is {dish['photo']!r}, expected {expected_photo!r}"
        )
        assert dish["audio"] == expected_audio, (
            f"K4: {key} audio is {dish['audio']!r}, expected {expected_audio!r}"
        )


def test_K4_missing_media_routes_answer_404(kitchen: Any) -> None:
    client, world = kitchen
    for key, (photo_ok, audio_ok) in MEDIA_CASES.items():
        for kind, ok in (("photo", photo_ok), ("audio", audio_ok)):
            response = client.get(f"/kitchen/{kind}/{world.dish_id(key)}")
            if ok:
                assert response.status_code == 200, (
                    f"K4: /kitchen/{kind}/<{key}> answered {response.status_code}"
                )
            else:
                assert response.status_code == 404, (
                    f"K4: missing {kind} of {key} answered {response.status_code}, expected 404"
                )
                assert not response.content.startswith((b"\x89PNG", b"RIFF")), (
                    f"K4: the 404 for {kind} of {key} carries a media file"
                )


def test_K4_media_outside_window_or_unknown_is_404(kitchen: Any) -> None:
    client, world = kitchen
    far = world.dish_id("farshore")
    unknown = max(world.ids.values()) + 50
    for kind in ("photo", "audio"):
        assert client.get(f"/kitchen/{kind}/{world.dish_id('quillberry')}").status_code == 200, (
            f"K4: the in-window {kind} route does not answer 200"
        )
        for dish_id in (far, unknown):
            response = client.get(f"/kitchen/{kind}/{dish_id}")
            assert response.status_code == 404, (
                f"K4: /kitchen/{kind}/{dish_id} (not this week) answered {response.status_code}"
            )


def test_K4_media_routes_need_the_kitchen_cookie(kitchen: Any) -> None:
    client, world = kitchen
    client.cookies.clear()
    for kind in ("photo", "audio"):
        response = client.get(f"/kitchen/{kind}/{world.dish_id('quillberry')}")
        assert response.status_code == 401, (
            f"K4: unpaired /kitchen/{kind}/<id> answered {response.status_code}, expected 401"
        )

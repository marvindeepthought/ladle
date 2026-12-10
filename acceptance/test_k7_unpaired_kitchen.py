"""K1 kitchen pairing and auth (GitHub issue #22, specs/issues.md K1).

Criterion K7 (specs/prd.md 12, E2E): an unpaired browser on /kitchen gets the set-up
message, and no plan data in the response.

Specs read: prd 4.1 (first run: "Ask Kirushanth to set up this screen" and nothing else;
signed out: same as first run), 12; tech-design 4 (tables), 4.1 (seed import), 8 (API) and
9 (the bullet "Kitchen pairing and auth (K1)" is the interface contract).

Interface contract (tech-design 9, names only):

    Unpaired GET /kitchen            401, a small HTML page whose only text is "Ask
                                     Kirushanth to set up this screen"; no plan, dish or
                                     event data.
    Unpaired GET /kitchen/week.json  401, no plan data.
    Cookie                           `ladle_kitchen` = hex HMAC-SHA256 of
                                     b"ladle-kitchen-cookie-v1" keyed with KITCHEN_SECRET;
                                     a wrong one is treated like none (401), so a screen
                                     logged out by rotation sees the same page (prd 4.1).
    Startup                          LADLE_DB_PATH -> temp file; KITCHEN_SECRET set;
                                     TestClient(app) as a context manager runs migrations.

How K7 (listed as E2E) is covered before K2 adds Playwright: the browser is FastAPI's
TestClient in-process (base_url https://testserver, so a Secure cookie would be sent). The
database holds a synthetic plan for yesterday, today and tomorrow, with two dishes imported
by `scripts/import_catalog.py` from `acceptance/fixtures/k1/catalog.json` and rows written to
`plans` and `meals` with the columns tech-design 4 names; the unpaired answers must carry
none of it. A real-browser rendering check of the same page belongs with K2's Playwright
suite. Everything runs in-process or as a local subprocess on a temp DB; no network.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import html
import importlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "k1"
CATALOG = FIXTURES / "catalog.json"
IMPORT_SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"

DB_ENV = "LADLE_DB_PATH"
SECRET_ENV = "KITCHEN_SECRET"  # noqa: S105 (the variable name, not a secret)
COOKIE = "ladle_kitchen"
COOKIE_LABEL = b"ladle-kitchen-cookie-v1"
BASE_URL = "https://testserver"
SETUP_MESSAGE = "Ask Kirushanth to set up this screen"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def _cookie_for(secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), COOKIE_LABEL, hashlib.sha256).hexdigest()


def _fresh_app_module(db_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str) -> Any:
    monkeypatch.setenv(DB_ENV, str(db_path))
    monkeypatch.setenv(SECRET_ENV, secret)
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    try:
        return importlib.import_module("app.main")
    except ImportError as exc:
        pytest.fail(f"K7: cannot import app.main: {exc!r}")


def _client(module: Any) -> Any:
    from fastapi.testclient import TestClient

    module.app.dependency_overrides.clear()
    return TestClient(module.app, base_url=BASE_URL, follow_redirects=False)


def _import_catalog(db_path: Path) -> None:
    env = dict(os.environ)
    env[DB_ENV] = str(db_path)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(REPO_ROOT), env.get("PYTHONPATH", "")) if p)
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(IMPORT_SCRIPT), str(CATALOG)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, (
        f"K7 setup: seed import failed ({result.returncode}): {result.stdout[-300:]}"
        f"{result.stderr[-300:]}"
    )


def _seed_plan(db_path: Path) -> dict[str, Any]:
    """Import the synthetic dishes and plan them for yesterday, today and tomorrow."""
    _import_catalog(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        dishes = [
            dict(r) for r in conn.execute("SELECT id, name_en, name_ta, photo_path FROM dishes")
        ]
        assert len(dishes) == 2, f"K7 setup: expected 2 synthetic dishes, found {len(dishes)}"
        main = next(d for d in dishes if d["name_en"] == "Quillberry Kootu")
        side = next(d for d in dishes if d["name_en"] == "Driftseed Poriyal")
        plan_version = 7
        conn.execute(
            "INSERT INTO plans (version, created_at, job, inputs) VALUES (?, ?, ?, ?)",
            (plan_version, "2026-12-13T21:00:00+00:00", "week_plan", json.dumps({})),
        )
        today = dt.datetime.now(IST).date()
        for offset in (-1, 0, 1):
            day = (today + dt.timedelta(days=offset)).isoformat()
            for slot in ("lunch", "dinner"):
                for position, dish in ((0, main), (1, side)):
                    conn.execute(
                        "INSERT INTO meals (date, slot, position, dish_id, plan_version,"
                        " row_version, locked, status, reason) VALUES (?, ?, ?, ?, ?, 1, 0,"
                        " 'planned', ?)",
                        (day, slot, position, dish["id"], plan_version, "synthetic reason"),
                    )
        conn.commit()
    finally:
        conn.close()
    return {"dishes": dishes, "plan_version": plan_version}


def _forbidden_strings(seed: dict[str, Any]) -> list[str]:
    found: list[str] = ["dish_id", "name_ta", "plan_version", "synthetic reason"]
    for dish in seed["dishes"]:
        found += [dish["name_en"], dish["name_ta"]]
        if dish["photo_path"]:
            found.append(dish["photo_path"])
            found.append(Path(dish["photo_path"]).name)
    return found


def _assert_no_plan_data(text: str, seed: dict[str, Any], where: str) -> None:
    decoded = html.unescape(text)
    for needle in _forbidden_strings(seed):
        assert needle not in text and needle not in decoded, (
            f"K7: {where} carries plan data ({needle!r})"
        )


def _set_cookie_headers(response: Any) -> list[str]:
    return [v for k, v in response.headers.multi_items() if k.lower() == "set-cookie"]


def _visible_text(page: str) -> str:
    body = re.sub(r"(?is)<(script|style|title|head)\b.*?</\1\s*>", " ", page)
    body = re.sub(r"(?s)<!--.*?-->", " ", body)
    body = re.sub(r"(?s)<[^>]*>", " ", body)
    return " ".join(html.unescape(body).split())


@pytest.fixture
def secret() -> str:
    return secrets.token_hex(32)


@pytest.fixture
def seeded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str) -> Iterator[Any]:
    """A booted app on a temp DB holding a synthetic plan around today; yields (client, seed)."""
    db_path = tmp_path / "ladle.db"
    module = _fresh_app_module(db_path, monkeypatch, secret)
    with _client(module):
        pass  # startup applies the migrations
    seed = _seed_plan(db_path)
    with _client(module) as client:
        yield client, seed


def _assert_setup_page(response: Any, seed: dict[str, Any], who: str) -> None:
    assert response.status_code == 401, (
        f"K7: {who} GET /kitchen answered {response.status_code}, expected 401"
    )
    assert "text/html" in response.headers.get("content-type", ""), (
        f"K7: {who} GET /kitchen is not an HTML page"
    )
    assert _visible_text(response.text) == SETUP_MESSAGE, (
        f"K7: {who} GET /kitchen does not show only the set-up message; shows "
        f"{_visible_text(response.text)[:120]!r}"
    )
    _assert_no_plan_data(response.text, seed, f"{who} GET /kitchen")
    for header in _set_cookie_headers(response):
        if not header.startswith(f"{COOKIE}="):
            continue
        value = header.split(";", 1)[0].split("=", 1)[1].strip('"')
        assert value == "" or "max-age=0" in header.lower(), (
            f"K7: {who} GET /kitchen set a kitchen cookie"
        )


def test_K7_unpaired_kitchen_shows_only_setup_message(seeded: Any) -> None:
    client, seed = seeded
    _assert_setup_page(client.get("/kitchen"), seed, "an unpaired browser's")


def test_K7_unpaired_week_json_has_no_plan_data(seeded: Any) -> None:
    client, seed = seeded
    response = client.get("/kitchen/week.json")
    assert response.status_code == 401, (
        f"K7: unpaired GET /kitchen/week.json answered {response.status_code}, expected 401"
    )
    _assert_no_plan_data(response.text, seed, "unpaired GET /kitchen/week.json")
    assert '"days"' not in response.text and '"lunch"' not in response.text, (
        "K7: unpaired GET /kitchen/week.json carries the week shape"
    )


@pytest.mark.parametrize("kind", ["wrong", "old_secret", "empty", "raw_secret"])
def test_K7_signed_out_kitchen_sees_same_setup_message(seeded: Any, secret: str, kind: str) -> None:
    """prd 4.1 "signed out: same as first run": a wrong or rotated cookie is unpaired."""
    client, seed = seeded
    client.cookies.set(
        COOKIE,
        {
            "wrong": "0" * 64,
            "old_secret": _cookie_for(secrets.token_hex(32)),
            "empty": "",
            "raw_secret": secret,
        }[kind],
    )
    _assert_setup_page(client.get("/kitchen"), seed, f"a {kind}-cookie browser's")


def test_K7_unpaired_kitchen_stores_and_returns_no_events(seeded: Any, tmp_path: Path) -> None:
    """The unpaired page carries no event data, and an unpaired POST /events stores nothing."""
    client, seed = seeded
    event = {
        "event_id": str(uuid.uuid4()),
        "type": "heartbeat",
        "device_role": "kitchen",
        "app_version": "0.0.0-test",
        "device_ts": "2026-12-14T09:30:00+05:30",
        "payload": {"cache_age_s": 12, "online": True},
    }
    response = client.post("/events", json={"events": [event]})
    assert response.status_code == 401, (
        f"K7: unpaired POST /events answered {response.status_code}, expected 401"
    )
    page = client.get("/kitchen")
    assert event["event_id"] not in page.text
    _assert_setup_page(page, seed, "an unpaired browser's")
    conn = sqlite3.connect(tmp_path / "ladle.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0, (
            "K7: an unpaired browser stored an event"
        )
    finally:
        conn.close()


def test_K7_paired_kitchen_does_not_get_setup_message(seeded: Any, secret: str) -> None:
    """The set-up page is for unpaired screens only; the same DB, paired, gets 200."""
    client, _seed = seeded
    pair = client.get(f"/k/{secret}")
    assert pair.status_code == 303, f"K7: pairing answered {pair.status_code}, expected 303"
    response = client.get("/kitchen")
    assert response.status_code == 200, (
        f"K7: a paired browser's GET /kitchen answered {response.status_code}"
    )
    assert SETUP_MESSAGE not in response.text, "K7: a paired screen is still asked to set up"

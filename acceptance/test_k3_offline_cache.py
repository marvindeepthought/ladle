"""K3 offline cache (GitHub issue #40): the server half of criterion K2, checked in-process.

Criterion K2 (specs/prd.md 12, E2E): load /kitchen once, turn the network off, reload at the
next slot time -> the correct cached slot shows with the offline dot; audio plays.

The browser check is `acceptance/e2e/test_k3_e2e_k2_offline.py`. This file checks the server
side of the same contract (tech-design 8.3, "Offline cache (K3, issue #40)"; 8, route table;
9, roles), so the main CI run (`pytest -q --ignore=acceptance/e2e`) also fails until K3 is
built:

    GET /kitchen/sw.js   a kitchen route (ROUTE_ROLES `kitchen`, require_kitchen: unpaired 401);
                         paired: 200 JavaScript, `Cache-Control: no-cache`,
                         `Service-Worker-Allowed: /kitchen`, its own CSP `default-src 'self'`;
                         it names its one cache `ladle-kitchen-v1`.
    GET /kitchen         its CSP adds `worker-src 'self'` (so the page may register it).

Not checked here: "holds the app version, so a deploy changes its bytes". The spec does not
say where the app version comes from, so a test can't change it from outside; the E2E file
shows the worker installs and serves the page.

Setup: temp `LADLE_DB_PATH`, `LADLE_MEDIA_DIR` and a runtime `KITCHEN_SECRET`; rows and
synthetic media from `acceptance/fixtures/k2/world.py`. No network.
"""

from __future__ import annotations

import importlib
import importlib.util
import re
import secrets
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "k2"
BASE_URL = "https://testserver"
SW_PATH = "/kitchen/sw.js"
CACHE_NAME = "ladle-kitchen-v1"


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
        pytest.fail(f"K2 (K3): cannot import app.main: {exc!r}")


@pytest.fixture
def app_and_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Any, Any, str]]:
    from fastapi.testclient import TestClient

    secret = secrets.token_hex(32)
    module = _fresh_app(tmp_path, monkeypatch, secret)
    module.app.dependency_overrides.clear()
    with TestClient(module.app, base_url=BASE_URL, follow_redirects=False):
        pass  # startup applies the migrations
    (tmp_path / "media").mkdir()
    world = WORLD.seed(tmp_path / "ladle.db", tmp_path / "media")
    yield module, world, secret


@pytest.fixture
def paired(app_and_world: tuple[Any, Any, str]) -> Iterator[Any]:
    from fastapi.testclient import TestClient

    module, _world, secret = app_and_world
    with TestClient(module.app, base_url=BASE_URL, follow_redirects=False) as client:
        pair = client.get(f"/k/{secret}")
        assert pair.status_code == 303, f"K2 (K3) setup: pairing answered {pair.status_code}"
        yield client


@pytest.fixture
def unpaired(app_and_world: tuple[Any, Any, str]) -> Iterator[Any]:
    from fastapi.testclient import TestClient

    module, _world, _secret = app_and_world
    with TestClient(module.app, base_url=BASE_URL, follow_redirects=False) as client:
        yield client


def _csp(header: str | None) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for part in (header or "").split(";"):
        words = part.split()
        if words:
            directives[words[0].lower()] = words[1:]
    return directives


def _role_names(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value}
    return {getattr(v, "value", v) for v in value}


def test_K2_service_worker_route_is_a_kitchen_route(app_and_world: tuple[Any, Any, str]) -> None:
    module, _world, _secret = app_and_world
    roles = getattr(module, "ROUTE_ROLES", None)
    assert roles is not None, "K2 (K3): app.main has no ROUTE_ROLES (tech-design 9)"
    assert SW_PATH in roles, (
        f"K2 (K3): {SW_PATH} is not in ROUTE_ROLES; the offline cache needs its service "
        "worker served as a kitchen route (tech-design 8, 8.3)"
    )
    assert _role_names(roles[SW_PATH]) == {"kitchen"}, f"K2 (K3): {SW_PATH} is not `kitchen`"


def test_K2_service_worker_script_is_served_to_the_paired_kitchen(paired: Any) -> None:
    response = paired.get(SW_PATH)
    assert response.status_code == 200, (
        f"K2 (K3): paired GET {SW_PATH} answered {response.status_code}; no service worker "
        "means a reload with no network shows nothing (tech-design 8.3)"
    )
    ctype = response.headers.get("content-type", "").split(";")[0].strip().lower()
    assert ctype in {"text/javascript", "application/javascript"}, (
        f"K2 (K3): {SW_PATH} has content-type {ctype!r}; a browser registers only JavaScript"
    )
    cache_control = {
        p.strip().lower() for p in response.headers.get("cache-control", "").split(",")
    }
    assert "no-cache" in cache_control, (
        f"K2 (K3): {SW_PATH} Cache-Control is {response.headers.get('cache-control')!r}, "
        "expected no-cache (a deploy must reach the device)"
    )
    assert response.headers.get("service-worker-allowed") == "/kitchen", (
        f"K2 (K3): {SW_PATH} Service-Worker-Allowed is "
        f"{response.headers.get('service-worker-allowed')!r}, expected '/kitchen'"
    )
    csp = _csp(response.headers.get("content-security-policy"))
    assert csp.get("default-src") == ["'self'"], (
        f"K2 (K3): {SW_PATH} CSP default-src is {csp.get('default-src')!r}, expected 'self'"
    )
    assert CACHE_NAME in response.text, (
        f"K2 (K3): the service worker does not name its cache {CACHE_NAME!r} (tech-design 8.3)"
    )


def test_K2_kitchen_page_csp_allows_its_own_worker(paired: Any) -> None:
    response = paired.get("/kitchen")
    assert response.status_code == 200, f"K2 (K3): paired GET /kitchen {response.status_code}"
    csp = _csp(response.headers.get("content-security-policy"))
    assert "'self'" in csp.get("worker-src", []), (
        f"K2 (K3): the kitchen page CSP has worker-src {csp.get('worker-src')!r}; it must add "
        "worker-src 'self' so the page can register /kitchen/sw.js (tech-design 8.3)"
    )
    assert re.search(r"""serviceWorker\s*\.\s*register\s*\(""", response.text), (
        "K2 (K3): the kitchen page never registers a service worker"
    )


def test_K2_service_worker_needs_the_kitchen_cookie(unpaired: Any, app_and_world: Any) -> None:
    _module, world, _secret = app_and_world
    response = unpaired.get(SW_PATH)
    assert response.status_code == 401, (
        f"K2 (K3): unpaired GET {SW_PATH} answered {response.status_code}, expected 401 "
        "(a kitchen route, tech-design 9)"
    )
    for dish in world.dishes.values():
        assert dish.name_ta not in response.text and dish.name_en not in response.text, (
            f"K2 (K3): unpaired GET {SW_PATH} carries plan data"
        )

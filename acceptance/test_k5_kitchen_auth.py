"""K1 kitchen pairing and auth (GitHub issue #22, specs/issues.md K1).

Criterion K5 (specs/prd.md 12, Unit): the kitchen cookie can GET /kitchen and
/kitchen/week.json and POST /events; every other route returns 403.

Specs read: prd 4.1 (kitchen states), 8.1 (kitchen events), 12; tech-design 4 (route roles),
5 (`POST /events`), 8 (API) and 9 (auth; the bullet "Kitchen pairing and auth (K1)" is the
interface contract).

Interface contract (tech-design 9, names only):

    KITCHEN_SECRET  environment variable, at least 32 characters. Unset or shorter: no
                    kitchen can pair and every kitchen route refuses; the app still starts.
    GET /k/{secret} right secret -> 303 to /kitchen, Set-Cookie `ladle_kitchen` = hex
                    HMAC-SHA256 of b"ladle-kitchen-cookie-v1" keyed with the secret;
                    HttpOnly, Secure, SameSite=Lax, Path=/, Max-Age 400 days. Wrong secret
                    -> 404, no cookie. Both carry Cache-Control: no-store and
                    Referrer-Policy: no-referrer.
    ROUTE_ROLES     in app.main, path -> roles: `public` (/healthz), `pairing`
                    (/k/{secret}), `kitchen` (/kitchen, /kitchen/week.json, /events).
                    Read at request time by an app-wide check.
    Default deny    undeclared route -> 403; valid kitchen cookie on a route whose roles are
                    not public, pairing or kitchen -> 403; unknown path -> 404.
    Kitchen routes  depend on app.main.require_kitchen: no cookie or a wrong one -> 401.
                    Paired GET /kitchen -> 200 (placeholder until K2); GET
                    /kitchen/week.json -> 200 JSON {version, days} (tech-design 8).
    Startup         LADLE_DB_PATH -> temp file; TestClient(app) as a context manager runs
                    the migrations.

"Every other route" is checked three ways: every route the app has, other than the public,
pairing and kitchen ones, is called with the cookie; a probe route the test adds with no
declaration; and a probe route declared only for `capture` (C1's role, not built yet).
Mounts (static files) are not routes in this sense and are left to K2.

The secret is made at runtime with `secrets.token_hex(32)`; nothing secret is committed.
Secure cookies are only sent back over https, so the client uses base_url https://testserver.
Everything runs in-process on a temp DB; no network.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import secrets
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

DB_ENV = "LADLE_DB_PATH"
SECRET_ENV = "KITCHEN_SECRET"  # noqa: S105 (the variable name, not a secret)
COOKIE = "ladle_kitchen"
COOKIE_LABEL = b"ladle-kitchen-cookie-v1"
BASE_URL = "https://testserver"
MAX_AGE_400_DAYS = 400 * 24 * 60 * 60

ALLOWED_ROLES = {"public", "pairing", "kitchen"}
KITCHEN_ROUTES = (("GET", "/kitchen"), ("GET", "/kitchen/week.json"), ("POST", "/events"))


def _cookie_for(secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), COOKIE_LABEL, hashlib.sha256).hexdigest()


def _heartbeat() -> dict[str, Any]:
    return {
        "event_id": str(uuid.uuid4()),
        "type": "heartbeat",
        "device_role": "kitchen",
        "app_version": "0.0.0-test",
        "device_ts": "2026-12-14T09:30:00+05:30",
        "device_id": "kitchen-test-1",
        "payload": {"cache_age_s": 12, "online": True},
    }


def _fresh_app_module(db_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str | None) -> Any:
    monkeypatch.setenv(DB_ENV, str(db_path))
    if secret is None:
        monkeypatch.delenv(SECRET_ENV, raising=False)
    else:
        monkeypatch.setenv(SECRET_ENV, secret)
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    try:
        return importlib.import_module("app.main")
    except ImportError as exc:
        pytest.fail(f"K5: cannot import app.main: {exc!r}")


def _client(module: Any) -> Any:
    from fastapi.testclient import TestClient

    module.app.dependency_overrides.clear()
    return TestClient(module.app, base_url=BASE_URL, follow_redirects=False)


def _request(client: Any, method: str, path: str) -> Any:
    if method == "POST" and path == "/events":
        return client.post(path, json={"events": [_heartbeat()]})
    return client.request(method, path)


def _route_roles(module: Any) -> Any:
    roles = getattr(module, "ROUTE_ROLES", None)
    assert roles is not None, "K5: app.main has no ROUTE_ROLES (tech-design 9)"
    return roles


def _roles_value(module: Any, names: list[str]) -> Any:
    """A ROUTE_ROLES value of the same kind the app uses for /healthz."""
    sample = _route_roles(module).get("/healthz")
    assert sample is not None, "K5: ROUTE_ROLES has no entry for /healthz (tech-design 9)"
    if isinstance(sample, str):
        return names[0]
    return type(sample)(names)


def _role_names(value: Any) -> set[str]:
    return {value} if isinstance(value, str) else set(value)


def _set_cookie_headers(response: Any) -> list[str]:
    return [v for k, v in response.headers.multi_items() if k.lower() == "set-cookie"]


@pytest.fixture
def secret() -> str:
    return secrets.token_hex(32)


@pytest.fixture
def module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str) -> Any:
    return _fresh_app_module(tmp_path / "ladle.db", monkeypatch, secret)


@pytest.fixture
def paired(module: Any, secret: str) -> Iterator[Any]:
    """A client that paired through GET /k/{secret} and holds the kitchen cookie."""
    with _client(module) as client:
        response = client.get(f"/k/{secret}")
        assert response.status_code == 303, (
            f"K5: pairing with the right secret answered {response.status_code}, expected 303"
        )
        assert client.cookies.get(COOKIE), f"K5: pairing set no `{COOKIE}` cookie"
        yield client


@pytest.fixture
def unpaired(module: Any) -> Iterator[Any]:
    with _client(module) as client:
        yield client


# --- pairing: GET /k/{secret} -----------------------------------------------------------


def test_K5_pairing_sets_kitchen_cookie(module: Any, secret: str) -> None:
    with _client(module) as client:
        response = client.get(f"/k/{secret}")
    assert response.status_code == 303, f"K5: pairing answered {response.status_code}, not 303"
    assert response.headers.get("location", "").endswith("/kitchen"), (
        f"K5: pairing redirects to {response.headers.get('location')!r}, not /kitchen"
    )
    cookies = [c for c in _set_cookie_headers(response) if c.startswith(f"{COOKIE}=")]
    assert len(cookies) == 1, f"K5: expected one `{COOKIE}` Set-Cookie, got {len(cookies)}"
    header = cookies[0]
    value = header.split(";", 1)[0].split("=", 1)[1].strip('"')
    assert value == _cookie_for(secret), (
        "K5: cookie value is not hex HMAC-SHA256 of the label keyed with KITCHEN_SECRET"
    )
    assert secret not in header, "K5: the cookie carries the secret itself"
    attrs = {a.strip().lower() for a in header.split(";")[1:]}
    assert "httponly" in attrs, "K5: kitchen cookie is not HttpOnly"
    assert "secure" in attrs, "K5: kitchen cookie is not Secure"
    assert "samesite=lax" in attrs, "K5: kitchen cookie is not SameSite=Lax"
    assert "path=/" in attrs, "K5: kitchen cookie Path is not /"
    assert f"max-age={MAX_AGE_400_DAYS}" in attrs, "K5: kitchen cookie Max-Age is not 400 days"
    assert "no-store" in response.headers.get("cache-control", "").lower(), (
        "K5: pairing answer lacks Cache-Control: no-store (the secret is in the URL)"
    )
    assert response.headers.get("referrer-policy", "").lower() == "no-referrer", (
        "K5: pairing answer lacks Referrer-Policy: no-referrer"
    )


@pytest.mark.parametrize("kind", ["wrong", "prefix", "cookie_value"])
def test_K5_wrong_secret_gets_404_and_no_cookie(module: Any, secret: str, kind: str) -> None:
    attempt = {
        "wrong": secrets.token_hex(32),
        "prefix": secret[:-1],
        "cookie_value": _cookie_for(secret),
    }[kind]
    with _client(module) as client:
        response = client.get(f"/k/{attempt}")
        assert response.status_code == 404, (
            f"K5: pairing with a {kind} secret answered {response.status_code}, expected 404"
        )
        assert not any(c.startswith(f"{COOKIE}=") for c in _set_cookie_headers(response)), (
            f"K5: pairing with a {kind} secret set the kitchen cookie"
        )
        assert "no-store" in response.headers.get("cache-control", "").lower(), (
            "K5: wrong-secret answer lacks Cache-Control: no-store"
        )
        assert response.headers.get("referrer-policy", "").lower() == "no-referrer", (
            "K5: wrong-secret answer lacks Referrer-Policy: no-referrer"
        )
        assert client.get("/kitchen").status_code == 401, (
            "K5: a failed pairing still let the browser into /kitchen"
        )


# --- the kitchen cookie can use the kitchen routes ---------------------------------------


def test_K5_kitchen_cookie_can_get_kitchen(paired: Any) -> None:
    response = paired.get("/kitchen")
    assert response.status_code == 200, f"K5: paired GET /kitchen answered {response.status_code}"
    assert "text/html" in response.headers.get("content-type", ""), (
        "K5: paired GET /kitchen is not HTML (tech-design 8)"
    )


def test_K5_kitchen_cookie_can_get_week_json(paired: Any) -> None:
    response = paired.get("/kitchen/week.json")
    assert response.status_code == 200, (
        f"K5: paired GET /kitchen/week.json answered {response.status_code}"
    )
    body = response.json()
    assert isinstance(body, dict), "K5: week.json is not a JSON object"
    assert "version" in body, "K5: week.json has no `version` (tech-design 8)"
    assert isinstance(body.get("days"), list), "K5: week.json `days` is not a list"


def test_K5_kitchen_cookie_can_post_events(paired: Any) -> None:
    response = paired.post("/events", json={"events": [_heartbeat()]})
    assert response.status_code == 200, (
        f"K5: paired POST /events answered {response.status_code}: {response.text[:200]}"
    )
    assert response.json() == {"stored": 1, "duplicates": 0}


def test_K5_pairing_redirect_lands_on_kitchen(module: Any, secret: str) -> None:
    """Following the 303 as a browser does: the new cookie opens /kitchen."""
    from fastapi.testclient import TestClient

    module.app.dependency_overrides.clear()
    with TestClient(module.app, base_url=BASE_URL, follow_redirects=True) as client:
        response = client.get(f"/k/{secret}")
    assert response.status_code == 200, (
        f"K5: /k/{{secret}} followed to /kitchen answered {response.status_code}"
    )
    assert response.url.path == "/kitchen", f"K5: landed on {response.url.path}, not /kitchen"


@pytest.mark.parametrize(("method", "path"), KITCHEN_ROUTES)
def test_K5_kitchen_routes_refuse_without_cookie(unpaired: Any, method: str, path: str) -> None:
    response = _request(unpaired, method, path)
    assert response.status_code == 401, (
        f"K5: {method} {path} with no cookie answered {response.status_code}, expected 401"
    )


@pytest.mark.parametrize(("method", "path"), KITCHEN_ROUTES)
def test_K5_kitchen_routes_refuse_wrong_cookie(
    unpaired: Any, method: str, path: str, secret: str
) -> None:
    for bad in ("0" * 64, _cookie_for(secrets.token_hex(32)), secret, ""):
        unpaired.cookies.set(COOKIE, bad)
        response = _request(unpaired, method, path)
        assert response.status_code == 401, (
            f"K5: {method} {path} with a wrong cookie answered {response.status_code}, expected 401"
        )


@pytest.mark.parametrize(("method", "path"), KITCHEN_ROUTES)
def test_K5_hmac_cookie_is_accepted_without_pairing_call(
    unpaired: Any, secret: str, method: str, path: str
) -> None:
    """The cookie is derived from the secret, so a screen paired earlier still works."""
    unpaired.cookies.set(COOKIE, _cookie_for(secret))
    response = _request(unpaired, method, path)
    assert response.status_code == 200, (
        f"K5: {method} {path} with the derived cookie answered {response.status_code}"
    )


def test_K5_rotating_secret_logs_kitchen_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    db_path = tmp_path / "ladle.db"
    old_cookie = _cookie_for(secret)
    first = _fresh_app_module(db_path, monkeypatch, secret)
    with _client(first) as client:
        client.cookies.set(COOKIE, old_cookie)
        assert client.get("/kitchen").status_code == 200, "K5: cookie refused before rotation"

    rotated = _fresh_app_module(db_path, monkeypatch, secrets.token_hex(32))
    with _client(rotated) as client:
        client.cookies.set(COOKIE, old_cookie)
        for method, path in KITCHEN_ROUTES:
            response = _request(client, method, path)
            assert response.status_code == 401, (
                f"K5: after rotating KITCHEN_SECRET, {method} {path} with the old cookie "
                f"answered {response.status_code}, expected 401"
            )
        assert client.get(f"/k/{secret}").status_code == 404, "K5: the old secret still pairs"


@pytest.mark.parametrize("kind", ["unset", "empty", "short"])
def test_K5_unset_or_short_secret_pairs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    bad_secret = {
        "unset": None,
        "empty": "",
        "short": secrets.token_hex(16)[:31],  # 31 characters, one short of the minimum
    }[kind]
    module = _fresh_app_module(tmp_path / "ladle.db", monkeypatch, bad_secret)
    with _client(module) as client:
        health = client.get("/healthz")
        assert health.status_code in (200, 503), (
            f"K5: with KITCHEN_SECRET {kind}, the app did not serve /healthz ({health.status_code})"
        )
        attempts = ["None", "x" * 40, *([bad_secret] if bad_secret else [])]
        for attempt in attempts:
            response = client.get(f"/k/{attempt}")
            assert response.status_code not in (200, 303), (
                f"K5: pairing succeeded with KITCHEN_SECRET {kind} ({response.status_code})"
            )
            assert not any(c.startswith(f"{COOKIE}=") for c in _set_cookie_headers(response)), (
                f"K5: KITCHEN_SECRET {kind} still set the kitchen cookie"
            )
        for cookie in {_cookie_for(bad_secret or ""), _cookie_for("None")}:
            client.cookies.set(COOKIE, cookie)
            for method, path in KITCHEN_ROUTES:
                response = _request(client, method, path)
                assert response.status_code in (401, 403), (
                    f"K5: with KITCHEN_SECRET {kind}, {method} {path} answered "
                    f"{response.status_code}, expected a refusal"
                )


# --- every other route returns 403 ------------------------------------------------------


def test_K5_route_roles_declare_kitchen_routes(module: Any) -> None:
    roles = _route_roles(module)
    assert _role_names(roles.get("/healthz", ())) == {"public"}, "K5: /healthz is not `public`"
    assert _role_names(roles.get("/k/{secret}", ())) == {"pairing"}, (
        "K5: /k/{secret} is not `pairing`"
    )
    for path in ("/kitchen", "/kitchen/week.json", "/events"):
        assert _role_names(roles.get(path, ())) == {"kitchen"}, f"K5: {path} is not `kitchen`"


def _other_routes(module: Any) -> list[tuple[str, str]]:
    roles = _route_roles(module)
    found: list[tuple[str, str]] = []
    for route in module.app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if not path or not methods:
            continue  # mounts and websocket routes
        declared = _role_names(roles[path]) if path in roles else set()
        if declared and declared <= ALLOWED_ROLES:
            continue
        concrete = path.replace("{", "").replace("}", "").replace(":path", "")
        for method in sorted(set(methods) - {"HEAD", "OPTIONS"}):
            found.append((method, concrete))
    return found


def test_K5_kitchen_cookie_gets_403_on_every_other_app_route(paired: Any, module: Any) -> None:
    """Every route the app has besides public, pairing and kitchen ones (docs included)."""
    for method, path in _other_routes(module):
        response = paired.request(method, path)
        assert response.status_code == 403, (
            f"K5: kitchen cookie on {method} {path} answered {response.status_code}, expected 403"
        )


def test_K5_kitchen_cookie_gets_403_on_undeclared_route(paired: Any, module: Any) -> None:
    probe = "/acceptance-k5-undeclared"
    assert probe not in _route_roles(module)

    @module.app.get(probe)
    def _undeclared() -> dict[str, str]:
        return {"leak": "undeclared route ran"}

    response = paired.get(probe)
    assert response.status_code == 403, (
        f"K5: kitchen cookie on an undeclared route answered {response.status_code}, expected 403"
    )
    assert "undeclared route ran" not in response.text


def test_K5_undeclared_route_is_403_without_cookie_too(unpaired: Any, module: Any) -> None:
    probe = "/acceptance-k5-undeclared-anon"

    @module.app.post(probe)
    def _undeclared() -> dict[str, str]:
        return {"leak": "undeclared route ran"}

    response = unpaired.post(probe)
    assert response.status_code == 403, (
        f"K5: an undeclared route with no cookie answered {response.status_code}, expected 403"
    )


def test_K5_kitchen_cookie_gets_403_on_capture_route(
    paired: Any, module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A route declared for another role (C1's `capture`) refuses the kitchen cookie."""
    probe = "/acceptance-k5/capture"
    roles = _route_roles(module)
    try:
        monkeypatch.setitem(roles, probe, _roles_value(module, ["capture"]))
    except TypeError as exc:
        pytest.fail(f"K5: ROUTE_ROLES cannot take a declaration at runtime: {exc!r}")

    @module.app.post(probe)
    def _capture() -> dict[str, str]:
        return {"leak": "capture route ran"}

    response = paired.post(probe, json={"account_label": "a"})
    assert response.status_code == 403, (
        f"K5: kitchen cookie on a capture route answered {response.status_code}, expected 403"
    )
    assert "capture route ran" not in response.text


def test_K5_kitchen_cookie_keeps_public_and_unknown_paths(paired: Any) -> None:
    health = paired.get("/healthz")
    assert health.status_code in (200, 503), (
        f"K5: /healthz (public) with the kitchen cookie answered {health.status_code}"
    )
    missing = paired.get("/acceptance-k5-no-such-path")
    assert missing.status_code == 404, (
        f"K5: an unknown path answered {missing.status_code}; unknown paths stay 404"
    )

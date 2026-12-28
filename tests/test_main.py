"""Unit tests for app/main.py (F1): startup and the routes FastAPI would add on its own."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import ROUTE_ROLES, app, require_kitchen


def test_startup_without_db_path_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(db.DB_ENV, raising=False)
    with pytest.raises(RuntimeError, match=db.DB_ENV), TestClient(app):
        pass


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
def test_generated_docs_are_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    monkeypatch.setenv(db.DB_ENV, str(tmp_path / "ladle.db"))
    with TestClient(app) as client:
        assert client.get(path).status_code == 404


def test_healthz_body_is_plain_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(db.DB_ENV, str(tmp_path / "ladle.db"))
    with TestClient(app) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.text == "ok"
    assert response.headers["content-type"].startswith("text/plain")


def test_every_route_declares_roles() -> None:
    """Default deny (tech-design 9): a route not in ROUTE_ROLES fails."""
    paths = {str(getattr(route, "path", "")) for route in app.routes}
    assert paths, "the app has no routes"
    assert paths <= set(ROUTE_ROLES), f"routes without a role: {sorted(paths - set(ROUTE_ROLES))}"
    assert all(ROUTE_ROLES[p] for p in paths), "a route declares an empty role set"
    public = {p for p in paths if "public" in ROUTE_ROLES[p]}
    assert public == {"/healthz", "/alive"}, f"only these may be public, found {sorted(public)}"


def test_no_mounts() -> None:
    """K1: app-wide dependencies (enforce_route_roles) don't run on mounted sub-apps, so a
    mount would skip default deny. K2 serves its CSS and script inline and its media through
    kitchen routes, so no mount is needed; a later one must be covered first."""
    from starlette.routing import Mount

    mounts = [str(getattr(r, "path", "")) for r in app.routes if isinstance(r, Mount)]
    assert not mounts, f"mounts bypass the role check: {mounts}"


def _dependency_calls(route: object) -> set[object]:
    dependant = getattr(route, "dependant", None)
    found: set[object] = set()
    stack = list(getattr(dependant, "dependencies", []))
    while stack:
        dep = stack.pop()
        found.add(dep.call)
        stack.extend(dep.dependencies)
    return found


def test_route_roles_match_auth_dependencies() -> None:
    """K1 (tech-design 9): a kitchen route depends on require_kitchen, and only kitchen
    routes do; only /k/{secret} is `pairing`; no role outside the known set."""
    known = {"public", "pairing", "kitchen"}
    for route in app.routes:
        path = str(getattr(route, "path", ""))
        roles = ROUTE_ROLES[path]
        assert roles <= known, f"{path}: unknown role in {sorted(roles)}"
        has_kitchen_dep = require_kitchen in _dependency_calls(route)
        assert has_kitchen_dep == ("kitchen" in roles), (
            f"{path}: roles {sorted(roles)} but require_kitchen dependency is {has_kitchen_dep}"
        )
    pairing = {p for p, r in ROUTE_ROLES.items() if "pairing" in r}
    assert pairing == {"/k/{secret}"}


def test_access_log_redacts_pairing_secret() -> None:
    """K1: the secret in /k/{secret} never reaches the access log."""
    import logging

    from app.main import RedactPairingPath

    secret = "ab" * 32
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1", "GET", f"/k/{secret}", "1.1", 303),
        None,
    )
    assert RedactPairingPath().filter(record)
    assert secret not in record.getMessage()
    assert "/k/[redacted]" in record.getMessage()
    assert any(
        isinstance(f, RedactPairingPath) for f in logging.getLogger("uvicorn.access").filters
    )


def test_healthz_never_creates_a_missing_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deleted database stays deleted, so a restore at the next start still runs (11.3)."""
    db_path = tmp_path / "ladle.db"
    monkeypatch.setenv(db.DB_ENV, str(db_path))
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        for suffix in ("", "-wal", "-shm"):
            Path(f"{db_path}{suffix}").unlink(missing_ok=True)
        response = client.get("/healthz")
        assert (response.status_code, response.text) == (503, "unavailable")
    assert not db_path.exists()

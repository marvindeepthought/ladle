"""Unit tests for app/main.py (F1): startup and the routes FastAPI would add on its own."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import ROUTE_ROLES, app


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
    """Default deny (tech-design 9): a route not in ROUTE_ROLES fails. K1 replaces this."""
    paths = {str(getattr(route, "path", "")) for route in app.routes}
    assert paths, "the app has no routes"
    assert paths <= set(ROUTE_ROLES), f"routes without a role: {sorted(paths - set(ROUTE_ROLES))}"
    assert all(ROUTE_ROLES[p] for p in paths), "a route declares an empty role set"
    public = {p for p in paths if "public" in ROUTE_ROLES[p]}
    assert public == {"/healthz"}, f"only /healthz may be public, found {sorted(public)}"

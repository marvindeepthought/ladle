"""Ladle web app (issue F1, tech-design 1, 2 and 8).

Startup reads LADLE_DB_PATH and applies pending migrations before the app serves anything,
so a fresh volume works. Later issues add the scheduler, the bot poller and the routes.

FastAPI's /docs, /redoc and /openapi.json are switched off: every route is declared on
purpose (tech-design 9, default deny), and the app is on a public host.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse

from app import db


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    path = db.db_path_from_env()
    db.migrate(path)
    app.state.db_path = path
    yield


# Roles per route (tech-design 9, default deny). TODO(K1): K1 builds the real mechanism, which
# checks the role on each request and fails a test for any route without one; until then this
# table is the declaration and tests/test_main.py fails if a route is missing from it.
# "public" means no auth on purpose: only /healthz, which returns no data (tech-design 8).
ROUTE_ROLES: dict[str, frozenset[str]] = {
    "/healthz": frozenset({"public"}),
}

app = FastAPI(
    title="Ladle",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/healthz", response_class=PlainTextResponse)
def healthz() -> str:
    """Liveness for Fly and the uptime checker; no auth, no data in the body (tech-design 8)."""
    return "ok"

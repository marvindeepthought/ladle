"""Ladle web app (issue F1, tech-design 1, 2 and 8).

Startup reads LADLE_DB_PATH and applies pending migrations before the app serves anything,
so a fresh volume works. With TELEGRAM_BOT_TOKEN and BOT_USERS set it also starts the bot
poller (B1). Later issues add the scheduler and the routes.

FastAPI's /docs, /redoc and /openapi.json are switched off: every route is declared on
purpose (tech-design 9, default deny), and the app is on a public host.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse

from app import db, events
from app.bot import poller as bot_poller
from app.bot import telegram as bot_telegram


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    path = db.db_path_from_env()
    db.migrate(path)
    app.state.db_path = path
    # The bot poller runs only when both secrets are set (B1, tech-design 8.1): CI, local runs
    # and the app before go-live start none, so nothing reaches Telegram.
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    users_raw = os.environ.get("BOT_USERS", "")
    if not (token and users_raw):
        yield
        return
    users = bot_poller.load_users(users_raw)
    client = bot_telegram.PTBClient(token)
    stop = asyncio.Event()
    task = asyncio.create_task(bot_poller.Poller(path, client, users).run(stop))
    try:
        yield
    finally:
        stop.set()
        task.cancel()  # a long poll can hold for up to 50 s; don't wait it out
        try:
            await task
        except asyncio.CancelledError:
            pass
        await client.aclose()


# Roles per route (tech-design 9, default deny). TODO(K1): K1 builds the real mechanism, which
# checks the role on each request and fails a test for any route without one; until then this
# table is the declaration and tests/test_main.py fails if a route is missing from it.
# "public" means no auth on purpose: only /healthz, which returns no data (tech-design 8).
ROUTE_ROLES: dict[str, frozenset[str]] = {
    "/healthz": frozenset({"public"}),
    "/events": frozenset({"kitchen"}),
}

# A kitchen batch holds what piled up while offline (a heartbeat every few minutes, taps):
# well under this. A bigger batch or body is refused rather than read.
MAX_EVENTS_PER_BATCH = 500
MAX_EVENTS_BODY_BYTES = 512 * 1024


def require_kitchen() -> None:
    """Kitchen auth for kitchen routes (tech-design 9). Denies every request until K1.

    TODO(K1): check the kitchen cookie set by GET /k/{secret}. Until then no kitchen exists,
    so default deny is the safe answer; tests override this dependency.
    """
    raise HTTPException(status_code=401, detail="kitchen not paired")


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


@app.post("/events", dependencies=[Depends(require_kitchen)])
async def post_events(request: Request) -> dict[str, int]:
    """Store a kitchen batch (tech-design 5 and 8): all valid or 400 with nothing stored.

    A repeated event_id (the kitchen resends after reconnecting) is counted as a duplicate
    and stored once; it does not fail the batch.
    """
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_EVENTS_BODY_BYTES:
        raise HTTPException(status_code=413, detail="batch too large")
    body = bytearray()
    async for chunk in request.stream():  # a body without Content-Length is still capped
        body += chunk
        if len(body) > MAX_EVENTS_BODY_BYTES:
            raise HTTPException(status_code=413, detail="batch too large")
    try:
        data: Any = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="body: not JSON") from None
    if (
        not isinstance(data, dict)
        or set(data) != {"events"}
        or not isinstance(data["events"], list)
    ):
        raise HTTPException(status_code=400, detail='body: must be {"events": [...]}')
    batch: list[Any] = data["events"]
    if len(batch) > MAX_EVENTS_PER_BATCH:
        raise HTTPException(status_code=413, detail="batch too large")

    checked: list[events.Event] = []
    for index, raw in enumerate(batch):
        try:
            checked.append(events.validate_kitchen(raw))
        except events.EventError as exc:
            raise HTTPException(status_code=400, detail=f"events[{index}]: {exc}") from None

    stored = 0
    conn = db.connect(request.app.state.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for event in checked:
                stored += events.insert(conn, event)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return {"stored": stored, "duplicates": len(checked) - stored}

"""Ladle web app (issue F1, tech-design 1, 2 and 8).

Startup reads LADLE_DB_PATH, restores a backup into a fresh volume when LADLE_RESTORE is set
(A3), and applies pending migrations before the app serves anything,
so a fresh volume works. It always starts the scheduler (A4, tech-design 6.10), which waits for
the single-runner lease before it runs a job. With TELEGRAM_BOT_TOKEN and BOT_USERS set, the
bot poller (B1) and the loops beside it (alert sending A1, cost line B7, told-cook question B6,
proposal expiry B3, fallback notices P5) start once this copy holds the lease.

FastAPI's /docs, /redoc and /openapi.json are switched off: every route is declared on
purpose (tech-design 9, default deny), and the app is on a public host.

Kitchen pairing and auth (K1, tech-design 9): `GET /k/{secret}` sets the kitchen cookie;
kitchen routes depend on `require_kitchen`; the app-wide `enforce_route_roles` refuses an
undeclared route, and a kitchen cookie on any route not declared for it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)

from app import (
    __version__,
    alerts,
    alive,
    backup,
    clock,
    cost_line,
    db,
    errors,
    events,
    jobs,
    kitchen,
    kitchen_auth,
    llm,
    scheduler,
)
from app.bot import bills as bot_bills
from app.bot import intent as bot_intent
from app.bot import notify as bot_notify
from app.bot import plan_now as bot_plan_now
from app.bot import poller as bot_poller
from app.bot import proposals as bot_proposals
from app.bot import replies as bot_replies
from app.bot import report as bot_report
from app.bot import swap as bot_swap
from app.bot import telegram as bot_telegram
from app.bot import told_cook as bot_told_cook

log = logging.getLogger(__name__)

# Tests only: `LADLE_SCHEDULER=off` (set by the root conftest) keeps the scheduler from running
# jobs at the real time on a test database. It still takes the lease and starts the bot. Ignored
# on Fly (FLY_APP_NAME is set there), so prod can't switch timed jobs off by mistake.
SCHEDULER_ENV = "LADLE_SCHEDULER"


def scheduler_paused() -> bool:
    if os.environ.get(SCHEDULER_ENV, "").strip().lower() != "off":
        return False
    if os.environ.get("FLY_APP_NAME"):
        log.warning("%s=off ignored on Fly", SCHEDULER_ENV)
        return False
    log.warning("scheduler paused (%s=off): no timed job runs", SCHEDULER_ENV)
    return True


async def _stop_tasks(tasks: list[asyncio.Task[None]]) -> None:
    for running in tasks:
        running.cancel()
    for running in tasks:
        try:
            await running
        except asyncio.CancelledError:
            pass


def _start_error_store(path: Path) -> int | None:
    """Record this start and prune. A failure here must never keep the app from starting."""
    try:
        boot_id = errors.start_boot(path)
    except Exception as exc:  # noqa: BLE001 (by type only)
        # No prune either: on a locked database it would wait out a second busy timeout.
        log.warning("start not recorded: %s", type(exc).__name__)
        return None
    try:
        errors.prune(path)
    except Exception as exc:  # noqa: BLE001 (by type only; the daily prune tries again)
        log.warning("error store not pruned: %s", type(exc).__name__)
    return boot_id


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    path = db.db_path_from_env()
    # A fresh volume with LADLE_RESTORE set gets last night's backup before anything else;
    # an existing database is never touched (A3, tech-design 11.1). A failed restore raises,
    # so startup stops and no empty database is created.
    backup.restore_on_startup(path)
    db.migrate(path)
    app.state.db_path = path
    app.state.started_at = clock.now()
    # Error store and restarts (M2, tech-design 11.4): before anything that can fail, so a start
    # that dies below counts as a crash at the next one.
    errors.install()
    boot_id = _start_error_store(path)
    stop = asyncio.Event()
    bot_tasks: list[asyncio.Task[None]] = []
    bot = _build_bot(path, stop, bot_tasks)
    # Read by /alive on each request (M1, 11.5); None with no bot, or until it reaches Telegram.
    app.state.telegram_at = bot.reached_at if bot is not None else lambda: None
    # The scheduler (A4, 6.10) runs whether or not the bot secrets are set; the bot starts only
    # once this copy holds the lease (on_lease), so a second copy runs neither.
    # Every job the schedule names must be registered here: app.main imports only some job
    # modules itself (found in the dry-run sitting: daily_check failed with UnknownJob).
    jobs.load_all()
    runner = scheduler.Scheduler(path, paused=scheduler_paused())
    runner_task = asyncio.create_task(
        runner.run(stop, on_lease=bot.start if bot is not None else None)
    )
    errors_task = asyncio.create_task(errors.run_loop(path, stop))
    try:
        yield
    finally:
        # First: the host may kill the process during a slow stop, which is still a clean one.
        if boot_id is not None:
            errors.stop_boot(path, boot_id)
        stop.set()
        try:
            # A long poll can hold for up to 50 s, a Telegram send for a while: don't wait them
            # out. Alerts resend on the next start, expiry is stateless, an undecided notice is
            # sent on the next start.
            await _stop_tasks(bot_tasks)
            try:  # releases the lease; a job still running is marked interrupted at next start
                await asyncio.wait_for(runner_task, timeout=10)
            except TimeoutError:
                log.warning("scheduler did not stop in time")
            if bot is not None:
                await bot.close()
        finally:  # last, and also when the stop above failed
            await errors_task
            errors.flush(path)


class _Bot:
    """The bot poller and its loops, started by the scheduler's on_lease (A4, 6.10)."""

    def __init__(
        self,
        client: bot_telegram.PTBClient,
        starters: list[Any],
        tasks: list[asyncio.Task[None]],
        drains: list[Any],
        reached_at: Callable[[], datetime | None],
    ) -> None:
        self.client = client
        self.starters = starters
        self.tasks = tasks
        self.drains = drains
        self.reached_at = reached_at
        self.started = False

    def start(self) -> None:
        if self.started:
            return
        self.started = True
        for make in self.starters:
            self.tasks.append(asyncio.create_task(make()))

    async def close(self) -> None:
        if self.started:
            try:  # let a bill being read, or a plan_now run, finish its reply, briefly
                await asyncio.wait_for(
                    asyncio.gather(*(drain() for drain in self.drains)), timeout=10
                )
            except TimeoutError:
                pass
        await self.client.aclose()


def _build_bot(path: Path, stop: asyncio.Event, tasks: list[asyncio.Task[None]]) -> _Bot | None:
    # The bot poller runs only when both secrets are set (B1, tech-design 8.1): CI, local runs
    # and the app before go-live start none, so nothing reaches Telegram.
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    users_raw = os.environ.get("BOT_USERS", "")
    if not (token and users_raw):
        return None
    users = bot_poller.load_users(users_raw)
    client = bot_telegram.PTBClient(token)
    # The Report a problem button stays under each admin's chat, nobody else's (M5, 11.8).
    client.under_chat = {u.chat_id: bot_report.LABEL for u in users.values() if u.admin}
    # Intent (B2, tech-design 8.2) needs the model key; without it the first message gets the
    # "can't read messages" reply and slash commands still work (B4, 8.5).
    model = llm.LLM(path, llm.make_client()) if os.environ.get("ANTHROPIC_API_KEY") else None
    # Proposals and Confirm (B3, tech-design 8.4): write actions become proposals, taps decide.
    proposals = bot_proposals.Proposals(path, client, users)
    # The 8 PM told-cook question (B6, tech-design 8.7): its typed answer is a proposal, its
    # Yes/No taps (`t:`) are routed ahead of Confirm and Cancel.
    proposals.register(bot_told_cook.SPEC)
    told_cook = bot_told_cook.ToldCook(path, client, users)
    proposals.route(bot_told_cook.PREFIX, told_cook.on_callback)
    # Bill photos and their buttons (I3, tech-design 6.7): `b:` taps routed like B6's `t:`;
    # correct_bill_line is a proposal of kind `none`.
    bills = bot_bills.Bills(path, model, client, users)
    proposals.register(bills.correction_spec())
    proposals.route(bot_bills.PREFIX, bills.on_callback)
    # Typed save anyway / discard and plan_now (B9, tech-design 8.9); notes are in
    # proposals.default_specs().
    for spec in bills.typed_specs():
        proposals.register(spec)
    plan_now = bot_plan_now.PlanNow(path, client, users, llm=model)
    proposals.register(plan_now.spec)
    # Read replies and slash commands (B4, 8.5).
    holder: list[bot_poller.Poller] = []
    reads = bot_replies.Reads(path, client, dropped=lambda: holder[0].dropped if holder else 0)
    # Swap a meal (B5, 8.6): registers swap_meal on proposals, routes its own buttons, /swap.
    swaps = bot_swap.Swaps(path, client, proposals, llm=model)
    proposals.route("s:", swaps.on_callback)
    proposals.route("m:", swaps.on_callback)
    reads.swap_command = swaps.command
    intent = bot_intent.Intent(
        path,
        model,
        client,
        # swap_meal goes to the swap flow, not to proposals' generic propose handler.
        handlers={**proposals.handlers(), **reads.handlers(), "swap_meal": swaps.handler},
        commands=reads,
        reports=bot_report.Reports(path, client),
    )
    poller = bot_poller.Poller(
        path,
        client,
        users,
        on_text=intent.on_text,
        on_callback=proposals.on_callback,
        on_photo=bills.on_photo,
    )
    holder.append(poller)
    starters = [
        lambda: poller.run(stop),
        # Proposal expiry every 5 minutes (B3, 6).
        lambda: proposals.run_loop(stop),
        # Alert sending every minute; the scheduler runs job `alerts` (A1, 11.2; A4, 6.10).
        lambda: alerts.run_loop(path, client, users, stop),
        # The Sunday 21:30 cost line, checked every 5 minutes (B7, tech-design 7.3).
        lambda: cost_line.run_loop(path, client, users, stop),
        # The 20:00 IST told-cook question, checked every 5 minutes (B6, tech-design 8.7).
        lambda: told_cook.run_loop(stop),
        # Fallback notices for job runs, checked every 5 minutes (P5, tech-design 6.9).
        lambda: bot_notify.run_loop(path, client, users, stop),
    ]
    return _Bot(client, starters, tasks, [bills.drain, plan_now.drain], lambda: poller.reached_at)


# Roles per route (tech-design 9, default deny), read on every request by
# `enforce_route_roles`. "public" means no auth on purpose: only /healthz and /alive, which
# return no data (tech-design 8). "pairing" is GET /k/{secret}: the secret in the path is the
# credential. tests/test_main.py fails for a route missing here or whose roles don't match
# its auth dependency.
ROUTE_ROLES: dict[str, frozenset[str]] = {
    "/healthz": frozenset({"public"}),
    "/alive": frozenset({"public"}),
    "/k/{secret}": frozenset({"pairing"}),
    "/kitchen": frozenset({"kitchen"}),
    "/kitchen/week.json": frozenset({"kitchen"}),
    "/kitchen/photo/{dish_id}": frozenset({"kitchen"}),
    "/kitchen/audio/{dish_id}": frozenset({"kitchen"}),
    "/kitchen/sw.js": frozenset({"kitchen"}),
    "/events": frozenset({"kitchen"}),
}

# Roles a valid kitchen cookie may use; anything else answers 403 to it (prd 12 K5).
KITCHEN_MAY_USE = frozenset({"public", "pairing", "kitchen"})

# A kitchen batch holds what piled up while offline (a heartbeat every few minutes, taps):
# well under this. A bigger batch or body is refused rather than read.
MAX_EVENTS_PER_BATCH = 500
MAX_EVENTS_BODY_BYTES = 512 * 1024

# Both pairing answers: the secret is in the URL, so nothing caches it or sends it onward.
PAIRING_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

SETUP_MESSAGE = "Ask Kirushanth to set up this screen"  # prd 4.1, first run and signed out
SETUP_PAGE = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    "<title>Ladle</title></head>"
    f"<body><p>{SETUP_MESSAGE}</p></body></html>"
)


# The kitchen page (K2, tech-design 8.3): one HTML file with inline CSS and script, so the
# kitchen needs no static mount (mounts skip the role check). Each answer gets a fresh nonce.
KITCHEN_TEMPLATE = (Path(__file__).parent / "templates" / "kitchen.html").read_text(
    encoding="utf-8"
)
KITCHEN_CSP = (
    "default-src 'self'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
    "img-src 'self'; media-src 'self'; connect-src 'self'; worker-src 'self'; object-src 'none'; "
    "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)

# The kitchen's service worker (K3, tech-design 8.3 "Offline cache"). Its scope is /kitchen,
# wider than its own folder, so it needs Service-Worker-Allowed. The app version in it makes
# a deploy change its bytes, so the browser installs the new worker.
KITCHEN_SW = (
    (Path(__file__).parent / "templates" / "kitchen-sw.js")
    .read_text(encoding="utf-8")
    .replace("__APP_VERSION__", __version__)
)
KITCHEN_SW_HEADERS = {
    "Cache-Control": "no-cache",
    "Service-Worker-Allowed": "/kitchen",
    "Content-Security-Policy": "default-src 'self'",
    "X-Content-Type-Options": "nosniff",
}

# Photos and clips change rarely; the page asks again within the hour.
MEDIA_CACHE_CONTROL = "private, max-age=3600"


class RedactPairingPath(logging.Filter):
    """Keep the pairing secret out of uvicorn's access log (which Fly keeps as app logs).

    uvicorn's access record args are (client, method, path, http_version, status).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            if args[2].startswith("/k/"):
                record.args = (*args[:2], "/k/[redacted]", *args[3:])
        return True


# uvicorn configures its loggers before it imports the app, so this filter stays on.
logging.getLogger("uvicorn.access").addFilter(RedactPairingPath())


class KitchenNotPaired(Exception):
    """No valid kitchen cookie on a kitchen route: 401 (set-up page on GET /kitchen)."""

    def __init__(self, had_cookie: bool) -> None:
        super().__init__("kitchen not paired")
        self.had_cookie = had_cookie


def require_kitchen(request: Request) -> None:
    """Kitchen auth for kitchen routes (tech-design 9): a valid `ladle_kitchen` cookie."""
    cookie = request.cookies.get(kitchen_auth.COOKIE)
    if not kitchen_auth.cookie_ok(cookie):
        raise KitchenNotPaired(had_cookie=cookie is not None)


def enforce_route_roles(request: Request) -> None:
    """App-wide default deny (tech-design 9), on every route including ones added later.

    An undeclared route answers 403 before its handler runs. A valid kitchen cookie on a
    route not declared for the kitchen answers 403. Requests without a credential go on to
    the route's own auth dependency (require_kitchen, later C1's capture check).
    """
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    roles = ROUTE_ROLES.get(path) if isinstance(path, str) else None
    if not roles:
        raise HTTPException(status_code=403, detail="forbidden")
    if roles <= KITCHEN_MAY_USE:
        return
    if kitchen_auth.cookie_ok(request.cookies.get(kitchen_auth.COOKIE)):
        raise HTTPException(status_code=403, detail="forbidden")


app = FastAPI(
    title="Ladle",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    dependencies=[Depends(enforce_route_roles)],
)
app.add_middleware(errors.RouteErrors)


@app.exception_handler(KitchenNotPaired)
async def kitchen_not_paired(request: Request, exc: KitchenNotPaired) -> Response:
    """401. GET /kitchen shows only the set-up message (prd 4.1, 12 K7); a stale or wrong
    cookie is cleared so the screen reads as signed out. Nothing about the plan is sent."""
    response: Response
    if request.url.path == "/kitchen":
        response = HTMLResponse(SETUP_PAGE, status_code=401, headers={"Cache-Control": "no-store"})
    else:
        response = PlainTextResponse("kitchen not paired", status_code=401)
    if exc.had_cookie:
        response.delete_cookie(
            kitchen_auth.COOKIE, path="/", secure=True, httponly=True, samesite="lax"
        )
    return response


PROBE_HEADER = "X-Ladle-Probe"
FLY_PROBE = "fly"  # sent by fly.toml's check: app-only answer (tech-design 11.3)


def _read_only(path: Path) -> sqlite3.Connection:
    """Read only: a missing file must stay missing (A3's restore refuses an existing one)."""
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@app.get("/healthz", response_class=PlainTextResponse)
def healthz(request: Request) -> Response:
    """Kitchen and app health, and Fly's probe (tech-design 11.3); fixed text, no auth.

    Fly's probe gets 200 while the process answers. Anyone else gets 503 while the kitchen is
    offline (alerts.kitchen_offline), or when the database can't be read.
    """
    if request.headers.get(PROBE_HEADER) == FLY_PROBE:
        return PlainTextResponse("ok")
    try:
        conn = _read_only(request.app.state.db_path)
        try:
            offline = alerts.kitchen_offline(conn, clock.now())
        finally:
            conn.close()
    except (sqlite3.Error, OSError, RuntimeError) as exc:
        log.warning("healthz: database unreadable (%s)", type(exc).__name__)
        return PlainTextResponse("unavailable", status_code=503)
    if offline:
        return PlainTextResponse("kitchen offline", status_code=503)
    return PlainTextResponse("ok")


@app.api_route("/alive", methods=["GET", "HEAD"], response_class=PlainTextResponse)
def alive_page(request: Request) -> Response:
    """For the outside checker (M1, tech-design 11.5): 503 when no alert could get out.

    HEAD too, because some checkers send it. The body never says why; the host log does.
    """
    state = request.app.state
    try:
        conn = _read_only(state.db_path)
        try:
            codes = alive.failing(
                conn, clock.now(), started_at=state.started_at, telegram_at=state.telegram_at()
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 (any failure here is "down"; logged by type only)
        unreadable = isinstance(exc, sqlite3.Error | OSError)
        codes = ["database" if unreadable else "check_failed"]
        log.warning("alive: down (%s: %s)", codes[0], type(exc).__name__)
    else:
        if codes:
            log.warning("alive: down (%s)", ", ".join(codes))
    headers = {"Cache-Control": "no-store"}
    if codes:
        return PlainTextResponse("down", status_code=503, headers=headers)
    return PlainTextResponse("ok", headers=headers)


@app.get("/k/{secret}")
def pair_kitchen(secret: str) -> Response:
    """Pair the kitchen screen (tech-design 9): the right secret sets the cookie, else 404."""
    cookie = kitchen_auth.pair(secret)
    if cookie is None:
        return PlainTextResponse("not found", status_code=404, headers=PAIRING_HEADERS)
    response = RedirectResponse("/kitchen", status_code=303, headers=PAIRING_HEADERS)
    response.set_cookie(
        kitchen_auth.COOKIE,
        cookie,
        max_age=kitchen_auth.MAX_AGE_S,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return response


@app.get("/kitchen", response_class=HTMLResponse, dependencies=[Depends(require_kitchen)])
def kitchen_page() -> Response:
    """The kitchen screen (prd 4.1, tech-design 8.3). The script picks the slot on the device."""
    nonce = secrets.token_urlsafe(18)
    # Dry-run clock offset in ms (tech-design 6.11): 0 unless LADLE_DRY_RUN=1.
    offset_ms = int(clock.dry_run_offset().total_seconds() * 1000)
    html = (
        KITCHEN_TEMPLATE.replace("__NONCE__", nonce)
        .replace("__APP_VERSION__", __version__)
        .replace("__CLOCK_OFFSET_MS__", str(offset_ms))
        .replace("__DRY_RUN__", "1" if os.environ.get(clock.DRY_RUN_ENV) == "1" else "0")
    )
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": KITCHEN_CSP.format(nonce=nonce),
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/kitchen/sw.js", dependencies=[Depends(require_kitchen)])
def kitchen_service_worker() -> Response:
    """The kitchen's offline cache worker (K3, tech-design 8.3); no plan data in it."""
    return Response(KITCHEN_SW, media_type="text/javascript", headers=KITCHEN_SW_HEADERS)


def _kitchen_conn(request: Request) -> sqlite3.Connection:
    conn = db.connect(request.app.state.db_path)
    conn.row_factory = sqlite3.Row
    return conn


@app.get("/kitchen/week.json", dependencies=[Depends(require_kitchen)])
def kitchen_week(request: Request) -> Response:
    """This week for the kitchen: yesterday to 7 days ahead (tech-design 8, 8.3)."""
    conn = _kitchen_conn(request)
    try:
        body = kitchen.week(conn)
    finally:
        conn.close()
    return Response(
        json.dumps(body, ensure_ascii=False),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


def _media(request: Request, dish_id: int, kind: kitchen.Kind) -> Response:
    conn = _kitchen_conn(request)
    try:
        path = kitchen.media_file(conn, dish_id, kind)
    finally:
        conn.close()
    if path is None:
        return PlainTextResponse("not found", status_code=404)
    return FileResponse(
        path,
        media_type=kitchen.media_type(path, kind),
        headers={"Cache-Control": MEDIA_CACHE_CONTROL, "X-Content-Type-Options": "nosniff"},
    )


@app.get("/kitchen/photo/{dish_id}", dependencies=[Depends(require_kitchen)])
def kitchen_photo(request: Request, dish_id: int) -> Response:
    """A dish's photo, only for a dish shown this week; 404 when missing (tech-design 8.3)."""
    return _media(request, dish_id, "photo")


@app.get("/kitchen/audio/{dish_id}", dependencies=[Depends(require_kitchen)])
def kitchen_audio(request: Request, dish_id: int) -> Response:
    """A dish's chosen clip, only for a dish shown this week; 404 when missing (8.3)."""
    return _media(request, dish_id, "audio")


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

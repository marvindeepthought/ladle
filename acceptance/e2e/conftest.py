"""Kitchen E2E harness for K2 (GitHub issue #28; tech-design 8.3, "E2E harness").

Run: `LADLE_E2E_BROWSER=<chrome or chromium executable> pytest acceptance/e2e -q`
(unset: Playwright's default browser).

- The app runs as a subprocess: `python -m uvicorn app.main:app --host 127.0.0.1 --port <free>`
  with `LADLE_DB_PATH`, `KITCHEN_SECRET` (made at runtime) and `LADLE_MEDIA_DIR` in a temp
  folder. Startup applies the migrations; the synthetic week from
  `acceptance/fixtures/k2/world.py` is then written with `sqlite3`.
- A real Chrome or Chromium is driven with Python Playwright, started with
  `--disable-background-networking`. Every context aborts any request whose host is not
  localhost or 127.0.0.1 and the test fails naming the host (the no-network plugin can't see
  the browser process; known-limits).
- Each page pairs through `http://localhost:<port>/k/<secret>` and fakes the device clock
  with `page.clock`. The server clock is the real one, so dates come from the real window.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlsplit

import pytest
from kitchen_e2e import (
    BROWSER_ENV,
    LOCAL_HOSTS,
    REPO_ROOT,
    WORLD,
    Kitchen,
    Server,
    _free_port,
    _wait_up,
)


@pytest.fixture(scope="session")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    root = tmp_path_factory.mktemp("kitchen_e2e")
    media = root / "media"
    media.mkdir()
    db_path = root / "ladle.db"
    secret = secrets.token_hex(32)
    port = _free_port()
    log = root / "app.log"
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"LADLE_RESTORE", "TELEGRAM_BOT_TOKEN", "BOT_USERS"}
    }
    env.update(
        {
            "LADLE_DB_PATH": str(db_path),
            "KITCHEN_SECRET": secret,
            "LADLE_MEDIA_DIR": str(media),
            "PYTHONPATH": os.pathsep.join(
                p for p in (str(REPO_ROOT), env.get("PYTHONPATH", "")) if p
            ),
        }
    )
    with log.open("wb") as log_file:
        proc = subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=REPO_ROOT,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    try:
        _wait_up(port, proc, log)
        conn = sqlite3.connect(db_path)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        finally:
            conn.close()
        assert {"dishes", "meals", "plans", "audio_clips"} <= tables, (
            "K2 E2E setup: the app did not apply the migrations"
        )
        world = WORLD.seed(db_path, media)
        yield Server(port, secret, db_path, media, world, log)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture(scope="session")
def browser() -> Iterator[Any]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        pytest.fail(f"K2 E2E: Python Playwright is not installed (tech-design 8.3): {exc}")
    executable = os.environ.get(BROWSER_ENV) or None
    with sync_playwright() as pw:
        instance = pw.chromium.launch(
            executable_path=executable,
            headless=True,
            args=["--disable-background-networking"],
        )
        try:
            yield instance
        finally:
            instance.close()


@pytest.fixture
def kitchen_factory(server: Server, browser: Any) -> Iterator[Callable[..., Kitchen]]:
    made: list[Kitchen] = []

    def make(timezone_id: str = "Asia/Kolkata") -> Kitchen:
        context = browser.new_context(timezone_id=timezone_id, locale="en-GB")
        kitchen = Kitchen(server, context)

        def guard(route: Any) -> None:
            url = route.request.url
            host = urlsplit(url).hostname or ""
            if url.startswith(("data:", "blob:", "about:")):
                route.continue_()
            elif host not in LOCAL_HOSTS:
                kitchen.blocked.append(host)
                route.abort()
            elif kitchen._offline and urlsplit(url).path == "/kitchen/week.json":
                kitchen.failed_week_fetches.append(url)
                route.abort("internetdisconnected")
            else:
                route.continue_()

        context.route("**/*", guard)
        made.append(kitchen)
        return kitchen

    yield make
    for kitchen in made:
        kitchen.context.close()
        assert not kitchen.blocked, (
            "K2 E2E: the kitchen page tried to reach non-local hosts: "
            f"{sorted(set(kitchen.blocked))}"
        )


@pytest.fixture
def kitchen(kitchen_factory: Callable[..., Kitchen]) -> Kitchen:
    return kitchen_factory()

"""Builder's kitchen browser tests (K2): a server and browser like acceptance/e2e's.

Reuses the acceptance harness helpers read-only (`acceptance/e2e/kitchen_e2e.py`, the
synthetic week in `acceptance/fixtures/k2/world.py`); never edits them. Run with the kitchen
E2E command: `pytest acceptance/e2e -q && pytest tests/e2e -q` (env `LADLE_E2E_BROWSER`).
"""

from __future__ import annotations

import importlib.util
import os
import secrets
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


HARNESS = _load("k2_kitchen_e2e_builder", REPO_ROOT / "acceptance" / "e2e" / "kitchen_e2e.py")


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Any]:
    root = tmp_path_factory.mktemp("kitchen_events")
    media = root / "media"
    media.mkdir()
    db_path = root / "ladle.db"
    secret = secrets.token_hex(32)
    port = HARNESS._free_port()
    log = root / "app.log"
    env = {k: v for k, v in os.environ.items() if k not in {"TELEGRAM_BOT_TOKEN", "BOT_USERS"}}
    env.update(
        {
            "LADLE_DB_PATH": str(db_path),
            "KITCHEN_SECRET": secret,
            "LADLE_MEDIA_DIR": str(media),
            "PYTHONPATH": str(REPO_ROOT),
        }
    )
    with log.open("wb") as out:
        proc = subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1"]
            + ["--port", str(port)],
            cwd=REPO_ROOT,
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    try:
        HARNESS._wait_up(port, proc, log)
        world = HARNESS.WORLD.seed(db_path, media)
        yield HARNESS.Server(port, secret, db_path, media, world, log)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        instance = pw.chromium.launch(
            executable_path=os.environ.get(HARNESS.BROWSER_ENV) or None,
            headless=True,
            args=["--disable-background-networking"],
        )
        try:
            yield instance
        finally:
            instance.close()


@pytest.fixture
def kitchen(server: Any, browser: Any) -> Iterator[Any]:
    context = browser.new_context(timezone_id="Asia/Kolkata")
    kitchen = HARNESS.Kitchen(server, context)

    def guard(route: Any) -> None:
        url = route.request.url
        if (urlsplit(url).hostname or "") not in HARNESS.LOCAL_HOSTS:
            kitchen.blocked.append(urlsplit(url).hostname or url)
            route.abort()
        elif kitchen._offline and urlsplit(url).path == "/kitchen/week.json":
            route.abort("internetdisconnected")
        else:
            route.continue_()

    context.route("**/*", guard)
    yield kitchen
    context.close()
    assert not kitchen.blocked, f"the page tried to reach {sorted(set(kitchen.blocked))}"
